"""Query the terminal calendar through a disposable chart."""

from __future__ import annotations

import csv
import math
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from mt5api.chartctl import command, paths, registry, tpl_builder
from mt5api.config import CALENDAR_COLD_WAIT_SECONDS, CHARTCTL_ENABLED, TERMINAL_DIR
from runtime_durations import CALENDAR_COLD_WAIT_DEFAULT_SECONDS

from mt5api.logger import log

RETRY_SECONDS = 2
COMMAND_TIMEOUT_SECONDS = 10
EXPORT_POLL_SECONDS = 0.1
EXPORT_FORMAT = "mt5-calendar-v2"
MAX_CURSOR = (1 << 64) - 1
_export_lock = threading.Lock()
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

class CalendarUnavailable(RuntimeError):
    """The terminal could not finish the query."""


class CalendarCursorAhead(ValueError):
    """The supplied cursor is ahead of the terminal calendar."""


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
    event_ids: frozenset[int] | None = None


def read_calendar_header(reader) -> tuple[int, int, int]:
    header = next(reader, ())
    if len(header) != 4 or header[0] != EXPORT_FORMAT:
        raise InvalidExport("missing calendar snapshot clock")
    fetched, offset, cursor = map(int, header[1:])
    if not 0 <= cursor <= MAX_CURSOR:
        raise InvalidExport("invalid calendar cursor")
    if not 0 < fetched <= time.time() + MAX_CLOCK_SKEW_SECONDS:
        raise InvalidExport("invalid calendar snapshot time")
    if abs(offset) > MAX_OFFSET_SECONDS or offset % MINUTE_SECONDS:
        raise InvalidExport("invalid calendar snapshot offset")
    if tuple(next(reader, ())) != COLUMNS:
        raise InvalidExport("unexpected calendar columns")
    return fetched, offset, cursor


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


def _discard(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("calendar could not remove temporary artifact: %s", exc)


def _run_export(
    filters: CalendarFilter, *, capture_cursor: bool, after: int | None, cursor_only: bool,
) -> tuple[int, int, int, list[dict]]:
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
    wait_seconds = CALENDAR_COLD_WAIT_SECONDS or CALENDAR_COLD_WAIT_DEFAULT_SECONDS
    deadline = time.monotonic() + wait_seconds
    start = filters.start if filters.start is not None else -1
    end = filters.end if filters.end is not None else -1
    event_ids = ",".join(map(str, sorted(filters.event_ids or ())))
    try:
        tpl_builder.write_tpl(
            deployment_id=job,
            expert_name=EXPORT_EXPERT,
            expert_rel_path=f"Experts\\Advisors\\{EXPORT_EXPERT}.ex5",
            inputs=[
                {"name": "InpApiExport", "value": "true"},
                {"name": "InpExportName", "value": job},
                {"name": "InpApiFromUTC", "value": str(start)},
                {"name": "InpApiToUTC", "value": str(end)},
                {"name": "InpApiEventIds", "value": event_ids},
                {"name": "InpApiCurrency", "value": filters.currency or ""},
                {"name": "InpApiCountry", "value": filters.country or ""},
                {"name": "InpApiCaptureCursor", "value": str(capture_cursor).lower()},
                {"name": "InpApiCursorOnly", "value": str(cursor_only).lower()},
                {"name": "InpApiAfter", "value": str(after or 0)},
            ],
        )
        result = command.run_command(
            "calendar_export", {"job_id": job}, timeout=min(COMMAND_TIMEOUT_SECONDS, wait_seconds)
        )
        if result.get("status") != "ok":
            raise CalendarUnavailable("chart loader refused the calendar export")
        chart = int(result["chart_id"])
        while time.monotonic() < deadline:
            if output.is_file():
                completed = True
                return _read_export(output, filters)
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


def _matches(row: dict, filters: CalendarFilter) -> bool:
    return (
        (filters.start is None or row["time"] >= filters.start)
        and (filters.end is None or row["time"] <= filters.end)
        and (filters.currency is None or row["currency"] == filters.currency)
        and (filters.country is None or row["country"] == filters.country)
        and (filters.importance is None or row["importance"] == filters.importance)
        and (filters.event_ids is None or row["event_id"] in filters.event_ids)
    )


def _read_export(path: Path, filters: CalendarFilter) -> tuple[int, int, int, list[dict]]:
    if path.stat().st_size > MAX_EXPORT_BYTES:
        raise CalendarUnavailable(
            "calendar response exceeds the export size limit; narrow your query",
        )
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, strict=True)
        fetched, offset, cursor = read_calendar_header(reader)
        events = [row for row in read_calendar_rows(reader, offset) if _matches(row, filters)]
    events.sort(key=lambda row: (row["time"], str(row["value_id"])))
    return fetched, offset, cursor, events


def query_calendar(
    filters: CalendarFilter,
    *,
    capture_cursor: bool = False,
    after: int | None = None,
    cursor_only: bool = False,
) -> tuple[int, int, int, list[dict]]:
    if not _export_lock.acquire(blocking=False):
        raise CalendarUnavailable("terminal calendar is already running a query")
    try:
        fetched, offset, cursor, events = _run_export(
            filters, capture_cursor=capture_cursor, after=after, cursor_only=cursor_only,
        )
        if capture_cursor and cursor == 0:
            raise CalendarUnavailable("MT5 calendar change cursor is not ready")
        if after is not None and after > cursor:
            raise CalendarCursorAhead("cursor is ahead of this terminal's calendar")
        return fetched, offset, cursor, events
    except (command.LoaderBusy, command.LoaderTimeout) as exc:
        raise CalendarUnavailable("chart loader could not complete the calendar query") from exc
    except CalendarCursorAhead:
        raise
    except (OSError, ValueError, csv.Error, KeyError) as exc:
        log.warning("calendar query failed: %s", exc)
        raise CalendarUnavailable("MT5 calendar response could not be read") from exc
    finally:
        _export_lock.release()


def retire_watcher() -> None:
    interval = Path(paths.PROTOCOL_DIR) / "calendar-live" / "interval.txt"
    if not interval.is_file():
        return
    try:
        if CHARTCTL_ENABLED:
            registry.rewrite_desired()
        interval.unlink(missing_ok=True)
    except OSError:
        log.exception("could not retire the previous calendar watcher")
