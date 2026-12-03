"""Bounded search regressions."""
from __future__ import annotations

import pytest

from northmere_instruments import dynamic_prompt_sampler as sampler
from northmere_instruments.dynamic_prompt_parser import enumerate_outcomes, parse
from northmere_instruments.dynamic_prompt_sampler import PromptLanguageError, expand_prompt


REFERENCE = '''choose outfit = {casual @3 | formal}
let scene = {indoors => studio | outdoors => garden}
let light = {soft => soft | hard => hard}
require outdoors -> soft
prefer indoors & hard * 2
?outfit.casual{shirt}?outfit.formal{jacket} $scene $light {book | cup}'''


@pytest.mark.parametrize(('seed', 'exact', 'approximate', 'attempts'), [
    (0, 'shirt studio hard book', 'shirt garden soft cup', 5),
    (1, 'shirt studio hard book', 'jacket studio hard book', 4),
    (2, 'shirt studio hard book', 'shirt garden soft cup', 5),
    (4, 'shirt studio hard cup', 'shirt studio soft book', 4),
    (42, 'jacket garden soft cup', 'shirt garden soft book', 4),
    (999, 'jacket studio soft cup', 'jacket garden soft cup', 4),
    (2**64 - 1, 'shirt studio soft book', 'shirt studio hard cup', 4),
])
def test_original_seed_vectors(seed: int, exact: str, approximate: str, attempts: int) -> None:
    assert expand_prompt(REFERENCE, seed, mode='exact') == exact
    result, trace = expand_prompt(REFERENCE, seed, mode='approximate', with_trace=True)
    assert result == approximate
    assert trace['attempts'] == attempts


def _pressure_prompt() -> str:
    decisions = '\n'.join(f'choose noise{i} = {{a | b}}' for i in range(18))
    preferences = '\n'.join(f'prefer noise{i}.a * 2' for i in range(18))
    return ('choose route = {blocked @1000000 | open}\n' + decisions + '\n'
            'require route.blocked -> east & west\n'
            'prefer route.blocked * 2\n' + preferences + '\n'
            '?route.open{open} {east => east | west => west}')


def test_search_recovers_from_exponential_backtracking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sampler, 'MAX_SEARCH', 2048)
    result, trace = expand_prompt(_pressure_prompt(), 0, mode='approximate', with_trace=True)
    assert result in ('open east', 'open west')
    assert 'route.open' in trace['facts']
    assert sampler.INITIAL_SEARCH < trace['attempts'] < 1100
    assert expand_prompt(_pressure_prompt(), 0, mode='approximate', with_trace=True) == (result, trace)


@pytest.mark.parametrize('source', [
    REFERENCE,
    'require start -> a & b\n{start => {a => A | b => B} @1000 | start => {a,b => AB | _ => N}}',
    'require x & !y -> z\nrequire z -> !w\n{x => X | _ => N}{y => Y | _ => N}{z => Z | w => W}',
    'let repeat = {a => A | b => B}\nrequire a -> b\n$repeat $repeat ?a{a}',
    'choose look = {plain | ornate}\nrequire look.ornate -> blue\n'
    'prefer look.ornate & blue * 3\n?look.plain{{small | large}} {blue => B | red => R}',
])
def test_pruned_search_matches_valid_exact_outcomes(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sampler, 'INITIAL_SEARCH', 0)
    valid = {(text, facts) for text, facts, _ in enumerate_outcomes(parse(source))}
    for seed in range(50):
        result, trace = expand_prompt(source, seed, mode='approximate', with_trace=True)
        assert (result, frozenset(trace['facts'])) in valid
        assert expand_prompt(source, seed, mode='approximate', with_trace=True) == (result, trace)


def test_pruned_search_rejects_unsatisfiable_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sampler, 'INITIAL_SEARCH', 0)
    source = 'require start -> a & b\n{start => {a => A | b => B} | start => N}'
    with pytest.raises(PromptLanguageError, match='No rule-consistent selection found'):
        expand_prompt(source, mode='approximate')


def test_total_attempt_budget_is_retained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sampler, 'INITIAL_SEARCH', 1)
    monkeypatch.setattr(sampler, 'MAX_SEARCH', 2)
    source = 'require a -> b\n{a => A | _ => N}{b => B | _ => N}'
    with pytest.raises(PromptLanguageError, match='Bounded constraint search exhausted'):
        expand_prompt(source, mode='approximate')


def test_flat_tagged_choices_do_not_use_the_python_call_stack() -> None:
    source = ' '.join('{a => A | _ => B}' for _ in range(1100))
    result, trace = expand_prompt(source, 0, mode='approximate', with_trace=True)
    assert len(result.split()) == 1100
    assert trace['attempts'] == 1101


def test_deep_reference_failure_has_prompt_diagnostic() -> None:
    source = '\n'.join(f'let ref{i} = $ref{i + 1}' for i in range(1100)) + '\nlet ref1100 = end\n$ref0'
    with pytest.raises(PromptLanguageError, match='Prompt nesting exceeds recursion limit'):
        expand_prompt(source, mode='approximate')


def test_pruned_search_retains_weights_and_preferences(monkeypatch: pytest.MonkeyPatch) -> None:
    source = 'require a -> a\nprefer a * 4\n{a => A @2 | b => B}'
    expected = [expand_prompt(source, seed, mode='approximate') for seed in range(100)]
    monkeypatch.setattr(sampler, 'INITIAL_SEARCH', 0)
    actual = [expand_prompt(source, seed, mode='approximate') for seed in range(100)]
    assert actual == expected
    assert 80 < actual.count('A') < 100
