"""Tests for mt5api.broker_clock: the auto broker UTC offset."""

import email.utils
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from mt5api import broker_clock as bc

H = 3600


def fresh(offset, jitter=0.0):
    """A raw reading from a live tick for a broker at `offset` seconds."""
    return offset - 2.0 + jitter


def test_first_measurement_replaces_the_fallback():
    history = bc.History()
    assert bc.decide([fresh(2 * H), fresh(2 * H, 1)], 0, bc.STATUS_FALLBACK, history) == (
        2 * H, "first measurement")


def test_an_unchanged_value_is_accepted_and_clears_pending():
    history = bc.History(pending=3 * H, count=1)
    value, reason = bc.decide([fresh(2 * H), fresh(2 * H)], 2 * H, bc.STATUS_MEASURED, history)
    assert (value, reason) == (2 * H, "unchanged")
    assert history.pending is None


def test_a_dst_step_needs_two_readings_in_a_row():
    history = bc.History()
    readings = [fresh(3 * H), fresh(3 * H)]
    assert bc.decide(readings, 2 * H, bc.STATUS_MEASURED, history)[0] is None
    assert bc.decide(readings, 2 * H, bc.STATUS_MEASURED, history) == (3 * H, "changed")


def test_any_other_jump_needs_three_readings_in_a_row():
    history = bc.History()
    readings = [fresh(5 * H), fresh(5 * H)]
    assert bc.decide(readings, 2 * H, bc.STATUS_SAVED, history)[0] is None
    assert bc.decide(readings, 2 * H, bc.STATUS_SAVED, history)[0] is None
    assert bc.decide(readings, 2 * H, bc.STATUS_SAVED, history) == (5 * H, "changed")


def test_a_different_reading_restarts_the_count():
    history = bc.History()
    bc.decide([fresh(3 * H)] * 2, 2 * H, bc.STATUS_MEASURED, history)
    bc.decide([fresh(1 * H)] * 2, 2 * H, bc.STATUS_MEASURED, history)
    assert bc.decide([fresh(3 * H)] * 2, 2 * H, bc.STATUS_MEASURED, history)[0] is None


def test_stale_ticks_from_a_closed_market_are_refused():
    stale = 2 * H - 2 * 86400 - 1234  # a Friday tick read on Sunday
    value, reason = bc.decide([stale, stale - 50], 2 * H, bc.STATUS_SAVED, bc.History())
    assert value is None
    assert "stale" in reason


def test_the_freshest_tick_decides_and_a_stale_one_does_not_count():
    history = bc.History()
    readings = [fresh(2 * H), fresh(2 * H, -1), 2 * H - 4000]
    assert bc.decide(readings, 0, bc.STATUS_FALLBACK, history)[0] == 2 * H


def test_symbols_that_disagree_are_refused():
    value, reason = bc.decide([fresh(2 * H), fresh(-3 * H)], 0,
                              bc.STATUS_FALLBACK, bc.History())
    assert value is None
    assert reason == "symbols disagree"


def test_a_single_fresh_symbol_is_measured_only_after_the_confirmations():
    """A broker with one live symbol (or a weekend with only crypto open) is
    still measured, but one reading is never a first measurement shortcut."""
    history = bc.History()
    assert bc.decide([fresh(H)], 0, bc.STATUS_FALLBACK, history)[0] is None
    assert bc.decide([fresh(H)], 0, bc.STATUS_FALLBACK, history) == (H, "changed")


def test_a_reading_outside_fourteen_hours_is_refused():
    value, reason = bc.decide([fresh(16 * H)] * 2, 0, bc.STATUS_FALLBACK, bc.History())
    assert value is None
    assert "14h" in reason


def test_no_ticks_change_nothing():
    assert bc.decide([], 2 * H, bc.STATUS_SAVED, bc.History()) == (None, "no ticks")


def test_half_hour_offsets_round_correctly():
    assert bc.round_offset(5.5 * H - 3) == 5.5 * H


