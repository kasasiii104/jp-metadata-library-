import copy
import re
import time
from typing import Any

import requests

from config import (NH_LATEST_PAGES, NH_LATEST_WINDOW_PAGES, NH_MAX_DETAILS_PER_RUN, NH_INITIAL_BACKFILL_ITEMS,
                    NH_BACKFILL_SEEK_PAGES, NH_SEARCH_DELAY_SEC, NH_DETAIL_DELAY_SEC,
                    NH_DETAIL_MAX_FAILURES, NH_REQUEST_TIMEOUT, NH_RUN_DEADLINE_SEC, NH_COLLECT_DEADLINE_SEC)
from sources.common import HEADERS, is_valid_source_id, iso_from_unix, polite_sleep, unique_strings
from sources.net_policy import URLPolicyError, guarded_request
from sources.reader_policy import (
    READER_MAX_PAGES, READER_MEDIA_ID, is_reader_excluded, reader_tags_verified,
)

SEARCH_URL = "https://nhentai.net/api/v2/search?query=language%3Ajapanese&sort=date&page={page}"
DETAIL_URL = "https://nhentai.net/api/v2/galleries/{gid}"


class DeadlineReached(Exception):
    pass


class HTTPError(RuntimeError):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}")


def _get_json(session: requests.Session, url: str) -> dict:
    response = guarded_request(
        session, "GET", url, purpose="nhentai_api",
        headers={**HEADERS, "Accept": "application/json"},
        timeout=NH_REQUEST_TIMEOUT, follow_redirects=False,
    )
    if response.status_code != 200:
        response.close()
        raise HTTPError(response.status_code)
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("expected JSON object")
    return payload


def _valid_id(gid: str) -> bool:
    return is_valid_source_id(gid, source="nhentai") and gid.isdigit()


def _search_page(session: requests.Session, page: int) -> list[dict]:
    rows, _ = _search_page_with_num_pages(session, page)
    return rows


def _search_page_with_num_pages(session: requests.Session, page: int) -> tuple[list[dict], int | None]:
    payload = _get_json(session, SEARCH_URL.format(page=int(page)))
    rows = payload.get("result")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or
                                            not _valid_id(str(row.get("id", ""))) for row in rows):
        raise ValueError("invalid search result")
    num_pages = payload.get("num_pages")
    return rows, num_pages if type(num_pages) is int and num_pages >= 0 else None


def _detail(session: requests.Session, gid: str) -> dict:
    if not _valid_id(gid):
        raise ValueError("invalid gallery ID")
    return _get_json(session, DETAIL_URL.format(gid=gid))


def _thumb_url(path: str) -> str:
    if isinstance(path, str) and re.fullmatch(r"galleries/[0-9]+/thumb\.[A-Za-z0-9.]+", path):
        return "https://t.nhentai.net/" + path
    return ""


READER_EXT_CODES = {"webp": "w", "jpg": "j", "png": "p", "gif": "g"}


def reader_fields(raw: dict, gid: str, tags: list) -> dict[str, str]:
    media_id = raw.get("media_id")
    pages = raw.get("pages")
    num_pages = raw.get("num_pages")
    if (str(raw.get("id")) != gid or type(media_id) not in (int, str)
            or not READER_MEDIA_ID.fullmatch(str(media_id))
            or not isinstance(pages, list) or not 1 <= len(pages) <= READER_MAX_PAGES
            or type(num_pages) is not int or len(pages) != num_pages
            or not reader_tags_verified(tags) or not any(tag.strip() for tag in tags)
            or is_reader_excluded(tags)):
        return {}
    codes = []
    for number, page in enumerate(pages, start=1):
        path = page.get("path") if isinstance(page, dict) else None
        if not isinstance(path, str):
            return {}
        match = re.fullmatch(rf"galleries/{media_id}/{number}\.(webp|jpg|png|gif)", path)
        if not match:
            return {}
        codes.append(READER_EXT_CODES[match[1]])
    return {"reader_media_id": str(media_id), "reader_exts": "".join(codes)}


