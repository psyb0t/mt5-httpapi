"""Apply config.yaml's push notification settings to the running terminal.

MT5 keeps "Enable Push notifications", the MetaQuotes IDs and the two source
boxes only until terminal64.exe restarts (every terminal in the VM starts
with ``/config:``), and the startup config has no keys for them. So the API
sets them in the Options dialog (winnotify) after the API starts, after every
terminal restart it performs, and when the generation watcher in monitor.py
sees a new terminal process. Same lifecycle as the WebRequest re-apply in
webrequest_apply.py.

No GUI call runs while a backtest holds RUN_LOCK: the tester's process runs
from the same terminal64.exe, so the pid lookup would find it.
"""

from __future__ import annotations

import os
import threading
import time

from mt5api import config
from mt5api.chartctl import terminal_pid, winnotify
from mt5api.chartctl import webrequest_apply as wa
from mt5api.chartctl.terminal_pid import TerminalPidError
from mt5api.chartctl.winoptions import OptionsError
from mt5api.logger import log

STATUS_OK = "OK"
CODE_INTERNAL = "internal_error"

_ATTEMPTS = 3
_RETRY_SECONDS = 15
_BACKTEST_POLL_SECONDS = 30
# Waits this much longer than the WebRequest re-apply after a start, so the
# two do not queue on the same Options dialog.
_AFTER_WEBREQUEST_SECONDS = 15

_applied_generation: tuple[int, float] | None = None


def available() -> bool:
    """True on Windows, where the terminal's windows can be driven."""
    return os.name == "nt"


def wanted() -> dict | None:
    """This terminal's push settings from config.yaml, or None when off."""
    return config.PUSH_NOTIFICATIONS


def settle_seconds() -> int:
    """How long to wait after a terminal starts before setting push."""
    return wa.gui_settle_seconds() + _AFTER_WEBREQUEST_SECONDS


def is_stale(generation: tuple[int, float] | None) -> bool:
    """The running terminal has push settings to get that it was not given."""
    if generation is None or wanted() is None:
        return False
    return generation != _applied_generation


def apply_now(reason: str) -> tuple[str, dict]:
    """Set the push settings on the running terminal once.

    Returns (status, detail): status "OK" or "FAIL:<code>"; detail is the
    driver's result on OK, else {"error", "diag"}. Never raises."""
    global _applied_generation
    settings = wanted()
    if settings is None:
        return STATUS_OK, {"changed": False}
    try:
        if wa.backtest_running():
            raise OptionsError(
                wa.CODE_BACKTEST_RUNNING,
                "a backtest is running on this terminal; try again after it",
            )
        generation = terminal_pid.find_terminal()
        result = winnotify.apply_push(generation[0], settings)
    except (OptionsError, TerminalPidError) as err:
        log.warning("Push notifications (%s) failed: %s %s", reason, err.code, err.message)
        return f"FAIL:{err.code}", {"error": err.message, "diag": err.diag}
    except Exception:  # noqa: BLE001 - a ctypes or OS failure must not kill the caller
        log.exception("Push notifications (%s) failed unexpectedly", reason)
        return f"FAIL:{CODE_INTERNAL}", {"error": "see the API log", "diag": {}}
    _applied_generation = generation
    log.info(
        "Push notifications (%s): OK ids=%d terminal=%s trade_server=%s changed=%s",
        reason,
        len(result.get(winnotify.FIELD_IDS, [])),
        result.get(winnotify.FIELD_TERMINAL),
        result.get(winnotify.FIELD_TRADE_SERVER),
        result.get("changed"),
    )
    return STATUS_OK, result


# One re-apply thread per API process; a request while one is waiting or
# running asks for one more pass after it.
_lock = threading.Lock()
_running = False
_again: tuple[float, str] | None = None


def pending() -> bool:
    with _lock:
        return _running


def _once(delay_seconds: float, reason: str) -> None:
    time.sleep(delay_seconds)
    attempt = 0
    while attempt < _ATTEMPTS:
        if wa.backtest_running():
            time.sleep(_BACKTEST_POLL_SECONDS)
            continue
        attempt += 1
        status, _detail = apply_now(reason)
        if status == STATUS_OK:
            return
        time.sleep(_RETRY_SECONDS)
    log.warning("Push notifications (%s) gave up after %d attempts", reason, _ATTEMPTS)


def _loop(delay_seconds: float, reason: str) -> None:
    global _running, _again
    while True:
        try:
            _once(delay_seconds, reason)
        except Exception:  # noqa: BLE001 - a daemon thread must log, not die silently
            log.exception("Push notifications re-apply (%s) failed", reason)
        with _lock:
            if _again is None:
                _running = False
                return
            (delay_seconds, reason), _again = _again, None


def reapply_in_background(delay_seconds: float, reason: str) -> None:
    """Set the push settings on a daemon thread after ``delay_seconds``. No-op
    off Windows or when push is off for this terminal."""
    global _running, _again
    if not available() or wanted() is None:
        return
    with _lock:
        if _running:
            _again = (delay_seconds, reason)
            return
        _running = True
    threading.Thread(
        target=_loop, args=(delay_seconds, reason), name="push-reapply", daemon=True
    ).start()
