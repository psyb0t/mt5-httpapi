"""Shared query timestamps expressed in UTC."""

from datetime import datetime, timezone


def parse_anchor(s: str | None) -> int | None:
    """Parse a `from`/`to` query value into real-UTC unix seconds.

    Accepted forms:
      - bare integer seconds (may be negative)
      - 'YYYY_MM_DD_HH_MM_SS' — explicit datetime, interpreted as real UTC
      - 'YYYY_MM_DD' — date only, time defaults to 00:00:00 UTC

    Returns int unix seconds, or None on parse failure.
    """
    if s is None:
        return None
    s = str(s).strip()
    if not s:
        return None
    # Bare integer (no underscores — Python's int() accepts '2024_01_15' as
    # a numeric literal with digit separators, which would mis-parse our
    # date format).
    if "_" not in s:
        try:
            return int(s)
        except ValueError:
            pass
    parts = s.split("_")
    try:
        if len(parts) == 6:
            y, mo, d, h, mi, se = (int(p) for p in parts)
            dt = datetime(y, mo, d, h, mi, se, tzinfo=timezone.utc)
        elif len(parts) == 3:
            y, mo, d = (int(p) for p in parts)
            dt = datetime(y, mo, d, tzinfo=timezone.utc)
        else:
            return None
        return int(dt.timestamp())
    except (TypeError, ValueError):
        return None