def _normalize(raw: dict[str, Any], fallback_thumb: str = "") -> dict[str, Any] | None:
    gid = str(raw.get("id") or "")
    if not _valid_id(gid):
        return None
    titles = raw.get("title") if isinstance(raw.get("title"), dict) else {}
    tags: dict[str, list[str]] = {}
    reader_tags = []
    for tag in raw.get("tags") or []:
        if isinstance(tag, dict):
            tag_type = tag.get("type", "")
            name = tag.get("name")
            tags.setdefault(tag_type, []).append(str(name or ""))
            if tag_type == "tag":
                reader_tags.append(name)
    thumbnail = raw.get("thumbnail") or {}
    path = thumbnail.get("path") if isinstance(thumbnail, dict) else ""
    return {
        "uid": f"nhentai:{gid}", "source": "nhentai", "source_id": gid,
        "source_url": f"https://nhentai.net/g/{gid}/",
        "title": str(titles.get("japanese") or titles.get("pretty") or titles.get("english") or "").strip(),
        "title_jp": str(titles.get("japanese") or "").strip(),
        "language": "japanese" if any(name.strip().lower() == "japanese" for name in tags.get("language", [])) else "",
        "category": (tags.get("category") or [""])[0],
        "artists": unique_strings(tags.get("artist", [])),
        "groups": unique_strings(tags.get("group", [])),
        "parodies": unique_strings(tags.get("parody", [])),
        "characters": unique_strings(tags.get("character", [])),
        "tags": unique_strings(tags.get("tag", [])),
        **reader_fields(raw, gid, reader_tags),
        "pages": int(raw.get("num_pages") or 0), "rating": None,
        "popularity": raw.get("num_favorites") if type(raw.get("num_favorites")) is int else None,
        "posted_at": iso_from_unix(raw.get("upload_date")) if raw.get("upload_date") else "",
        "thumbnail": _thumb_url(path or fallback_thumb),
    }


class DetailRun:
    def __init__(self, *, seconds: float | None = None):
        self.audited_ids: set[str] = set()
        self.deadline = None
        self.restart(NH_RUN_DEADLINE_SEC if seconds is None else seconds)

    def restart(self, seconds: float | None = None):
        now = time.monotonic()
        self.remaining_before_restart = (None if self.deadline is None
                                         else max(0.0, self.deadline - now))
        self.deadline_sec = NH_COLLECT_DEADLINE_SEC if seconds is None else seconds
        self.deadline = now + self.deadline_sec

    def remaining_seconds(self):
        return max(0.0, self.deadline - time.monotonic())

    def expired(self):
        return time.monotonic() >= self.deadline


def audit_existing_tags(gallery_ids: list[str], *, run: DetailRun | None = None) -> tuple[dict[str, list[str]], dict]:
    """Fetch content tags for saved galleries through the normal detail API."""
    tags_by_id, _, status = audit_existing_details(gallery_ids, set(gallery_ids), {}, run=run)
    return tags_by_id, status


