"""Calendar filters and the per-terminal JSON route."""

from __future__ import annotations

import re
import time
from datetime import datetime

from flask import jsonify, request

from runtime_durations import parse_duration_to_seconds

from mt5api.calendar_query import (
    CalendarCursorAhead,
    CalendarFilter,
    CalendarUnavailable,
    MAX_TIMESTAMP,
    RETRY_SECONDS,
    MAX_CURSOR,
    query_calendar,
)
from mt5api.config import ACCOUNT, BROKER, INSTANCE
from mt5api.time_query import parse_anchor

DEFAULT_PAGE_SIZE = 1000
MAX_PAGE_SIZE = 10_000
MAX_PAGE_OFFSET = 10_000_000
MAX_IMPORTANCE = 3
CURRENCY = re.compile(r"[A-Z]{3}")
COUNTRY = re.compile(r"[A-Z]{2}")


def _date_bound(name: str) -> int | None:
    raw = request.args.get(name)
    if raw is None:
        return None
    timestamp = parse_anchor(raw)
    if timestamp is None:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timezone required")
            timestamp = int(parsed.timestamp())
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError(
                f"{name} must be UTC datetime, YYYY_MM_DD[_HH_MM_SS], or Unix seconds"
            ) from exc
    if not 0 <= timestamp <= MAX_TIMESTAMP:
        raise ValueError(f"{name} is outside the supported calendar time range")
    return timestamp


def _integer(name: str, minimum: int, maximum: int, default: int | None = None) -> int | None:
    raw = request.args.get(name)
    if raw is None:
        return default
    value = int(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _code(name: str, pattern: re.Pattern) -> str | None:
    raw = request.args.get(name)
    if raw is None:
        return None
    code = raw.upper()
    if not pattern.fullmatch(code):
        raise ValueError(f"invalid {name} code")
    return code



def _event_ids() -> frozenset[int] | None:
    raw = request.args.get("event_ids")
    if raw is None:
        return None
    ids = frozenset(_calendar_id(item.strip(), "event_ids") for item in raw.split(","))
    if 0 in ids:
        raise ValueError("event_ids must contain positive event IDs")
    return ids


def _calendar_id(raw: str, field: str) -> int:
    if not re.fullmatch(r"[0-9]{1,20}", raw) or int(raw) > MAX_CURSOR:
        raise ValueError(f"{field} must contain unsigned 64-bit decimal IDs")
    return int(raw)


def _start_bound() -> int | None:
    start = _date_bound("from")
    since = request.args.get("since")
    if since is None:
        return start
    text = since.strip().lower()
    message = "since must be a positive duration with units, such as 30m or 1h30m"
    if not text or text[-1] not in "dhms":
        raise ValueError(message)
    try:
        seconds = parse_duration_to_seconds(text)
    except (ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if seconds <= 0:
        raise ValueError(message)
    return max(start or 0, int(time.time()) - seconds)


def _filters(*, paged: bool = True) -> CalendarFilter:
    start, end = _start_bound(), _date_bound("to")
    if start is not None and end is not None and start > end:
        raise ValueError("from must not be later than to")
    limit, offset = DEFAULT_PAGE_SIZE, 0
    if paged:
        limit = _integer("limit", 1, MAX_PAGE_SIZE, DEFAULT_PAGE_SIZE)
        offset = _integer("offset", 0, MAX_PAGE_OFFSET, 0)
    return CalendarFilter(
        start=start,
        end=end,
        currency=_code("currency", CURRENCY),
        country=_code("country", COUNTRY),
        importance=_integer("importance", 0, MAX_IMPORTANCE),
        limit=limit,
        offset=offset,
        event_ids=_event_ids(),
    )


def _response(payload: dict):
    return (
        jsonify({"broker": BROKER, "account": ACCOUNT, "instance": INSTANCE, **payload}),
        200,
        {"Cache-Control": "no-store"},
    )


def _unavailable(exc: CalendarUnavailable, code: str = "CALENDAR_UNAVAILABLE"):
    return (
        jsonify({"error": str(exc), "code": code}),
        503,
        {"Retry-After": str(RETRY_SECONDS)},
    )


def get_calendar():
    try:
        filters = _filters()
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "BAD_CALENDAR_QUERY"}), 400
    try:
        fetched, offset, _, events = query_calendar(filters)
    except CalendarUnavailable as exc:
        return _unavailable(exc)
    page = events[filters.offset:filters.offset + filters.limit]
    return _response({
        "fetched_at": fetched, "broker_utc_offset": offset, "events": page,
        "count": len(page), "total": len(events), "limit": filters.limit,
        "offset": filters.offset, "has_more": filters.offset + len(page) < len(events),
        "stale": False,
    })


def get_calendar_updates():
    try:
        raw = request.args.get("after")
        after = _calendar_id(raw, "after") if raw is not None else None
        filters = _filters(paged=False)
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "BAD_CALENDAR_QUERY"}), 400
    cursor_only = not after and all(
        value is None for value in (
            filters.start, filters.end, filters.event_ids, filters.currency,
            filters.country, filters.importance,
        )
    )
    try:
        fetched, offset, cursor, events = query_calendar(
            filters, capture_cursor=True, after=after, cursor_only=cursor_only,
        )
    except CalendarCursorAhead as exc:
        return jsonify({"error": str(exc), "code": "CALENDAR_CURSOR_AHEAD"}), 409
    except CalendarUnavailable as exc:
        return _unavailable(exc, "CALENDAR_FEED_UNAVAILABLE")
    changes = [{**row, "observed_at": fetched, "broker_utc_offset": offset} for row in events]
    return _response({
        "cursor": str(cursor), "last_checked_at": fetched, "live": True,
        "has_more": False, "observed_at": fetched if events else None,
        "broker_utc_offset": offset if events else None, "changes": changes,
    })
