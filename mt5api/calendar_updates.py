"""Read the per-terminal MT5 calendar change feed."""

from __future__ import annotations

import csv
import re
import time
from dataclasses import dataclass
from pathlib import Path

from mt5api.calendar_cache import (
    MAX_CLOCK_SKEW_SECONDS,
    MAX_EXPORT_BYTES,
    read_calendar_header,
    read_calendar_rows,
)
from mt5api.chartctl import paths, registry, tpl_builder
from mt5api.config import (
    CALENDAR_LIVE_ENABLED,
    CALENDAR_LIVE_POLL_SECONDS,
    CHARTCTL_ENABLED,
    SYMBOL_SUFFIX,
)
from mt5api.logger import log

WATCH_EXPERT = "MT5NewsCalendarWatcher"
WATCH_DIRECTORY = "calendar-live"
WATCH_TIMEFRAME = "H4"
MAX_CURSOR = (1 << 64) - 1
CURSOR_DIGITS = re.compile(r"[0-9]{1,20}")
HEARTBEAT_MAX_MISSED_POLLS = 3
# Keep a cursor at a batch boundary even if one poll contains more rows.
FILTERED_PAGE_TARGET = 1000


@dataclass(frozen=True)
class CalendarUpdateFilter:
    observed_from: int | None
    event_ids: frozenset[int] | None


class CalendarFeedUnavailable(RuntimeError):
    """The terminal has not started the feed."""


class CalendarCursorAhead(ValueError):
    """The requested cursor is newer than this terminal's feed."""


def _directory() -> Path:
    return Path(paths.PROTOCOL_DIR) / WATCH_DIRECTORY


def configure_watcher() -> None:
    symbol = f"EURUSD{SYMBOL_SUFFIX}"
    try:
        # A chart restored after a terminal restart also reads the new interval.
        directory = _directory()
        if CALENDAR_LIVE_ENABLED:
            paths.ensure_dirs()
            directory.mkdir(exist_ok=True)
            tpl_builder.write_tpl(
                deployment_id=registry.CALENDAR_WATCH_ID,
                expert_name=WATCH_EXPERT,
                expert_rel_path=f"Experts\\Advisors\\{WATCH_EXPERT}.ex5",
                inputs=[],
            )
            paths.atomic_write_text(
                str(directory / "interval.txt"), f"{CALENDAR_LIVE_POLL_SECONDS}\n",
            )
        else:
            (directory / "interval.txt").unlink(missing_ok=True)
        if not CHARTCTL_ENABLED:
            return
        registry.configure_calendar_watch(
            WATCH_EXPERT, symbol, WATCH_TIMEFRAME, CALENDAR_LIVE_ENABLED,
        )
    except OSError:
        log.exception("could not configure the calendar watcher")


def _unsigned_id(raw: str, message: str) -> int:
    if not CURSOR_DIGITS.fullmatch(raw) or int(raw) > MAX_CURSOR:
        raise ValueError(message)
    return int(raw)


def parse_cursor(raw: str) -> int:
    return _unsigned_id(raw, "after must be an unsigned 64-bit decimal cursor")


def parse_event_ids(raw: str) -> frozenset[int]:
    message = "event_ids must be comma-separated, positive 64-bit decimal event IDs"
    ids = frozenset(_unsigned_id(item.strip(), message) for item in raw.split(","))
    if 0 in ids:
        raise ValueError(message)
    return ids


def _watermark(directory: Path) -> tuple[int, int]:
    try:
        observed, latest = map(int, (directory / "heartbeat.txt").read_text(
            encoding="ascii",
        ).split(","))
    except (FileNotFoundError, PermissionError, ValueError) as exc:
        raise CalendarFeedUnavailable("MT5 calendar watcher is starting") from exc
    if not 0 < observed <= time.time() + MAX_CLOCK_SKEW_SECONDS or not 0 < latest <= MAX_CURSOR:
        raise CalendarFeedUnavailable("MT5 calendar watcher heartbeat is invalid")
    return observed, latest


def _batch_paths(directory: Path, after: int, latest: int) -> list[tuple[int, Path]]:
    available = []
    for path in directory.glob("changes_*.csv"):
        suffix = path.stem.removeprefix("changes_")
        if CURSOR_DIGITS.fullmatch(suffix):
            cursor = int(suffix)
            if after < cursor <= latest:
                available.append((cursor, path))
    if not available:
        raise CalendarFeedUnavailable("MT5 calendar change batch is missing")
    return sorted(available)


def _read_batch(
    path: Path, filters: CalendarUpdateFilter | None,
) -> tuple[int, int, list[dict]]:
    if path.stat().st_size > MAX_EXPORT_BYTES:
        raise CalendarFeedUnavailable("MT5 calendar change batch exceeds the export size limit")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        observed, offset = read_calendar_header(reader)
        if filters is None:
            return observed, offset, list(read_calendar_rows(reader, offset))
        if filters.observed_from is not None and observed < filters.observed_from:
            return observed, offset, []
        changes = [
            {**row, "observed_at": observed, "broker_utc_offset": offset}
            for row in read_calendar_rows(reader, offset)
            if filters.event_ids is None or row["event_id"] in filters.event_ids
        ]
    return observed, offset, changes


def _read_page(
    directory: Path, after: int, latest: int, filters: CalendarUpdateFilter | None,
) -> tuple[int, int, int, list[dict]]:
    changes = []
    for cursor, path in _batch_paths(directory, after, latest):
        observed, offset, rows = _read_batch(path, filters)
        changes.extend(rows)
        if filters is None or cursor == latest or len(changes) >= FILTERED_PAGE_TARGET:
            break
    return cursor, observed, offset, changes


def read_updates(after: int | None, filters: CalendarUpdateFilter | None = None) -> dict:
    if not CALENDAR_LIVE_ENABLED:
        raise CalendarFeedUnavailable("MT5 calendar live updates are not enabled")
    directory = _directory()
    if after is None and filters is not None:
        after = 0

    checked, latest = _watermark(directory)
    live = time.time() - checked <= CALENDAR_LIVE_POLL_SECONDS * HEARTBEAT_MAX_MISSED_POLLS
    if after is not None and after > latest:
        raise CalendarCursorAhead("cursor is ahead of this terminal's calendar feed")
    cursor, observed, offset, changes = latest, None, None, []
    if after is not None and after < latest:
        cursor, observed, offset, changes = _read_page(directory, after, latest, filters)
    return {
        "cursor": str(cursor), "last_checked_at": checked, "live": live,
        "has_more": cursor < latest, "observed_at": observed,
        "broker_utc_offset": offset, "changes": changes,
    }
