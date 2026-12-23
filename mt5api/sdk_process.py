"""Runs MetaTrader5 SDK calls in a child process.

A call stuck inside the SDK holds Python's global lock, so in the API's own
process no timer fires and nothing else answers until it returns. Here the
caller gives up at its timeout while the child finishes the call. A slow child
is not killed: its replacement would have to reconnect to a terminal that is
still busy, and that hangs too. The caller must hold the MT5 lock: one call at
a time.
"""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from mt5api.logger import log
from mt5api.sdk_wire import decode, read_message, write_message

# Importing the SDK and numpy from a busy disk at boot can take minutes.
START_TIMEOUT = 180
# How often a waiting call checks that the process still exists. A closed pipe
# normally reports it first.
EXIT_CHECK_INTERVAL = 1
KILL_TIMEOUT = 5
# How long a new call waits for an abandoned one to finish before it is refused.
# Short enough that the refusal reaches the client before nginx's 60 s.
ABANDONED_CALL_WAIT = 15

INITIALIZE = "initialize"
SHUTDOWN = "shutdown"
# These calls make, drop or do not need the connection to the terminal.
_CONNECTIONLESS_CALLS = frozenset({INITIALIZE, SHUTDOWN, "last_error"})

_PACKAGE_PARENT = Path(__file__).resolve().parent.parent


class SdkCallTimeout(Exception):
    """The call ran past its timeout. The process is still working on it."""


class SdkProcessExited(Exception):
    """The process ended during the call, so the outcome of the call is unknown."""


class SdkNotReady(Exception):
    """The process is starting or busy with an abandoned call. The call was not sent."""


