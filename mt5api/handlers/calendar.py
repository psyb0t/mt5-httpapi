"""Calendar filters and the per-terminal JSON route."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime

from flask import jsonify, request

from mt5api.calendar_cache import (
    CalendarFilter,
    CalendarUnavailable,
    MAX_TIMESTAMP,
    RETRY_SECONDS,
    cache,
)
from mt5api.config import ACCOUNT, BROKER, INSTANCE
from mt5api.logger import log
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


def get_calendar():
    try:
        start, end = _date_bound("from"), _date_bound("to")
        if start is not None and end is not None and start > end:
            raise ValueError("from must not be later than to")
        filters = CalendarFilter(
            start=start,
            end=end,
            currency=_code("currency", CURRENCY),
            country=_code("country", COUNTRY),
            importance=_integer("importance", 0, MAX_IMPORTANCE),
            limit=_integer("limit", 1, MAX_PAGE_SIZE, DEFAULT_PAGE_SIZE),
            offset=_integer("offset", 0, MAX_PAGE_OFFSET, 0),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "BAD_CALENDAR_QUERY"}), 400
    try:
        payload = cache.get(filters)
    except CalendarUnavailable as exc:
        return (
            jsonify({"error": str(exc), "code": "CALENDAR_UNAVAILABLE"}),
            503,
            {"Retry-After": str(RETRY_SECONDS)},
        )
    except (OSError, sqlite3.Error) as exc:
        log.error("calendar cache read failed: %s", exc)
        return jsonify(
            {"error": "calendar cache could not be read", "code": "CALENDAR_CACHE_ERROR"}
        ), 500

    return jsonify({"broker": BROKER, "account": ACCOUNT, "instance": INSTANCE, **payload})
