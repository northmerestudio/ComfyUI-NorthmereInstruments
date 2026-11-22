"""Prompt expansion: exact small-state sampling and bounded constrained search.

Approximate search enforces hard rules but does not reproduce exact probabilities.
"""
from __future__ import annotations

import logging
import math
import random
import re
from typing import Literal, TypeAlias

from . import dynamic_prompt_parser as language

MAX_NODES = 30000
MAX_RENDERED = 1000000
MAX_SEARCH = 200000
EXACT_BUDGET = 12000


class PromptLanguageError(ValueError):
    """Invalid prompt or a sampling resource limit was reached."""


def _expand_refs(
    nodes: tuple[language.Node, ...], templates: dict[str, tuple[language.Node, ...]],
    count: list[int], stack: tuple[str, ...] = (),
) -> tuple[language.Node, ...]:
    result: list[language.Node] = []
    for node in nodes:
        count[0] += 1
        if count[0] > MAX_NODES:
            raise PromptLanguageError('Expanded AST exceeds node budget')
        if isinstance(node, language.Ref):
            if node.name in stack:
                raise PromptLanguageError('Cyclic template reference')
            result.extend(_expand_refs(templates[node.name], templates, count, stack + (node.name,)))
        elif isinstance(node, language.Choice):
            branches = tuple(
                language.Branch(_expand_refs(b.children, templates, count, stack), b.facts, b.weight)
                for b in node.branches
            )
            result.append(language.Choice(branches))
        elif isinstance(node, language.Conditional):
            result.append(language.Conditional(node.condition, _expand_refs(node.children, templates, count, stack)))
        else:
            result.append(node)
    return tuple(result)


def _possible(nodes: tuple[language.Node, ...]) -> set[str]:
    facts: set[str] = set()
    for node in nodes:
        if isinstance(node, language.Choice):
            for b in node.branches:
                facts.update(b.facts)
                facts.update(_possible(b.children))
    return facts


def _render(
    nodes: tuple[language.Node, ...], facts: frozenset[str],
    rng: random.Random, count: list[int],
) -> str:
    out: list[str] = []
    for node in nodes:
        if isinstance(node, language.Text):
            out.append(node.value)
            count[0] += len(node.value)
        elif isinstance(node, language.Conditional):
            if node.condition in facts:
                out.append(_render(node.children, facts, rng, count))
        elif isinstance(node, language.Choice):
            choice = rng.choices(node.branches, weights=[float(b.weight) for b in node.branches], k=1)[0]
            out.append(_render(choice.children, facts, rng, count))
        else:
            raise AssertionError(type(node))
        if count[0] > MAX_RENDERED:
            raise PromptLanguageError('Rendered prompt exceeds size limit')
    return ''.join(out)


def _expr_names(expr: language.Expression) -> set[str]:
    if isinstance(expr, language.NameExpr):
        return {expr.name}
    if isinstance(expr, language.NotExpr):
        return _expr_names(expr.operand)
    return _expr_names(expr.left) | _expr_names(expr.right)


def _tri(
    expr: language.Expression, present: frozenset[str], possible: set[str],
) -> bool | None:
    """False/True/None for definitely false/true/as-yet-undecided."""
    if isinstance(expr, language.NameExpr):
        return True if expr.name in present else None if expr.name in possible else False
    if isinstance(expr, language.NotExpr):
        value = _tri(expr.operand, present, possible)
        return None if value is None else not value
    a = _tri(expr.left, present, possible)
    b = _tri(expr.right, present, possible)
    if expr.operator == 'and':
        return False if a is False or b is False else True if a is True and b is True else None
    return True if a is True or b is True else False if a is False and b is False else None


