import json
import os
import random
import time
import unittest
from collections import Counter
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, field
from functools import cache, lru_cache
from unittest.mock import patch

from sources import nhentai as nh
from tools.json_storage import validate_source_mapping


@dataclass
class Run:
    state: dict
    status: dict
    responses: list
    requested: list
    seconds: float

    @property
    def pages(self):
        return [page for page, _, _ in self.responses]

    @property
    def observed(self):
        return {gid for _, _, batch in self.responses for gid in batch}

    @property
    def cursor(self):
        return self.state["latest_id"]


class Listing:
    def __init__(self, ids, pp):
        self.ids = list(ids)
        self.pp = pp
        self.highest = max(ids)
        self.deleted = set()
        self.known = set(ids)

    def insert(self, count):
        arrivals = list(range(self.highest + count, self.highest, -1))
        self.ids[:0] = arrivals
        self.highest += count
        self.known.update(arrivals)

    def delete(self, index):
        if index < len(self.ids):
            self.deleted.add(self.ids.pop(index))

    def change(self, event, argument):
        if event == "insert":
            self.insert(argument)
        elif event == "delete":
            self.delete(argument)

    def run(self, state, event=None, at=None):
        responses, requested = [], []
        clock = 0.0

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        def search(session, url):
            page = int(url.rsplit("=", 1)[-1])
            if event is not None and len(responses) + 1 == at:
                event(self)
            start = (page - 1) * self.pp
            batch = self.ids[start:start + self.pp]
            total = (len(self.ids) + self.pp - 1) // self.pp
            responses.append((page, total, batch))
            return {"result": [{"id": gid} for gid in batch],
                    "num_pages": total}

        def detail(session, gid):
            gid = int(gid)
            requested.append(gid)
            if gid in self.deleted:
                raise nh.HTTPError(404)
            return {"id": gid, "title": {"pretty": "Fixture"},
                    "tags": [{"type": "language", "name": "japanese"}]}

        with patch.multiple(nh, _get_json=search, _detail=detail, polite_sleep=sleep), patch.object(
            nh.time, "monotonic", new=lambda: clock,
        ):
            _, saved, status = nh.collect(state)
        return Run(saved, status, responses, requested, clock)


def bounded_order(ids, pp):
    ranks = {gid: index for index, gid in enumerate(sorted(ids, reverse=True))}
    return all(abs(index - ranks[gid]) < pp for index, gid in enumerate(ids))


@dataclass
class Verdict:
    errors: list = field(default_factory=list)
    # Additional crossings that would violate the original A3 lower edge.
    a3_only: list = field(default_factory=list)
    # Additional crossings rejected when every run's responses are counted.
    all_runs_only: list = field(default_factory=list)
    gap_run: int | None = None


