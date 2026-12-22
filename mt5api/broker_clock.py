"""The broker server's UTC offset, static or measured from live ticks.

MT5 stamps ticks, bars, orders and deals with the broker server's wall clock
disguised as unix seconds. Most brokers move that clock twice a year, so a
static `utc_offset` is an hour wrong for half the year. With `utc_offset: auto`
this module works the offset out instead:

- The reference clock is the Docker host, read from the HTTP `Date` header of
  the wickworks sidecar, because the guest's own clock is only as good as its
  last time sync (Windows' internet sync fails in the VM). The guest clock is
  the fallback, and the status says which one was used.
- A measurement runs only while the terminal is connected to its trade
  server, reads the latest tick of a few busy near-24h symbols and rounds
  `tick time - reference UTC` to 30 minutes.
- Only fresh readings vote: the symbol's tick moved since the previous
  measurement and lands close to a whole step. A closed market's last tick
  fails the first test even when its age happens to be a whole number of
  steps, which the second test alone cannot see (see decide).
- `decide` accepts a value inside +-14 h that the fresh symbols agree on. A
  change from a known value needs CONFIRMATIONS_FOR_CHANGE readings in a row
  when it is one daylight saving step and CONFIRMATIONS_FOR_OTHER_JUMPS for
  any other jump, so one odd reading never shifts every timestamp and a wrong
  saved value still gives way.
- The accepted value is saved next to the terminal and loaded on the next
  start, so a restart on a weekend keeps the right value until the market
  opens.

The current offset is kept for live operations. Historical reads use a
configured clock or a rule fitted to raw hourly FX bars.
"""

from __future__ import annotations

import email.utils
import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from mt5api.config import (
    BROKER_CLOCK_CONFIG_VALID,
    BROKER_CLOCK_RULE,
    BROKER_OFFSET_PERIODS,
    TERMINAL_DIR,
    UTC_OFFSET_AUTO,
    UTC_OFFSET_SECONDS,
    WICKWORKS_URL,
)
from mt5api.clock_rules import Clock, ClockRule, DAY, HOUR, fit_clock
from mt5api.logger import log

# Broker offsets are whole hours almost everywhere and half hours at most, so
# readings round to this step.
OFFSET_STEP_SECONDS = 1800
# A fresh tick lands this close to a whole step: request latency plus the
# reference clock's one-second resolution plus normal quote gaps. A tick from
# a closed market is minutes to days old and usually misses it, but one in
# three such ages lands within it by chance, so a tick must also have moved
# since the previous measurement to count as fresh.
MAX_RESIDUAL_SECONDS = 300
# Real offsets run from UTC-12 to UTC+14.
MAX_ABS_OFFSET_SECONDS = 14 * 3600
# The size of a daylight saving step.
DST_STEP_SECONDS = 3600
# Readings in a row that must agree before a known value changes by one DST step.
CONFIRMATIONS_FOR_CHANGE = 2
# Readings in a row that must agree before any other jump is accepted, so a
# wrong saved value cannot stick forever.
CONFIRMATIONS_FOR_OTHER_JUMPS = 3
# Symbols that quote almost around the clock; the first matches the broker
# lists (with any suffix) are measured. Two agreeing is the normal bar.
MEASURE_SYMBOL_PREFIXES = ("EURUSD", "GBPUSD", "USDJPY", "BTCUSD", "XAUUSD")
MIN_AGREEING_SYMBOLS = 2
# How often the measuring thread runs. A measurement is a handful of tick
# reads under the SDK lock, so every few minutes costs nothing and picks up a
# broker's clock change within minutes of the weekly open.
MEASURE_INTERVAL_SECONDS = 300
# Until the first good reading, try again sooner (the terminal may still be
# logging in).
RETRY_INTERVAL_SECONDS = 60
# The reference clock request must not hold up a measurement.
REFERENCE_TIMEOUT_SECONDS = 3
STATE_BASENAME = "broker_utc_offset.json"
FX_REFERENCE_PREFIXES = MEASURE_SYMBOL_PREFIXES[:3]
# Four years and a margin, so a tie on the last year has older weekends to use.
FIT_HISTORY_BARS = 1500 * DAY // HOUR

MODE_STATIC = "static"
MODE_AUTO = "auto"
STATUS_STATIC = "static"
STATUS_SAVED = "saved"
STATUS_FALLBACK = "fallback"
STATUS_MEASURED = "measured"
CLOCK_HOST = "host"
CLOCK_VM = "vm"


@dataclass(frozen=True)
class Reading:
    """One symbol's `tick time - reference UTC`, and whether its tick moved
    since the previous measurement (a closed market's tick never does)."""

    symbol: str
    offset: float
    moved: bool


@dataclass
class History:
    """Readings that were not applied yet, for the confirmation rules."""

    pending: int | None = None
    count: int = 0
    log: list = field(default_factory=list)