def _bounded_sample(p: language.Program, seed: int) -> tuple[str, dict[str, object]]:
    rng = random.Random(seed)
    tree = _expand_refs(p.body, p.templates, [0])
    decisions: list[language.Choice] = []
    for name, variants in p.decisions.items():
        branches = [language.Branch((), frozenset({name + '.' + v}), w) for v, w in variants]
        decisions.append(language.Choice(tuple(branches)))
    tree = tuple(decisions) + tree
    drivers = set().union(*(_expr_names(a) | _expr_names(b) for a, b in p.requirements)) if p.requirements else set()
    pref_names = set().union(*(_expr_names(a) for a, _ in p.preferences)) if p.preferences else set()
    count = [0]

    def search(
        nodes: tuple[language.Node, ...], selected: frozenset[str],
    ) -> tuple[tuple[language.Node, ...], frozenset[str]] | None:
        count[0] += 1
        if count[0] > MAX_SEARCH:
            raise PromptLanguageError('Bounded constraint search exhausted; simplify rules or choices')
        possible = _possible(nodes)
        for a, b in p.requirements:
            lhs = _tri(a, selected, possible)
            rhs = _tri(b, selected, possible)
            if lhs is True and rhs is False:
                return None
        candidates = []
        for i, node in enumerate(nodes):
            if isinstance(node, language.Choice):
                tags = _possible((node,))
                if tags:
                    priority = 3 if tags & pref_names else 2 if tags & drivers else 1
                    candidates.append((priority, i, node))
        if not candidates:
            if all((not language.eval_expr(a, selected) or language.eval_expr(b, selected) for a, b in p.requirements)):
                return (nodes, selected)
            return None
        _, index, choice = max(candidates, key=lambda t: t[0])
        remaining = list(choice.branches)
        while remaining:
            weights = []
            for branch in remaining:
                after = selected | branch.facts
                w = float(branch.weight)
                for predicate, factor in p.preferences:
                    if language.eval_expr(predicate, after) and (not language.eval_expr(predicate, selected)):
                        w *= float(factor)
                if not math.isfinite(w) or w <= 0:
                    raise PromptLanguageError('Preference weights overflow')
                weights.append(w)
            idx = rng.choices(range(len(remaining)), weights=weights, k=1)[0]
            branch = remaining.pop(idx)
            proposal = nodes[:index] + branch.children + nodes[index + 1:]
            answer = search(proposal, selected | branch.facts)
            if answer is not None:
                return answer
        return None
    resolved = search(tree, frozenset())
    if resolved is None:
        raise PromptLanguageError('No rule-consistent selection found')
    nodes, facts = resolved
    return (_render(nodes, facts, rng, [0]), {'mode': 'approximate', 'facts': sorted(facts), 'attempts': count[0]})


SamplingMode: TypeAlias = Literal['auto', 'exact', 'approximate']


def expand_prompt(
    source: str, seed: int = 0, *, mode: SamplingMode = 'auto', with_trace: bool = False,
) -> str | tuple[str, dict[str, object]]:
    """Expand a prompt with deterministic seed and optional solver trace.

    Exact mode draws from the normalized derivation distribution. Automatic
    mode falls back to bounded search when exact enumeration is too large.
    """
    if not isinstance(source, str):
        raise PromptLanguageError('Prompt must be text')
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0 or (seed >= 2 ** 64):
        raise PromptLanguageError('Seed must be an unsigned 64-bit integer')
    if mode not in ('auto', 'exact', 'approximate'):
        raise PromptLanguageError('Invalid sampling mode')
    # Reject legacy directives rather than treating them as literal text.
    if re.search('(?<!\\\\)@(?:pick|if|use|define|rules|end)\\b', source):
        raise PromptLanguageError('Legacy v3 @directive syntax is unsupported; convert this template to the current syntax')
    try:
        p = language.parse(source)
    except language.LanguageError as e:
        if e.offset is not None:
            line = source.count('\n', 0, e.offset) + 1
            column = e.offset - source.rfind('\n', 0, e.offset)
            raise PromptLanguageError(f'Line {line}, column {column}: {e}') from e
        raise PromptLanguageError(str(e)) from e
    if mode != 'approximate':
        try:
            outcomes = language.enumerate_outcomes(p, max_states=EXACT_BUDGET)
            if seed < 2 ** 63:
                output, facts = language.exact_sample(p, seed, outcomes)
            else:
                output, facts = language.exact_sample(p, seed - 2 ** 64, outcomes)
            trace = {'mode': 'exact', 'facts': sorted(facts), 'states': len(outcomes)}
            return (output, trace) if with_trace else output
        except language.LanguageError as e:
            if 'budget exceeded' not in str(e) or mode == 'exact':
                raise PromptLanguageError(str(e)) from e
    result, trace = _bounded_sample(p, seed)
    logging.getLogger(__name__).debug('Northmere prompt used bounded approximate search: %s', trace)
    return (result, trace) if with_trace else result