def check_runs(runs, listing, initial, *, target, bound):
    """Check cursor crossings using only API observations and saved state."""
    # Later responses can disqualify a skip even if a detail request in a
    # later run would otherwise hide that it happened.
    live = listing.known - listing.deleted
    requested = set()
    start = initial
    verdict = Verdict()
    for index, run in enumerate(runs, 1):
        if run.status["status"] == "error":
            verdict.errors.append(("G4", (index, run.status["message"])))
        requested.update(run.requested)
        end = run.cursor
        missing = {gid for gid in live if start < gid <= end and gid not in requested}
        if missing:
            observed = run.observed
            boundary = any(gid <= start for gid in observed) or any(
                not batch and page > total for page, total, batch in run.responses)
            if verdict.gap_run is None and not boundary and observed:
                verdict.gap_run = index
                seen = set().union(*(r.observed for r in runs))
                horizon = max(index, bound)
                seen_in_time = (seen if horizon >= len(runs) else
                                set().union(*(r.observed for r in runs[:horizon])))
                floor_star = min(observed)
                depth = max(run.pages)
                guard = max(0, (3 * listing.pp - 4) // listing.pp) + 1
                floor_d = min((gid for page, _, batch in run.responses if page <= depth - guard
                               for gid in batch if gid > start), default=floor_star)
                strict = {gid for gid in missing if gid >= floor_star or gid in seen}
                all_runs = {gid for gid in missing if gid >= floor_d or gid in seen}
                missing = {gid for gid in all_runs if gid >= floor_d or gid in seen_in_time}
                if strict - all_runs:
                    verdict.a3_only.append((index, sorted(strict - all_runs)))
                if all_runs - missing:
                    verdict.all_runs_only.append((index, sorted(all_runs - missing)))
            if missing:
                verdict.errors.append(("G1" if verdict.gap_run is None else "G2", (index, sorted(missing))))
        start = run.cursor

    reached = next((i for i, run in enumerate(runs, 1) if run.cursor >= target), None)
    if reached is None or reached > bound:
        verdict.errors.append(("G3", (reached, target, bound)))
    return verdict


@contextmanager
def settings(window, limit, *, cost=False):
    options = {} if cost else dict(NH_MAX_DETAILS_PER_RUN=10000, NH_COLLECT_DEADLINE_SEC=100000)
    with patch.multiple(nh, NH_LATEST_WINDOW_PAGES=window, NH_LATEST_PAGES=limit, **options):
        yield


def run_until(listing, cursor, target, bound, event=None, at=None, repeat=False, before=None):
    state = {"latest_id": cursor}
    runs = []
    for index in range(bound):
        if before is not None:
            before(listing)
        run = listing.run(state, event if repeat or index == 0 else None, at=at)
        runs.append(run)
        state = run.state
        current_target = max(listing.ids, default=cursor) if target is None else target
        if run.cursor >= current_target:
            break
    return runs


@cache
def static_trace(ids, pp, cursor, window, limit):
    with settings(window, limit):
        runs = run_until(Listing(ids, pp), cursor, max(ids), len(ids) + 2)
    return tuple(run.cursor for run in runs), len(runs[0].pages)


def static_metrics(ids, pp, cursor, window, limit):
    cursors, calls = static_trace(ids, pp, cursor, window, limit)
    return len(cursors), calls


@lru_cache(maxsize=1)
def first_run(ids, pp, cursor, window, limit, event, argument, at):
    # Once-only and repeated events have identical first runs. Branch at
    # that checkpoint so both scenarios can be checked in the CI budget.
    listing = Listing(ids, pp)
    with settings(window, limit):
        run = listing.run({"latest_id": cursor}, lambda site: site.change(event, argument), at)
    return run, listing


@dataclass(frozen=True)
class Scenario:
    ids: tuple
    pp: int
    cursor: int
    window: int
    limit: int
    event: str
    argument: int
    at: int
    repeat: bool
    between: int = 0
    after_m0: bool = False

    def check(self, transitions=None):
        first, checkpoint = first_run(self.ids, self.pp, self.cursor, self.window, self.limit,
                                      self.event, self.argument, self.at)
        listing = copy(checkpoint)
        listing.ids = checkpoint.ids.copy()
        listing.known = checkpoint.known.copy()
        listing.deleted = checkpoint.deleted.copy()
        valid = bounded_order(listing.ids, self.pp)

        def advance(state, repeat_event=False):
            nonlocal valid
            event = self.event if repeat_event else "none"
            fired = False

            def change(site):
                nonlocal fired
                fired = True
                site.change(event, self.argument)

            # Identical inputs to collect produce the same trace and fire the
            # same event. Only reuse complete transitions within this sweep.
            cached = None
            if transitions is not None:
                key = (self.pp, self.window, self.limit, tuple(listing.ids), listing.highest,
                       frozenset(listing.deleted), json.dumps(state), event,
                       (self.argument, self.at) if event != "none" else None)
                cached = transitions.get(key)
            if cached is None:
                result = listing.run(state, change if event != "none" else None, self.at)
                if transitions is not None:
                    if len(transitions) >= 4096:
                        transitions.clear()
                    transitions[key] = result, fired
            else:
                result, fired = cached
                if fired:
                    listing.change(event, self.argument)
            if fired:
                valid &= bounded_order(listing.ids, self.pp)
            return result

        static_cursors, _ = static_trace(self.ids, self.pp, self.cursor, self.window, self.limit)
        with settings(self.window, self.limit):
            run = first
            runs = [first]
            target = max(set(self.ids) - listing.deleted, default=self.cursor)
            # Schedule repeated events independently of cursor progress.
            last_event_run = len(static_cursors) + 2 if self.repeat else 1
            arrival_due = bool(self.between and self.after_m0)
            while True:
                if arrival_due and run.cursor >= target:
                    listing.insert(self.between)
                    arrival_due = False
                if self.between and not self.after_m0 and (len(runs) == 1 or len(runs) < last_event_run):
                    listing.insert(self.between)
                if len(runs) >= last_event_run and not (arrival_due and len(runs) < len(static_cursors) + 2):
                    break
                run = advance(run.state, self.repeat)
                runs.append(run)
                target = max(set(self.ids) - listing.deleted, default=self.cursor)
            if not valid:
                return None, runs
            final = max(listing.ids, default=self.cursor)
            drain_limit = sum(gid > run.cursor for gid in listing.ids) + 2
            for _ in range(drain_limit):
                if run.cursor >= final:
                    break
                run = advance(run.state)
                runs.append(run)

        static_count = next((i for i, cursor in enumerate(static_cursors, 1) if cursor >= target),
                            len(static_cursors))
        verdict = check_runs(runs, listing, self.cursor, target=target, bound=static_count + 2)
        if arrival_due:
            verdict.errors.append(("C3", ("missed post-M0 insertion", target)))
        if run.cursor < final:
            verdict.errors.append(("C3", (run.cursor, final, drain_limit)))
        return verdict, runs


def shifted_pairs(size):
    return tuple(gid + offset for offset in range(size - 20, -1, -20)
                 for gid in (20, 18, 19, 17, 16, 14, 15, 13, 12, 10,
                             11, 9, 8, 6, 7, 5, 4, 2, 3, 1))


def arrival_cases():
    for window in (2, 4):
        ids = tuple(range(22, 2, -1))
        for count in (0, 1, 11, 17, 40):
            for after_m0 in (False, True):
                yield Scenario(ids, 2, 3, window, 5, "none", 0, 0, False, count, after_m0)
        _, calls = static_metrics((12,), 2, 10, window, 400)
        for at in range(1, calls + 1):
            for event, argument in (("insert", 1), ("delete", 0)):
                yield Scenario((12,), 2, 10, window, 400, event, argument, at, False)
    for size in (20, 60):
        ids = shifted_pairs(size)
        _, calls = static_metrics(ids, 2, 1, 2, 400)
        for at in range(1, calls + 1):
            for repeat in (False, True):
                yield Scenario(ids, 2, 1, 2, 400, "insert", 1, at, repeat)


def event_cases(ids, pp, cursor, window, limit, calls, deletion_positions):
    yield Scenario(ids, pp, cursor, window, limit, "none", 0, 0, False)
    events = [("insert", count) for count in range(1, pp)]
    events.extend(("delete", pos) for pos in deletion_positions)
    for event, argument in events:
        for at in range(1, calls + 1):
            for repeat in (False, True):
                yield Scenario(ids, pp, cursor, window, limit, event, argument, at, repeat)


def scenarios(full):
    yield from arrival_cases()
    rng = random.Random(4729)
    for pp in (2, 3):
        for window in (2, 4):
            for page_count in range(6, 11):
                for offset in ((0, pp - 1) if full and page_count % 2 == 0 else (0,)):
                    size = pp * page_count - offset
                    ordered = tuple(range(size + 10, 10, -1))
                    cursor_positions = sorted({0, pp, (window - 1) * pp, window * pp, size - 1})
                    cases = [(ordered, cursor_index) for cursor_index in cursor_positions]
                    for position in range(size - 1):
                        ids = list(ordered)
                        ids[position:position + 2] = reversed(ids[position:position + 2])
                        viable = [index for index in cursor_positions if index != position + 1]
                        selected = [viable[position % len(viable)]]
                        if full:
                            selected.append(viable[(position + 1) % len(viable)])
                        cases.extend((tuple(ids), cursor_index) for cursor_index in selected)

                    for _ in range(4 if full else 2):
                        cursor_index = rng.choice(cursor_positions)
                        ids = list(ordered)
                        for _ in range(size):
                            position = rng.randrange(size - 1)
                            if position + 1 == cursor_index:
                                continue
                            ids[position], ids[position + 1] = ids[position + 1], ids[position]
                            if not bounded_order(ids, pp):
                                ids[position], ids[position + 1] = ids[position + 1], ids[position]
                        cases.append((tuple(ids), cursor_index))

                    for ids, cursor_index in dict.fromkeys(cases):
                        cursor = ordered[cursor_index]
                        limits = (page_count + 2, max(2, min(4, cursor_index // pp)))
                        if not full and ids != ordered:
                            # Keep every inversion position and request time
                            # in CI. The full run crosses both limit settings.
                            inversion = next(index for index, pair in enumerate(zip(ids, ordered))
                                             if pair[0] != pair[1])
                            limits = (limits[(cursor_index + inversion) % len(limits)],)
                        for limit in limits:
                            _, calls = static_metrics(ids, pp, cursor, window, limit)
                            if ids == ordered and cursor_index == cursor_positions[-1]:
                                positions = range(size)
                            elif full:
                                positions = sorted({0, cursor_index, (cursor_index + page_count) % size, size - 1})
                            else:
                                positions = ((cursor_index + page_count) % size,)
                            yield from event_cases(ids, pp, cursor, window, limit, calls, positions)
                            if ids == ordered and cursor_index == cursor_positions[-1]:
                                for between in (1, pp + 1):
                                    for at in range(1, calls + 1):
                                        yield Scenario(ids, pp, cursor, window, limit, "insert", pp - 1, at,
                                                       True, between)


def sparse_scenarios(full):
    rng = random.Random(4729)
    for pp in ((2, 3) if full else (2,)):
        size = 6 * pp
        for newer, older in ((2, 2), (3, 3), (1, 2), (1, 3), (2, 1), (3, 1)):
            ids = [11]
            for index in range(1, size):
                ids.append(ids[-1] + (older if index < size // 2 else newer))
            ordered = tuple(reversed(ids))
            orders = [ordered]
            for pos in range(size - 1):
                rows = list(ordered)
                rows[pos], rows[pos + 1] = rows[pos + 1], rows[pos]
                orders.append(tuple(rows))
            rows = list(ordered)
            for _ in range(size * 2):
                pos = rng.randrange(size - 1)
                rows[pos], rows[pos + 1] = rows[pos + 1], rows[pos]
                if not bounded_order(rows, pp):
                    rows[pos], rows[pos + 1] = rows[pos + 1], rows[pos]
            orders.append(tuple(rows))

            for index, rows in enumerate(dict.fromkeys(orders)):
                # Keep M5 even for a swap at the oldest row.
                cursor = min(rows) if rows[-1] == min(rows) else min(rows) - 1
                window = (2, 4)[index % 2]
                for limit in (2, 8):
                    _, calls = static_metrics(rows, pp, cursor, window, limit)
                    yield from event_cases(rows, pp, cursor, window, limit, calls, range(size))


class NhentaiLatestModelTests(unittest.TestCase):
    def test_latest_window_model(self):
        full = os.environ.get("NH_MODEL_CHECK_FULL") == "1"
        start = time.perf_counter()
        count = sparse_count = strict_failures = all_runs_failures = failures = c1_changed = 0
        failures_by_rule = Counter()
        examples = []
        transitions = {}
        with patch.object(nh.requests, "Session", new=nullcontext):
            for sparse, cases in ((False, scenarios(full)), (True, sparse_scenarios(full))):
                for scenario in cases:
                    verdict, runs = scenario.check(transitions)
                    if verdict is None:
                        continue
                    count += 1
                    sparse_count += sparse
                    all_runs_failed = bool(verdict.errors or verdict.all_runs_only)
                    all_runs_failures += all_runs_failed
                    strict_failures += bool(all_runs_failed or verdict.a3_only)
                    # Paired C1 comparison on this same trace and H1 horizon.
                    # The old gate disabled the entire exemption in this case.
                    if verdict.gap_run and not verdict.errors:
                        c1_changed += not any(total >= scenario.limit for run in runs
                                              for _, total, _ in run.responses)
                    if verdict.errors:
                        failures += 1
                        failures_by_rule.update(rule for rule, _ in verdict.errors)
                        if len(examples) < 20:
                            trace = [(r.cursor, r.requested) for r in runs]
                            examples.append(f"{scenario} -> {verdict.errors}; (L, requests)={trace}")
        elapsed = time.perf_counter() - start
        summary = (f"NH model {'full' if full else 'default'}: {count} cases ({sparse_count} sparse), "
                   f"A3 failures={strict_failures}, G1 failures={all_runs_failures}, G1+H1 failures={failures}, "
                   f"G1 newly allowed={strict_failures - all_runs_failures}, "
                   f"H1 newly allowed={all_runs_failures - failures}, C1 changed={c1_changed}, "
                   f"{elapsed:.3f}s")
        if failures_by_rule:
            summary += f" ({dict(failures_by_rule)})"
        print(summary, flush=True)
        self.assertGreaterEqual(count, 20_000 if full else 2_000, summary)
        self.assertGreater(sparse_count, 0, summary)
        if examples:
            self.fail(summary + "\n" + "\n".join(examples))


class NhentaiLatestRegressionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("requests.adapters.HTTPAdapter.send",
                                side_effect=AssertionError("Network forbidden")))

    def assert_coverage(self, runs, listing, cursor, target, *, gap=False, bound=12):
        verdict = check_runs(runs, listing, cursor, target=target, bound=bound)
        self.assertEqual(verdict.errors, [])
        if not gap:
            self.assertIsNone(verdict.gap_run)

    def assert_scenario(self, scenario):
        verdict, runs = scenario.check()
        self.assertEqual(verdict.errors, [], (scenario, [run.cursor for run in runs]))
        return runs

    def test_r8_second_gap_keeps_id_17(self):
        runs = self.assert_scenario(Scenario(tuple(range(22, 2, -1)), 2, 3, 2, 5,
                                             "none", 0, 0, False, 17))
        self.assertTrue(any(17 in run.requested for run in runs))
        self.assertEqual(runs[-1].cursor, 39)

    def test_r8v_inter_run_insertions(self):
        for window in (2, 4):
            for count in (1, 11, 17, 40):
                with self.subTest(window=window, count=count):
                    self.assert_scenario(Scenario(tuple(range(22, 2, -1)), 2, 3, window, 5,
                                                  "none", 0, 0, False, count))

    def test_r8b_arrivals_after_catch_up(self):
        runs = self.assert_scenario(Scenario(tuple(range(20, 0, -1)), 2, 1, 4, 2,
                                             "none", 0, 0, False, 10))
        self.assertTrue(set(range(21, 31)).issubset(gid for run in runs for gid in run.requested))

    def test_r9_one_row_shift(self):
        for scenario in arrival_cases():
            if len(scenario.ids) == 20 and scenario.event == "insert" and not scenario.repeat:
                with self.subTest(at=scenario.at):
                    self.assert_scenario(scenario)

    def test_r9v_long_one_row_shift(self):
        for scenario in arrival_cases():
            if len(scenario.ids) == 60:
                with self.subTest(at=scenario.at, repeat=scenario.repeat):
                    self.assert_scenario(scenario)

    def test_r10_single_gallery_deletion(self):
        for scenario in arrival_cases():
            if scenario.ids == (12,) and scenario.event == "delete":
                with self.subTest(window=scenario.window, at=scenario.at):
                    self.assert_scenario(scenario)

    def test_r12_sparse_lower_edge_with_deletion(self):
        ids = (*range(40, 28, -1), *range(28, 1, -2))
        for window in (2, 4):
            with settings(window, 5), patch.object(nh, "NH_MAX_DETAILS_PER_RUN", 10):
                static = run_until(Listing(ids, 2), 2, 40, len(ids) + 2)
                self.assertEqual(static[-1].cursor, 40)
                self.assert_coverage(static, Listing(ids, 2), 2, 40, gap=True, bound=len(static))
                for pos in range(len(ids)):
                    for at in range(1, len(static[0].pages) + 1):
                        with self.subTest(window=window, pos=pos, at=at):
                            listing = Listing(ids, 2)
                            runs = run_until(listing, 2, None, len(static) + 2,
                                             lambda site: site.delete(pos), at)
                            target = max(listing.ids)
                            bound = next(i for i, run in enumerate(static, 1) if run.cursor >= target) + 2
                            self.assert_coverage(runs, listing, 2, target, gap=True, bound=bound)

    def test_r13_production_sparse_gap(self):
        listing = Listing(range(75000, 2, -3), 25)
        runs = run_until(listing, 300, 75000, 3)
        self.assertEqual(len(runs), 3)
        self.assertEqual(len(runs[0].requested), 90)
        self.assertGreater(runs[0].cursor, 44700)
        previous = 300
        for index, run in enumerate(runs):
            self.assertEqual(run.status["status"], "ok")
            self.assertGreater(run.cursor, previous)
            self.assertLessEqual(max(run.pages), 404 if index == 0 else 804)
            self.assertLessEqual(run.seconds, 510)
            previous = run.cursor
        self.assert_coverage(runs, listing, 300, runs[-1].cursor, gap=True, bound=3)

    def test_r1_deletion_between_unprobed_pages(self):
        ids = tuple(range(24, 8, -1))
        bound, calls = static_metrics(ids, 2, 11, 4, 400)
        for at in range(1, calls + 1):
            with self.subTest(at=at), settings(4, 400):
                listing = Listing(ids, 2)
                runs = run_until(listing, 11, 23, bound + 2, lambda site: site.delete(0), at)
                self.assert_coverage(runs, listing, 11, 23, bound=bound + 2)
                self.assertTrue(any(16 in run.requested for run in runs))

    def test_r2_boundary_moves_beyond_limit(self):
        ids = tuple(range(26, 8, -1))
        _, calls = static_metrics(ids, 2, 15, 4, 6)
        for at in range(1, calls + 1):
            with self.subTest(at=at), settings(4, 6):
                listing = Listing(ids, 2)
                runs = run_until(listing, 15, 28, 12, lambda site: site.insert(2), at)
                self.assert_coverage(runs, listing, 15, 28, gap=False)

    def test_r3_gap_floor_survives_interrupted_sweep(self):
        ids = tuple(range(26, 8, -1))
        _, calls = static_metrics(ids, 2, 10, 4, 6)
        after_limit = Listing(ids, 2)
        with settings(4, 6):
            first = after_limit.run({"latest_id": 10})
        at_after_limit = first.pages.index(6) + 2
        for at in range(1, calls + 1):
            with self.subTest(at=at), settings(4, 6):
                listing = Listing(ids, 2)
                runs = run_until(listing, 10, 36, 12, lambda site: site.insert(10), at)
                self.assert_coverage(runs, listing, 10, 36, gap=True)
                if at == at_after_limit:
                    self.assertEqual(runs[0].state["latest_resume_floor"], 15)
                    self.assertEqual(runs[0].status["latest_resume_floor"], 15)
                    self.assertTrue(set(range(15, 25)).issubset(
                        {gid for run in runs for gid in run.requested}))
                    self.assertNotIn("latest_resume_floor", runs[-1].state)

    def test_r3_repeated_large_insertions_are_recordable(self):
        ids = tuple(range(26, 8, -1))
        _, calls = static_metrics(ids, 2, 10, 4, 6)
        for at in range(1, calls + 1):
            with self.subTest(at=at), settings(4, 6):
                listing = Listing(ids, 2)
                run_until(listing, 10, 10_000, 3, lambda site: site.insert(10), at, repeat=True)

    def test_r4_repeated_deletion_at_the_same_request(self):
        ids = tuple(range(18, 10, -1))
        bound, _ = static_metrics(ids, 2, 12, 2, 400)
        with settings(2, 400):
            listing = Listing(ids, 2)
            listing.insert(1)
            calls = len(listing.run({"latest_id": 12}).pages)
            for at in range(1, calls + 1):
                with self.subTest(at=at):
                    listing = Listing(ids, 2)
                    runs = run_until(listing, 12, 18, bound + 2, lambda site: site.delete(0), at,
                                     repeat=True, before=lambda site: site.insert(1))
                    self.assert_coverage(runs, listing, 12, 18, bound=bound + 2)

    def test_r5_shrinking_list_uses_current_total(self):
        ids = tuple(range(18, 11, -1))
        bound, calls = static_metrics(ids, 2, 13, 4, 400)
        for at in range(1, calls + 1):
            for repeat in (False, True):
                with self.subTest(at=at, repeat=repeat), settings(4, 400):
                    listing = Listing(ids[1:] if repeat else ids, 2)
                    runs = run_until(listing, 13, 17, bound + 2, lambda site: site.delete(0), at,
                                     repeat=repeat, before=(lambda site: site.insert(1)) if repeat else None)
                    self.assert_coverage(runs, listing, 13, 17, bound=bound + 2)

    def test_single_gallery_can_be_deleted_during_latest_search(self):
        with settings(4, 400):
            run = Listing([12], 2).run({"latest_id": 10}, lambda site: site.delete(0), at=2)

        self.assertEqual(run.status["status"], "ok")
        self.assertEqual(run.pages, [1, 2])
        self.assertEqual(run.requested, [12])

    def test_r6_cap_leaves_the_cross_page_inversion_for_next_run(self):
        self.assert_static_coverage([10, 9, 8, 6, 7, 5, 4, 3, 2, 1], 1, 4)

    def test_r6b_widening_keeps_the_cross_page_inversion(self):
        self.assert_static_coverage([12, 11, 10, 9, 8, 6, 7, 5, 4, 3], 5, 2)

    def test_deferred_inversion_survives_a_shift_past_the_next_boundary(self):
        ids = [26, 27, 28, 24, 22, 25, 21, 23, 19, 18, 20, 17, 14, 15, 16, 12, 13, 11]
        with settings(4, 8):
            listing = Listing(ids, 3)
            first = listing.run({"latest_id": 11}, lambda site: site.insert(2), at=8)
            second = listing.run(first.state)

        self.assertEqual(first.cursor, 18)
        self.assertIn(20, first.state["latest_pending_ids"])
        self.assertNotIn(20, second.observed)
        self.assertIn(20, second.requested)
        self.assert_coverage([first, second], listing, 11, 30)

    def test_gap_guard_covers_insertion_during_older_page_check(self):
        ids = [24, 26, 25, 23, 21, 22, 20, 19, 18, 16, 17, 13, 15, 14, 12, 11]
        with settings(2, 4):
            listing = Listing(ids, 3)
            runs = run_until(listing, 11, 28, 12, lambda site: site.insert(2), at=6)
        self.assertEqual(runs[0].status["latest_gap_floor"], 13)
        self.assertIn(14, runs[0].requested)
        self.assert_coverage(runs, listing, 11, 28, gap=True)

    def assert_static_coverage(self, ids, cursor, window):
        with settings(window, 400):
            listing = Listing(ids, 2)
            runs = run_until(listing, cursor, max(ids), 12)
        self.assert_coverage(runs, listing, cursor, max(ids))
        self.assertCountEqual([gid for run in runs for gid in run.requested], range(cursor + 1, max(ids) + 1))

    def test_deleted_pending_cursor_keeps_its_page_hint(self):
        ids = (19, 20, 18, 17, 15, 16, 14, 13, 11, 12, 10, 9, 7, 8, 6, 4, 5, 3, 2, 1)
        runs = self.assert_scenario(Scenario(ids, 2, 1, 2, 6, "delete", 7, 4, True, 1))
        self.assertEqual(runs[1].cursor, 13)
        self.assertNotIn(13, runs[1].observed)
        self.assertIn("pages_from_end", runs[1].state["latest_gap_anchor"])

    def test_resume_old_gap_checkpoint_after_large_arrival(self):
        # Actual 89efcc1 checkpoint after the first R8 window.
        state = {"latest_id": 14, "latest_resume_floor": 15,
                 "latest_pending_ids": [15, 16, 19, 20, 21, 22]}
        listing = Listing(range(22, 2, -1), 2)
        listing.insert(40)
        with settings(2, 5):
            runs = []
            while len(runs) < 20:
                run = listing.run(state)
                runs.append(run)
                state = run.state
                if run.cursor >= listing.highest:
                    break
        self.assert_coverage(runs, listing, 14, listing.highest, bound=20)
        self.assertIn("latest_gap_anchor", state)

    def test_repeated_insertions_in_long_inverted_windows(self):
        rows = list(range(200, 0, -1))
        for index in range(1, len(rows) - 2, 3):
            rows[index:index + 2] = reversed(rows[index:index + 2])
        for window in (2, 4):
            with self.subTest(window=window):
                self.assert_scenario(Scenario(tuple(rows), 2, 1, window, 400, "insert", 1, 2, True))

    def test_deep_resume_cost_after_large_arrival(self):
        listing = Listing(range(20500, 1, -1), 25)
        with settings(4, 400, cost=True):
            first = listing.run({"latest_id": 100, "latest_resume_floor": 501})
            listing.insert(30001)
            second = listing.run(first.state)
        self.assertGreater(second.status["latest_boundary_page"], 800)
        self.assertEqual(second.requested, list(range(first.cursor + 1, second.cursor + 1)))
        self.assertGreaterEqual(len(second.requested), 50)
        self.assertFalse(second.status["latest_gap"])
        self.assertFalse(second.status["deadline_reached"])
        self.assertEqual(second.status["status"], "ok")
        self.assertLessEqual(second.seconds, 510)

    def test_resume_cost_independent_of_head_insertions(self):
        first = Listing(range(25000, 0, -1), 25).run({"latest_id": 24200})
        self.assertEqual(first.state["latest_gap_anchor"], first.status["latest_gap_anchor"])
        self.assertEqual(first.cursor, 24250)
        self.assertEqual(first.requested, list(range(24201, first.cursor + 1)))
        calls = []
        for exponent in (35, 38, 52):
            with self.subTest(exponent=exponent):
                # Materialize only pages that are read from this virtual listing.
                listing = Listing([1], 25)
                listing.ids = range(25000 + 25 * 2**exponent, 0, -1)
                second = listing.run(first.state)
                calls.append(len(second.pages))
                self.assertEqual(second.status["status"], "ok")
                self.assertLessEqual(second.seconds, 510)
                self.assertFalse(second.status["deadline_reached"])
                self.assertGreater(second.cursor, first.cursor)
                self.assertEqual(second.requested, list(range(first.cursor + 1, second.cursor + 1)))
        self.assertEqual(len(set(calls)), 1)

    def test_invalid_migration_intervals_are_discarded(self):
        site = Listing((10, 9), 2)
        for bounds in (None, [], 1, [0.0, 1], [False, 1], [-1, 1], [2, 1], [1, 2, 3]):
            with self.subTest(bounds=bounds):
                run = site.run({"latest_id": 10, "latest_gap_anchor": {"next_id": 11, "tail_bounds": bounds}})
                self.assertEqual(run.status["status"], "ok")
                self.assertIsNone(run.status["latest_gap_anchor"])
                self.assertNotIn("latest_gap_anchor", run.state)

    def test_migrate_wide_legacy_checkpoint_across_arrivals(self):
        # 89efcc1 and 5216ad0 stored only floor and pending after B=33.
        # Sparse IDs prevent guessing the cursor rank from its numeric value.
        site = Listing([1], 25)
        top = 3 * 25 * 2**35
        site.ids = range(top, 0, -3)
        first = site.run({"latest_id": top - 3 * 800})
        state = dict(first.state)
        del state["latest_gap_anchor"]
        site.ids = range(top + 3 * 25 * 2**38, 0, -3)
        for _ in range(5):
            previous = state["latest_id"]
            run = site.run(json.loads(json.dumps(state)))
            state = run.state
            self.assertEqual(run.status["status"], "ok")
            self.assertFalse(run.status["deadline_reached"])
            self.assertLessEqual(run.seconds, 510)
            self.assertTrue(run.requested)
            self.assertTrue(set(range(previous + 3, run.cursor + 1, 3)).issubset(run.requested))
            validate_source_mapping({"nhentai": state})
            validate_source_mapping({"nhentai": run.status})
            self.assertEqual(run.status["latest_gap_anchor"], state["latest_gap_anchor"])
            if run.cursor > first.cursor:
                break
            self.assertIn("tail_bounds", state["latest_gap_anchor"])
            site.ids = range(site.ids.start + 3 * 25 * 2**40, 0, -3)
        self.assertGreater(run.cursor, first.cursor)
        self.assertIn("pages_from_end", state["latest_gap_anchor"])

    def test_gap_cost_at_sparse_lower_edge(self):
        # Sparse IDs at the lower edge must not extend the scan.
        ids = [gid + max(0, min(100, gid - 425)) for gid in range(20500, 1, -1)]
        listing = Listing(ids, 25)
        with settings(4, 400, cost=True):
            run = listing.run({"latest_id": 100, "latest_resume_floor": 577},
                              lambda site: site.insert(100), at=12)
        self.assertEqual(max(run.pages), 804)
        self.assertEqual(len(run.requested), 90)
        self.assertEqual(run.status["status"], "ok")
        self.assertFalse(run.status["deadline_reached"])
        self.assertLessEqual(run.seconds, 510)
        self.assert_coverage([run], listing, 100, run.cursor, gap=True)

    def test_gap_with_resume_max_extension_cost(self):
        listing = Listing(range(20500, 1, -1), 25)
        with settings(4, 400, cost=True):
            run = listing.run({"latest_id": 100, "latest_resume_floor": 501},
                              lambda site: site.insert(100), at=12)

        self.assertEqual(run.pages[:11], [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 800])
        self.assertEqual(run.pages[11:], [*range(797, 805), *range(803, 796, -1)])
        self.assertTrue(run.status["latest_gap"])
        self.assertFalse(run.status["deadline_reached"])
        self.assertEqual(run.status["status"], "ok")
        self.assertEqual(run.requested, list(range(501, 591)))
        self.assertLessEqual(run.seconds, 510)


class NhentaiCheckerFaultTests(unittest.TestCase):
    @staticmethod
    def run_record(cursor, responses, requests, floor=None, error=False):
        return Run({"latest_id": cursor},
                   {"status": "error" if error else "ok", "message": "injected",
                    "latest_gap": floor is not None, "latest_gap_floor": floor},
                   responses, list(requests), 0.0)

    def check(self, ids, start, runs, target=None, bound=12):
        return check_runs(runs, Listing(ids, 2), start,
                          target=max(ids) if target is None else target, bound=bound).errors

    def test_fault_missing_request_on_second_repeated_event(self):
        scenario = Scenario((12,), 2, 10, 2, 400, "insert", 1, 1, True)
        collect_run = Listing.run

        def omit_request(site, state, *args, **kwargs):
            run = collect_run(site, state, *args, **kwargs)
            if state["latest_id"] == 13:
                run.requested.remove(14)
            return run

        with patch.object(Listing, "run", omit_request):
            verdict, runs = scenario.check()
        self.assertEqual(verdict.errors, [("G1", (2, [14]))])
        self.assertEqual([run.cursor for run in runs], [13, 14, 15])

    def test_gap_from_observations_with_total_below_limit(self):
        scenario = Scenario((18, 17, 16, 15, 14, 13), 2, 12, 2, 12, "none", 0, 0, False)
        first = self.run_record(18, [(1, 3, [18, 17]), (2, 3, [16, 15])], range(15, 19))
        with patch(__name__ + ".first_run", return_value=(first, Listing(scenario.ids, 2))):
            verdict, _ = scenario.check()
        self.assertEqual(verdict.errors, [])

    def test_fault_skips_arrivals_after_m0(self):
        one = self.run_record(20, [(1, 10, [20, 19]), (2, 10, [18, 17]),
                                   (3, 10, [16, 15])], range(15, 21), 17)
        two = self.run_record(30, [(1, 15, [30, 29]), (2, 15, [28, 27]),
                                   (3, 15, [26, 25])], range(25, 31), 27)
        self.assertIn(("G2", (2, list(range(21, 25)))),
                      self.check(range(1, 31), 1, [one, two], target=20))

    def test_fault_crossing_before_first_gap(self):
        missing = [9, 10, 11, 12, 13, 14, 17, 18]
        one = self.run_record(22, [(1, 10, [22, 21]), (10, 10, [4, 3])],
                              set(range(4, 23)) - set(missing))
        two = self.run_record(36, [(1, 28, [58, 57]), (12, 28, [36, 35])], [35, 36], 35)
        self.assertIn(("G1", (1, missing)), self.check(range(3, 59), 3, [one, two], target=22))

    def test_fault_r8_drops_17(self):
        one = self.run_record(14, [(1, 10, [22, 21]), (5, 10, [14, 13]),
                                   (6, 10, [12, 11])], range(11, 15), 13)
        two = self.run_record(21, [(1, 19, [39, 38]), (10, 19, [21, 20]),
                                   (11, 19, [19, 18])], [15, 16, 18, 19, 20, 21], 20)
        self.assertIn(("G2", (2, [17])), self.check(range(3, 40), 3, [one, two], target=21))

    def test_fault_r9_late_first_arrival(self):
        runs = []
        start = 1
        for end in (3, 5, 7, 9, 11, 13, 15, 17, 21):
            runs.append(self.run_record(end, [(1, 11, [21, 20])], range(start + 1, end + 1)))
            start = end
        self.assertIn(("G3", (9, 20, 7)), self.check(range(1, 22), 1, runs, target=20, bound=7))

    def test_fault_error_run(self):
        run = self.run_record(10, [(1, 0, [])], [], error=True)
        self.assertIn(("G4", (1, "injected")), self.check([10], 10, [run]))

    def test_fault_forged_status_floor(self):
        run = self.run_record(16, [(1, 10, [22, 21]), (5, 10, [14, 13])], [13, 14, 16], 20)
        listing = Listing(range(3, 23), 2)
        verdict = check_runs([run], listing, 3, target=16, bound=1)
        self.assertEqual(verdict.a3_only, [(1, [15])])
        self.assertEqual(verdict.errors, [])
        # Two guard pages put P5 inside floor_d, with the same false status.
        run.responses.extend([(6, 10, [12, 11]), (7, 10, [10, 9])])
        run.requested.extend([9, 10, 11, 12])
        self.assertIn(("G2", (1, [15])), self.check(range(3, 23), 3, [run], target=16))

    def test_fault_unobserved_id_above_guard_floor(self):
        # D=5, pp=2: the minimum through P3 is 19, the minimum overall is 11.
        responses = [(1, 8, [24, 23]), (3, 8, [20, 19]), (5, 8, [12, 11])]
        run = self.run_record(24, responses, [11, 12, 19, 20, 23, 24])
        verdict = check_runs([run], Listing([24, 23, 21, 20, 19, 12, 11, 1], 2), 1,
                             target=24, bound=1)
        self.assertEqual(verdict.errors, [("G2", (1, [21]))])

    def test_guard_allows_only_unobserved_id_below_guard_floor(self):
        responses = [(1, 8, [24, 23]), (3, 8, [20, 19]), (5, 8, [12, 11])]
        run = self.run_record(24, responses, [11, 12, 19, 20, 23, 24])
        verdict = check_runs([run], Listing([24, 23, 20, 19, 15, 12, 11, 1], 2), 1,
                             target=24, bound=1)
        self.assertEqual(verdict.errors, [])
        self.assertEqual(verdict.a3_only, [(1, [15])])

    def test_h1_counts_late_observation_only_at_original_gap(self):
        one = self.run_record(18, [(1, 3, [18, 17]), (2, 3, [16, 15])], range(15, 19))
        steady = self.run_record(18, [(1, 3, [18, 17])], [])
        late = self.run_record(20, [(1, 4, [20, 19]), (4, 4, [14, 13])], [20])
        listing = Listing(range(13, 21), 2)
        verdict = check_runs([one, steady, late], listing, 12, target=18, bound=2)
        self.assertEqual(verdict.all_runs_only, [(1, [13, 14])])
        self.assertEqual(verdict.errors, [("G2", (3, [19]))])
        verdict = check_runs([one, steady, late], listing, 12, target=18, bound=3)
        self.assertEqual(verdict.errors, [("G2", (1, [13, 14])), ("G2", (3, [19]))])

    def test_fault_later_observation_below_guard_floor(self):
        one = self.run_record(24, [(1, 8, [24, 23]), (3, 8, [20, 19]), (5, 8, [12, 11])],
                              [11, 12, 19, 20, 23, 24])
        two = self.run_record(24, [(4, 8, [15, 12])], [15])
        self.assertEqual(self.check([24, 23, 20, 19, 15, 12, 11, 1], 1, [one, two]),
                         [("G2", (1, [15]))])