def test_saved_value_round_trips(tmp_path):
    path = str(tmp_path / bc.STATE_BASENAME)
    bc._save(path, 3 * H, 1700000000.0, bc.CLOCK_HOST)
    assert bc._load_saved(path) == 3 * H


@pytest.mark.parametrize("content", ["", "{", '{"offset_seconds": "x"}',
                                     '{"offset_seconds": 1000}', '{"offset_seconds": 90000}'])
def test_a_torn_or_odd_saved_file_is_ignored(tmp_path, content):
    path = tmp_path / bc.STATE_BASENAME
    path.write_text(content, encoding="utf-8")
    assert bc._load_saved(str(path)) is None


def test_a_missing_saved_file_is_ignored(tmp_path):
    assert bc._load_saved(str(tmp_path / "nope.json")) is None


def test_auto_starts_from_the_saved_value(monkeypatch, tmp_path):
    monkeypatch.setattr(bc, "UTC_OFFSET_AUTO", True)
    path = tmp_path / bc.STATE_BASENAME
    path.write_text(json.dumps({"offset_seconds": 2 * H}), encoding="utf-8")
    monkeypatch.setattr(bc, "_offset", 0)
    monkeypatch.setattr(bc, "_status", bc.STATUS_STATIC)
    bc.init(str(path))
    assert (bc.offset_seconds(), bc._status) == (2 * H, bc.STATUS_SAVED)


def test_auto_without_a_saved_value_falls_back_to_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(bc, "UTC_OFFSET_AUTO", True)
    monkeypatch.setattr(bc, "_offset", 7 * H)
    monkeypatch.setattr(bc, "_status", bc.STATUS_STATIC)
    bc.init(str(tmp_path / "missing.json"))
    assert (bc.offset_seconds(), bc._status) == (0, bc.STATUS_FALLBACK)


def test_static_keeps_the_configured_value(monkeypatch, tmp_path):
    monkeypatch.setattr(bc, "UTC_OFFSET_AUTO", False)
    monkeypatch.setattr(bc, "UTC_OFFSET_SECONDS", 3 * H)
    monkeypatch.setattr(bc, "_offset", 0)
    monkeypatch.setattr(bc, "_status", bc.STATUS_FALLBACK)
    bc.init(str(tmp_path / "unused.json"))
    snap = bc.snapshot()
    assert snap["broker_utc_offset_seconds"] == 3 * H
    assert snap["broker_utc_offset_mode"] == bc.MODE_STATIC
    assert snap["broker_utc_offset_status"] == bc.STATUS_STATIC


def test_apply_saves_and_reports_the_measurement(monkeypatch, tmp_path):
    monkeypatch.setattr(bc, "UTC_OFFSET_AUTO", True)
    monkeypatch.setattr(bc, "_offset", 0)
    path = str(tmp_path / bc.STATE_BASENAME)
    bc.apply(2 * H, "first measurement", bc.CLOCK_HOST, path)
    snap = bc.snapshot()
    assert snap["broker_utc_offset_seconds"] == 2 * H
    assert snap["broker_utc_offset_status"] == bc.STATUS_MEASURED
    assert snap["broker_utc_offset_clock"] == bc.CLOCK_HOST
    assert bc._load_saved(path) == 2 * H


class _DateHandler(BaseHTTPRequestHandler):
    skew = 0.0
    header = None
    status = 200

    def do_HEAD(self):  # noqa: N802 - http.server naming
        # send_response would add the real Date header first.
        self.send_response_only(self.status)
        self.send_header("Date", self.header or email.utils.formatdate(
            time.time() + self.skew, usegmt=True))
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def date_server():
    servers = []

    def start(skew=0.0, header=None, status=200):
        handler = type("H", (_DateHandler,), {"skew": skew, "header": header,
                                              "status": status})
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}/"

    yield start
    for server in servers:
        server.shutdown()


def test_the_reference_clock_reads_the_host_date_header(date_server):
    delta, clock = bc.reference_utc_delta(date_server(skew=120.0), timeout=2)
    assert clock == bc.CLOCK_HOST
    assert 118 <= delta <= 122