_lock = threading.Lock()
_offset: int = UTC_OFFSET_SECONDS
_status: str = STATUS_STATIC
_measured_at: float | None = None
_clock: str | None = None
_last_error: str | None = None
_history = History()
# Each measured symbol's tick time_msc at the previous measurement, to tell a
# live tick from a frozen one. Cleared while the terminal is not connected, so
# the jump from cached quotes to the server's on reconnect is not "moving".
_last_ticks: dict[str, int] = {}
_detected_clock: Clock | None = None


def offset_seconds() -> int:
    """The broker's current UTC offset in seconds."""
    return _offset


def historical_clock() -> Clock:
    if not BROKER_CLOCK_CONFIG_VALID:
        return Clock(None)
    if BROKER_CLOCK_RULE is not None:
        return Clock(BROKER_CLOCK_RULE, BROKER_OFFSET_PERIODS)
    if not UTC_OFFSET_AUTO:
        rule = None if BROKER_OFFSET_PERIODS else ClockRule(offset_seconds())
        return Clock(rule, BROKER_OFFSET_PERIODS)
    with _lock:
        detected = _detected_clock
        if detected is None:
            return Clock(None, BROKER_OFFSET_PERIODS)
        return Clock(detected.rule, BROKER_OFFSET_PERIODS, detected.verified_from)


def snapshot() -> dict:
    """What GET /terminal reports about the offset."""
    with _lock:
        return {
            "broker_utc_offset_hours": _offset / 3600.0,
            "broker_utc_offset_seconds": _offset,
            "broker_utc_offset_mode": MODE_AUTO if UTC_OFFSET_AUTO else MODE_STATIC,
            "broker_utc_offset_status": _status,
            "broker_utc_offset_measured_at": _measured_at,
            "broker_utc_offset_clock": _clock,
            "broker_utc_offset_error": _last_error,
            "broker_clock_rule": (
                {
                    "standard_offset_seconds": rule.base,
                    "dst": rule.dst,
                }
                if (rule := BROKER_CLOCK_RULE or (_detected_clock and _detected_clock.rule))
                else None
            ),
            "broker_clock_verified_from": _detected_clock.verified_from if _detected_clock else None,
        }


def state_path() -> str:
    return os.path.join(TERMINAL_DIR, STATE_BASENAME)


