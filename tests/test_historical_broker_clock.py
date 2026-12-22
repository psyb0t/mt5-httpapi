"""Broker time regression tests with synthetic calendar and SDK data."""

from datetime import datetime, timezone

import pytest

from mt5api import broker_clock
from mt5api.clock_rules import Clock, ClockRule, ClockUnavailable, fit_clock, parse_rule
from mt5api.config import parse_clock_config
from mt5api.handlers import symbols


def stamp(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())


def utc_date(value):
    return datetime.fromtimestamp(value, timezone.utc).date().isoformat()


def _bar_at(utc, offset):
    return (utc + offset, 1.1, 1.2, 1.0, 1.15, 100, 1, 1000)


def _tick_at(utc, offset):
    wall = utc + offset
    return (wall, 1.1, 1.2, 0.0, 1, wall * 1000 + 123, 6, 0.01)


@pytest.mark.parametrize("name,switch", [
    ("ny7", "2024-03-10T07:00:00"),
    ("eu_dst", "2024-03-31T01:00:00"),
])
def test_clock_calendar_changes_at_the_brokers_transition(name, switch):
    clock = Clock(parse_rule(name))
    transition = stamp(switch)
    assert clock.offset_at(transition - 1) == 7200
    assert clock.offset_at(transition) == 10800
    assert clock.to_utc(transition + 10800) == transition
    with pytest.raises(ClockUnavailable):
        clock.to_utc(transition + 7200)


def test_backward_clock_change_can_repeat_a_wall_clock_timestamp():
    clock = Clock(parse_rule("eu_dst"))
    transition = stamp("2024-10-27T01:00:00")
    with pytest.raises(ClockUnavailable):
        clock.to_utc(transition + 7200)
    with pytest.raises(ClockUnavailable):
        clock.broker_datetime(transition)


def test_explicit_clock_periods_cover_only_the_configured_utc_interval():
    rule, periods = parse_clock_config({
        "offset_periods": [{
            "from": "2024-01-01T00:00:00Z",
            "to": "2024-02-01T00:00:00Z",
            "offset_seconds": 10800,
        }],
    })
    clock = Clock(rule, periods)
    start = stamp("2024-01-01T00:00:00")
    assert clock.to_utc(start + 10800) == start
    with pytest.raises(ClockUnavailable):
        clock.offset_at(start - 1)


@pytest.mark.parametrize("from_value", ["2024-01-01T00:00:00", "2024-01-01T00:00:00+02:00"])
def test_offset_periods_require_explicit_utc_bounds(from_value):
    with pytest.raises(ValueError, match="UTC bounds"):
        parse_clock_config({
            "offset_periods": [{
                "from": from_value,
                "to": "2024-02-01T00:00:00Z",
                "offset_seconds": 10800,
            }],
        })


@pytest.mark.parametrize("name", ["ny7", "eu_dst"])
def test_fx_weekends_distinguish_us_and_european_clock_rules(name):
    inferred = []
    first = stamp("2024-01-05T00:00:00")
    for week in range(52):
        friday = first + week * 7 * 86400
        ny_summer = 10 <= week < 44
        us_offset = 10800 if ny_summer else 7200
        # The EU date is later in spring and earlier in autumn.
        broker_offset = us_offset if name == "ny7" else (10800 if 13 <= week < 43 else 7200)
        saturday = friday + 86400
        edge = broker_offset - us_offset
        inferred.extend((saturday - 3600 + min(edge, 0), saturday + 2 * 86400 + max(edge, 0)))
    result = fit_clock(inferred, stamp("2024-12-30T00:00:00"), 7200)
    assert result is not None
    assert result.rule == parse_rule(name)
    assert fit_clock(inferred[-20:], stamp("2024-12-30T00:00:00"), 7200) is None


def _eu_broker_weekends(weeks, us_style_fridays):
    """Friday close and Sunday open times for an EU-DST broker."""
    times = []
    first = stamp("2023-01-06T00:00:00")
    for week in range(weeks):
        friday = first + week * 7 * 86400
        saturday = friday + 86400
        us_offset = ClockRule(7200, "us").offset_at(friday)
        offset = ClockRule(7200, "eu").offset_at(friday)
        if utc_date(friday) in us_style_fridays:
            offset = us_offset
        edge = offset - us_offset
        times.extend((saturday - 3600 + min(edge, 0), saturday + 2 * 86400 + max(edge, 0)))
    return times


def test_older_weekends_break_a_tie_between_us_and_european_clock_rules():
    # Two of the four weekends that separate US and EU rules in the last year
    # follow each rule, so only older history can tell them apart.
    times = _eu_broker_weekends(208, {"2026-03-13", "2026-10-30"})
    now = stamp("2026-12-30T00:00:00")

    result = fit_clock(times, now, 7200)

    assert result is not None
    assert result.rule == parse_rule("eu_dst")
    assert fit_clock(times[-104:], now, 7200) is None


@pytest.mark.parametrize("route,sdk_call,make_row", [
    ("rates", "copy_rates_range", _bar_at),
    ("ticks", "copy_ticks_range", _tick_at),
])
def test_history_range_splits_at_dst_and_returns_real_utc(
    api_client, patch_handler, monkeypatch, route, sdk_call, make_row,
):
    transition = stamp("2024-03-31T01:00:00")
    clock = Clock(parse_rule("eu_dst"))
    monkeypatch.setattr(broker_clock, "historical_clock", lambda: clock)
    sdk = patch_handler(symbols)
    sdk.set(sdk_call, [make_row(transition - 60, 7200), make_row(transition, 10800)])
    result = api_client.get(f"/symbols/TESTUSD/{route}?from={transition - 60}&to={transition + 60}")
    assert result.status_code == 200
    assert [row["time"] for row in result.json] == [transition - 60, transition]
    if route == "ticks":
        assert [row["time_msc"] for row in result.json] == [
            (transition - 60) * 1000 + 123, transition * 1000 + 123,
        ]
    else:
        assert [row["broker_time"] for row in result.json] == [
            transition - 60 + 7200, transition + 10800,
        ]
    positions = slice(2, 4) if route == "rates" else slice(1, 3)
    bounds = [[int(date.timestamp()) for date in call["args"][positions]] for call in sdk.calls_to(sdk_call)]
    assert bounds == [[transition - 60 + 7200, transition - 1 + 7200],
                      [transition + 10800, transition + 60 + 10800]]


def test_history_without_a_verified_clock_refuses_the_range(api_client, patch_handler, monkeypatch):
    monkeypatch.setattr(broker_clock, "historical_clock", lambda: Clock(None))
    sdk = patch_handler(symbols)
    response = api_client.get("/symbols/TESTUSD/rates?from=1700000000&to=1700000600")
    assert response.status_code == 409
    assert response.json["code"] == "BROKER_CLOCK_UNAVAILABLE"
    assert sdk.calls_to("copy_rates_range") == []


def test_fixed_broker_offset_still_supports_the_legacy_contract(monkeypatch):
    monkeypatch.setattr(broker_clock, "UTC_OFFSET_AUTO", False)
    monkeypatch.setattr(broker_clock, "BROKER_CLOCK_RULE", None)
    monkeypatch.setattr(broker_clock, "_offset", -18000)
    assert broker_clock.historical_clock().rule == ClockRule(-18000)