def audit_existing_details(gallery_ids: list[str], tag_ids: set[str],
                           saved_reader_tags: dict[str, list[str]],
                           *, run: DetailRun | None = None
                           ) -> tuple[dict[str, list[str]], dict[str, dict[str, str]], dict]:
    """An empty reader result marks a gallery with no usable reader fields."""
    tags_by_id = {}
    reader_by_id = {}
    status = {"attempted": 0, "tagged": 0, "confirmed_empty": 0, "excluded": 0,
              "stopped": False, "errors": []}
    if not gallery_ids:
        return tags_by_id, reader_by_id, status

    run = run if run is not None else DetailRun()
    consecutive_failures = 0
    with requests.Session() as session:
        for gid in gallery_ids:
            if len(run.audited_ids) >= NH_MAX_DETAILS_PER_RUN:
                break
            if gid in run.audited_ids:
                continue
            if status["attempted"]:
                polite_sleep(NH_DETAIL_DELAY_SEC)
            if run.expired():
                break
            run.audited_ids.add(gid)
            status["attempted"] += 1
            status["last_attempted_id"] = gid
            try:
                raw = _detail(session, gid)
                if str(raw.get("id")) != gid:
                    raise ValueError("detail ID mismatch")
                if not isinstance(raw.get("tags"), list) or any(
                    not isinstance(tag, dict) or not isinstance(tag.get("type"), str)
                    or not isinstance(tag.get("name"), str) or not tag["name"].strip()
                    for tag in raw["tags"]
                ):
                    raise ValueError("invalid detail tags")
                tags = unique_strings(tag["name"] for tag in raw["tags"] if tag["type"] == "tag")
            except (URLPolicyError, HTTPError, requests.RequestException, ValueError) as exc:
                if gid in saved_reader_tags and (
                    isinstance(exc, HTTPError) and exc.status_code == 404
                    or isinstance(exc, ValueError) and not isinstance(exc, requests.RequestException)
                ):
                    reader_by_id[gid] = {}
                status["errors"].append(f"{gid}: {str(exc)[:200]}")
                consecutive_failures += 1
                if (isinstance(exc, URLPolicyError)
                        or getattr(exc, "status_code", None) in (401, 403, 429)):
                    status["stopped"] = True
                    break
                if consecutive_failures >= NH_DETAIL_MAX_FAILURES:
                    break
                continue
            consecutive_failures = 0
            if gid in tag_ids:
                tags_by_id[gid] = tags
                status["tagged" if tags else "confirmed_empty"] += 1
            if gid in saved_reader_tags:
                reader_by_id[gid] = reader_fields(raw, gid, saved_reader_tags[gid] + tags) if tags else {}
    return tags_by_id, reader_by_id, status


