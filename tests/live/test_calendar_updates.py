"""Check the read-only calendar watcher through an opted-in terminal."""

import os
import time
from http import HTTPStatus

import pytest

from tests.live.live_client import RestClient

UPDATES_PATH = "/calendar/updates"
WATCHER_START_TIMEOUT_SECONDS = 90
RETRY_SECONDS = 1


def test_calendar_watcher_reports_successive_polls(rest: RestClient) -> None:
    if os.environ.get("MT5_LIVE_CALENDAR_UPDATES") != "1":
        pytest.skip("set MT5_LIVE_CALENDAR_UPDATES=1 for a terminal with the watcher enabled")

    deadline = time.monotonic() + WATCHER_START_TIMEOUT_SECONDS
    first = None
    while time.monotonic() < deadline:
        response = rest.request(
            "GET", UPDATES_PATH, expect=(HTTPStatus.OK, HTTPStatus.SERVICE_UNAVAILABLE),
        )
        if response.status_code == HTTPStatus.OK and response.json()["live"]:
            first = response.json()
            break
        time.sleep(RETRY_SECONDS)
    assert first is not None, "calendar watcher did not start"
    assert first["changes"] == []
    assert int(first["cursor"]) > 0

    cursor = first["cursor"]
    deadline = time.monotonic() + WATCHER_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        next_poll = rest.get(UPDATES_PATH, params={"after": cursor})
        assert next_poll["live"]
        assert int(next_poll["cursor"]) >= int(cursor)
        if next_poll["last_checked_at"] > first["last_checked_at"]:
            return
        cursor = next_poll["cursor"]
        time.sleep(RETRY_SECONDS)
    pytest.fail("calendar watcher did not report another successful poll")
