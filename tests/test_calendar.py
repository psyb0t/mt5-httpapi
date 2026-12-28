"""Calendar REST contract through temporary chart exports."""

import csv
import time
from pathlib import Path

import pytest

from mt5api import calendar_query
from runtime_durations import calendar_wait_seconds

START = 1797206400
OFFSET = 7200


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [(None, 40), ("1m30s", 90), (90, 90), ("0s", 0), ("8m30s", 510)],
)
def test_calendar_timeout_accepts_durations_and_integer_seconds(raw, seconds):
    assert calendar_wait_seconds({"calendar": {"cold_wait_timeout": raw}}) == seconds


@pytest.mark.parametrize("raw", ["bad", "", "-5s", True, 0.02])
def test_invalid_calendar_timeout_falls_back_to_the_default(raw, caplog):
    assert calendar_wait_seconds({"calendar": {"cold_wait_timeout": raw}}) == 40
    assert "invalid calendar.cold_wait_timeout" in caplog.text


@pytest.fixture
def calendar_client(tmp_path, monkeypatch, chartctl_app):
    expert = tmp_path / "MQL5/Experts/Advisors/MT5NewsCalendarExporter.ex5"
    expert.parent.mkdir(parents=True)
    expert.touch()
    monkeypatch.setattr(calendar_query, "TERMINAL_DIR", str(tmp_path))
    return chartctl_app.test_client()