def collect(state: dict | None = None, *, run: DetailRun | None = None) -> tuple[list[dict], dict, dict]:
    shared_run = run is not None
    run = run if run is not None else DetailRun(seconds=NH_COLLECT_DEADLINE_SEC)
    entry_remaining = run.remaining_seconds()
    original = copy.deepcopy(state or {})
    new = copy.deepcopy(original)
    for key in ("latest_id", "backfill_before_id", "backfill_page", "backfill_remaining"):
        try:
            value = int(new.get(key))
        except (ValueError, TypeError, OverflowError):
            value = -1
        new.pop(key, None)
        if value >= 0:
            new[key] = value
    if "latest_id" in new and "backfill_before_id" not in new:
        new.update(backfill_complete=True, backfill_remaining=0)
    failures = {}
    raw_failures = new.get("detail_failures")
    if isinstance(raw_failures, dict):
        for gid, value in raw_failures.items():
            try:
                failures[str(gid)] = int(value)
            except (ValueError, TypeError, OverflowError):
                pass
    if "detail_failures" in new:
        new["detail_failures"] = dict(failures)
    items, errors = [], []
    # Audit candidates already have a saved row. Count every attempt against
    # the run budget and leave failed audits for the next run.
    seen, discovered = set(run.audited_ids), set()
    calls = {"search": 0, "detail": 0}
    halted = False
    policy_denied = False
    budget_limited = False
    confirmation_used = False
    budget = NH_MAX_DETAILS_PER_RUN - len(run.audited_ids)
    latest_before = int(new.get("latest_id") or 0)
    resume_floor = new.pop("latest_resume_floor", None)
    if type(resume_floor) is not int or resume_floor <= latest_before:
        resume_floor = None
    stored_floor = resume_floor
    anchor = new.pop("latest_gap_anchor", None)
    tail_bounds = anchor.get("tail_bounds") if isinstance(anchor, dict) else None
    if (not latest_before or not isinstance(anchor, dict)
            or set(anchor) - {"next_id", "pages_from_end", "tail_bounds"}
            or ("tail_bounds" in anchor and
                ("pages_from_end" in anchor or not isinstance(tail_bounds, list) or len(tail_bounds) != 2
                 or any(type(n) is not int for n in tail_bounds) or not 0 <= tail_bounds[0] <= tail_bounds[1]))
            or type(anchor.get("next_id")) is not int or anchor["next_id"] != latest_before + 1
            or ("pages_from_end" in anchor and
                (type(anchor["pages_from_end"]) is not int or anchor["pages_from_end"] < 0))):
        anchor = None
        tail_bounds = None
    stored_anchor = anchor
    remaining_tail_bounds = None
    locations = {}
    raw_pending = new.pop("latest_pending_ids", None)
    pending_ids = set()
    if latest_before and isinstance(raw_pending, list):
        pending_ids = {gid for gid in raw_pending if type(gid) is int and gid > latest_before}
    # Older checkpoints stored the obligation and deferred IDs without a
    # page hint. Re-establish their boundary before taking another gap.
    if anchor is None and resume_floor is not None and pending_ids:
        anchor = {"next_id": latest_before + 1}
    observed_latest = {}
    back_before = new.get("backfill_before_id")
    latest_boundary_page = latest_window_start = None
    latest_cap = latest_gap_floor = None
    latest_done = False
    stage = "latest_seek"
    deadline_stage = None
    counts = dict(latest_new=0, backfill_processed=0, skipped_non_japanese=0,
                  detail_errors=0, detail_successes=0, skipped_failed=0, rate_limited=False,
                  latest_gap=False, deadline_reached=False)

    def check_deadline():
        nonlocal deadline_stage
        if run.expired():
            counts["deadline_reached"] = True
            deadline_stage = stage
            raise DeadlineReached()

    def request(kind, fn, *args):
        # Retain the standalone first-page probe. Shared runs always honor
        # the deadline supplied by the caller.
        check_time = shared_run or kind != "search" or calls["search"] > 0
        delayed = calls[kind] > 0 or (kind == "detail" and bool(run.audited_ids))
        if check_time:
            check_deadline()
        if delayed:
            polite_sleep(NH_SEARCH_DELAY_SEC if kind == "search" else NH_DETAIL_DELAY_SEC)
            if check_time:
                check_deadline()
        calls[kind] += 1
        return fn(session, *args)

    def error(context, exc):
        nonlocal halted, policy_denied
        errors.append(f"{context}: {str(exc)[:200]}")
        if isinstance(exc, URLPolicyError):
            policy_denied = halted = True
        if getattr(exc, "status_code", None) == 429:
            counts["rate_limited"] = True
            halted = True

    def process(row, next_row=None, confirmation=False):
        nonlocal budget, budget_limited, confirmation_used
        gid = str(row["id"])
        discovered.add(gid)
        if gid in seen:
            return True
        if not confirmation and failures.get(gid, 0) >= NH_DETAIL_MAX_FAILURES:
            failures.pop(gid, None)
            counts["skipped_failed"] += 1
            seen.add(gid)
            return True
        if budget <= 0 or halted:
            budget_limited = budget <= 0
            return False
        seen.add(gid)
        budget -= 1
        try:
            raw = request("detail", _detail, gid)
            if str(raw.get("id")) != gid:
                raise ValueError("detail ID mismatch")
            item = _normalize(raw, row.get("thumbnail", ""))
            if item is None:
                raise ValueError("invalid detail")
            counts["detail_successes"] += 1
            if item["language"] == "japanese":
                items.append(item)
            else:
                counts["skipped_non_japanese"] += 1
            failures.pop(gid, None)
            return True
        except URLPolicyError as exc:
            counts["detail_errors"] += 1
            error(gid, exc)
            return False
        except DeadlineReached:
            return False
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                failures.pop(gid, None)
                return True
            if not confirmation and getattr(exc, "status_code", None) != 429:
                failures[gid] = failures.get(gid, 0) + 1
            counts["detail_errors"] += 1
            error(gid, exc)
            if next_row is None:
                next_row = next((candidate for candidate in first
                                 if str(candidate["id"]) != gid and str(candidate["id"]) not in seen
                                 and (latest_cap is None or int(candidate["id"]) <= latest_cap)), None)
            if (not confirmation and not confirmation_used and not halted and
                    not counts["detail_successes"] and next_row is not None and budget > 0):
                confirmation_used = True
                process(next_row, confirmation=True)
            return False

    def finish(page_one_ok=True):
        progressed = (new.get("latest_id", 0) != latest_before or
                      new.get("backfill_before_id") != back_before)
        ok = (page_one_ok and not policy_denied
              and (not errors or counts["detail_successes"] > 0 or progressed))
        if policy_denied:
            items.clear()
        if counts["detail_successes"]:
            new["detail_failures"] = dict(list(failures.items())[-50:])
        latest_after = new.get("latest_id", 0)
        if ok and latest_before:
            resume_floor_after = resume_floor
            if latest_after == latest_before and observed_latest:
                observed_floor = min(observed_latest)
                resume_floor_after = min(resume_floor, observed_floor) if resume_floor else observed_floor
            elif (latest_after > latest_before and (resume_floor is None or latest_after >= resume_floor)
                  and (remaining_tail_bounds is not None or
                       (latest_window_start is not None and latest_window_start > 1))):
                # The next window must meet the saved cursor even if arrivals
                # push its boundary beyond the configured seek limit.
                resume_floor_after = latest_after + 1
            if resume_floor_after is not None and latest_after < resume_floor_after:
                new["latest_resume_floor"] = resume_floor_after
            pending = sorted(gid for gid in pending_ids.union(observed_latest) if gid > latest_after)
            if pending:
                new["latest_pending_ids"] = pending
            if (anchor is not None or (counts["latest_gap"] and latest_after > latest_before)
                    or ("latest_resume_floor" in new and pending
                        and (latest_after in locations or latest_boundary_page is not None))):
                # Keep the obligation across full catch-up. A page's distance
                # from the tail survives arbitrarily many head insertions
                # (up to rounding). The ID binds this hint to its cursor.
                saved_anchor = {"next_id": latest_after + 1}
                if latest_after in locations:
                    saved_anchor["pages_from_end"] = locations[latest_after]
                elif remaining_tail_bounds is not None:
                    # Only a contiguous prefix can advance during migration.
                    # Moving past k integer IDs moves the sorted boundary by
                    # at most k rows towards the head.
                    extra_pages = (latest_after - latest_before + len(first) - 1) // len(first)
                    near, far = remaining_tail_bounds
                    saved_anchor["tail_bounds"] = [near, far + extra_pages]
                elif latest_after > latest_before and num_pages:
                    # A deferred row may already be deleted (detail 404).
                    # Anchor on its nearest observed newer neighbour, or P1
                    # when the cursor is above everything in the response.
                    neighbour = min((gid for gid in locations if gid > latest_after), default=None)
                    saved_anchor["pages_from_end"] = locations.get(neighbour, num_pages - 1)
                elif latest_after == latest_before and latest_boundary_page and num_pages:
                    saved_anchor["pages_from_end"] = max(0, num_pages - latest_boundary_page)
                elif latest_after == latest_before and anchor is not None:
                    saved_anchor = anchor
                new["latest_gap_anchor"] = saved_anchor
        result_state = new if ok else original
        status = {"status": "ok" if ok else "error", "discovered": len(discovered),
                  "accepted_raw": len(items), "message": " | ".join(errors[:3]),
                  **counts,
                  "partial": bool(errors) or budget_limited or counts["deadline_reached"] or not latest_done,
                  "search_calls": calls["search"], "detail_calls": calls["detail"],
                  "deadline_stage": deadline_stage, "deadline_sec": run.deadline_sec,
                  "latest_boundary_page": latest_boundary_page, "latest_window_start": latest_window_start,
                  "latest_cap": latest_cap, "latest_gap_floor": latest_gap_floor,
                  "latest_resume_floor": new.get("latest_resume_floor") if ok else stored_floor,
                  "latest_gap_anchor": new.get("latest_gap_anchor") if ok else stored_anchor,
                  "latest_pending_ids": new.get("latest_pending_ids") if ok else sorted(pending_ids) or None,
                  "collect_remaining_before_restart_sec": run.remaining_before_restart,
                  "collect_entry_remaining_sec": entry_remaining,
                  "latest_id_before": latest_before,
                  "latest_id_after": result_state.get("latest_id", 0),
                  "backfill_before_id_before": back_before,
                  "backfill_before_id_after": result_state.get("backfill_before_id"),
                  "backfill_remaining": result_state.get("backfill_remaining", 0)}
        return items, result_state, status

    with requests.Session() as session:
        try:
            first, num_pages = request("search", _search_page_with_num_pages, 1)
            if not first and num_pages:
                raise ValueError(f"empty search result within num_pages={num_pages}")
        except DeadlineReached:
            return finish()
        except Exception as exc:
            error("page 1", exc)
            return finish(False)
        initial = not latest_before
        rows = first
        if initial:
            latest_window_start = 1
        else:
            limit = max(1, NH_LATEST_PAGES) * (2 if resume_floor is not None else 1)
            page = 1
            probes = {1: first}
            pages = dict(probes)

            def remember(batch, number, total):
                for row in batch:
                    gid = int(row["id"])
                    if total is not None and gid >= latest_before:
                        locations[gid] = max(0, total - number)
                    if gid > latest_before:
                        observed_latest.setdefault(gid, row)

            remember(first, 1, num_pages)

            def reaches_boundary(batch):
                return not batch or any(int(row["id"]) <= latest_before for row in batch)

            def load_latest_page(number, *, guard=False):
                nonlocal page
                page = number
                batch, current_total = request("search", _search_page_with_num_pages, page)
                if not batch:
                    if page == 1 and first:
                        raise ValueError("empty search result on page 1 recheck")
                    total = current_total if current_total is not None else num_pages
                    if total is not None and page <= total:
                        raise ValueError(f"empty search result within num_pages={total}")
                    previous = pages.get(page - 1)
                    if total is None and previous and len(previous) == len(first):
                        # A legacy listing can end on a full page. After
                        # seeing the cursor's successor, an optional guard
                        # read may be the first empty page beyond that end.
                        if not (guard and latest_before + 1 in observed_latest):
                            raise ValueError("empty search result after a full page")
                pages[page] = batch
                remember(batch, page, current_total)
                check_deadline()
                return batch

            def probe(number):
                batch = load_latest_page(number)
                probes[number] = batch
                return reaches_boundary(batch)

            def resume_boundary():
                nonlocal remaining_tail_bounds
                max_probes = 18
                # P2 retains the fast shallow path. M4 supplies the far end.
                if probe(2):
                    return 2
                low, high = 2, max(3, num_pages + 1)
                # At most L+1 distinct nonnegative IDs can be <= L.
                # Allow for rounding, M1 displacement and an event at the seam.
                suffix_start = num_pages - (latest_before + 1) // len(first) - 3
                tail = anchor.get("pages_from_end")
                if tail is not None:
                    # Start on the newer side so a previous gap's skipped rows
                    # don't become observations. A head insertion changes the
                    # rounded tail distance by at most one page. M1 and one
                    # in-run event leave the cursor in this local neighbourhood.
                    predicted = num_pages - tail
                    for number in range(max(3, predicted - 3), min(high, predicted + 5) + 1):
                        if probe(number):
                            high = number
                            # The first guess can itself be the boundary.
                            for newer in range(high - 1, max(low, high - 6), -1):
                                if not probe(newer):
                                    low = newer
                                    break
                                high = newer
                            break
                        low = number
                elif tail_bounds is None and suffix_start < limit:
                    # Try the old shallow seek before probing a distant tail.
                    while low < min(limit, high) and calls["search"] < max_probes:
                        number = min(2 * low, limit, high)
                        if probe(number):
                            high = number
                            break
                        low = number

                low = max(low, suffix_start)
                if tail_bounds is not None:
                    newer = max(low, num_pages - tail_bounds[1] - 4)
                    older = min(high, num_pages - tail_bounds[0] + 4)
                    # Verify migrated endpoints before trusting a saved interval.
                    if newer < older:
                        if newer > low and not probe(newer):
                            low = newer
                        if older < high and probe(older):
                            high = older

                while high - low > 1:
                    # A deep steady window commits at most (W-2)*pp details
                    # (50 at the defaults). Its unused detail time buys more
                    # bisections. Even an unfinished seek can do 90 details
                    # after 35 searches in 505.8 seconds.
                    if resume_floor is not None and low > 2 * max(2, NH_LATEST_WINDOW_PAGES):
                        max_probes = 35
                    # Leave room for both window passes and 90 details under
                    # the default clock. A legacy interval of arbitrary width
                    # may need another run. Store both ends relative to the
                    # tail so another head arrival doesn't restart the search.
                    if calls["search"] >= max_probes:
                        remaining_tail_bounds = [max(0, num_pages - high), max(0, num_pages - low)]
                        return None
                    middle = (low + high) // 2
                    if probe(middle):
                        high = middle
                    else:
                        low = middle
                return high

            try:
                check_deadline()
                if reaches_boundary(first):
                    latest_boundary_page = 1
                elif anchor is not None and num_pages is not None:
                    latest_boundary_page = resume_boundary()
                    if latest_boundary_page is None:
                        # These outstanding IDs are already search observations.
                        # Deliver them while localizing an old checkpoint, but
                        # never commit across even one unverified integer ID.
                        stage = "latest_process"
                        for gid in sorted(pending_ids.union(observed_latest)):
                            if not process(observed_latest.get(gid, {"id": gid})):
                                break
                            if gid == new["latest_id"] + 1:
                                new["latest_id"] = gid
                                counts["latest_new"] += 1
                        return finish()
                    limit = num_pages + 1
                else:
                    low, high = 1, min(2, limit)
                    if anchor is not None:
                        limit = max(2, limit)
                        high = 2
                    while low < high and not probe(high):
                        low, high = high, min(high * 2, limit)
                    if anchor is not None and low == high:
                        # Legacy checkpoints have no page hint. Search
                        # beyond the old limit until the cursor is bracketed.
                        high = 2 * low
                        while not probe(high):
                            low, high = high, high * 2
                        limit = high
                    if low < high:
                        while high - low > 1:
                            middle = (low + high) // 2
                            if probe(middle):
                                high = middle
                            else:
                                low = middle
                        latest_boundary_page = high

                counts["latest_gap"] = latest_boundary_page is None
                window_end = latest_boundary_page or limit
                window_size = max(2, NH_LATEST_WINDOW_PAGES)
                if counts["latest_gap"]:
                    # Keep the original gap floor even if arrivals shift the limit page.
                    latest_gap_floor = min(observed_latest)
                    if resume_floor is not None and latest_gap_floor > resume_floor:
                        resume_floor = None
                latest_window_start = max(1, window_end - window_size + 1)
                window_pages = list(range(latest_window_start, window_end + 1))
                # Reuse probes if their request order already provides the forward pass.
                reuse_probes = list(probes) == window_pages
                stage = "latest_window"
                for number in range(latest_window_start, limit + window_size + 1):
                    batch = probes[number] if reuse_probes and number in probes else load_latest_page(number)
                    if number < window_end:
                        continue
                    if latest_gap_floor is None:
                        if reaches_boundary(batch):
                            latest_boundary_page = number
                            break
                    elif not batch or any(int(row["id"]) <= latest_gap_floor for row in batch):
                        break
                else:
                    return finish()

                if latest_gap_floor is not None and batch:
                    # Rank displacement under M1 can put a higher ID up to
                    # 2*pp-3 rows behind the floor row. Allow another page
                    # for one head insertion while reading that interval.
                    page_size = len(first)
                    guard_pages = max(0, (3 * page_size - 4) // page_size) + 1
                    guard_end = min(number + guard_pages, limit + max(window_size, guard_pages))
                    while number < guard_end and not reaches_boundary(batch):
                        number += 1
                        batch = load_latest_page(number, guard=True)

                # The newer pages cannot contain IDs below the minimum of a
                # full start page under M1 (rank displacement < one page).
                # Leave that minimum for the next run so this page cannot
                # become its boundary while the adjacent older page has work.
                start = latest_window_start
                # A two-page window otherwise can advance by fewer rows than
                # arrive in every run and exceed the static catch-up bound.
                min_progress = 2 * len(first) if window_size == 2 and len(first) > 1 else 1
                # On successive windows a variable number of confirmed rows
                # per page can compound a one-row shift over many runs. Take
                # a fixed number of oldest rows while a newer window remains.
                steady_window = not counts["latest_gap"] and resume_floor is not None and len(first) > 1
                if steady_window:
                    min_progress = max(2, window_size - 2) * len(first)
                while start > 1:
                    batch = pages[start]
                    if batch and len(batch) >= len(first):
                        cap = min(int(row["id"]) for row in batch) - 1
                        if sum(gid <= cap for gid in observed_latest) >= min_progress:
                            latest_cap = cap
                            break
                    start -= 1
                    load_latest_page(start)
                latest_window_start = start

                # Deletion can move an unread row into a newer, already read
                # page on the way out. The reverse pass covers those seams,
                # including any extension and the final start page.
                # A singleton followed by its end page has no seam to recheck.
                if not (num_pages == 1 and len(first) == 1 and number == 2 and not pages[2]):
                    for reverse_page in range(number - 1, start - 1, -1):
                        load_latest_page(reverse_page)
                if steady_window and latest_cap is not None:
                    eligible = sorted(gid for gid in pending_ids.union(observed_latest) if gid <= latest_cap)
                    if len(eligible) > min_progress:
                        latest_cap = eligible[min_progress - 1]
                rows = list(observed_latest.values())
                rows.extend({"id": gid} for gid in pending_ids - observed_latest.keys())
            except DeadlineReached:
                return finish()
            except Exception as exc:
                error(f"page {page}", exc)
                return finish(False)

        latest = {}
        for row in rows:
            gid = int(row["id"])
            if gid > latest_before and (latest_cap is None or gid <= latest_cap):
                latest.setdefault(gid, row)
        latest_done = latest_window_start == 1 and not counts["latest_gap"]
        ordered_latest = (list(reversed(latest.values())) if initial
                          else [latest[gid] for gid in sorted(latest)])
        stage = "latest_process"
        for index, row in enumerate(ordered_latest):
            next_row = ordered_latest[index + 1] if index + 1 < len(ordered_latest) else None
            if not process(row, next_row):
                latest_done = False
                break
            new["latest_id"] = max(new.get("latest_id", 0), int(row["id"]))
            counts["latest_new"] += 1
            if not initial and next_row is not None:
                try:
                    check_deadline()
                except DeadlineReached:
                    latest_done = False
                    break
        if initial and first and counts["latest_new"]:
            new.update(backfill_before_id=int(first[-1]["id"]), backfill_page=2,
                       backfill_remaining=NH_INITIAL_BACKFILL_ITEMS,
                       backfill_complete=NH_INITIAL_BACKFILL_ITEMS <= 0)
        remaining = int(new.get("backfill_remaining") or 0)
        if remaining <= 0 and "backfill_remaining" in new:
            new["backfill_complete"] = True
        if (latest_done and remaining > 0 and budget > 0 and not halted
                and "backfill_before_id" in new):
            stage = "backfill"
            boundary = int(new["backfill_before_id"])
            page = max(1, int(new.get("backfill_page") or 2))
            newer_pages = {1} if initial else set()
            for _ in range(NH_BACKFILL_SEEK_PAGES):
                try:
                    rows = request("search", _search_page, page)
                except DeadlineReached:
                    break
                except Exception as exc:
                    error(f"backfill page {page}", exc)
                    break
                new["backfill_page"] = page
                if not rows:
                    if page > 1 and page - 1 not in newer_pages:
                        page -= 1
                        new["backfill_page"] = page
                        continue
                    new.update(backfill_complete=True, backfill_remaining=0)
                    break
                older = [row for row in rows if int(row["id"]) < boundary]
                if not older:
                    newer_pages.add(page)
                    page += 1
                    new["backfill_page"] = page
                    continue
                if len(older) == len(rows) and page > 1 and page - 1 not in newer_pages:
                    page -= 1
                    new["backfill_page"] = page
                    continue
                newer_pages.discard(page)
                processed_page = True
                for index, row in enumerate(older):
                    next_row = older[index + 1] if index + 1 < len(older) else None
                    if remaining <= 0 or not process(row, next_row):
                        processed_page = False
                        break
                    new["backfill_before_id"] = int(row["id"])
                    counts["backfill_processed"] += 1
                    remaining -= 1
                    new["backfill_remaining"] = remaining
                if remaining <= 0:
                    new["backfill_complete"] = True
                if not processed_page or remaining <= 0 or budget <= 0 or halted:
                    break
                boundary = int(new["backfill_before_id"])
                page += 1
                new["backfill_page"] = page
    return finish()
