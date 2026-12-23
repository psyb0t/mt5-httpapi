"""A MetaTrader5 module for the SDK process in tests/test_sdk_process.py.

The real one is Windows only. This one is imported by the real child process, so
the pipes, the kill and the restart are all real. Every call is appended to the
file named by FAKE_SDK_CALLS, across restarts of the process.
"""

import ctypes
import os
from collections import namedtuple

import numpy as np

TerminalInfo = namedtuple("TerminalInfo", "connected build")
TradeRequest = namedtuple("TradeRequest", "symbol volume")
OrderSendResult = namedtuple("OrderSendResult", "retcode request")

HANG_SECONDS = int(os.environ.get("FAKE_SDK_HANG_SECONDS", "60"))
HANGING_SYMBOL = "HANGUSD"

_is_initialized = False


def _record(name):
    with open(os.environ["FAKE_SDK_CALLS"], "a", encoding="utf-8") as calls:
        calls.write(f"{name}\n")


def _hang():
    # PyDLL keeps the global lock during the call, like the real SDK does.
    ctypes.PyDLL(None).sleep(HANG_SECONDS)


def initialize(path=None, **_login):
    global _is_initialized
    _record("initialize")
    _is_initialized = True
    return True


def shutdown():
    global _is_initialized
    _record("shutdown")
    _is_initialized = False


def last_error():
    _record("last_error")
    return (1, "Success") if _is_initialized else (-10004, "No IPC connection")


def terminal_info():
    _record("terminal_info")
    return TerminalInfo(True, 5000) if _is_initialized else None


def symbols_get(group=None):
    _record("symbols_get")
    print("noise on stdout")
    return (TerminalInfo(True, 1), TerminalInfo(False, 2))


def symbol_info(symbol):
    _record("symbol_info")
    raise ValueError(f"bad symbol {symbol}")


def copy_rates_from_pos(symbol, timeframe, start, count):
    _record("copy_rates_from_pos")
    if symbol == HANGING_SYMBOL:
        _hang()
    rates = np.zeros(count, dtype=[("time", "i8"), ("close", "f8")])
    rates["time"] = np.arange(count)
    return rates


def order_send(symbol, volume):
    _record("order_send")
    if symbol == HANGING_SYMBOL:
        os._exit(3)
    return OrderSendResult(10009, TradeRequest(symbol, volume))
