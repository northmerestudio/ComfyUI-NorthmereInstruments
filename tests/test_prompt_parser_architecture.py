"""Regressions for the typed AST and nested-token lexical boundaries."""
from dataclasses import FrozenInstanceError

import pytest

from northmere_instruments.dynamic_prompt_ast import BinaryExpr, NameExpr, NotExpr
from northmere_instruments.dynamic_prompt_parser import eval_expr, parse_expr
from northmere_instruments.dynamic_prompt_sampler import PromptLanguageError, expand_prompt


def test_rules_have_immutable_typed_ast_with_correct_precedence():
    expression = parse_expr('!day & (sun | moon)')
    assert expression == BinaryExpr('and', NotExpr(NameExpr('day')),
                                    BinaryExpr('or', NameExpr('sun'), NameExpr('moon')))
    assert eval_expr(expression, {'sun'})
    assert not eval_expr(expression, {'sun', 'day'})
    with pytest.raises(FrozenInstanceError):
        expression.operator = 'or'


@pytest.mark.parametrize(('source', 'options'), [
    ('{${"contains } and |"} | plain}', {'contains } and |', 'plain'}),
    ('fn echo(value: text) = $value\n{$echo("red|blue}") | plain}', {'red|blue}', 'plain'}),
    ('fn caps(value: text) = ${upper(value)}\n'
     '{$caps("a,(b|c)}") | plain}', {'A,(B|C)}', 'plain'}),
    ('const closer: text = "}"\n$closer', {'}'}),
    ('fn echo(value: text = "}") = $value\n$echo()', {'}'}),
    ('fn f() = ${"{unbalanced looking} literal"}\n$f()', {'{unbalanced looking} literal'}),
    ('fn f() = ${upper(\n    "}")\n}\n$f()', {'}'}),
])
def test_nested_delimiters_and_quotes_are_not_control_syntax(source, options):
    assert {expand_prompt(source, seed) for seed in range(30)} == options


@pytest.mark.parametrize(('source', 'diagnostic'), [
    ('first\n${"unterminated}', 'Line 2, column 1: unclosed computed expression'),
    ('first\n{red | $f("unterminated)', 'Line 2, column 10: unclosed function call'),
    ('require ' + '!' * 513 + 'x -> x\n{x => A | _ => B}', 'Boolean expression too complex'),
    ('const big: text = ' + repr('x' * 10001) + '\n$big', 'function literal too large'),
])
def test_invalid_or_excessive_tokens_fail_with_diagnostics(source, diagnostic):
    with pytest.raises(PromptLanguageError, match=diagnostic):
        expand_prompt(source)


def test_existing_literal_quote_semantics_unchanged():
    assert set(expand_prompt('{"one" | "two"}', s) for s in range(30)) == {'"one"', '"two"'}
