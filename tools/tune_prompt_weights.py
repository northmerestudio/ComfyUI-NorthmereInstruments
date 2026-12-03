#!/usr/bin/env python3
"""Inspect and edit Dynamic Prompt weights."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
import re
import multiprocessing
import sys
import time
import uuid
if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from northmere_instruments import dynamic_prompt_parser as lang
from northmere_instruments import dynamic_prompt_sampler as sampler
from northmere_instruments import dynamic_prompt_syntax as syntax
from northmere_instruments.dynamic_prompt_ast import Node, Outcome
from typing import TypeAlias, Iterable
Sample: TypeAlias = tuple[int, frozenset[str] | None, Counter[tuple[int, int]] | None, str | None, str | None]
WEIGHT = re.compile('\\s+@([0-9]+(?:\\.[0-9]+)?)$')
TAG = re.compile(f'^((?:{syntax.ID})(?:\\s*,\\s*{syntax.ID})*|_)\\s*=>\\s*')
NAME = re.compile(syntax.PATH)
NUMBER = re.compile('[0-9]+(?:\\.[0-9]+)?\\Z')

@dataclass(frozen=True)

class Option:
    label: str
    facts: frozenset[str]
    weight: Fraction
    start: int
    end: int
    insertion: bool = False
    editable: bool = True

@dataclass(frozen=True)

class Group:
    key: str
    owner: str
    ordinal: int
    kind: str
    line: int
    options: tuple[Option, ...]


def compact(s: str, limit: int = 105) -> str:
    s = ' '.join(s.split())
    return s if len(s) <= limit else s[:limit - 3] + '...'


def positive(value: str) -> Fraction:
    if not NUMBER.fullmatch(value) or Fraction(value) <= 0:
        raise ValueError('Enter a positive integer or decimal, for example 3 or 0.5.')
    return Fraction(value)


def header_end(source: str) -> int:
    offset = 0
    started = False
    current = ''
    for line in source.splitlines(keepends=True):
        stripped = line.strip().lstrip('\ufeff').strip()
        if not started and (not stripped or stripped.startswith('#')):
            offset += len(line)
            continue
        if not current and stripped and (not stripped.startswith('#')) and (not re.match('(?:choose|let|const|fn|require|prefer)\\s+', stripped)):
            break
        started = True
        if not stripped.startswith('#'):
            current += line
            if syntax.declaration_braces(current) == 0:
                current = ''
        offset += len(line)
    return offset if started else 0


def clean_region(source: str, begin: int, end: int, comment: str) -> tuple[str, list[int]]:
    """Keep a source map while removing complete comment lines."""
    chunks, positions = ([], [])
    offset = begin
    for line in source[begin:end].splitlines(keepends=True):
        if not line.lstrip('\ufeff \t').startswith(comment):
            chunks.append(line)
            positions.extend(range(offset, offset + len(line)))
        offset += len(line)
    return (''.join(chunks), positions)


class Catalog:

    def __init__(self, source: str) -> None:
        self.source = source
        self.groups: list[Group] = []
        self.by_owner: dict[str, list[Group]] = defaultdict(list)
        self.facts: set[str] = set()
        self.scan()

    def add(self, owner: str, kind: str, position: int, options: list[Option]) -> Group:
        ordinal = len(self.by_owner[owner]) + 1
        g = Group(f'{owner}#{ordinal}', owner, ordinal, kind, self.source.count('\n', 0, position) + 1, tuple(options))
        self.groups.append(g)
        self.by_owner[owner].append(g)
        for opt in options:
            self.facts.update(opt.facts)
        return g

    def option(self, text: str, start: int, positions: list[int], decision: str | None = None) -> tuple[Option, int, str]:
        lead = len(text) - len(text.lstrip())
        trimmed = text.strip()
        origin = start + lead
        wm = WEIGHT.search(trimmed)
        core = trimmed[:wm.start()] if wm else trimmed
        tag = TAG.match(core) if decision is None else None
        facts = frozenset((x.strip() for x in tag.group(1).split(',') if x.strip() != '_')) if tag else frozenset()
        body = core[tag.end():] if tag else core
        if decision is not None:
            facts = frozenset({decision + '.' + core.strip()})
        label = ' '.join(body.split()) or '(empty)'
        if facts and decision is None:
            label = ', '.join(sorted(facts)) + ' => ' + label
        if wm:
            a = positions[origin + wm.start(1)]
            b = positions[origin + wm.end(1) - 1] + 1
            return (Option(label, facts, Fraction(wm.group(1)), a, b), origin + (tag.end() if tag else 0), body)
        if not trimmed:
            return (Option(label, facts, Fraction(1), 0, 0, editable=False), origin, body)
        pos = positions[origin + len(trimmed) - 1] + 1
        return (Option(label, facts, Fraction(1), pos, pos, insertion=True), origin + (tag.end() if tag else 0), body)

    def scan_nodes(self, data: str, positions: list[int], owner: str, start: int = 0, stop: int | None = None) -> None:
        pos = start
        end = len(data) if stop is None else stop
        while pos < end:
            c = data[pos]
            if c == '\\':
                pos += 2
                continue
            if data.startswith('${', pos):
                _, pos = syntax.read_computed(data, pos)
                continue
            if c == '$':
                m = NAME.match(data, pos + 1)
                if m:
                    pos = m.end()
                    after = pos
                    while after < end and data[after] in ' \t':
                        after += 1
                    if after < end and data[after] == '(':
                        _, pos = syntax.read_call(data, after)
                    continue
            if c == '?':
                m = NAME.match(data, pos + 1)
                if m:
                    after = m.end()
                    while after < end and data[after] in ' \t':
                        after += 1
                    if after < end and data[after] == '{':
                        _, close = syntax.choice_sections(data, after + 1)
                        self.scan_nodes(data, positions, owner, after + 1, close - 1)
                        pos = close
                        continue
            if c == '{':
                sections, close = syntax.choice_sections(data, pos + 1)
                if close > end:
                    raise ValueError('Choice crosses declaration boundary.')
                entries = [self.option(text, idx, positions) for text, idx in sections]
                self.add(owner, 'choice', positions[pos], [x[0] for x in entries])
                for _, idx, body in entries:
                    self.scan_nodes(data, positions, owner, idx, idx + len(body))
                pos = close
                continue
            pos += 1

    def scan(self) -> None:
        cut = header_end(self.source)
        header, hp = clean_region(self.source, 0, cut, '#')
        cursor = 0
        start = None
        for line in header.splitlines(keepends=True):
            if start is None and line.strip('\ufeff \t\r\n'):
                start = cursor
            cursor += len(line)
            if start is None:
                continue
            statement = header[start:cursor]
            if syntax.declaration_braces(statement) != 0:
                continue
            m = re.match(f'\\s*\\ufeff?\\s*(let|choose|fn)\\s+({syntax.PATH})\\s*', statement)
            if m:
                kind, owner = m.groups()
                after = m.end()
                if kind == 'fn':
                    _, after = syntax.read_call(statement, after)
                equals = re.match('\\s*=\\s*', statement[after:])
                if not equals:
                    raise ValueError('Cannot locate definition: ' + owner)
                definition = after + equals.end()
                if kind == 'choose':
                    sections, _ = syntax.choice_sections(header, start + definition + 1)
                    opts = [self.option(text, idx, hp, owner)[0] for text, idx in sections]
                    self.add(owner, 'decision', hp[start + definition], opts)
                else:
                    self.scan_nodes(header, hp, owner, start + definition, cursor)
            else:
                pref = re.fullmatch('\\s*prefer\\s+(.+)\\s+\\*\\s+([0-9]+(?:\\.[0-9]+)?)\\s*', statement)
                if pref:
                    a = hp[start + pref.start(2)]
                    b = hp[start + pref.end(2) - 1] + 1
                    self.add('preferences', 'preference', hp[start], [Option(pref.group(1).strip(), frozenset(), Fraction(pref.group(2)), a, b)])
            start = None
        body, bp = clean_region(self.source, cut, len(self.source), '//')
        self.scan_nodes(body, bp, '<body>')

    def edit(self, group: Group, changes: dict[int, str]) -> str:
        # Replace numeric spans only; verify the resulting AST.
        patches = []
        for index, value in changes.items():
            positive(value)
            if not 0 <= index < len(group.options):
                raise ValueError('Branch index out of range.')
            opt = group.options[index]
            if not opt.editable:
                raise ValueError('An empty untagged branch cannot be weighted with this parser.')
            if positive(value) == opt.weight:
                continue
            patches.append((opt.start, opt.end, (' @' if opt.insertion else '') + value))
        result = self.source
        for a, b, text in sorted(patches, reverse=True):
            result = result[:a] + text + result[b:]
        nextcat = Catalog(result)
        expected = [(g.key, g.kind, [(o.label, o.facts, positive(changes[i]) if g.key == group.key and i in changes else o.weight) for i, o in enumerate(g.options)]) for g in self.groups]
        actual = [(g.key, g.kind, [(o.label, o.facts, o.weight) for o in g.options]) for g in nextcat.groups]
        if actual != expected:
            expected2 = [(g.key, g.kind, [(o.facts, positive(changes[i]) if g.key == group.key and i in changes else o.weight) for i, o in enumerate(g.options)]) for g in self.groups]
            actual2 = [(g.key, g.kind, [(o.facts, o.weight) for o in g.options]) for g in nextcat.groups]
            if expected2 != actual2:
                raise ValueError('Edit changed unexpected choice structure; not applied.')
        before, after = (lang.parse(self.source), lang.parse(result))
        if shape(before) != shape(after):
            raise ValueError('Edit changed non-weight AST content; not applied.')
        return result


def shape(p: lang.Program) -> tuple:

    def nodes(seq: tuple[Node, ...]) -> tuple:
        return tuple((('choice', tuple(((b.facts, nodes(b.children)) for b in n.branches))) if isinstance(n, lang.Choice) else ('condition', n.condition, nodes(n.children)) if isinstance(n, lang.Conditional) else n for n in seq))
    return (nodes(p.body), {k: nodes(v) for k, v in p.templates.items()}, {k: tuple((name for name, _ in v)) for k, v in p.decisions.items()}, p.requirements, tuple((pred for pred, _ in p.preferences)), p.constants, {k: (f.params, nodes(f.body)) for k, f in (p.functions or {}).items()})


class Engine:
    """Sample a parsed prompt and count its branches.

    Branch observation adds only text markers before function compilation. No
    selection facts, rules, preferences or random operations are introduced.
    """

    def __init__(self, source: str, mode: str = 'auto', branches: bool = True) -> None:
        self.source = source
        self.mode = mode
        self.catalog = Catalog(source)
        self.marker = '\x1eNM' + uuid.uuid4().hex + ':'
        self.pattern = re.compile(re.escape(self.marker) + '(\\d+),(\\d+)\\x1f')
        self.group_ids = {g.key: i for i, g in enumerate(self.catalog.groups)}
        self.program = lang.parse(source)
        self.observed = self.program
        self.branches = branches
        if branches:
            self.observed = self.instrument(source)
        self.exact = self.prepare(self.observed)
        self.normal_exact = self.prepare(self.program) if branches else self.exact
        if branches and (self.exact is None) != (self.normal_exact is None):
            raise ValueError('Instrumentation changed exact/approximate mode. Use --facts-only.')

    def instrument(self, source: str) -> lang.Program:
        # Insert markers before function compilation; restore the parser hook afterwards.
        original = lang.compile_functions
        groups = self.catalog.by_owner
        ids = self.group_ids

        def compile_with_markers(p: lang.Program) -> None:

            def visit(seq: tuple[Node, ...], owner: str) -> tuple[Node, ...]:
                choices = [g for g in groups.get(owner, []) if g.kind == 'choice']
                cursor = 0

                def walk(items: tuple[Node, ...]) -> tuple[Node, ...]:
                    nonlocal cursor
                    out = []
                    for n in items:
                        if isinstance(n, lang.Choice):
                            if cursor >= len(choices):
                                raise ValueError('Unmapped parser choice: ' + owner)
                            g = choices[cursor]
                            cursor += 1
                            if len(g.options) != len(n.branches) or any((o.facts != b.facts or o.weight != b.weight for o, b in zip(g.options, n.branches))):
                                raise ValueError('Catalog/parser mismatch: ' + g.key)
                            bs = []
                            for i, b in enumerate(n.branches):
                                children = walk(b.children)
                                marker = self.marker + f'{ids[g.key]},{i}\x1f'
                                if children and isinstance(children[0], lang.Text):
                                    children = (lang.Text(marker + children[0].value),) + children[1:]
                                else:
                                    children = (lang.Text(marker),) + children
                                bs.append(replace(b, children=children))
                            out.append(replace(n, branches=tuple(bs)))
                        elif isinstance(n, lang.Conditional):
                            out.append(replace(n, children=walk(n.children)))
                        else:
                            out.append(n)
                    return tuple(out)
                result = walk(seq)
                if cursor != len(choices):
                    raise ValueError('Unmapped source choice: ' + owner)
                return result
            p.body = visit(p.body, '<body>')
            p.templates = {k: visit(v, k) for k, v in p.templates.items()}
            p.functions = {k: replace(f, body=visit(f.body, k)) for k, f in (p.functions or {}).items()}
            original(p)
        lang.compile_functions = compile_with_markers
        try:
            return lang.parse(source)
        finally:
            lang.compile_functions = original

    def prepare(self, p: lang.Program) -> list[Outcome] | None:
        if self.mode == 'approximate':
            return None
        try:
            return lang.enumerate_outcomes(p, max_states=sampler.EXACT_BUDGET)
        except lang.LanguageError as e:
            if self.mode == 'exact' or 'budget exceeded' not in str(e):
                raise
            return None

    @staticmethod
    def sample(p: lang.Program, outcomes: list[Outcome] | None, seed: int) -> tuple[str, frozenset[str], str]:
        if outcomes is None:
            text, trace = sampler._bounded_sample(p, seed)
            return (text, frozenset(trace['facts']), trace['mode'])
        text, facts = lang.exact_sample(p, seed if seed < 2 ** 63 else seed - 2 ** 64, outcomes)
        return (text, facts, 'exact')

    def verify(self, seeds: Iterable[int]) -> None:
        for seed in seeds:
            try:
                plain, trace = sampler.expand_prompt(self.source, seed=seed, mode=self.mode, with_trace=True)
            except sampler.PromptLanguageError as e:
                try:
                    self.sample(self.observed, self.exact, seed)
                except (sampler.PromptLanguageError, lang.LanguageError) as other:
                    if str(other) == str(e):
                        continue
                raise ValueError(f'Instrumentation/reference mismatch at seed {seed}: {e}') from e
            output, facts, mode = self.sample(self.observed, self.exact, seed)
            if self.pattern.sub('', output) != plain or facts != frozenset(trace['facts']) or mode != trace['mode']:
                raise ValueError(f'Instrumentation/reference mismatch at seed {seed}. Use --facts-only.')

    def run_one(self, seed: int) -> Sample:
        try:
            output, facts, mode = self.sample(self.observed, self.exact, seed)
            if any((lang.eval_expr(a, facts) and (not lang.eval_expr(b, facts)) for a, b in self.program.requirements)):
                return (seed, None, None, None, 'Hard-rule violation in returned trace')
            draws = Counter(((int(a), int(b)) for a, b in self.pattern.findall(output))) if self.branches else Counter()
            for i, g in enumerate(self.catalog.groups):
                if g.kind == 'decision':
                    for j, o in enumerate(g.options):
                        if o.facts <= facts:
                            draws[i, j] += 1
                elif g.kind == 'preference' and lang.eval_expr(lang.parse_expr(g.options[0].label), facts):
                    draws[i, 0] += 1
            return (seed, facts, draws, mode, None)
        except (sampler.PromptLanguageError, lang.LanguageError) as e:
            return (seed, None, None, None, str(e))
_WORKER: Engine | None = None


def init_worker(source: str, mode: str, branches: bool) -> None:
    global _WORKER
    _WORKER = Engine(source, mode, branches)


def worker(seed: int) -> Sample:
    assert _WORKER is not None
    return _WORKER.run_one(seed)

@dataclass

class Result:
    source: str
    count: int
    seed: int
    facts: Counter[str]
    draws: Counter[tuple[int, int]]
    hits: Counter[tuple[int, int]]
    active: Counter[int]
    modes: Counter[str]
    failures: list[tuple[int, str]]
    profiles: list[frozenset[str]]
    elapsed: float

    @property
    def success(self) -> int:
        return self.count - len(self.failures)


def measure(source: str, count: int, seed: int, mode: str, jobs: int, branches: bool, quiet: bool = False) -> Result:
    if not 1 <= count or seed < 0 or seed + count > 2 ** 64:
        raise ValueError('Count must be positive and seeds must fit unsigned 64-bit range.')
    start = time.monotonic()
    engine = Engine(source, mode, branches)
    engine.verify(sorted({seed, seed + count // 2, seed + count - 1}))
    result = Result(source, count, seed, Counter(), Counter(), Counter(), Counter(), Counter(), [], [], 0)

    def consume(rows: Iterable[Sample]) -> None:
        for i, (s, facts, draws, used, error) in enumerate(rows, 1):
            if error is not None:
                result.failures.append((s, error))
            else:
                result.facts.update(facts)
                result.profiles.append(facts)
                result.draws.update(draws)
                result.hits.update(draws.keys())
                result.active.update({group for group, branch in draws})
                result.modes[used] += 1
            if not quiet and (i % 100 == 0 or i == count):
                print(f'  {i}/{count} seeds; {len(result.failures)} failed', flush=True)
    if jobs == 1:
        consume(map(engine.run_one, range(seed, seed + count)))
    else:
        with ProcessPoolExecutor(max_workers=jobs, mp_context=multiprocessing.get_context('spawn'), initializer=init_worker, initargs=(source, mode, branches)) as pool:
            consume(pool.map(worker, range(seed, seed + count), chunksize=4))
    result.elapsed = time.monotonic() - start
    return result


def pct(n: int | Fraction, d: int | Fraction) -> str:
    return f'{100 * n / d:6.2f}%' if d else '     --'


def weight_text(w: Fraction) -> str:
    return str(w.numerator) if w.denominator == 1 else f'{float(w):.12g}'


def report(result: Result) -> None:
    print(f'\n{result.success}/{result.count} succeeded; {len(result.failures)} failed; {result.elapsed:.1f}s')
    print('Modes: ' + ', '.join((f'{k}={v}' for k, v in result.modes.items())))
    for seed, reason in result.failures[:10]:
        print(f'  Failed seed {seed}: {reason}')
    if len(result.failures) > 10:
        print(f'  ... {len(result.failures) - 10} more failures')
HELP = 'Commands (numbers from list/show):\n  list [text]              List choice groups, decisions and preferences\n  show GROUP               Select group and show weights and occurrences\n  run [COUNT]              Test (default 1000); use same seed range each time\n  facts [text]             List discovered facts with measured counts\n  expr BOOLEAN             Count an expression, e.g. day & !flash\n  weight GROUP BRANCH W    Set one branch/factor weight (positive decimal)\n  weights GROUP W W ...   Set every branch weight in a group at once\n  undo                    Undo last weight edit\n  save [PATH]             Save validated template (default: NAME_tuned.txt)\n  help                    Show commands\n  quit                    Exit\nGroups are numbered from 1, as are branches. Search is case-insensitive.\nPlain branches are counted by text-only markers; facts-only mode cannot count them.\nAfter edits, run again to refresh counts. Percentages use successful seeds.\n'


class Session:

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.path = args.template
        self.source = self.path.read_bytes().decode('utf-8')
        lang.parse(self.source)
        self.catalog = Catalog(self.source)
        self.result: Result | None = None
        self.previous: Result | None = None
        self.history: list[str] = []
        self.saved = self.source
        self.focus: int | None = None

    def group(self, raw: str) -> tuple[int, Group]:
        try:
            idx = int(raw) - 1
            if not 0 <= idx < len(self.catalog.groups):
                raise ValueError()
            return (idx, self.catalog.groups[idx])
        except ValueError:
            raise ValueError('Enter a valid group number from list.') from None

    def list(self, query: str = '') -> None:
        print('\nGroup  Line  Kind         Name (number of options)')
        q = query.casefold()
        for i, g in enumerate(self.catalog.groups, 1):
            if q in (g.key + ' ' + g.kind + ' ' + ' '.join((o.label for o in g.options))).casefold():
                print(f'{i:5} {g.line:5}  {g.kind:11}  {g.key} ({len(g.options)})')

    def current(self) -> Result | None:
        if self.result is not None and self.result.source != self.source:
            print('Counts are from the last tested version; run to refresh.')
        return self.result

    def show(self, raw: str) -> None:
        if not raw:
            if self.focus is None:
                raise ValueError('Select a group using show GROUP.')
            raw = str(self.focus + 1)
        i, g = self.group(raw)
        self.focus = i
        r = self.current()
        print(f'\n{g.key}, line {g.line}, {g.kind}')
        total = sum((o.weight for o in g.options))
        tracked = self.args.branches or g.kind != 'choice'
        if r and tracked:
            print(f'Group active in {r.active[i]}/{r.success} successful seeds. Hits = seeds containing option; draws = visible selections.')
        for j, o in enumerate(g.options):
            line = f' {j + 1:3}  weight={weight_text(o.weight):>8}'
            if g.kind != 'preference':
                line += f'  nominal={pct(o.weight, total)}'
            if r and tracked:
                h = r.hits[i, j]
                d = r.draws[i, j]
                line += f'  hits={h:5} ({pct(h, r.success)}) draws={d:5} ({pct(d, sum((r.draws[i, k] for k in range(len(g.options)))))})'
                if self.previous and self.previous.count == r.count and (self.previous.seed == r.seed):
                    line += f'  change={h - self.previous.hits[i, j]:+5}'
            print(line + '  ' + o.label)
        if r and (not tracked):
            print('Branch tracking disabled. Use facts to see fact incidence.')

    def facts(self, query: str = '') -> None:
        r = self.current()
        q = query.casefold()
        for tag in sorted(self.catalog.facts | (set(r.facts) if r else set())):
            if q in tag.casefold():
                suffix = f'  {r.facts[tag]:5} ({pct(r.facts[tag], r.success)})' if r else ''
                if r and self.previous and (self.previous.count == r.count) and (self.previous.seed == r.seed):
                    suffix += f'  change={r.facts[tag] - self.previous.facts[tag]:+5}'
                print(tag + suffix)

    def run(self, count: int | None = None) -> None:
        count = self.args.count if count is None else count
        print(f'Testing {count} seeds starting at {self.args.seed}; mode={self.args.mode}; jobs={self.args.jobs}', flush=True)
        r = measure(self.source, count, self.args.seed, self.args.mode, self.args.jobs, self.args.branches)
        self.previous = self.result
        self.result = r
        report(r)
        if self.focus is not None:
            self.show(str(self.focus + 1))

    def edit(self, raw: str, changes: dict[int, str]) -> None:
        i, g = self.group(raw)
        self.focus = i
        new = self.catalog.edit(g, changes)
        if new != self.source:
            self.history.append(self.source)
            self.source = new
            self.catalog = Catalog(new)
            print('Weight edit validated. Run to measure new frequencies.')
        else:
            print('No weight change.')

    def save(self, path: str | None = None) -> None:
        dest = Path(path).expanduser() if path else self.path.with_name(self.path.stem + '_tuned' + self.path.suffix)
        lang.parse(self.source)
        if dest.exists() and input(f'{dest} exists. Overwrite? [y/N] ').strip().lower() != 'y':
            print('Not saved.')
            return
        if self.result is None or self.result.source != self.source:
            print('Note: current weights have been parsed but have not completed a fresh runtime test.')
        elif self.result.failures:
            print(f'Warning: {len(self.result.failures)} seeds failed in the current runtime test.')
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp = dest.with_name(dest.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            temp.write_bytes(self.source.encode('utf-8'))
            temp.replace(dest)
        finally:
            if temp.exists():
                temp.unlink()
        self.saved = self.source
        print('Saved ' + str(dest.resolve()))

    def loop(self) -> None:
        print(f'Loaded {self.path}: {len(self.catalog.groups)} choice/decision/preference groups, {len(self.catalog.facts)} facts.')
        print(HELP)
        while True:
            try:
                raw = input('weights> ').strip()
                if not raw:
                    continue
                cmd, _, rest = raw.partition(' ')
                cmd = cmd.lower()
                rest = rest.strip()
                if cmd in ('quit', 'q', 'exit'):
                    if self.source != self.saved and input('Unsaved edits. Quit anyway? [y/N] ').strip().lower() != 'y':
                        continue
                    break
                if cmd in ('list', 'l'):
                    self.list(rest)
                elif cmd in ('show', 'g'):
                    self.show(rest)
                elif cmd in ('run', 'r', 'test'):
                    self.run(int(rest) if rest else None)
                elif cmd in ('facts', 'f'):
                    self.facts(rest)
                elif cmd == 'expr':
                    r = self.current()
                    if not r:
                        print('Run a test first.')
                        continue
                    e = lang.parse_expr(rest)
                    unknown = sampler._expr_names(e) - self.catalog.facts
                    if unknown:
                        raise ValueError('Unknown facts: ' + ', '.join(sorted(unknown)))
                    n = sum((lang.eval_expr(e, p) for p in r.profiles))
                    print(f'{rest}: {n}/{r.success} ({pct(n, r.success)})')
                elif cmd in ('weight', 'w'):
                    group, branch, value = rest.split()
                    self.edit(group, {int(branch) - 1: value})
                elif cmd == 'weights':
                    group, *values = rest.split()
                    _, g = self.group(group)
                    if len(values) != len(g.options):
                        raise ValueError(f'Enter exactly {len(g.options)} weights.')
                    self.edit(group, dict(enumerate(values)))
                elif cmd == 'undo':
                    if self.history:
                        self.source = self.history.pop()
                        self.catalog = Catalog(self.source)
                        print('Undone.')
                    else:
                        print('No edit to undo.')
                elif cmd in ('save', 's'):
                    self.save(rest.strip('"\'') or None)
                elif cmd in ('help', '?'):
                    print(HELP)
                else:
                    print('Unknown command. Type help.')
            except EOFError:
                print('\nExiting; unsaved edits discarded.')
                break
            except KeyboardInterrupt:
                print('\nInterrupted. No partial test result retained.')
            except (ValueError, OSError) as exc:
                print('Error: ' + str(exc))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('template', type=Path, nargs='?', help='Dynamic Prompt text file')
    ap.add_argument('-n', '--count', type=int, default=1000)
    ap.add_argument('--seed', type=int, default=0)
    ap.add_argument('--mode', choices=['auto', 'exact', 'approximate'], default='auto')
    ap.add_argument('--jobs', type=int, default=1, help='Worker processes; try 4 on larger templates')
    ap.add_argument('--facts-only', dest='branches', action='store_false', help='Use uninstrumented source, count facts/decisions/preferences only')
    ap.add_argument('--run', action='store_true', help='Run initial batch before opening menu')
    args = ap.parse_args()
    if args.jobs < 1 or args.count < 1 or args.seed < 0 or (args.seed + args.count > 2 ** 64):
        ap.error('Invalid count, jobs or seed range')
    if not args.template:
        args.template = Path(input('Dynamic Prompt file: ').strip().strip('"\'')).expanduser()
    try:
        session = Session(args)
        if args.run:
            session.run()
        session.loop()
    except (ValueError, OSError) as exc:
        ap.exit(1, 'Error: ' + str(exc) + '\n')
if __name__ == '__main__':
    main()