def test_a_405_answer_still_gives_the_host_clock(date_server):
    """wickworks answers HEAD / with 405 Method Not Allowed; its Date still counts."""
    delta, clock = bc.reference_utc_delta(date_server(skew=60.0, status=405), timeout=2)
    assert clock == bc.CLOCK_HOST
    assert 58 <= delta <= 62


def test_an_unreachable_reference_falls_back_to_the_guest_clock():
    assert bc.reference_utc_delta("http://127.0.0.1:9/", timeout=0.5) == (0.0, bc.CLOCK_VM)


def test_a_malformed_date_header_falls_back_to_the_guest_clock(date_server):
    assert bc.reference_utc_delta(date_server(header="not a date"), timeout=2) == (
        0.0, bc.CLOCK_VM)


def test_read_offsets_uses_the_shortest_symbol_per_prefix():
    now = time.time()
    ticks = {"EURUSD": now + 2 * H, "GBPUSD.r": now + 2 * H}
    fake = SimpleNamespace(
        symbols_get=lambda group=None: [SimpleNamespace(name=n) for n in
                                        ("EURUSD", "EURUSD.r", "GBPUSD.r", "TESTUSD")],
        symbol_select=lambda name, enable: True,
        symbol_info_tick=lambda name: SimpleNamespace(time=int(ticks[name]),
                                                      time_msc=int(ticks[name] * 1000)),
    )
    seen = []

    def call(fn, *args, **kwargs):
        if fn is fake.symbol_info_tick:
            seen.append(args[0])
        return fn(*args, **kwargs)

    last_ticks = {}
    readings = bc.read_offsets(fake, call, 0.0, last_ticks)
    assert seen == ["EURUSD", "GBPUSD.r"]
    assert [r.symbol for r in readings] == ["EURUSD", "GBPUSD.r"]
    assert all(abs(r.offset - 2 * H) < 5 for r in readings)
    assert set(last_ticks) == {"EURUSD", "GBPUSD.r"}


def test_a_tick_counts_as_moved_only_when_it_changed_since_the_previous_read():
    ticks = {"EURUSD": 1700000000000, "GBPUSD": 1700000000000}
    fake = SimpleNamespace(
        symbols_get=lambda group=None: [SimpleNamespace(name=n) for n in ticks],
        symbol_select=lambda name, enable: True,
        symbol_info_tick=lambda name: SimpleNamespace(time=ticks[name] // 1000,
                                                      time_msc=ticks[name]),
    )
    last_ticks = {}
    call = lambda fn, *args, **kwargs: fn(*args, **kwargs)  # noqa: E731
    assert [r.moved for r in bc.read_offsets(fake, call, 0.0, last_ticks)] == [False, False]
    ticks["EURUSD"] += 250
    assert [r.moved for r in bc.read_offsets(fake, call, 0.0, last_ticks)] == [True, False]


