"""SDK calls in their own process, against a real child running tests/fake_sdk."""

import os
import threading
import time
from pathlib import Path

import MetaTrader5 as mt5
import pytest

import mt5api.mt5client as mc
from mt5api import sdk_process
from mt5api.server import app

FAKE_SDK = Path(__file__).parent / "fake_sdk"
HANGING_SYMBOL = "HANGUSD"
SHORT_TIMEOUT = 1
# Far below the fake's 60 s hang, with room for a slow test machine.
PROMPT_SECONDS = 15


@pytest.fixture
def sdk_calls(tmp_path, monkeypatch):
    """Start the SDK process and return a reader of the calls it received."""
    calls = tmp_path / "calls"
    calls.touch()
    monkeypatch.setenv("FAKE_SDK_CALLS", str(calls))
    python_path = [str(FAKE_SDK), os.environ.get("PYTHONPATH", "")]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, python_path)))
    mc.use_sdk_process()
    yield lambda: calls.read_text().split()
    mc.stop_sdk_process()


def _hang(timeout=SHORT_TIMEOUT):
    return mc.m(mt5.copy_rates_from_pos, HANGING_SYMBOL, 1, 0, 1, _timeout=timeout)


def test_results_arrive_as_the_sdk_returned_them(sdk_calls):
    assert mc.m(mt5.terminal_info) is None
    assert mc.m(mt5.initialize, path="x") is True
    assert mc.to_dict(mc.m(mt5.terminal_info)) == {"connected": True, "build": 5000}
    assert [info.build for info in mc.m(mt5.symbols_get)] == [1, 2]
    result = mc.m(mt5.order_send, symbol="TESTUSD", volume=0.5)
    assert (result.retcode, result.request.volume) == (10009, 0.5)
    rates = mc.m(mt5.copy_rates_from_pos, "TESTUSD", 1, 0, 3)
    assert rates.dtype.names == ("time", "close")
    assert rates["time"].tolist() == [0, 1, 2]


def test_an_exception_from_the_sdk_reaches_the_caller(sdk_calls):
    with pytest.raises(ValueError, match="bad symbol TESTUSD"):
        mc.m(mt5.symbol_info, "TESTUSD")


@pytest.fixture
def slow_sdk_calls(monkeypatch, sdk_calls):
    """Like sdk_calls, but a hanging call returns after 3 s."""
    monkeypatch.setenv("FAKE_SDK_HANG_SECONDS", "3")
    mc.stop_sdk_process()
    mc.use_sdk_process()
    return sdk_calls


def test_a_stuck_call_ends_at_its_timeout_and_later_calls_are_refused(sdk_calls, monkeypatch):
    monkeypatch.setattr(sdk_process, "ABANDONED_CALL_WAIT", SHORT_TIMEOUT)
    mc.m(mt5.initialize, path="x")
    started = time.monotonic()
    with pytest.raises(mc.MT5Timeout) as raised:
        _hang()
    assert not isinstance(raised.value, mc.MT5Wedged)
    with pytest.raises(mc.MT5Wedged, match="copy_rates_from_pos stuck"):
        mc.m(mt5.terminal_info)
    assert time.monotonic() - started < PROMPT_SECONDS
    assert mc.sdk_worker_snapshot()[0] == 1
    assert sdk_calls() == ["initialize", "copy_rates_from_pos"]


def test_a_slow_call_finishes_and_the_connection_survives(slow_sdk_calls):
    mc.m(mt5.initialize, path="x")
    with pytest.raises(mc.MT5Timeout):
        _hang()
    assert mc.m(mt5.terminal_info).connected
    assert len(mc.m(mt5.copy_rates_from_pos, "TESTUSD", 1, 0, 3)) == 3
    assert slow_sdk_calls().count("initialize") == 1
    assert mc.sdk_worker_snapshot() == (0, None)


def test_a_finished_slow_call_stops_counting_without_another_call(slow_sdk_calls):
    mc.m(mt5.initialize, path="x")
    with pytest.raises(mc.MT5Timeout):
        _hang()
    assert mc.sdk_worker_snapshot()[0] == 1
    deadline = time.monotonic() + PROMPT_SECONDS
    while mc.sdk_worker_snapshot()[0] and time.monotonic() < deadline:
        time.sleep(0.1)
    assert mc.sdk_worker_snapshot() == (0, None)


def test_the_reconnect_after_a_terminal_restart_does_not_wait_for_a_stuck_call(sdk_calls):
    mc.m(mt5.initialize, path="x")
    with pytest.raises(mc.MT5Timeout):
        _hang()
    assert mc.init_mt5(allow_wedged=True) is True
    assert mc.m(mt5.terminal_info).connected


def _lose_the_process():
    with pytest.raises(mc.MT5Timeout, match="ended during order_send"):
        mc.m(mt5.order_send, symbol=HANGING_SYMBOL, volume=1)


def test_a_new_process_connects_to_the_terminal_before_its_first_call(sdk_calls):
    mc.m(mt5.initialize, path="x")
    _lose_the_process()
    assert mc.m(mt5.terminal_info).connected
    assert sdk_calls() == ["initialize", "order_send", "initialize", "terminal_info"]


def test_a_new_process_stays_disconnected_after_a_shutdown(sdk_calls):
    mc.m(mt5.initialize, path="x")
    mc.m(mt5.shutdown)
    _lose_the_process()
    assert mc.m(mt5.terminal_info) is None


def test_ping_answers_while_a_call_is_stuck(sdk_calls):
    mc.m(mt5.last_error)
    errors = []

    def _stuck():
        try:
            _hang(timeout=4)
        except mc.MT5Timeout as error:
            errors.append(error)

    caller = threading.Thread(target=_stuck)
    caller.start()
    time.sleep(1)
    started = time.monotonic()
    reply = app.test_client().get("/ping").get_json()
    assert time.monotonic() - started < 1
    assert reply["sdk_threads_alive"] == 1
    assert reply["sdk_oldest_alive_s"] > 0
    caller.join(PROMPT_SECONDS)
    assert len(errors) == 1


def test_an_order_whose_process_dies_is_not_sent_again(sdk_calls):
    with pytest.raises(mc.MT5Timeout, match="ended during order_send"):
        mc.m(mt5.order_send, symbol=HANGING_SYMBOL, volume=1)
    assert mc.m(mt5.last_error) == (-10004, "No IPC connection")
    assert sdk_calls().count("order_send") == 1


def test_a_process_that_cannot_start_is_reported_as_not_sent(sdk_calls, monkeypatch, tmp_path):
    (tmp_path / "MetaTrader5.py").write_text("raise ImportError('no SDK here')\n", encoding="utf-8")
    working_path = os.environ["PYTHONPATH"]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(tmp_path), working_path]))
    mc.stop_sdk_process()
    mc.use_sdk_process()
    with pytest.raises(mc.MT5Wedged, match="did not start"):
        mc.m(mt5.terminal_info)
    monkeypatch.setenv("PYTHONPATH", working_path)
    assert mc.m(mt5.terminal_info) is None


@pytest.mark.parametrize(("name", "timeout"), [("order_send", 50), ("terminal_info", 30)])
def test_an_order_gets_longer_than_other_calls(monkeypatch, name, timeout):
    seen = []
    monkeypatch.setattr(
        mc, "_run_with_timeout", lambda _fn, timeout, **_kwargs: seen.append(timeout))
    mc.m(getattr(mt5, name))
    assert seen == [timeout]
