import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import crawler
from sources import nhentai as nh
from tools.json_storage import load_json, validate_source_mapping


class NhentaiLatestWindowTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0
        self.search_pages = []
        self.detail_ids = []
        self.top_id = 200
        self.enterContext(patch.multiple(
            nh, NH_LATEST_PAGES=400, NH_LATEST_WINDOW_PAGES=4,
            NH_MAX_DETAILS_PER_RUN=90, NH_RUN_DEADLINE_SEC=420, NH_COLLECT_DEADLINE_SEC=600,
            NH_SEARCH_DELAY_SEC=6.5, NH_DETAIL_DELAY_SEC=3.2,
        ))
        self.enterContext(patch.object(nh.time, "monotonic", side_effect=lambda: self.clock))
        self.enterContext(patch.object(nh, "polite_sleep"))
        self.enterContext(self.mock_search(self.search))
        self.enterContext(patch.object(nh, "_detail", side_effect=self.detail))
        self.enterContext(patch("requests.adapters.HTTPAdapter.send", side_effect=AssertionError("Network forbidden")))

    def search(self, session, page):
        self.search_pages.append(page)
        upper = self.top_id - (page - 1) * 25
        return [{"id": gid} for gid in range(upper, max(0, upper - 25), -1)]

    def mock_search(self, search, **metadata):
        def get_json(session, url):
            page = int(url.rsplit("=", 1)[-1])
            return {"result": search(session, page), **metadata}

        return patch.object(nh, "_get_json", side_effect=get_json)

    def search_ids(self, ids, page, per_page=2):
        self.search_pages.append(page)
        start = (page - 1) * per_page
        return [{"id": gid, "num_pages": 99} for gid in ids[start:start + per_page]]

    def detail(self, session, gid):
        self.detail_ids.append(int(gid))
        return {"id": int(gid), "title": {"pretty": "Sample"},
                "tags": [{"type": "language", "name": "japanese"}]}

    def test_restart_keeps_audit_budget_and_enables_collection(self):
        run = nh.DetailRun()
        nh.audit_existing_details(["198"], set(), {}, run=run)
        self.clock = nh.NH_RUN_DEADLINE_SEC
        self.assertTrue(run.expired())

        with patch.object(nh, "NH_MAX_DETAILS_PER_RUN", 2):
            run.restart(seconds=42)
            _, state, status = nh.collect({"latest_id": 197}, run=run)

        self.assertEqual(run.audited_ids, {"198"})
        self.assertEqual(self.search_pages, [1])
        self.assertEqual(self.detail_ids, [198, 199])
        self.assertEqual(state["latest_id"], 199)
        self.assertEqual(status["collect_remaining_before_restart_sec"], 0)
        self.assertEqual(status["collect_entry_remaining_sec"], 42)
        self.assertEqual(status["deadline_sec"], 42)
        self.assertEqual(status["detail_calls"], 1)

    def test_default_restart_and_standalone_use_the_collect_budget(self):
        with patch.multiple(nh, NH_RUN_DEADLINE_SEC=5, NH_COLLECT_DEADLINE_SEC=12):
            run = nh.DetailRun()
            self.assertEqual(run.deadline_sec, 5)
            self.clock = 5
            self.assertTrue(run.expired())

            run.restart()
            self.assertEqual(run.remaining_before_restart, 0)
            self.assertEqual(run.remaining_seconds(), 12)

            _, _, status = nh.collect({"latest_id": 199})
            self.assertEqual(status["deadline_sec"], 12)
            self.assertEqual(status["collect_entry_remaining_sec"], 12)
            self.assertIsNone(status["collect_remaining_before_restart_sec"])

    def test_catches_up_from_page_fifty_then_backfills(self):
        self.top_id = 1545
        state = {"latest_id": 300, "backfill_before_id": 300,
                 "backfill_page": 50, "backfill_remaining": 2}
        caught_up = False

        for run_number in range(26):
            before = state["latest_id"]
            self.search_pages.clear()
            items, state, status = nh.collect(state)

            self.assertFalse(status["latest_gap"])
            self.assertGreater(state["latest_id"], before)
            latest_items = [int(item["source_id"]) for item in items if int(item["source_id"]) > before]
            self.assertEqual(latest_items, list(range(before + 1, state["latest_id"] + 1)))
            if run_number == 0:
                self.assertEqual(status["latest_boundary_page"], 50)
                self.assertEqual(status["latest_window_start"], 47)
                self.assertEqual(self.search_pages[-7:], [47, 48, 49, 50, 49, 48, 47])
                self.assertLess(status["search_calls"], 20)
                self.assertEqual(status["latest_cap"], 370)
                self.assertEqual(state["latest_id"], 370)
            if state["latest_id"] == self.top_id:
                self.assertEqual(status["latest_window_start"], 1)
                self.assertEqual(status["backfill_processed"], 2)
                self.assertTrue(state["backfill_complete"])
                caught_up = True
                break
            self.assertEqual(status["backfill_processed"], 0)

        self.assertTrue(caught_up)
        self.assertEqual(self.detail_ids, list(range(301, self.top_id + 1)) + [299, 298])

    def test_gap_sweeps_only_the_oldest_window_and_resumes_without_another_gap(self):
        self.top_id = 1560
        original = {"latest_id": 300, "backfill_before_id": 250, "backfill_remaining": 2}
        with patch.multiple(nh, NH_LATEST_PAGES=50, NH_MAX_DETAILS_PER_RUN=120):
            _, state, status = nh.collect(original)

            self.assertEqual(self.search_pages, [1, 2, 4, 8, 16, 32, 50, 47, 48, 49, 50, 51, 50, 49, 48, 47])
            self.assertEqual(status["search_calls"], 16)
            self.assertEqual(status["status"], "ok")
            self.assertTrue(status["latest_gap"])
            self.assertEqual(status["latest_gap_floor"], 311)
            self.assertEqual(status["latest_cap"], 385)
            self.assertTrue(status["partial"])
            self.assertEqual(status["backfill_processed"], 0)
            self.assertEqual(state["backfill_remaining"], 2)
            self.assertEqual(state["latest_id"], 385)
            self.assertEqual(self.detail_ids, list(range(301, 386)))

            self.detail_ids.clear()
            _, resumed, status = nh.collect(state)

        self.assertFalse(status["latest_gap"])
        self.assertGreater(resumed["latest_id"], state["latest_id"])
        self.assertEqual(self.detail_ids, list(range(386, resumed["latest_id"] + 1)))

    def test_gap_defers_backfill_even_when_the_window_starts_at_page_one(self):
        original = {"latest_id": 170, "backfill_before_id": 160, "backfill_remaining": 2}
        with patch.object(nh, "NH_LATEST_PAGES", 1):
            _, state, status = nh.collect(original)

        self.assertEqual(self.search_pages, [1, 2, 1])
        self.assertEqual(state["latest_id"], 200)
        self.assertTrue(status["latest_gap"])
        self.assertTrue(status["partial"])
        self.assertEqual(status["backfill_processed"], 0)
        self.assertEqual(state["backfill_remaining"], 2)

    def test_gap_reaches_details_before_the_default_collect_deadline(self):
        self.top_id = 10500

        def advance_clock(seconds):
            self.clock += seconds

        with patch.object(nh, "polite_sleep", side_effect=advance_clock):
            _, state, status = nh.collect({"latest_id": 100})

        self.assertTrue(status["latest_gap"])
        self.assertFalse(status["deadline_reached"])
        self.assertEqual(status["deadline_sec"], 600)
        self.assertEqual(status["search_calls"], 23)
        self.assertEqual(self.search_pages[-13:], [*range(397, 404), *range(402, 396, -1)])
        self.assertEqual(status["latest_gap_floor"], 501)
        self.assertEqual(status["latest_cap"], 575)
        self.assertEqual(status["detail_calls"], 90)
        self.assertEqual(self.detail_ids, list(range(426, 516)))
        self.assertEqual(state["latest_id"], 515)
        self.assertLess(self.clock, 600)

        # The extra guard rows use part of the first run's detail budget.
        # Check the rest of the original window as its cursor is crossed.
        for _ in range(2):
            _, state, _ = nh.collect(state)
        self.assertGreaterEqual(state["latest_id"], 575)
        self.assertEqual(self.detail_ids, list(range(426, state["latest_id"] + 1)))

    def test_one_page_window_setting_still_advances_before_the_boundary(self):
        with patch.object(nh, "NH_LATEST_WINDOW_PAGES", 1):
            _, state, status = nh.collect({"latest_id": 175})

        self.assertEqual(status["latest_boundary_page"], 2)
        self.assertEqual(status["latest_window_start"], 1)
        self.assertEqual(self.search_pages, [1, 2, 1])
        self.assertEqual(self.detail_ids, list(range(176, 201)))
        self.assertEqual(state["latest_id"], 200)

    def test_window_cap_defers_out_of_order_ids_until_next_run(self):
        def search(session, page):
            return self.search_ids([19, 17, 18, 16, *range(15, 5, -1)], page)

        for cursor, gap_floor in ((6, 10), (9, 10), (10, None)):
            with self.subTest(cursor=cursor), self.mock_search(search, num_pages=7), patch.object(
                nh, "NH_LATEST_PAGES", 5,
            ):
                self.detail_ids.clear()
                state = {"latest_id": cursor}
                first_id = cursor + 1

                _, state, status = nh.collect(state)
                self.assertEqual(status["latest_window_start"], 2)
                self.assertEqual(status["latest_cap"], 15)
                self.assertEqual(status["latest_gap_floor"], gap_floor)
                self.assertEqual(status["latest_gap"], gap_floor is not None)
                self.assertEqual(state["latest_id"], 15)
                self.assertEqual(self.detail_ids, list(range(first_id, 16)))

                for _ in range(3):
                    _, state, status = nh.collect(state)
                self.assertEqual(state["latest_id"], 19)
                self.assertEqual(self.detail_ids, list(range(first_id, 20)))
                self.assertIsNone(status["latest_cap"])
                self.assertIsNone(status["latest_gap_floor"])

    def test_confirmation_does_not_fetch_above_window_cap(self):
        def search(session, page):
            return self.search_ids(range(19, 13, -1), page, per_page=2)

        original = {"latest_id": 15}
        with self.mock_search(search, num_pages=3), patch.object(
            nh, "NH_LATEST_WINDOW_PAGES", 2,
        ), patch.object(nh, "_detail", side_effect=nh.HTTPError(500)) as detail:
            _, state, status = nh.collect(original)

        self.assertEqual([call.args[1] for call in detail.call_args_list], ["16", "17"])
        self.assertIsNone(status["latest_cap"])
        self.assertEqual(status["status"], "error")
        self.assertEqual(state, original)

    def test_confirmation_single_row_pages(self):
        def search(session, page):
            return self.search_ids(range(19, 13, -1), page, per_page=1)

        original = {"latest_id": 15}
        with self.mock_search(search, num_pages=6), patch.object(
            nh, "NH_LATEST_WINDOW_PAGES", 2,
        ), patch.object(nh, "_detail", side_effect=nh.HTTPError(500)) as detail:
            _, state, status = nh.collect(original)

        self.assertEqual(status["status"], "error")
        detail.assert_called_once()
        self.assertEqual(detail.call_args.args[1], "16")
        self.assertEqual(status["latest_cap"], 16)
        self.assertEqual(state, original)

    def test_short_last_page_probes_newer_rows_below_its_cap(self):
        def search(session, page):
            return self.search_ids([8, 7, 6, 5, 4, 2, 3], page)

        with self.mock_search(search, num_pages=4), patch.object(nh, "NH_LATEST_WINDOW_PAGES", 2):
            _, state, status = nh.collect({"latest_id": 1})

            self.assertEqual(self.search_pages, [1, 2, 4, 8, 6, 5, 4, 5, 3, 2, 1, 4, 3, 2, 1])
            self.assertEqual(status["latest_boundary_page"], 5)
            self.assertEqual(status["latest_window_start"], 1)
            self.assertIsNone(status["latest_cap"])
            self.assertEqual(state["latest_id"], 8)
            self.assertEqual(self.detail_ids, list(range(2, 9)))

            for _ in range(3):
                _, state, _ = nh.collect(state)
        self.assertEqual(self.detail_ids, list(range(2, 9)))
        self.assertEqual(state["latest_id"], 8)

    def test_window_keeps_probed_row_after_leading_deletion(self):
        def search(session, page):
            return self.search_ids(range(15 if self.clock < 30 else 14, 7, -1), page)

        def detail(session, gid):
            row = self.detail(session, gid)
            if gid == "15":
                raise nh.HTTPError(404)
            return row

        def advance_clock(seconds):
            self.clock += seconds

        with self.mock_search(search, num_pages=4), patch.object(
            nh, "polite_sleep", side_effect=advance_clock,
        ), patch.object(nh, "_detail", side_effect=detail):
            items, state, status = nh.collect({"latest_id": 10})

        self.assertEqual(self.search_pages, [1, 2, 4, 3, 1, 2, 3, 2, 1])
        self.assertEqual(self.detail_ids, [11, 12, 13, 14, 15])
        self.assertEqual([int(item["source_id"]) for item in items], [11, 12, 13, 14])
        self.assertEqual(status["latest_new"], 5)
        self.assertEqual(status["detail_errors"], 0)
        self.assertEqual(state["latest_id"], 15)

    def test_gap_sweep_extends_to_probed_floor_after_leading_insertions(self):
        def search(session, page):
            return self.search_ids(range(26 if self.clock < 35 else 28, 8, -1), page)

        def advance_clock(seconds):
            self.clock += seconds

        with self.mock_search(search, num_pages=9), patch.object(
            nh, "NH_LATEST_PAGES", 6,
        ), patch.object(nh, "polite_sleep", side_effect=advance_clock):
            _, state, status = nh.collect({"latest_id": 10})

            self.assertEqual(self.search_pages, [1, 2, 4, 6, 3, 4, 5, 6, 7, 8, 9, 8, 7, 6, 5, 4, 3])
            self.assertTrue(status["latest_gap"])
            self.assertEqual(status["latest_gap_floor"], 15)
            self.assertEqual(status["latest_cap"], 20)
            self.assertEqual(self.detail_ids, list(range(11, 21)))
            for _ in range(3):
                _, state, status = nh.collect(state)
                if state["latest_id"] == 28:
                    break

        self.assertEqual(self.detail_ids, list(range(11, 29)))
        self.assertEqual(state["latest_id"], 28)
        self.assertIsNone(status["latest_gap_floor"])

    def test_gap_does_not_advance_when_floor_is_beyond_extended_sweep(self):
        def search(session, page):
            return self.search_ids(range(26 if self.clock < 35 else 36, 8, -1), page)

        def advance_clock(seconds):
            self.clock += seconds

        original = {"latest_id": 10, "backfill_before_id": 9, "backfill_remaining": 1}
        with self.mock_search(search, num_pages=9), patch.object(
            nh, "NH_LATEST_PAGES", 6,
        ), patch.object(nh, "polite_sleep", side_effect=advance_clock):
            items, state, status = nh.collect(original)

        self.assertEqual(self.search_pages, [1, 2, 4, 6, *range(3, 11)])
        self.assertTrue(status["latest_gap"])
        self.assertTrue(status["partial"])
        self.assertEqual(status["latest_gap_floor"], 15)
        self.assertEqual(status["backfill_processed"], 0)
        self.assertEqual(self.detail_ids, [])
        self.assertEqual(items, [])
        self.assertEqual(state, {**original, "latest_resume_floor": 15,
                                 "latest_pending_ids": list(range(15, 29))})

    def test_num_pages_allows_empty_page_after_last_result_page(self):
        for ids, per_page, num_pages in (([14, 13, 12, 11], 2, 2), ([12, 11], 25, 1)):
            with self.subTest(ids=ids, per_page=per_page):
                self.detail_ids.clear()

                def search(session, page):
                    return self.search_ids(ids, page, per_page)

                with self.mock_search(search, num_pages=num_pages, per_page=per_page):
                    _, state, status = nh.collect({"latest_id": 10})

                self.assertEqual(status["status"], "ok")
                self.assertFalse(status["partial"])
                self.assertEqual(status["latest_boundary_page"], num_pages + 1)
                self.assertEqual(self.detail_ids, list(reversed(ids)))
                self.assertEqual(state["latest_id"], ids[0])

    def test_num_pages_validates_empty_first_probe(self):
        original = {"latest_id": 10}
        for num_pages, expected in ((0, "ok"), (1, "error")):
            with self.subTest(num_pages=num_pages), self.mock_search(
                lambda session, page: [], num_pages=num_pages,
            ):
                _, state, status = nh.collect(original)
                self.assertEqual(status["status"], expected)
                self.assertEqual(status["partial"], bool(num_pages))
                self.assertEqual(state["latest_id"], 10)
                self.assertEqual(self.detail_ids, [])

    def test_num_pages_rejects_empty_first_page_during_sweep(self):
        def get_json(session, url):
            page = int(url.rsplit("=", 1)[-1])
            batch = self.search_ids(range(15, 7, -1), page)
            if page == 1 and self.search_pages.count(1) == 1:
                return {"result": batch, "num_pages": 4}
            return {"result": [] if page == 1 else batch, "num_pages": 0}

        original = {"latest_id": 10, "backfill_before_id": 10, "backfill_page": 4, "backfill_remaining": 1}
        with patch.object(nh, "_get_json", side_effect=get_json):
            items, state, status = nh.collect(original)

        self.assertEqual(self.search_pages, [1, 2, 4, 3, 1])
        self.assertEqual(status["status"], "error")
        self.assertIn("page 1: empty search result on page 1 recheck", status["message"])
        self.assertEqual(status["backfill_processed"], 0)
        self.assertEqual(self.detail_ids, [])
        self.assertEqual(items, [])
        self.assertEqual(state, original)

    def test_empty_page_one_recheck_without_num_pages(self):
        def search(session, page):
            batch = self.search_ids(range(15, 7, -1), page)
            return [] if page == 1 and self.search_pages.count(1) > 1 else batch

        original = {"latest_id": 10, "backfill_before_id": 10, "backfill_remaining": 1}
        with self.mock_search(search):
            items, state, status = nh.collect(original)

        self.assertEqual(status["status"], "error")
        self.assertEqual(status["backfill_processed"], 0)
        self.assertEqual(self.detail_ids, [])
        self.assertEqual(items, [])
        self.assertEqual(state, original)

    def test_num_pages_rejects_empty_window_start_without_prior_probe(self):
        self.top_id = 260

        def search(session, page):
            batch = self.search(session, page)
            return [] if page == 4 and self.search_pages.count(4) == 2 else batch

        original = {"latest_id": 100}
        with self.mock_search(search, num_pages=11):
            items, state, status = nh.collect(original)

        self.assertEqual(self.search_pages, [1, 2, 4, 8, 6, 7, 4])
        self.assertEqual(status["latest_window_start"], 4)
        self.assertEqual(status["status"], "error")
        self.assertIn("page 4: empty search result within num_pages=11", status["message"])
        self.assertEqual(self.detail_ids, [])
        self.assertEqual(items, [])
        self.assertEqual(state, original)

    def test_num_pages_rejects_empty_probe_with_unprobed_predecessor(self):
        def search(session, page):
            batch = self.search_ids(range(20, 7, -1), page)
            return [] if page == 4 else batch

        original = {"latest_id": 10}
        with self.mock_search(search, num_pages=7):
            items, state, status = nh.collect(original)

        self.assertEqual(self.search_pages, [1, 2, 4])
        self.assertEqual(status["status"], "error")
        self.assertIn("page 4: empty search result within num_pages=7", status["message"])
        self.assertEqual(self.detail_ids, [])
        self.assertEqual(items, [])
        self.assertEqual(state, original)

    def test_empty_page_after_a_full_page_aborts_the_sweep(self):
        cases = (
            (2, 4, 1, [1, 2]),
            (3, 4, 1, [1, 2, 4, 3]),
            (3, 2, 2, [1, 2, 4, 3, 3]),
        )
        for empty_page, window_size, empty_on_call, expected_pages in cases:
            with self.subTest(empty_page=empty_page, window_size=window_size):
                self.search_pages.clear()

                def search_with_empty_page(session, page):
                    batch = self.search(session, page)
                    if page == empty_page and self.search_pages.count(page) >= empty_on_call:
                        return []
                    return batch

                original = {"latest_id": 110}
                with self.mock_search(search_with_empty_page), patch.object(
                    nh, "NH_LATEST_WINDOW_PAGES", window_size,
                ):
                    items, state, status = nh.collect(original)

                self.assertEqual(self.search_pages, expected_pages)
                self.assertEqual(status["status"], "error")
                self.assertIn(f"page {empty_page}: empty search result after a full page", status["message"])
                self.assertEqual(state, original)
                self.assertEqual(self.detail_ids, [])
                self.assertEqual(items, [])

    def test_empty_page_after_a_short_page_completes_the_sweep(self):
        self.top_id = 40

        def search_with_final_page(session, page):
            return [row for row in self.search(session, page) if row["id"] > 10]

        with self.mock_search(search_with_final_page):
            _, state, status = nh.collect({"latest_id": 10})

        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["latest_boundary_page"], 3)
        self.assertFalse(status["partial"])
        self.assertEqual(self.detail_ids, list(range(11, 41)))
        self.assertEqual(state["latest_id"], 40)

    def test_window_extends_when_insertions_move_the_boundary(self):
        def shifting_search(session, page):
            batch = self.search(session, page)
            if page == 4 and self.search_pages.count(4) == 2:
                self.top_id += 40
            return batch

        for limit in (400, 8):
            with self.subTest(limit=limit):
                self.top_id = 260
                self.search_pages.clear()
                self.detail_ids.clear()
                with self.mock_search(shifting_search), patch.multiple(
                    nh, NH_MAX_DETAILS_PER_RUN=200, NH_LATEST_PAGES=limit,
                ):
                    _, state, status = nh.collect({"latest_id": 100})

                self.assertEqual(status["latest_window_start"], 4)
                self.assertFalse(status["latest_gap"])
                self.assertEqual(self.search_pages, [1, 2, 4, 8, 6, 7, 4, 5, 6, 7, 8, 9, 8, 7, 6, 5, 4])
                self.assertEqual(status["latest_boundary_page"], 9)
                self.assertEqual(status["latest_cap"], 160)
                self.assertEqual(self.detail_ids, list(range(101, 161)))
                self.assertEqual(state["latest_id"], 160)

    def test_process_deadline_preserves_last_completed_id_and_resumes(self):
        def slow_detail(session, gid):
            raw = self.detail(session, gid)
            if gid == "198":
                self.clock = nh.NH_COLLECT_DEADLINE_SEC
            return raw

        with patch.object(nh, "_detail", side_effect=slow_detail):
            _, state, status = nh.collect({"latest_id": 196})

        self.assertEqual(state["latest_id"], 198)
        self.assertEqual(status["deadline_stage"], "latest_process")
        self.assertTrue(status["deadline_reached"])
        self.assertTrue(status["partial"])
        self.assertEqual(status["detail_calls"], 2)
        _, state, status = nh.collect(state)
        self.assertEqual(state["latest_id"], 200)
        self.assertIsNone(status["deadline_stage"])
        self.assertEqual(self.detail_ids, [197, 198, 199, 200])

    def test_last_latest_detail_can_finish_after_the_deadline(self):
        def slow_detail(session, gid):
            self.clock += nh.NH_COLLECT_DEADLINE_SEC + 1
            return self.detail(session, gid)

        for backfill in ({}, {"backfill_before_id": 175, "backfill_remaining": 1}):
            with self.subTest(backfill=backfill):
                self.search_pages.clear()
                with patch.object(nh, "_detail", side_effect=slow_detail):
                    _, state, status = nh.collect({"latest_id": 199, **backfill})

                self.assertEqual(state["latest_id"], 200)
                self.assertEqual(self.search_pages, [1])
                self.assertEqual(status["detail_calls"], 1)
                self.assertEqual(status["deadline_stage"], "backfill" if backfill else None)
                self.assertEqual(status["partial"], bool(backfill))

    def test_search_deadline_reports_phase_without_advancing_latest(self):
        self.top_id = 260
        for stage, search_count in [("latest_seek", 2), ("latest_window", 7)]:
            with self.subTest(stage=stage):
                self.clock = 0
                self.search_pages.clear()

                def slow_search(session, page):
                    batch = self.search(session, page)
                    if len(self.search_pages) == search_count:
                        self.clock = nh.NH_COLLECT_DEADLINE_SEC
                    return batch

                with self.mock_search(slow_search):
                    items, state, status = nh.collect({"latest_id": 100})

                self.assertEqual(status["status"], "ok")
                self.assertEqual(status["deadline_stage"], stage)
                self.assertEqual(status["search_calls"], search_count)
                self.assertEqual(status["detail_calls"], 0)
                self.assertEqual(state["latest_id"], 100)
                expected_floor = min(gid for page in self.search_pages for gid in range(
                    self.top_id - 25 * (page - 1), self.top_id - 25 * page, -1) if gid > 100)
                self.assertEqual(state["latest_resume_floor"], expected_floor)
                self.assertEqual(status["latest_resume_floor"], expected_floor)
                self.assertEqual(items, [])

    def test_resume_state_validation_and_cleanup(self):
        def search(session, page):
            return self.search_ids([10, 9], page)

        for bad in (None, -1, 0, 10, True, "11", 11.0, [], {}):
            with self.subTest(bad=bad), self.mock_search(search, num_pages=1):
                _, state, status = nh.collect({"latest_id": 10, "latest_resume_floor": bad,
                                               "latest_pending_ids": [True, "12", -2, 10]})
                for key in ("latest_resume_floor", "latest_pending_ids"):
                    self.assertNotIn(key, state)
                    self.assertIsNone(status[key])

        saved = {"latest_id": 10, "latest_resume_floor": 12, "latest_pending_ids": [11, 12]}
        with self.mock_search(search, num_pages=1):
            with patch.object(nh, "NH_MAX_DETAILS_PER_RUN", 1):
                _, state, status = nh.collect(saved)
            self.assertEqual(state["latest_id"], 11)
            self.assertEqual(state["latest_resume_floor"], 12)
            self.assertEqual(state["latest_pending_ids"], [12])
            validate_source_mapping({"nhentai": state})
            validate_source_mapping({"nhentai": status})
            _, state, status = nh.collect(state)

        self.assertEqual(state["latest_id"], 12)
        self.assertNotIn("latest_resume_floor", state)
        self.assertNotIn("latest_pending_ids", state)
        self.assertIsNone(status["latest_resume_floor"])
        self.assertIsNone(status["latest_pending_ids"])

    def test_gap_anchor_validation_and_persistence(self):
        good = {"next_id": 11, "pages_from_end": 0}
        invalid = (None, 11, {}, {"next_id": 10}, {"next_id": 12}, {"next_id": True},
                   {"next_id": "11"}, {"next_id": 11.0}, {"next_id": 11, "extra": 1},
                   *({**good, "pages_from_end": tail} for tail in (-1, 0.0, True, "0")))
        for anchor in (*invalid, good):
            with self.subTest(anchor=anchor), self.mock_search(
                lambda _, page: self.search_ids([10, 9], page), num_pages=1,
            ):
                _, state, status = nh.collect({"latest_id": 10, "latest_gap_anchor": anchor})
                if anchor is good:
                    self.assertEqual(state["latest_gap_anchor"], good)
                    self.assertEqual(status["latest_gap_anchor"], good)
                else:
                    self.assertNotIn("latest_gap_anchor", state)
                    self.assertIsNone(status["latest_gap_anchor"])
                validate_source_mapping({"nhentai": state})
                validate_source_mapping({"nhentai": status})

    def test_resume_state_is_unchanged_after_error(self):
        def search(session, page):
            if page == 2:
                raise nh.HTTPError(500)
            return self.search_ids([13, 12], page)

        original = {"latest_id": 10, "latest_resume_floor": 11, "latest_pending_ids": [11, 12]}
        with self.mock_search(search, num_pages=2):
            items, state, status = nh.collect(original)

        self.assertEqual(status["status"], "error")
        self.assertEqual(state, original)
        self.assertEqual(status["latest_resume_floor"], 11)
        self.assertEqual(status["latest_pending_ids"], [11, 12])
        self.assertEqual(items, [])

    def test_backfill_deadline_reports_phase_and_does_not_count_unsent_search(self):
        state = {"latest_id": 200, "backfill_before_id": 175,
                 "backfill_page": 2, "backfill_remaining": 1}

        def slow_sleep(seconds):
            self.clock = nh.NH_COLLECT_DEADLINE_SEC

        with patch.object(nh, "polite_sleep", side_effect=slow_sleep) as sleep:
            _, saved, status = nh.collect(state)

        sleep.assert_called_once_with(nh.NH_SEARCH_DELAY_SEC)
        self.assertEqual(saved, state)
        self.assertEqual(status["deadline_stage"], "backfill")
        self.assertEqual(status["search_calls"], 1)
        self.assertEqual(self.search_pages, [1])

    def test_steady_state_uses_one_search_and_persists_status(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            crawler, DOCS_DIR=root, DATA_FILE=root / "data.json",
            STATE_FILE=root / "crawl_state.json", STATUS_FILE=root / "source_status.json",
            FILTER_STATE_FILE=root / "filter_audit.json", HENTAI3_ID_MAP_FILE=root / "id-map.json",
        ))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(crawler.hentai3, "enrich_existing_for_filter", return_value={}))
        self.enterContext(patch.object(crawler, "monotonic", side_effect=lambda: self.clock))
        self.enterContext(patch.dict(crawler.SOURCES, {"nhentai": nh.collect}, clear=True))
        crawler.save_json(crawler.STATE_FILE, {"nhentai": {"latest_id": 199}})

        def nh_audit(*args):
            self.clock += 12
            return {"attempted": 0}

        def hitomi_audit(*args):
            self.clock += nh.NH_RUN_DEADLINE_SEC
            return {"attempted": 0}

        with patch.object(crawler, "audit_existing_nhentai", side_effect=nh_audit), patch.object(
            crawler, "audit_existing_hitomi", side_effect=hitomi_audit,
        ):
            self.assertEqual(crawler.main(), 0)

        self.assertEqual(self.search_pages, [1])
        self.assertEqual(self.detail_ids, [200])
        statuses = load_json(crawler.STATUS_FILE, {}, validate_source_mapping)
        status = statuses["nhentai"]
        expected = {"search_calls": 1, "detail_calls": 1, "deadline_stage": None,
                    "latest_boundary_page": 1, "latest_window_start": 1,
                    "latest_cap": None, "latest_gap_floor": None, "latest_resume_floor": None,
                    "latest_pending_ids": None, "latest_gap_anchor": None,
                    "collect_remaining_before_restart_sec": 0,
                    "collect_entry_remaining_sec": 600, "deadline_sec": 600,
                    "timing": {"nhentai_existing_audit_sec": 12, "hitomi_existing_audit_sec": 420}}
        self.assertEqual({key: status[key] for key in expected}, expected)
        filter_store = load_json(crawler.FILTER_STATE_FILE, {})
        self.assertNotIn("timing", filter_store["last_audit"])
        self.assertNotIn("timing", filter_store)
