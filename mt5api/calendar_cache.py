"""Read the terminal's economic calendar through a disposable chart and SQLite."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from mt5api.chartctl import command, paths, tpl_builder
from mt5api.config import (
    ACCOUNT,
    BASE_DIR,
    BROKER,
    CALENDAR_CACHE_ROOT,
    CALENDAR_COLD_WAIT_SECONDS,
    INSTANCE,
    TERMINAL_DIR,
)
from mt5api.logger import log

CACHE_TTL_SECONDS = 600
RETRY_SECONDS = 30
EXPORT_TIMEOUT_SECONDS = 150
COMMAND_TIMEOUT_SECONDS = 10
EXPORT_POLL_SECONDS = 0.1
SQLITE_TIMEOUT_SECONDS = 5
EXPORT_FORMAT = "mt5-calendar-v1"
EXPORT_EXPERT = "MT5NewsCalendarExporter"
EXPORT_DIRECTORY = "calendar"
MAX_OFFSET_SECONDS = 14 * 3600
MINUTE_SECONDS = 60
MAX_CLOCK_SKEW_SECONDS = 30
MAX_TIMESTAMP = 253402300799
MAX_EXPORT_BYTES = 100 * 1024 * 1024
COLUMNS = (
    "value_id",
    "event_id",
    "broker_time",
    "period_broker_time",
    "revision",
    "actual",
    "forecast",
    "previous",
    "revised_previous",
    "country",
    "currency",
    "event_code",
    "name",
    "importance",
    "time_mode",
    "unit",
    "multiplier",
    "source_url",
)
INTEGER_FIELDS = {
    "value_id",
    "event_id",
    "broker_time",
    "period_broker_time",
    "revision",
    "importance",
    "time_mode",
    "unit",
    "multiplier",
}
NUMBER_FIELDS = {"actual", "forecast", "previous", "revised_previous"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    fetched_at INTEGER NOT NULL,
    broker_utc_offset INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    value_id TEXT PRIMARY KEY,
    time INTEGER NOT NULL,
    currency TEXT,
    country TEXT,
    importance INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_time_idx ON events(time, value_id);
CREATE INDEX IF NOT EXISTS events_currency_idx ON events(currency, time, value_id);
CREATE INDEX IF NOT EXISTS events_country_idx ON events(country, time, value_id);
"""


class CalendarUnavailable(RuntimeError):
    """No complete calendar snapshot can be served."""


class InvalidExport(ValueError):
    """The bridge did not produce a valid, complete export."""


@dataclass(frozen=True)
class CalendarFilter:
    start: int | None
    end: int | None
    currency: str | None
    country: str | None
    importance: int | None
    limit: int
    offset: int


def read_calendar_header(reader) -> tuple[int, int]:
    header = next(reader, ())
    if len(header) != 3 or header[0] != EXPORT_FORMAT:
        raise InvalidExport("missing calendar snapshot clock")
    fetched, offset = int(header[1]), int(header[2])
    if not 0 < fetched <= time.time() + MAX_CLOCK_SKEW_SECONDS:
        raise InvalidExport("invalid calendar snapshot time")
    if abs(offset) > MAX_OFFSET_SECONDS or offset % MINUTE_SECONDS:
        raise InvalidExport("invalid calendar snapshot offset")
    if tuple(next(reader, ())) != COLUMNS:
        raise InvalidExport("unexpected calendar columns")
    return fetched, offset


def read_calendar_rows(reader, offset: int):
    for line in reader:
        if len(line) != len(COLUMNS):
            raise InvalidExport("invalid calendar row width")
        payload = {}
        for key, value in zip(COLUMNS, line, strict=True):
            if value == "":
                payload[key] = None
            elif key in INTEGER_FIELDS:
                payload[key] = int(value)
            elif key in NUMBER_FIELDS:
                number = float(value)
                if not math.isfinite(number):
                    raise InvalidExport("non-finite calendar value")
                payload[key] = number
            else:
                payload[key] = value

        raw_time = payload["broker_time"]
        value_id = payload["value_id"]
        if (
            value_id is None
            or value_id < 0
            or raw_time is None
            or not 0 <= raw_time <= MAX_TIMESTAMP
        ):
            raise InvalidExport("missing calendar release identity or timestamp")
        timestamp = raw_time - offset
        payload["time"] = timestamp
        yield payload


def _db_rows(reader, offset: int):
    for payload in read_calendar_rows(reader, offset):
        yield (
            str(payload["value_id"]),
            payload["time"],
            payload["currency"],
            payload["country"],
            payload["importance"],
            json.dumps(payload, ensure_ascii=False),
        )


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("calendar could not remove temporary artifact: %s", exc)


