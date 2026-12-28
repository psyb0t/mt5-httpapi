"""Check the direct calendar cursor on an opted-in terminal."""

import os
import time
from http import HTTPStatus

import pytest

from tests.live.live_client import RestClient

UPDATES_PATH = "/calendar/updates"
CURSOR_START_TIMEOUT_SECONDS = 90
REQUEST_TIMEOUT_SECONDS = 70
RETRY_SECONDS = 2


def test_calendar_updates_use_a_terminal_cursor(rest: RestClient) -> None:
    if os.environ.get("MT5_LIVE_CALENDAR_UPDATES") != "1":
        pytest.skip("set MT5_LIVE_CALENDAR_UPDATES=1 on a live Chart Deployments terminal")

    deadline = time.monotonic() + CURSOR_START_TIMEOUT_SECONDS
    first = None
    while time.monotonic() < deadline:
        response = rest.request(
            "GET", UPDATES_PATH, expect=(HTTPStatus.OK, HTTPStatus.SERVICE_UNAVAILABLE),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == HTTPStatus.OK:
            first = response.json()
            break
        time.sleep(RETRY_SECONDS)
    assert first is not None, "MT5 did not return a calendar cursor"
    assert first["changes"] == []
    assert int(first["cursor"]) > 0

    result = rest.get(
        UPDATES_PATH, params={"after": first["cursor"]}, timeout=REQUEST_TIMEOUT_SECONDS,
    )
    assert result["live"]
    assert int(result["cursor"]) >= int(first["cursor"])
    assert result["last_checked_at"] >= first["last_checked_at"]
