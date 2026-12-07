import os
import random
import time
import unittest
from collections import Counter
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import cache
from unittest.mock import patch

from sources import nhentai as nh


@dataclass
class Run:
    state: dict
    status: dict
    pages: list
    observed: set
    requested: list
    seconds: float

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

    def run(self, state, event=None, at=None):
        pages, observed, requested = [], set(), []
        clock = 0.0

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        def search(session, url):
            pages.append(int(url.rsplit("=", 1)[-1]))
            if event is not None and len(pages) == at:
                event(self)
            start = (pages[-1] - 1) * self.pp
            batch = self.ids[start:start + self.pp]
            observed.update(gid for gid in batch if gid > state["latest_id"])
            return {"result": [{"id": gid} for gid in batch],
                    "num_pages": (len(self.ids) + self.pp - 1) // self.pp}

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
        return Run(saved, status, pages, observed, requested, clock)


def bounded_order(ids, pp):
    ranks = {gid: index for index, gid in enumerate(sorted(ids, reverse=True))}
    return all(abs(index - ranks[gid]) < pp for index, gid in enumerate(ids))


def check_runs(runs, listing, initial, *, gap_allowed, target, bound):
    """Check cursor crossings using only API observations and saved state."""
    seen, requested, crossed = set(), set(), set()
    first_floor = None
    errors = []
    for run in runs:
        if run.status["status"] == "error":
            errors.append(("G4", run.status["message"]))
        if first_floor is None and run.status["latest_gap"]:
            first_floor = run.status["latest_gap_floor"]
        seen.update(run.observed)
        requested.update(run.requested)
        crossed.update({gid for gid in listing.known if initial < gid <= run.cursor} - requested)

    if not gap_allowed or first_floor is None:
        missing = crossed - listing.deleted
        if missing:
            errors.append(("G1", sorted(missing)))
    else:
        missing = {gid for gid in crossed if gid in seen or gid >= first_floor} - listing.deleted
        if missing:
            errors.append(("G2", sorted(missing)))

    if len(runs) > bound or runs[-1].cursor < target:
        errors.append(("G3", (runs[-1].cursor, target, bound)))
    return errors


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
        if run.cursor >= target:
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

    def check(self):
        listing = Listing(self.ids, self.pp)
        valid = True

        def change(site):
            nonlocal valid
            if self.event == "insert":
                site.insert(self.argument)
            else:
                site.delete(self.argument)
            valid &= bounded_order(site.ids, self.pp)

        static_cursors, _ = static_trace(self.ids, self.pp, self.cursor, self.window, self.limit)
        with settings(self.window, self.limit):
            state = {"latest_id": self.cursor}
            runs = []
            for index in range(len(static_cursors) + 2):
                if index and self.between:
                    listing.insert(self.between)
                event = change if self.event != "none" and (self.repeat or index == 0) else None
                run = listing.run(state, event, self.at)
                runs.append(run)
                state = run.state
                target = max(set(self.ids) - listing.deleted)
                if run.cursor >= target:
                    break
        if not valid:
            return None, runs
        static_count = next((i for i, cursor in enumerate(static_cursors, 1) if cursor >= target), len(static_cursors))
        bound = static_count + 2
        gaps_allowed = self.limit <= 4 or self.between > 0
        return check_runs(runs, listing, self.cursor, gap_allowed=gaps_allowed, target=target, bound=bound), runs


def scenarios(full):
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
                            yield Scenario(ids, pp, cursor, window, limit, "none", 0, 0, False)
                            events = [("insert", count) for count in range(1, pp)]
                            if ids == ordered and cursor_index == cursor_positions[-1]:
                                positions = range(size)
                            elif full:
                                positions = sorted({0, cursor_index, (cursor_index + page_count) % size, size - 1})
                            else:
                                positions = ((cursor_index + page_count) % size,)
                            events.extend(("delete", position) for position in positions)
                            for event, argument in events:
                                for at in range(1, calls + 1):
                                    for repeat in (False, True):
                                        yield Scenario(ids, pp, cursor, window, limit, event, argument, at, repeat)
                            if ids == ordered and cursor_index == cursor_positions[-1]:
                                for between in (1, pp + 1):
                                    for at in range(1, calls + 1):
                                        yield Scenario(ids, pp, cursor, window, limit, "insert", pp - 1, at,
                                                       True, between)


class NhentaiLatestModelTests(unittest.TestCase):
    def test_latest_window_model(self):
        full = os.environ.get("NH_MODEL_CHECK_FULL") == "1"
        start = time.perf_counter()
        count = failure_count = 0
        failures_by_rule = Counter()
        examples = []
        with patch.object(nh.requests, "Session", new=nullcontext):
            for scenario in scenarios(full):
                errors, runs = scenario.check()
                if errors is None:
                    continue
                count += 1
                if errors:
                    failure_count += 1
                    failures_by_rule.update(rule for rule, _ in errors)
                    if len(examples) < 20:
                        trace = [(run.cursor, run.status["latest_gap_floor"], run.requested) for run in runs]
                        examples.append(f"{scenario} -> {errors}; (L, floor, requests)={trace}")
        elapsed = time.perf_counter() - start
        summary = f"NH model {'full' if full else 'default'}: {count} cases, {failure_count} failures, {elapsed:.3f}s"
        if failures_by_rule:
            summary += f" ({dict(failures_by_rule)})"
        print(summary, flush=True)
        self.assertGreaterEqual(count, 20_000 if full else 2_000, summary)
        if examples:
            self.fail(summary + "\n" + "\n".join(examples))


class NhentaiLatestRegressionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("requests.adapters.HTTPAdapter.send",
                                side_effect=AssertionError("Network forbidden")))

    def assert_coverage(self, runs, listing, cursor, target, *, gap=False, bound=12):
        self.assertEqual(check_runs(runs, listing, cursor, gap_allowed=gap, target=target, bound=bound), [])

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