def write_response(name, rows, cursor=0):
    output = Path(calendar_query.paths.PROTOCOL_DIR) / "calendar" / f"{name}.csv"
    output.parent.mkdir(exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow((calendar_query.EXPORT_FORMAT, int(time.time()), OFFSET, cursor))
        writer.writerow(calendar_query.COLUMNS)
        for value_id, event_id, release_time, actual in rows:
            writer.writerow(
                (value_id, event_id, release_time + OFFSET, 0, 0, actual, "", "-0.5",
                 "", "US", "USD", "example", "Release, example", 3, 0, 0, 0, "")
            )


def test_calendar_fetches_fresh_rows_by_event_id_and_forwards_date_bounds(
    calendar_client, monkeypatch,
):
    jobs = []

    def loader(action, payload, timeout):
        assert action == "calendar_export"
        name = payload["job_id"]
        jobs.append(name)
        template = Path(calendar_query.tpl_builder.TEMPLATES_DIR) / f"{name}.tpl"
        inputs = set(template.read_text(encoding="utf-16").splitlines())
        assert {"InpApiEventIds=100,102", f"InpApiFromUTC={START}",
                f"InpApiToUTC={START + 60}", "InpApiCurrency=USD"} <= inputs
        write_response(
            name, [(1, 100, START, len(jobs)), (2, 102, START + 60, 2),
                   (3, 101, START, 3), (4, 102, START + 61, 4)],
        )
        return {"status": "ok", "chart_id": 41}

    monkeypatch.setattr(calendar_query.command, "run_command", loader)
    url = (
        "/calendar?from=2026-12-14T00:00:00Z&to=2026_12_14_00_01_00"
        "&event_ids=102,100,100&currency=usd&limit=1"
    )
    first = calendar_client.get(url)
    assert first.status_code == 200
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json["total"] == 2 and first.json["has_more"]
    assert first.json["events"][0]["time"] == START
    assert first.json["events"][0]["broker_time"] == START + OFFSET
    assert first.json["events"][0]["actual"] == 1
    revised = calendar_client.get(url)
    assert revised.json["events"][0]["actual"] == 2
    second_page = calendar_client.get(f"{url}&offset=1")
    assert [row["event_id"] for row in second_page.json["events"]] == [102]
    assert not second_page.json["has_more"]
    assert len(set(jobs)) == 3
    assert not list(Path(calendar_query.paths.PROTOCOL_DIR).rglob("cal_*.csv"))
    assert not list(Path(calendar_query.tpl_builder.TEMPLATES_DIR).glob("cal_*.tpl"))


def test_calendar_cursor_is_sent_back_to_mt5_for_revisions(calendar_client, monkeypatch):
    first_cursor = 2 ** 63
    revision_cursor = first_cursor + 100
    calls = []

    def loader(action, payload, timeout):
        name = payload["job_id"]
        template = Path(calendar_query.tpl_builder.TEMPLATES_DIR) / f"{name}.tpl"
        inputs = set(template.read_text(encoding="utf-16").splitlines())
        assert "InpApiCaptureCursor=true" in inputs
        calls.append(inputs)
        if len(calls) == 1:
            assert "InpApiCursorOnly=true" in inputs
            write_response(name, [], first_cursor)
        else:
            assert f"InpApiAfter={first_cursor}" in inputs
            assert "InpApiEventIds=100" in inputs
            write_response(name, [(71, 100, START, 5), (72, 101, START, 6)], revision_cursor)
        return {"status": "ok", "chart_id": 41}

    monkeypatch.setattr(calendar_query.command, "run_command", loader)
    first = calendar_client.get("/calendar/updates").json
    assert first["cursor"] == str(first_cursor) and first["changes"] == []
    updated = calendar_client.get(f"/calendar/updates?after={first['cursor']}&event_ids=100")
    assert updated.status_code == 200
    assert updated.json["cursor"] == str(revision_cursor)
    assert [row["actual"] for row in updated.json["changes"]] == [5]
    assert updated.json["changes"][0]["observed_at"] == updated.json["last_checked_at"]
    assert updated.json["changes"][0]["broker_utc_offset"] == OFFSET
    assert not updated.json["has_more"]


def test_calendar_rejects_a_cursor_ahead_of_mt5(calendar_client, monkeypatch):
    def loader(action, payload, timeout):
        write_response(payload["job_id"], [], 100)
        return {"status": "ok", "chart_id": 41}

    monkeypatch.setattr(calendar_query.command, "run_command", loader)
    response = calendar_client.get("/calendar/updates?after=101")
    assert response.status_code == 409
    assert response.json["code"] == "CALENDAR_CURSOR_AHEAD"


def test_calendar_failure_closes_chart_and_does_not_return_old_data(calendar_client, monkeypatch):
    commands = []

    def loader(action, payload, timeout):
        commands.append(action)
        if action == "calendar_export":
            if len(commands) == 1:
                write_response(payload["job_id"], [(1, 100, START, 1)])
            else:
                marker = (
                    Path(calendar_query.paths.PROTOCOL_DIR) / "calendar"
                    / f"{payload['job_id']}.failed"
                )
                marker.touch()
        return {"status": "ok", "chart_id": 41}

    monkeypatch.setattr(calendar_query.command, "run_command", loader)
    assert calendar_client.get("/calendar").status_code == 200
    failed = calendar_client.get("/calendar")
    assert failed.status_code == 503
    assert failed.json["code"] == "CALENDAR_UNAVAILABLE"
    assert int(failed.headers["Retry-After"]) > 0
    assert commands == ["calendar_export", "calendar_export", "close_chart"]
    assert not list(Path(calendar_query.paths.PROTOCOL_DIR).rglob("cal_*"))


@pytest.mark.parametrize(
    "query", ["from=bad", "to=2026-12-14T00:00:00", "from=5&to=4", "limit=0",
              "offset=-1", "importance=4", "currency=US", "country=USA", "event_ids=",
              "event_ids=100,,101", "event_ids=0", "since=0m", "since=-5m", "since=30"],
)
def test_bad_calendar_filters_do_not_open_a_chart(calendar_client, monkeypatch, query):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid filters reached the terminal")

    monkeypatch.setattr(calendar_query.command, "run_command", unexpected)
    response = calendar_client.get("/calendar?" + query)
    assert response.status_code == 400
    assert response.json["code"] == "BAD_CALENDAR_QUERY"
