"""Document state and batch sampling for the weight editor."""
from __future__ import annotations

import multiprocessing as mp
import time
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from threading import Event
from typing import TypeAlias

from tools import tune_prompt_weights as core

RunSettings: TypeAlias = tuple[int, int, str, bool]
Progress: TypeAlias = tuple[int, int, int, float]
Notification: TypeAlias = Callable[[str, str | Progress], None]


def weight_string(weight: Fraction) -> str:
    with localcontext() as ctx:
        ctx.prec = max(32, len(str(weight.numerator)) + len(str(weight.denominator)) + 5)
        return format(Decimal(weight.numerator) / Decimal(weight.denominator), 'f')


def percent(n: int | Fraction, d: int | Fraction) -> str:
    return f'{100 * n / d:.1f}%' if d else '—'


def group_name(group: core.Group) -> str:
    return group.options[0].label if group.kind == 'preference' else group.key


def filter_groups(catalog: core.Catalog, query: str, kind: str | None = None) -> list[int]:
    query = query.casefold().strip()
    return [
        i for i, group in enumerate(catalog.groups)
        if (kind is None or group.kind == kind)
        and query in ' '.join((group.key, group.kind, *(o.label for o in group.options),
                               *(fact for o in group.options for fact in sorted(o.facts)))).casefold()
    ]


def visible_selection(indices: list[int], current: int | None) -> int | None:
    return current if current in indices else (indices[0] if indices else None)


class Cancelled(Exception):
    pass


def run_batch(source: str, count: int, seed: int, mode: str, jobs: int, branches: bool,
              notify: Notification, cancel: Event) -> core.Result:
    if count < 1 or seed < 0 or seed + count > 2**64 or jobs < 1:
        raise ValueError('Invalid sample count, seed range or worker count.')
    start = time.monotonic()
    notify('phase', 'Checking sampler…')
    engine = core.Engine(source, mode, branches)
    engine.verify(sorted({seed, seed + count // 2, seed + count - 1}))
    if cancel.is_set():
        raise Cancelled()
    result = core.Result(source, count, seed, Counter(), Counter(), Counter(), Counter(), Counter(), [], [], 0)
    done = 0

    def consume(row: core.Sample) -> None:
        nonlocal done
        s, facts, draws, used, error = row
        if error is not None:
            result.failures.append((s, error))
        else:
            assert facts is not None and draws is not None and used is not None
            result.facts.update(facts)
            result.profiles.append(facts)
            result.draws.update(draws)
            result.hits.update(draws.keys())
            result.active.update({i for i, j in draws})
            result.modes[used] += 1
        done += 1
        if done % 10 == 0 or done == count:
            notify('progress', (done, count, len(result.failures), time.monotonic() - start))

    notify('phase', 'Sampling…')
    if jobs == 1:
        for s in range(seed, seed + count):
            if cancel.is_set():
                raise Cancelled()
            consume(engine.run_one(s))
    else:
        with ProcessPoolExecutor(max_workers=jobs, mp_context=mp.get_context('spawn'),
                                 initializer=core.init_worker, initargs=(source, mode, branches)) as pool:
            seeds = iter(range(seed, seed + count))
            pending: set[Future[core.Sample]] = set()

            def submit() -> None:
                s = next(seeds, None)
                if s is not None:
                    pending.add(pool.submit(core.worker, s))

            for _ in range(min(count, jobs * 2)):
                submit()
            while pending:
                if cancel.is_set():
                    for future in pending:
                        future.cancel()
                    notify('phase', 'Stopping…')
                    raise Cancelled()
                finished, pending = wait(pending, timeout=.15, return_when=FIRST_COMPLETED)
                for future in finished:
                    consume(future.result())
                    submit()
    if cancel.is_set():
        raise Cancelled()
    result.failures.sort()
    result.elapsed = time.monotonic() - start
    return result


class Model:
    def __init__(self) -> None:
        self.path: Path | None = None
        self.source = ''
        self.saved = ''
        self.catalog: core.Catalog | None = None
        self.history: list[str] = []
        self.result: core.Result | None = None
        self.previous: core.Result | None = None
        self.baseline: core.Result | None = None
        self.settings: RunSettings | None = None
        self.previous_settings: RunSettings | None = None
        self.baseline_settings: RunSettings | None = None

    def load(self, path: str | Path) -> None:
        source = Path(path).read_bytes().decode('utf-8')
        core.lang.parse(source)
        catalog = core.Catalog(source)
        self.__init__()
        self.path = Path(path)
        self.source = self.saved = source
        self.catalog = catalog

    def edit(self, index: int, changes: dict[int, str]) -> None:
        if self.catalog is None:
            raise ValueError('No file open.')
        source = self.catalog.edit(self.catalog.groups[index], changes)
        if source != self.source:
            self.history.append(self.source)
            self.source = source
            self.catalog = core.Catalog(source)

    def undo(self) -> None:
        if self.history:
            self.source = self.history.pop()
            self.catalog = core.Catalog(self.source)

    def accept(self, result: core.Result, settings: RunSettings) -> None:
        self.previous = self.result
        self.previous_settings = self.settings
        self.result = result
        self.settings = settings
        if self.baseline is None or self.baseline_settings != settings:
            self.baseline = result
            self.baseline_settings = settings

    def pin(self) -> None:
        self.baseline = self.result
        self.baseline_settings = self.settings

    def comparison(self, which: str) -> core.Result | None:
        result, settings = (self.baseline, self.baseline_settings) if which == 'Baseline' else (
            self.previous, self.previous_settings)
        return result if result is not None and settings == self.settings else None

    def save(self, path: str | Path) -> None:
        core.lang.parse(self.source)
        dest = Path(path)
        tmp = dest.with_name(dest.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            tmp.write_bytes(self.source.encode('utf-8'))
            tmp.replace(dest)
        finally:
            if tmp.exists():
                tmp.unlink()
        self.path = dest
        self.saved = self.source
