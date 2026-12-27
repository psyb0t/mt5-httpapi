"""Calendar route contract with a simulated chart loader and on-disk SQLite."""

import csv
import threading
import time
from pathlib import Path

import pytest

from runtime_durations import calendar_wait_seconds
from mt5api import calendar_cache
from mt5api.handlers import calendar

START = 1797206400
OFFSET = 7200
AUTHORITY = "example"


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [(None, 40), ("1m30s", 90), (90, 90), ("0s", 0), ("8m30s", 510)],
)
def test_calendar_cold_wait_accepts_durations_and_integer_seconds(raw, seconds):
    assert calendar_wait_seconds({"calendar": {"cold_wait_timeout": raw}}) == seconds


@pytest.mark.parametrize("raw", ["bad", "", "-5s", True, 0.02])
def test_invalid_calendar_cold_wait_falls_back_to_the_default(raw, caplog):
    assert calendar_wait_seconds({"calendar": {"cold_wait_timeout": raw}}) == 40
    assert "invalid calendar.cold_wait_timeout" in caplog.text


def write_snapshot(path, events, fetched=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow((calendar_cache.EXPORT_FORMAT, fetched or int(time.time()), OFFSET))
        writer.writerow(calendar_cache.COLUMNS)
        for value_id, time_utc, currency, country, importance in events:
            writer.writerow(
                (
                    value_id,
                    100,
                    time_utc + OFFSET,
                    0,
                    0,
                    "1.25",
                    "",
                    "-0.5",
                    "",
                    country,
                    currency,
                    "example",
                    "Release, example",
                    importance,
                    0,
                    0,
                    0,
                    "",
                )
            )


@pytest.fixture
def calendar_client(tmp_path, monkeypatch, chartctl_app):
    expert = tmp_path / "MQL5/Experts/Advisors/MT5NewsCalendarExporter.ex5"
    expert.parent.mkdir(parents=True)
    expert.touch()
    cache = calendar_cache.CalendarCache(tmp_path / "calendar.sqlite3")
    monkeypatch.setattr(calendar_cache, "TERMINAL_DIR", str(tmp_path))
    monkeypatch.setattr(calendar, "cache", cache)
    monkeypatch.setattr(calendar, "BROKER", AUTHORITY)
    return chartctl_app.test_client(), cache


def test_cold_request_exports_once_and_filters_persistent_cache(calendar_client, monkeypatch):
    client, cache = calendar_client
    commands = []

    def loader(action, payload, timeout):
        commands.append(action)
        assert action == "calendar_export"
        name = payload["job_id"]
        template = Path(calendar_cache.tpl_builder.TEMPLATES_DIR) / f"{name}.tpl"
        assert "InpApiExport=true" in template.read_text(encoding="utf-16")
        output = Path(calendar_cache.paths.PROTOCOL_DIR) / "calendar" / f"{name}.csv"
        write_snapshot(
            output,
            (
                (1, START - 1, "USD", "US", 3),
                (2, START, "USD", "US", 3),
                (3, START, "EUR", "DE", 2),
                (4, START + 1, "USD", "US", 3),
            ),
        )
        return {"status": "ok", "chart_id": 41}

    monkeypatch.setattr(calendar_cache.command, "run_command", loader)
    first = client.get("/calendar?from=2026-12-14T00:00:00Z&currency=usd&limit=1").get_json()
    assert first["broker"] == AUTHORITY
    assert first["total"] == 2 and first["has_more"] and not first["stale"]
    assert first["events"][0]["value_id"] == 2
    assert first["events"][0]["broker_time"] == START + OFFSET
    assert first["events"][0]["time"] == START
    assert first["events"][0]["forecast"] is None
    assert first["events"][0]["actual"] == 1.25
    assert not list(Path(calendar_cache.paths.PROTOCOL_DIR).rglob("cal_*.csv"))
    assert not list(Path(calendar_cache.tpl_builder.TEMPLATES_DIR).glob("cal_*.tpl"))

    monkeypatch.setattr(calendar, "cache", calendar_cache.CalendarCache(cache.path))
    second = client.get(
        "/calendar?from=2026_12_14&country=US&importance=3&limit=1&offset=1"
    ).get_json()
    assert second["events"][0]["value_id"] == 4 and not second["has_more"]
    assert client.get("/calendar?to=2026_12_14_00_00_00").get_json()["total"] == 3
    empty = client.get("/calendar?currency=JPY").get_json()
    assert empty["total"] == 0 and empty["events"] == [] and not empty["stale"]
    assert cache.path.is_file()
    assert commands == ["calendar_export"]


def test_failed_refresh_closes_its_chart_and_preserves_old_snapshot(
    calendar_client, monkeypatch, tmp_path
):
    client, cache = calendar_client
    existing = tmp_path / "previous.csv"
    write_snapshot(existing, [(1, START, "USD", "US", 3)], fetched=int(time.time()) - 1000)
    cache.replace(existing)
    commands = []
    closed = threading.Event()

    def loader(action, payload, timeout):
        commands.append((action, payload))
        if action == "calendar_export":
            failed = (
                Path(calendar_cache.paths.PROTOCOL_DIR) / "calendar" / f"{payload['job_id']}.failed"
            )
            failed.parent.mkdir()
            failed.touch()
        else:
            closed.set()
        return {"status": "ok", "chart_id": 41}

    monkeypatch.setattr(calendar_cache.command, "run_command", loader)
    first = client.get("/calendar").get_json()
    assert first["stale"] and first["events"][0]["value_id"] == 1
    assert closed.wait(2)
    with cache.refresh_lock:
        assert cache.retry_at > time.monotonic()
    assert client.get("/calendar").get_json() == first
    assert commands[-1] == ("close_chart", {"chart_id": 41})
    assert len(commands) == 2


def test_partial_or_duplicate_import_rolls_back(calendar_client, tmp_path):
    client, cache = calendar_client
    original = tmp_path / "original.csv"
    malformed = tmp_path / "duplicate.csv"
    write_snapshot(original, [(1, START, "USD", "US", 3)])
    write_snapshot(malformed, [(2, START, "USD", "US", 3)] * 2)
    cache.replace(original)
    with pytest.raises(calendar_cache.sqlite3.IntegrityError):
        cache.replace(malformed)
    assert [row["value_id"] for row in client.get("/calendar").get_json()["events"]] == [1]


@pytest.mark.parametrize(
    "query",
    [
        "from=bad",
        "to=2026-12-14T00:00:00",
        "from=5&to=4",
        "limit=0",
        "offset=-1",
        "importance=4",
        "currency=US",
        "country=USA",
    ],
)
def test_bad_calendar_filters_do_not_trigger_export(calendar_client, query):
    client, cache = calendar_client
    response = client.get("/calendar?" + query)
    assert response.status_code == 400
    assert response.get_json()["code"] == "BAD_CALENDAR_QUERY"
    assert not cache.path.exists()


def test_slow_cold_export_replies_503_then_reuses_the_finished_snapshot(
    calendar_client, monkeypatch
):
    client, cache = calendar_client
    may_finish = threading.Event()
    started = threading.Event()
    exports = []

    def export(import_file):
        exports.append(1)
        started.set()
        if not may_finish.wait(3):
            raise calendar_cache.CalendarUnavailable("test export did not finish")
        output = cache.path.with_suffix(".csv")
        write_snapshot(output, [(1, START, "USD", "US", 3)])
        import_file(output)

    monkeypatch.setattr(calendar_cache, "_run_export", export)
    monkeypatch.setattr(calendar_cache, "CALENDAR_COLD_WAIT_SECONDS", 0.02)
    try:
        assert client.get("/calendar").status_code == 503
        assert started.wait(2)
        assert client.get("/calendar").status_code == 503
    finally:
        may_finish.set()
        with cache.refresh_lock:
            pass
    assert client.get("/calendar").get_json()["total"] == 1
    assert exports == [1]


def test_unavailable_cold_calendar_returns_a_retryable_error(calendar_client):
    client, _ = calendar_client
    response = client.get("/calendar")
    assert response.status_code == 503
    assert response.get_json()["code"] == "CALENDAR_UNAVAILABLE"
    assert response.headers["Retry-After"] == str(calendar_cache.RETRY_SECONDS)


def test_terminal_cache_directories_separate_brokers_accounts_and_instances():
    roots = {
        calendar_cache.terminal_cache_dir("first", "demo", "default"),
        calendar_cache.terminal_cache_dir("second", "demo", "default"),
        calendar_cache.terminal_cache_dir("first", "other", "default"),
        calendar_cache.terminal_cache_dir("first", "demo", "alternate"),
    }
    assert len(roots) == 4