class _Child:
    """One SDK process and the thread that reads its replies."""

    def __init__(self) -> None:
        self.started_at = time.monotonic()
        self.is_ready = False
        self._is_closed = False
        # Each item is a one-element tuple with a message, or None at the end.
        self._replies: queue.SimpleQueue = queue.SimpleQueue()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "mt5api.sdk_worker"],
            cwd=_PACKAGE_PARENT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(target=self._read_replies, daemon=True, name="mt5-sdk-replies").start()

    def _read_replies(self) -> None:
        with self.process.stdout as stream:
            while True:
                try:
                    message = read_message(stream)
                except (EOFError, OSError):
                    self._replies.put(None)
                    return
                self._replies.put((message,))

    def has_reply(self) -> bool:
        return not self._replies.empty()

    def has_exited(self) -> bool:
        return self._is_closed or self.process.poll() is not None

    def send(self, message: Any) -> None:
        write_message(self.process.stdin, message)

    def receive(self, timeout: float) -> Any:
        """Return the next message. Raises SdkCallTimeout or SdkProcessExited."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0, deadline - time.monotonic())
            try:
                reply = self._replies.get(timeout=min(remaining, EXIT_CHECK_INTERVAL))
            except queue.Empty:
                if not remaining:
                    raise SdkCallTimeout(f"no answer after {timeout:g}s") from None
                if self.has_exited() and self._replies.empty():
                    raise SdkProcessExited(f"exit code {self.process.returncode}") from None
                continue
            if reply is None:
                self._is_closed = True
                raise SdkProcessExited("it closed its pipe")
            return reply[0]

    def kill(self) -> None:
        self.process.kill()
        try:
            self.process.wait(timeout=KILL_TIMEOUT)
        except subprocess.TimeoutExpired:
            log.error("SDK process pid=%d is still there %ds after the kill",
                      self.process.pid, KILL_TIMEOUT)
        try:
            self.process.stdin.close()
        except OSError as error:
            log.info("SDK process pid=%d left an unsent request (%s)", self.process.pid, error)


class SdkProcess:
    """The SDK as this API process sees it, across restarts of the child."""

    def __init__(self, terminal_path: str) -> None:
        self._terminal_path = terminal_path
        self._child: _Child | None = None
        self._is_attached = False
        self._must_attach = False
        # (function name, start time) of a call whose caller gave up on it.
        self._abandoned: tuple[str, float] | None = None

    def start(self) -> None:
        self._child = _Child()
        log.info("SDK process started pid=%d", self._child.process.pid)

    def stop(self) -> None:
        if self._child is not None:
            self._child.kill()
            self._child = None
        self._abandoned = None

    def stuck_call(self) -> tuple[str, float] | None:
        """(name, start time) of the abandoned call while it is still running.

        Takes no lock, so /ping can read it.
        """
        abandoned, child = self._abandoned, self._child
        if abandoned is None or child is None or child.has_reply() or child.has_exited():
            return None
        return abandoned

    def drop_stuck_call(self) -> None:
        """Replace the process if a call is stuck in it.

        Only for after the terminal was killed, when that call may never return.
        """
        if self.stuck_call() is not None:
            self._replace("terminal_restarted")

    def call(self, name: str, args: tuple, kwargs: dict, timeout: float) -> Any:
        """Run one SDK function and return its result, or raise its exception.

        A new process has no connection to the terminal, so the first call after
        a restart connects first. A call is never sent twice: it may be an order.
        """
        self._wait_until_ready(timeout)
        self._finish_abandoned_call()
        if self._must_attach and name not in _CONNECTIONLESS_CALLS:
            self._run(INITIALIZE, (), {"path": self._terminal_path}, timeout)
        return self._run(name, args, kwargs, timeout)

    def _replace(self, reason: str) -> None:
        self._must_attach = self._must_attach or self._is_attached
        self._is_attached = False
        log.warning("Replacing the SDK process reason=%s", reason)
        self.stop()
        self.start()

    def _wait_until_ready(self, timeout: float) -> None:
        if self._child is None:
            self.start()
        elif self._child.has_exited():
            self._replace("exited")
        child = self._child
        if child.is_ready:
            return
        try:
            child.receive(timeout)
        except SdkProcessExited as error:
            raise SdkNotReady(f"the SDK process did not start ({error})") from error
        except SdkCallTimeout as error:
            age = time.monotonic() - child.started_at
            if age > START_TIMEOUT:
                self._replace("start_timeout")
            raise SdkNotReady(f"the SDK process has been starting for {age:.0f}s") from error
        child.is_ready = True

    def _finish_abandoned_call(self) -> None:
        """Wait a little for the abandoned call and drop its answer."""
        if self._abandoned is None:
            return
        name, started_at = self._abandoned
        try:
            is_result, value = self._child.receive(ABANDONED_CALL_WAIT)
        except SdkCallTimeout as error:
            age = time.monotonic() - started_at
            raise SdkNotReady(f"{name} stuck {age:.0f}s") from error
        except SdkProcessExited as error:
            self._replace("exited_during_call")
            raise SdkNotReady(f"the SDK process ended during {name} ({error})") from error
        self._abandoned = None
        log.warning("Dropped the late answer of mt5.%s reason=caller_gave_up age_s=%.0f",
                    name, time.monotonic() - started_at)
        if is_result:
            self._track_connection(name, value)

    def _run(self, name: str, args: tuple, kwargs: dict, timeout: float) -> Any:
        started_at = time.monotonic()
        try:
            self._child.send((name, args, kwargs))
            is_result, value = self._child.receive(timeout)
        except SdkCallTimeout:
            self._abandoned = (name, started_at)
            raise
        except (SdkProcessExited, OSError) as error:
            self._replace("exited_during_call")
            raise SdkProcessExited(f"the SDK process ended during {name} ({error})") from error
        if not is_result:
            raise value
        self._track_connection(name, value)
        return decode(value)

    def _track_connection(self, name: str, value: Any) -> None:
        if name == INITIALIZE and value:
            self._is_attached = True
            self._must_attach = False
        if name == SHUTDOWN:
            self._is_attached = False
            self._must_attach = False
