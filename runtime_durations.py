"""Duration settings shared by the API, nginx generator and MCP unifier."""

import logging
import math
import re
from collections.abc import Mapping

CALENDAR_COLD_WAIT_DEFAULT_SECONDS = 40
CALENDAR_LIVE_POLL_DEFAULT_SECONDS = 10
# Allow the terminal time to serialize before MCP gives up, then leave the
# proxy time to return the unified MCP response.
CALENDAR_RESPONSE_MARGIN_SECONDS = 30
_log = logging.getLogger(__name__)

_DURATION_RE = re.compile(
    r"^\s*(?P<sign>[+-])?\s*"
    r"(?:(?P<d>\d+(?:\.\d+)?)\s*d)?\s*"
    r"(?:(?P<h>\d+(?:\.\d+)?)\s*h)?\s*"
    r"(?:(?P<m>\d+(?:\.\d+)?)\s*m)?\s*"
    r"(?:(?P<s>\d+(?:\.\d+)?)\s*s)?\s*$",
    re.IGNORECASE,
)


def parse_duration_to_seconds(value):
    """Parse '3d', '3h', '3h30m', '-2h', '90m', '0' into integer seconds.

    Bare numbers (e.g. '3' or '3.5' or 3) are interpreted as HOURS for
    convenience — most brokers run on whole-hour offsets.
    """
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        f = float(value)
        if not math.isfinite(f):
            raise ValueError(f"Invalid duration: {value!r}. Must be finite.")
        return int(round(f * 3600))
    s = str(value).strip()
    if not s:
        return 0
    # Bare number → hours.
    try:
        f = float(s)
    except ValueError:
        f = None
    if f is not None:
        if not math.isfinite(f):
            raise ValueError(f"Invalid duration: {value!r}. Must be finite.")
        return int(round(f * 3600))
    m = _DURATION_RE.match(s)
    if not m or not (m.group("d") or m.group("h") or m.group("m") or m.group("s")):
        raise ValueError(
            f"Invalid duration: {value!r}. "
            "Use '3d', '3h', '3h30m', '-2h', '90m', or a bare number (hours)."
        )
    d = float(m.group("d") or 0)
    h = float(m.group("h") or 0)
    minutes = float(m.group("m") or 0)
    secs = float(m.group("s") or 0)
    total = d * 86400 + h * 3600 + minutes * 60 + secs
    # The unit path needs the same finiteness guard as the bare-number paths:
    # the regex accepts arbitrarily many digits, so a ~400-digit hours value
    # makes float() return inf and int(round(inf)) raise an uncaught
    # OverflowError — a 500 where the caller should get a 400.
    if not math.isfinite(total):
        raise ValueError(f"Invalid duration: {value!r}. Must be finite.")
    if m.group("sign") == "-":
        total = -total
    return int(round(total))


def _calendar_seconds(config: Mapping, key: str, default: int, minimum: int) -> int:
    block = config.get("calendar")
    raw = block.get(key) if isinstance(block, Mapping) else None
    if raw is None:
        return default
    text = str(raw).strip()
    try:
        if re.fullmatch(r"[+-]?\d+", text):
            seconds = int(text)
        elif text and text[-1].lower() in "dhms":
            seconds = parse_duration_to_seconds(text)
        else:
            seconds = None
    except (ValueError, OverflowError):
        seconds = None
    if seconds is not None and seconds >= minimum:
        return seconds
    _log.warning(
        "invalid calendar.%s: expected a duration of at least %ss; using %ss",
        key, minimum, default,
    )
    return default


def calendar_wait_seconds(config: Mapping) -> int:
    return _calendar_seconds(config, "cold_wait_timeout", CALENDAR_COLD_WAIT_DEFAULT_SECONDS, 0)


def calendar_live_poll_seconds(config: Mapping) -> int:
    return _calendar_seconds(config, "live_poll_interval", CALENDAR_LIVE_POLL_DEFAULT_SECONDS, 1)
