"""Prompt expansion: exact small-state sampling and bounded constrained search.

Approximate search enforces hard rules but does not reproduce exact probabilities.
"""
from __future__ import annotations

import logging
import math
import random
import re
from dataclasses import dataclass
from typing import Literal, TypeAlias

from . import dynamic_prompt_parser as language

MAX_NODES = 30000
MAX_RENDERED = 1000000
MAX_SEARCH = 200000
EXACT_BUDGET = 12000
MAX_FAILED_STATES = 4096
MAX_STATE_ITEMS = 256
INITIAL_SEARCH = 1024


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


_StateKey: TypeAlias = tuple[frozenset[str], tuple[int, ...]]


@dataclass
class _SearchFrame:
    nodes: tuple[language.Node, ...]
    selected: frozenset[str]
    index: int
    remaining: list[language.Branch]
    key: _StateKey | None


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
    # The expanded tree retains every choice for the lifetime of the search.
    tags_by_id: dict[int, frozenset[str]] = {}
    rule_names = [(_expr_names(a) | _expr_names(b)) for a, b in p.requirements]
    failed: set[_StateKey] = set()
    frames: list[_SearchFrame] = []
    nodes = tree
    selected: frozenset[str] = frozenset()
    attempts = 0
    pruning = False

    def tags_for(node: language.Choice) -> frozenset[str]:
        identity = id(node)
        if identity not in tags_by_id:
            tags_by_id[identity] = frozenset(_possible((node,)))
        return tags_by_id[identity]

    def remember(key: _StateKey | None) -> None:
        if key is not None and len(failed) < MAX_FAILED_STATES:
            failed.add(key)

    def constrained_choice(
        candidates: list[tuple[int, int, language.Choice]],
        active: list[int],
    ) -> tuple[int, list[language.Branch]]:
        # Prefer the choice with the fewest branches that can still satisfy
        # the active rules. A branch is rejected only on a definite violation.
        best_index = candidates[0][1]
        best_branches: list[language.Branch] | None = None
        active_names: set[str] = set().union(*(rule_names[i] for i in active))
        ordered = sorted(candidates, key=lambda c: (len(c[2].branches), -c[0], c[1]))
        for _, index, choice in ordered:
            tags = tags_for(choice)
            if not tags & active_names:
                continue
            affected = [p.requirements[i] for i in active if tags & rule_names[i]]
            other: set[str] = set()
            for _, j, node in candidates:
                if j != index:
                    other.update(tags_for(node))
            viable: list[language.Branch] = []
            for branch in choice.branches:
                after = selected | branch.facts
                future = other | _possible(branch.children)
                if not any(_tri(a, after, future) is True and _tri(b, after, future) is False
                           for a, b in affected):
                    viable.append(branch)
                    if best_branches is not None and len(viable) >= len(best_branches):
                        break
            if best_branches is None or len(viable) < len(best_branches):
                best_index, best_branches = index, viable
                if not best_branches:
                    break
        if best_branches is None:
            _, index, choice = max(candidates, key=lambda c: c[0])
            return index, list(choice.branches)
        return best_index, best_branches

    while True:
        attempts += 1
        if attempts > MAX_SEARCH:
            raise PromptLanguageError('Bounded constraint search exhausted; simplify rules or choices')
        if p.requirements and not pruning and attempts > INITIAL_SEARCH:
            # Keep the original weighted search for ordinary seeds. Restart
            # difficult searches once, within the same overall attempt budget.
            pruning = True
            rng.seed(seed)
            nodes, selected = tree, frozenset()
            frames.clear()
        possible: set[str] = set()
        candidates: list[tuple[int, int, language.Choice]] = []
        pending: list[int] = []
        for i, node in enumerate(nodes):
            if not isinstance(node, language.Choice):
                continue
            tags = tags_for(node)
            possible.update(tags)
            if not tags:
                continue
            relevant = bool(tags & drivers)
            if pruning and relevant:
                pending.append(id(node))
            priority = 3 if tags & pref_names else 2 if relevant else 1
            candidates.append((priority, i, node))
        # Only rule facts and remaining rule-producing choices affect feasibility.
        key: _StateKey | None = None
        if pruning and p.requirements:
            rule_facts = selected & drivers
            if len(rule_facts) + len(pending) <= MAX_STATE_ITEMS:
                key = (rule_facts, tuple(pending))
        if key is None or key not in failed:
            viable = True
            active: list[int] = []
            for i, (a, b) in enumerate(p.requirements):
                lhs, rhs = _tri(a, selected, possible), _tri(b, selected, possible)
                if lhs is True and rhs is False:
                    viable = False
                    break
                if pruning and lhs is not False and rhs is not True:
                    active.append(i)
            if viable and not candidates:
                return (_render(nodes, selected, rng, [0]),
                        {'mode': 'approximate', 'facts': sorted(selected), 'attempts': attempts})
            if viable:
                if pruning and active:
                    index, branches = constrained_choice(candidates, active)
                else:
                    _, index, choice = max(candidates, key=lambda c: c[0])
                    branches = list(choice.branches)
                if branches:
                    frames.append(_SearchFrame(nodes, selected, index, branches, key))
                else:
                    remember(key)
            else:
                remember(key)

        # Depth-first backtracking without growing the Python call stack.
        while frames:
            frame = frames[-1]
            if not frame.remaining:
                remember(frame.key)
                frames.pop()
                continue
            weights: list[float] = []
            for branch in frame.remaining:
                after = frame.selected | branch.facts
                w = float(branch.weight)
                for predicate, factor in p.preferences:
                    if language.eval_expr(predicate, after) and not language.eval_expr(predicate, frame.selected):
                        w *= float(factor)
                if not math.isfinite(w) or w <= 0:
                    raise PromptLanguageError('Preference weights overflow')
                weights.append(w)
            idx = rng.choices(range(len(frame.remaining)), weights=weights, k=1)[0]
            branch = frame.remaining.pop(idx)
            nodes = frame.nodes[:frame.index] + branch.children + frame.nodes[frame.index + 1:]
            selected = frame.selected | branch.facts
            break
        else:
            raise PromptLanguageError('No rule-consistent selection found')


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
    except RecursionError as e:
        raise PromptLanguageError('Prompt nesting exceeds recursion limit') from e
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
        except RecursionError as e:
            raise PromptLanguageError('Prompt nesting exceeds recursion limit') from e
        except language.LanguageError as e:
            if 'budget exceeded' not in str(e) or mode == 'exact':
                raise PromptLanguageError(str(e)) from e
    try:
        result, trace = _bounded_sample(p, seed)
    except RecursionError as e:
        raise PromptLanguageError('Prompt nesting exceeds recursion limit') from e
    logging.getLogger(__name__).debug('Northmere prompt used bounded approximate search: %s', trace)
    return (result, trace) if with_trace else result