def _load_saved(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        value = int(data["offset_seconds"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if abs(value) > MAX_ABS_OFFSET_SECONDS or value % OFFSET_STEP_SECONDS:
        log.warning("Ignoring saved broker UTC offset %r in %s", value, path)
        return None
    return value


def _save(path: str, value: int, measured_at: float, clock: str) -> None:
    """Write the accepted value atomically. Best effort: a failed save only
    costs the next start its head start."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"offset_seconds": value, "measured_at": measured_at, "clock": clock}, fh)
        os.replace(tmp, path)
    except OSError as err:
        log.warning("Could not save the broker UTC offset to %s: %s", path, err)


def init(path: str | None = None) -> None:
    """Set the starting value: the static offset, or for auto the saved value,
    else 0 until the first measurement."""
    global _offset, _status
    with _lock:
        if not UTC_OFFSET_AUTO:
            _offset, _status = UTC_OFFSET_SECONDS, STATUS_STATIC
            return
        saved = _load_saved(path or state_path())
        if saved is None:
            _offset, _status = 0, STATUS_FALLBACK
            log.warning("Broker UTC offset is auto and nothing is saved yet; "
                        "using 0 until the first measurement.")
            return
        _offset, _status = saved, STATUS_SAVED
        log.info("Broker UTC offset is auto; starting from the saved %+.1fh.", saved / 3600)


def reference_utc_delta(url: str = WICKWORKS_URL,
                        timeout: float = REFERENCE_TIMEOUT_SECONDS) -> tuple[float, str]:
    """Seconds to add to the guest clock to get host UTC, and which clock that is.

    The host's time comes from the `Date` header of a HEAD request to the
    wickworks sidecar, which runs on the Docker host. The header has one-second
    resolution and is truncated, so half a second is added, and the request's
    midpoint stands for the moment it was taken. Falls back to the guest clock
    (delta 0) when the sidecar does not answer or sends no usable header."""
    try:
        request = urllib.request.Request(url, method="HEAD")
        before = time.time()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                header = resp.headers.get("Date")
        except urllib.error.HTTPError as err:
            # Any HTTP answer carries the server's Date, and wickworks answers
            # a HEAD on its root with 405.
            header = err.headers.get("Date")
        after = time.time()
    except Exception as err:  # noqa: BLE001 - any failure falls back to the guest clock
        log.debug("Reference clock unavailable (%s); using the guest clock.", err)
        return 0.0, CLOCK_VM
    try:
        host = email.utils.parsedate_to_datetime(header).timestamp() + 0.5
    except (TypeError, ValueError):
        return 0.0, CLOCK_VM
    return host - (before + after) / 2, CLOCK_HOST


def round_offset(raw: float) -> int:
    return int(round(raw / OFFSET_STEP_SECONDS)) * OFFSET_STEP_SECONDS


def _is_fresh(reading: float, moved: bool) -> bool:
    return moved and abs(reading - round_offset(reading)) <= MAX_RESIDUAL_SECONDS


def decide(readings: list[float], current: int, status: str,
           history: History, moved: list[bool] | None = None) -> tuple[int | None, str]:
    """Pick the offset a set of raw readings supports, or None with the reason.

    `readings` are `tick time - reference UTC` in seconds, one per symbol;
    `moved` says per reading whether that tick moved since the previous
    measurement (None: all did). Updates `history` for the confirmation rules.

    Stale readings are dropped before anything is counted, so a closed
    market cannot outvote a live one: on a weekend the forex and metal ticks
    are a day old and only crypto is fresh. One fresh reading is still used,
    because on a weekend that is all there is and a wrong saved value must be
    able to recover, but it is never a first measurement shortcut and never
    changes a known value without the usual run of confirmations. Two or more
    fresh readings must agree, as before.

    The residual test alone is not enough: a tick that is a whole number of
    30-minute steps old lands on a step too. Two hours after a Friday close a
    UTC+2 broker's last ticks read as 0, all agree, and that 0 was once saved.
    Hence the `moved` test."""
    if not readings:
        return None, "no ticks"
    if moved is None:
        moved = [True] * len(readings)
    fresh = [r for r, mv in zip(readings, moved, strict=True) if _is_fresh(r, mv)]
    if not fresh:
        return None, "stale ticks (market closed?)"
    candidate = round_offset(max(fresh))
    if abs(candidate) > MAX_ABS_OFFSET_SECONDS:
        return None, "reading outside +-14h"
    single = len(fresh) == 1
    agreeing = sum(1 for r in fresh if round_offset(r) == candidate)
    if not single and agreeing < MIN_AGREEING_SYMBOLS:
        return None, "symbols disagree"

    if candidate == current and status in (STATUS_MEASURED, STATUS_SAVED, STATUS_STATIC):
        history.pending, history.count = None, 0
        return candidate, "unchanged"
    if status == STATUS_FALLBACK and not single:
        history.pending, history.count = None, 0
        return candidate, "first measurement"

    if candidate == history.pending:
        history.count += 1
    else:
        history.pending, history.count = candidate, 1
    needed = (CONFIRMATIONS_FOR_CHANGE if abs(candidate - current) == DST_STEP_SECONDS
              else CONFIRMATIONS_FOR_OTHER_JUMPS)
    if history.count < needed:
        return None, f"change to {candidate:+d}s seen {history.count}/{needed} times"
    history.pending, history.count = None, 0
    return candidate, "changed"


def _measure_symbols(mt5, call) -> list[str]:
    """The shortest broker name for each preferred prefix that exists."""
    found = []
    # The group filter keeps this to a few symbols on brokers that list thousands.
    group = ",".join(f"*{prefix}*" for prefix in MEASURE_SYMBOL_PREFIXES)
    symbols = call(mt5.symbols_get, group=group) or ()
    names = [s.name for s in symbols if getattr(s, "name", None)]
    for prefix in MEASURE_SYMBOL_PREFIXES:
        matches = sorted((n for n in names if n.upper().startswith(prefix)), key=len)
        if matches:
            found.append(matches[0])
    return found


def read_offsets(mt5, call, delta: float,
                 last_ticks: dict[str, int] | None = None) -> list[Reading]:
    """`tick time - reference UTC` for each measured symbol with a tick.

    `last_ticks` holds each symbol's tick time_msc from the previous call and
    is updated in place; a symbol absent from it counts as not moved."""
    if last_ticks is None:
        last_ticks = {}
    readings = []
    for name in _measure_symbols(mt5, call):
        call(mt5.symbol_select, name, True)
        tick = call(mt5.symbol_info_tick, name)
        stamp = int(getattr(tick, "time_msc", 0) or 0)
        if not stamp:
            stamp = int(getattr(tick, "time", 0) or 0) * 1000
        if stamp <= 0:
            continue
        previous = last_ticks.get(name)
        last_ticks[name] = stamp
        moved = previous is not None and stamp > previous
        readings.append(Reading(name, stamp / 1000.0 - (time.time() + delta), moved))
    return readings


def _describe(readings: list[Reading]) -> str:
    """Readings for the log: symbol, rounded offset, and `frozen` for a tick
    that did not move."""
    return "[" + ", ".join(
        f"{r.symbol} {round(r.offset):+d}{'' if r.moved else ' frozen'}" for r in readings
    ) + "]"


def _connected(mt5, call) -> bool:
    """Whether the terminal is connected to its trade server
    (TERMINAL_CONNECTED). A terminal still starting or reconnecting can answer
    symbol_info_tick with cached quotes, which are no measurement."""
    info = call(mt5.terminal_info)
    return bool(getattr(info, "connected", False))


def apply(value: int, reason: str, clock: str, path: str | None = None,
          readings: str = "") -> None:
    """Make an accepted measurement current and save it. Only measure_once
    calls this, and only with a value decide() accepted from fresh readings;
    every save is logged with those readings so a wrong value can be traced."""
    global _offset, _status, _measured_at, _clock, _last_error, _detected_clock
    now = time.time()
    with _lock:
        old = _offset
        _offset, _status, _measured_at, _clock, _last_error = (
            value, STATUS_MEASURED, now, clock, None)
        if _detected_clock is not None and _detected_clock.offset_at(int(now)) != value:
            _detected_clock = None
    if value != old:
        log.warning("Broker UTC offset changed: %+.1fh -> %+.1fh (%s, %s clock)",
                    old / 3600, value / 3600, reason, clock)
    target = path or state_path()
    log.info("Broker UTC offset %+ds saved to %s (%s; readings %s, %s clock)",
             value, target, reason, readings, clock)
    _save(target, value, now, clock)


def _reject(reason: str, readings: str, clock: str) -> None:
    global _last_error
    with _lock:
        _last_error = reason
    log.info("Broker UTC offset not updated: %s (readings %s, %s clock)",
             reason, readings, clock)


def measure_once() -> None:
    """One measurement under the SDK lock, applied when decide() accepts it."""
    import MetaTrader5 as mt5

    from mt5api.mt5client import ensure_initialized, m, session

    delta, clock = reference_utc_delta()
    with session(bypass_queue_cap=True):
        if not ensure_initialized():
            _last_ticks.clear()
            return _reject("terminal not initialized", "[]", clock)
        if not _connected(mt5, m):
            _last_ticks.clear()
            return _reject("terminal not connected to its trade server", "[]", clock)
        readings = read_offsets(mt5, m, delta, _last_ticks)
    described = _describe(readings)
    with _lock:
        current, status = _offset, _status
    value, reason = decide([r.offset for r in readings], current, status, _history,
                           [r.moved for r in readings])
    if value is None:
        return _reject(reason, described, clock)
    apply(value, reason, clock, readings=described)


def _loop() -> None:
    while True:
        try:
            measure_once()
            _fit_history_once()
        except Exception:  # noqa: BLE001 - never kill the measuring thread
            log.exception("Broker UTC offset measurement failed")
        with _lock:
            measured = _status == STATUS_MEASURED and _last_error is None
        time.sleep(MEASURE_INTERVAL_SECONDS if measured else RETRY_INTERVAL_SECONDS)


def _fit_history_once() -> None:
    global _detected_clock
    if not BROKER_CLOCK_CONFIG_VALID or BROKER_CLOCK_RULE is not None:
        return
    with _lock:
        if _detected_clock is not None or _status != STATUS_MEASURED:
            return
        offset = _offset
    import MetaTrader5 as mt5

    from mt5api.mt5client import ensure_initialized, m, session

    delta, _ = reference_utc_delta()
    with session(bypass_queue_cap=True):
        if not ensure_initialized():
            return
        info = m(mt5.terminal_info)
        if not getattr(info, "connected", False):
            return
        limit = int(getattr(info, "maxbars", 0) or FIT_HISTORY_BARS)
        if limit <= 1:
            return
        names = _measure_symbols(mt5, m)
        name = next((name for name in names if name.upper().startswith(FX_REFERENCE_PREFIXES)), None)
        if name is None or not m(mt5.symbol_select, name, True):
            log.info("Broker clock detection waiting for an FX reference symbol")
            return
        rates = m(mt5.copy_rates_from_pos, name, mt5.TIMEFRAME_H1, 1, min(FIT_HISTORY_BARS, limit - 1))
    if rates is None or len(rates) == 0:
        log.info("Broker clock detection waiting for hourly history on %s", name)
        return
    detected = fit_clock([int(row[0]) for row in rates], int(time.time() + delta), offset)
    if detected is None:
        log.info("Broker clock detection found no unique historical rule on %s", name)
        return
    with _lock:
        if _offset != offset:
            return
        _detected_clock = detected
    log.info("Broker clock detected on %s: %s", name, detected.rule)


def start() -> None:
    """Start measuring in the background when the offset is auto."""
    if not UTC_OFFSET_AUTO:
        return
    threading.Thread(target=_loop, daemon=True, name="broker-utc-offset").start()
    log.info("Broker UTC offset is auto: measuring every %ds.", MEASURE_INTERVAL_SECONDS)


init()
