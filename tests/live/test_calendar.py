"""Exercise the calendar and chart loader through the deployed REST API."""

from __future__ import annotations

import time
from http import HTTPStatus

import pytest

from tests.live.live_client import RestClient

CALENDAR_PATH = "/calendar"
# Retry a busy terminal or one whose calendar is still loading.
REFRESH_TIMEOUT_SECONDS = 210
# Give a calendar query more time than the ordinary REST smoke tests.
CALENDAR_REQUEST_TIMEOUT_SECONDS = 180
POLL_SECONDS = 2
CHART_SETTLE_TIMEOUT_SECONDS = 15
SAMPLE_PAGE_SIZE = 100


def _fresh_calendar(rest: RestClient) -> dict:
    deadline = time.monotonic() + REFRESH_TIMEOUT_SECONDS
    while True:
        response = rest.request(
            "GET",
            CALENDAR_PATH,
            expect=(HTTPStatus.OK, HTTPStatus.SERVICE_UNAVAILABLE),
            params={"limit": SAMPLE_PAGE_SIZE},
            timeout=CALENDAR_REQUEST_TIMEOUT_SECONDS,
        )
        body = response.json()
        wait = POLL_SECONDS
        if response.status_code == HTTPStatus.OK:
            if not body["stale"]:
                return body
        else:
            assert body["code"] == "CALENDAR_UNAVAILABLE"
            wait = int(response.headers["Retry-After"])
            assert wait > 0
        if time.monotonic() + wait >= deadline:
            pytest.fail("the terminal did not produce a fresh calendar response")
        time.sleep(wait)


def _chart_ids(rest: RestClient) -> set[int]:
    state = rest.get("/charts")
    assert state["loader_alive"], "the chart loader is not reporting live charts"
    return {chart["chart_id"] for chart in state["charts"]}


def test_calendar_event_ids_filter_live_data_and_leave_other_charts_open(
    rest: RestClient,
    chartctl_enabled: bool,
    state_changes_allowed: None,
) -> None:
    if not chartctl_enabled:
        pytest.skip("Chart Deployments are not enabled on the target terminal")

    original_charts = _chart_ids(rest)
    initial = _fresh_calendar(rest)
    event = next(
        (row for row in initial["events"] if row["country"] and row["currency"]),
        None,
    )
    assert event is not None, "the terminal calendar returned no release with country and currency"
    filters = {
        "event_ids": str(event["event_id"]),
        "country": event["country"],
        "currency": event["currency"],
        "importance": event["importance"],
        "from": event["time"],
        "to": event["time"],
    }
    filtered = rest.get(CALENDAR_PATH, params=filters)
    assert filtered["total"] > 0
    assert event["value_id"] in {row["value_id"] for row in filtered["events"]}
    for row in filtered["events"]:
        assert row["time"] == event["time"]
        assert row["event_id"] == event["event_id"]
        assert row["broker_time"] - row["time"] == filtered["broker_utc_offset"]
        for field in ("currency", "country", "importance"):
            assert row[field] == filters[field]

    empty = rest.get(CALENDAR_PATH, params={**filters, "offset": filtered["total"]})
    assert empty["events"] == []
    assert empty["total"] == filtered["total"]
    for page in (filtered, empty):
        assert page["fetched_at"] >= initial["fetched_at"]
        assert not page["stale"]

    deadline = time.monotonic() + CHART_SETTLE_TIMEOUT_SECONDS
    while (current_charts := _chart_ids(rest)) != original_charts:
        if time.monotonic() >= deadline:
            pytest.fail(f"chart IDs changed from {original_charts} to {current_charts}")
        time.sleep(POLL_SECONDS)