def _run_export(import_file) -> None:
    expert = Path(TERMINAL_DIR) / "MQL5" / "Experts" / "Advisors" / f"{EXPORT_EXPERT}.ex5"
    if not expert.is_file():
        raise CalendarUnavailable(
            "calendar expert missing; restart the VM to compile chart deployments"
        )

    paths.ensure_dirs()
    job = "cal_" + secrets.token_hex(8)
    output = Path(paths.PROTOCOL_DIR) / EXPORT_DIRECTORY / f"{job}.csv"
    failed = output.with_suffix(".failed")
    template = Path(tpl_builder.TEMPLATES_DIR) / tpl_builder.tpl_filename(job)
    chart = None
    completed = False
    try:
        tpl_builder.write_tpl(
            deployment_id=job,
            expert_name=EXPORT_EXPERT,
            expert_rel_path=f"Experts\\Advisors\\{EXPORT_EXPERT}.ex5",
            inputs=[
                {"name": "InpApiExport", "value": "true"},
                {"name": "InpExportName", "value": job},
            ],
        )
        result = command.run_command(
            "calendar_export", {"job_id": job}, timeout=COMMAND_TIMEOUT_SECONDS
        )
        if result.get("status") != "ok":
            raise CalendarUnavailable("chart loader refused the calendar export")
        chart = int(result["chart_id"])
        deadline = time.monotonic() + EXPORT_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if output.is_file():
                completed = True
                import_file(output)
                return
            if failed.is_file():
                raise CalendarUnavailable("MT5 could not export its economic calendar")
            time.sleep(EXPORT_POLL_SECONDS)
        raise CalendarUnavailable("MT5 calendar export timed out")
    finally:
        if chart is not None and not completed:
            try:
                command.run_command(
                    "close_chart", {"chart_id": chart}, timeout=COMMAND_TIMEOUT_SECONDS
                )
            except (OSError, command.LoaderBusy, command.LoaderTimeout) as exc:
                log.warning("calendar chart close deferred to loader watchdog: %s", exc)
        for artifact in (output, failed, template):
            _discard(artifact)


class CalendarCache:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.refresh_lock = threading.Lock()
        self.retry_at = 0.0

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        return connection

    def replace(self, path: Path) -> None:
        """Publish the new snapshot and its index in a single transaction."""
        if path.stat().st_size > MAX_EXPORT_BYTES:
            raise InvalidExport("calendar snapshot exceeds size limit")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(encoding="utf-8-sig", newline="") as file, closing(self._connect()) as db:
            reader = csv.reader(file, strict=True)
            fetched, offset = read_calendar_header(reader)
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
            with db:
                db.execute("DELETE FROM events")
                db.executemany(
                    "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)", _db_rows(reader, offset)
                )
                db.execute("INSERT OR REPLACE INTO snapshot VALUES (1, ?, ?)", (fetched, offset))

    def _select(self, filters: CalendarFilter) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self._connect()) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'snapshot'").fetchone() is None:
                return None
            db.execute("BEGIN")
            snapshot = db.execute("SELECT fetched_at, broker_utc_offset FROM snapshot").fetchone()
            if snapshot is None:
                return None
            clauses, args = [], []
            for clause, value in (
                ("time >= ?", filters.start),
                ("time <= ?", filters.end),
                ("currency = ?", filters.currency),
                ("country = ?", filters.country),
                ("importance = ?", filters.importance),
            ):
                if value is not None:
                    clauses.append(clause)
                    args.append(value)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            total = db.execute("SELECT COUNT(*) FROM events" + where, args).fetchone()[0]
            rows = db.execute(
                "SELECT payload FROM events" + where + " ORDER BY time, value_id LIMIT ? OFFSET ?",
                (*args, filters.limit, filters.offset),
            )
            events = [json.loads(row[0]) for row in rows]
            return {
                **dict(snapshot),
                "events": events,
                "count": len(events),
                "total": total,
                "limit": filters.limit,
                "offset": filters.offset,
                "has_more": filters.offset + len(events) < total,
                "stale": time.time() - snapshot["fetched_at"] >= CACHE_TTL_SECONDS,
            }

    def _refresh(self, done: threading.Event) -> None:
        try:
            _run_export(self.replace)
        except (
            CalendarUnavailable,
            command.LoaderBusy,
            command.LoaderTimeout,
            OSError,
            sqlite3.Error,
            csv.Error,
            ValueError,
            KeyError,
        ) as exc:
            self.retry_at = time.monotonic() + RETRY_SECONDS
            log.warning("calendar refresh failed: %s", exc)
        finally:
            self.refresh_lock.release()
            done.set()

    def get(self, filters: CalendarFilter) -> dict:
        cached = self._select(filters)
        if cached is not None and not cached["stale"]:
            return cached
        if time.monotonic() >= self.retry_at and self.refresh_lock.acquire(blocking=False):
            done = threading.Event()
            started = False
            try:
                cached = self._select(filters)
                if cached is not None and not cached["stale"]:
                    return cached
                worker = threading.Thread(
                    target=self._refresh, args=(done,), name="calendar-refresh", daemon=True
                )
                worker.start()
                started = True
            finally:
                if not started:
                    self.refresh_lock.release()
            if cached is None:
                done.wait(CALENDAR_COLD_WAIT_SECONDS)
                cached = self._select(filters)
        if cached is not None:
            return cached
        raise CalendarUnavailable("calendar refresh pending or unavailable; retry shortly")


def terminal_cache_dir(broker: str, account: str, instance: str) -> Path:
    identity = json.dumps((BASE_DIR, broker, account, instance)).encode("utf-8")
    key = hashlib.sha256(identity).hexdigest()
    return Path(CALENDAR_CACHE_ROOT) / key


cache = CalendarCache(terminal_cache_dir(BROKER, ACCOUNT, INSTANCE) / "calendar.sqlite3")