class FakeTerminal:
    """Stands in for `m` in measure_once. `ticks` maps a symbol to a function
    giving its latest tick as `broker time - now` in seconds, or None for no
    tick. A symbol listed in `frozen` keeps the tick it had the first time it
    was read, the way a closed market does."""

    def __init__(self, ticks, frozen=(), connected=True):
        self.ticks = ticks
        self.frozen = set(frozen)
        self.connected = connected
        self.seen = {}
        self.counter = 0
        self.tick_reads = 0

    def _tick(self, name):
        self.tick_reads += 1
        if name in self.frozen and name in self.seen:
            stamp = self.seen[name]
        else:
            offset = self.ticks[name]()
            if offset is None:
                return None
            # A live tick moves by at least a millisecond between reads.
            self.counter += 1
            stamp = int((time.time() + offset) * 1000) + self.counter
            self.seen[name] = stamp
        return SimpleNamespace(time=stamp // 1000, time_msc=stamp)

    def __call__(self, fn, *args, **kwargs):
        name = fn.__name__
        if name == "symbols_get":
            return [SimpleNamespace(name=n) for n in self.ticks]
        if name == "symbol_select":
            return True
        if name == "terminal_info":
            return SimpleNamespace(connected=self.connected)
        if name == "symbol_info_tick":
            return self._tick(args[0])
        raise AssertionError(f"unexpected SDK call {name}")


@pytest.fixture
def clock(monkeypatch, tmp_path):
    """measure_once wired to a FakeTerminal, a host clock equal to the guest
    clock and a state file in tmp_path. Returns a function that installs the
    terminal and the starting saved value, then runs init()."""
    import contextlib

    from mt5api import mt5client

    path = str(tmp_path / bc.STATE_BASENAME)
    monkeypatch.setattr(bc, "UTC_OFFSET_AUTO", True)
    monkeypatch.setattr(bc, "state_path", lambda: path)
    monkeypatch.setattr(bc, "reference_utc_delta", lambda: (0.0, bc.CLOCK_HOST))
    monkeypatch.setattr(mt5client, "session", lambda **_: contextlib.nullcontext())
    monkeypatch.setattr(mt5client, "ensure_initialized", lambda: True)
    for name, value in (("_offset", 0), ("_status", bc.STATUS_FALLBACK),
                        ("_measured_at", None), ("_clock", None), ("_last_error", None)):
        monkeypatch.setattr(bc, name, value)
    monkeypatch.setattr(bc, "_history", bc.History())
    monkeypatch.setattr(bc, "_last_ticks", {})

    def setup(terminal, saved=None):
        monkeypatch.setattr(mt5client, "m", terminal)
        if saved is not None:
            bc._save(path, saved, 1700000000.0, bc.CLOCK_HOST)
        bc.init(path)
        return path

    return setup


def saved_file(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def test_closing_ticks_exactly_one_offset_old_never_replace_the_saved_value(clock):
    """The weekend incident: about two hours after the Friday close, the last
    ticks of a UTC+2 broker are as old as its offset, so `tick - UTC` reads
    close to 0 and the closed symbols agreed on a 0 that was then saved."""
    terminal = FakeTerminal({
        "EURUSD": lambda: 50.0, "GBPUSD": lambda: 50.0, "USDJPY": lambda: 50.0,
        "XAUUSD": lambda: -250.0, "BTCUSD": lambda: None,
    }, frozen=("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"))
    path = clock(terminal, saved=2 * H)
    for _ in range(2 * bc.CONFIRMATIONS_FOR_OTHER_JUMPS):
        bc.measure_once()
    assert (bc.offset_seconds(), bc._status) == (2 * H, bc.STATUS_SAVED)
    assert saved_file(path) == {"offset_seconds": 2 * H, "measured_at": 1700000000.0,
                                "clock": bc.CLOCK_HOST}


def test_stale_readings_do_not_vote_against_a_fresh_one():
    """Weekend shape: four closed-market symbols a day old, one live crypto
    symbol. The stale ones used to make it "symbols disagree" forever."""
    stale = [-106477.0, -106477.0, -106477.0, -106778.0]
    readings = stale[:3] + [2 * H + 1.0] + stale[3:]
    moved = [False, False, False, True, False]
    assert bc.decide(readings, 2 * H, bc.STATUS_SAVED, bc.History(), moved) == (
        2 * H, "unchanged")


def test_stale_readings_are_dropped_by_their_residual_even_when_moved():
    readings = [2 * H - 4000.0, 2 * H - 4100.0, 2 * H + 1.0]
    assert bc.decide(readings, 2 * H, bc.STATUS_SAVED, bc.History()) == (2 * H, "unchanged")


def test_two_fresh_readings_must_still_agree():
    value, reason = bc.decide([fresh(2 * H), fresh(3 * H)], 2 * H, bc.STATUS_SAVED,
                              bc.History(), [True, True])
    assert (value, reason) == (None, "symbols disagree")


def test_no_fresh_reading_is_stale_ticks():
    value, reason = bc.decide([fresh(2 * H), fresh(2 * H)], 2 * H, bc.STATUS_SAVED,
                              bc.History(), [False, False])
    assert (value, reason) == (None, "stale ticks (market closed?)")


def test_a_single_fresh_reading_never_changes_a_known_value_at_once():
    history = bc.History()
    for _ in range(bc.CONFIRMATIONS_FOR_CHANGE - 1):
        assert bc.decide([fresh(3 * H)], 2 * H, bc.STATUS_MEASURED, history)[0] is None
    assert bc.decide([fresh(3 * H)], 2 * H, bc.STATUS_MEASURED, history) == (3 * H, "changed")


def test_a_wrong_saved_zero_recovers_from_one_live_symbol_and_survives_a_restart(clock):
    """The weekend state after the incident: 0 saved, forex and metal closed
    since Friday, crypto live at UTC+2. It moves to 7200 after the
    confirmations and the next start loads 7200."""
    terminal = FakeTerminal({
        "EURUSD": lambda: -106477.0, "GBPUSD": lambda: -106477.0,
        "USDJPY": lambda: -106477.0, "BTCUSD": lambda: 2 * H + 1.0,
        "XAUUSD": lambda: -106778.0,
    }, frozen=("EURUSD", "GBPUSD", "USDJPY", "XAUUSD"))
    path = clock(terminal, saved=0)
    assert (bc.offset_seconds(), bc._status) == (0, bc.STATUS_SAVED)
    bc.measure_once()  # takes the first tick of every symbol: nothing moved yet
    assert bc._last_error == "stale ticks (market closed?)"
    for _ in range(bc.CONFIRMATIONS_FOR_OTHER_JUMPS - 1):
        bc.measure_once()
        assert bc.offset_seconds() == 0
        assert saved_file(path)["offset_seconds"] == 0
    bc.measure_once()
    assert (bc.offset_seconds(), bc._status) == (2 * H, bc.STATUS_MEASURED)
    assert saved_file(path)["offset_seconds"] == 2 * H

    bc._offset, bc._status = 0, bc.STATUS_FALLBACK
    bc.init(path)
    assert (bc.offset_seconds(), bc._status) == (2 * H, bc.STATUS_SAVED)


def test_nothing_is_measured_or_saved_while_the_terminal_is_not_connected(clock):
    """A terminal still logging in can answer with cached or local-clock
    quotes. Here every tick reads 0, which would otherwise be accepted."""
    terminal = FakeTerminal({"EURUSD": lambda: 0.0, "GBPUSD": lambda: 0.0},
                            connected=False)
    path = clock(terminal)
    for _ in range(2 * bc.CONFIRMATIONS_FOR_OTHER_JUMPS):
        bc.measure_once()
    assert terminal.tick_reads == 0
    assert (bc.offset_seconds(), bc._status) == (0, bc.STATUS_FALLBACK)
    assert bc._last_error == "terminal not connected to its trade server"
    assert not os.path.exists(path)


def test_a_reconnect_starts_the_moved_check_over(clock):
    """The jump from cached quotes to the server's on reconnect is not a live
    tick."""
    terminal = FakeTerminal({"EURUSD": lambda: fresh(2 * H), "GBPUSD": lambda: fresh(2 * H)})
    clock(terminal)
    bc.measure_once()
    terminal.connected = False
    bc.measure_once()
    terminal.connected = True
    bc.measure_once()
    assert bc._last_error == "stale ticks (market closed?)"
    bc.measure_once()
    assert (bc.offset_seconds(), bc._status) == (2 * H, bc.STATUS_MEASURED)


def test_every_save_is_logged_with_its_readings_and_reason(clock, monkeypatch):
    lines = []
    monkeypatch.setattr(bc.log, "info", lambda msg, *args: lines.append(msg % args))
    terminal = FakeTerminal({"EURUSD": lambda: fresh(2 * H), "GBPUSD": lambda: fresh(2 * H)})
    clock(terminal, saved=2 * H)
    bc.measure_once()
    bc.measure_once()
    saves = [line for line in lines if "saved to" in line]
    assert len(saves) == 1
    assert "unchanged" in saves[0] and "EURUSD +7198" in saves[0]
