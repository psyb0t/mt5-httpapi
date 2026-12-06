"""History depth and the terminal's maxbars, read-only.

A range window before a symbol's first bar must come back empty instead of
with the first bar the terminal has; a count the terminal cannot serve is a
400 naming its maxbars instead of a silent []; and a terminal configured with
max_bars in config.yaml runs with that value. Nothing here changes state.

MT5_LIVE_MAX_BARS is the max_bars config.yaml sets for the target terminal;
the last test skips when it is not set.
"""
from __future__ import annotations

import os

import pytest

from tests.live.live_client import RestClient

_HTTP_BAD_REQUEST = 400
# D1 keeps every read small: few symbols have maxbars daily bars, so the
# "all of it" read below returns what the terminal holds, not maxbars rows.
_TIMEFRAME = "D1"
_DAY_SECONDS = 86_400
# The window ends this long before the first bar. Not near 1970: an anchor
# far before the stored history makes MetaTrader download back to it first,
# which has outlasted nginx's 60 second timeout (docs/market-data.md).
_WINDOW_GAP_DAYS = 30
_WINDOW_DAYS = 365


def _maxbars(rest: RestClient) -> int:
    maxbars = rest.get("/terminal").get("maxbars")
    assert isinstance(maxbars, int) and maxbars > 0, f"GET /terminal maxbars={maxbars!r}"
    return maxbars


def _all_daily_bars(rest: RestClient, symbol: str) -> list[dict]:
    return rest.get(
        f"/symbols/{symbol}/rates",
        params={"timeframe": _TIMEFRAME, "count": -(_maxbars(rest) - 1)},
    )


def test_a_rates_window_before_the_first_bar_is_empty(
    rest: RestClient, settings: dict[str, str]
) -> None:
    """A 2018 window on a terminal whose history started in 2022 used to
    return the first 2022 bar instead of []."""
    bars = _all_daily_bars(rest, settings["symbol"])
    assert bars, "the terminal holds no daily bars for the symbol"
    to_utc = bars[0]["time"] - _WINDOW_GAP_DAYS * _DAY_SECONDS
    from_utc = to_utc - _WINDOW_DAYS * _DAY_SECONDS

    window = rest.get(
        f"/symbols/{settings['symbol']}/rates",
        params={"timeframe": _TIMEFRAME, "from": from_utc, "to": to_utc},
    )

    assert window == []


def test_a_count_at_maxbars_is_a_400_naming_the_limit(
    rest: RestClient, settings: dict[str, str]
) -> None:
    maxbars = _maxbars(rest)

    resp = rest.request(
        "GET",
        f"/symbols/{settings['symbol']}/rates",
        expect=_HTTP_BAD_REQUEST,
        params={"timeframe": "M15", "count": -maxbars},
    )

    body = resp.json()
    assert body["maxbars"] == maxbars
    assert body["max_count"] == maxbars - 1


def test_a_count_just_below_maxbars_returns_bars(
    rest: RestClient, settings: dict[str, str]
) -> None:
    assert len(_all_daily_bars(rest, settings["symbol"])) > 0


def test_the_configured_max_bars_is_what_the_terminal_runs_with(rest: RestClient) -> None:
    configured = os.environ.get("MT5_LIVE_MAX_BARS", "").strip()
    if not configured:
        pytest.skip("MT5_LIVE_MAX_BARS not set (the target's max_bars in config.yaml)")

    assert _maxbars(rest) == int(configured)
