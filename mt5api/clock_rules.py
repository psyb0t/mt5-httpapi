"""Broker wall-clock rules and conversion independent of the host timezone."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Callable, Iterable, TypeVar
from zoneinfo import ZoneInfo

HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
DST_ZONES = {
    "us": "America/New_York",
    "eu": "Europe/Athens",
    "au": "Australia/Sydney",
}
STANDARD = "none"
NAMED_RULES = {
    "ny7": (2, "us"),
    "eu_dst": (2, "eu"),
    "uk": (0, "eu"),
    "us_eastern": (-5, "us"),
    "sydney": (10, "au"),
    "utc": (0, STANDARD),
}
MIN_OFFSET_HOURS = -12
MAX_OFFSET_HOURS = 14
MAX_QUERY_SECONDS = 200 * 366 * DAY
WEEKEND_GAP = 40 * HOUR
MAX_WEEKEND_EDGE = 12 * HOUR
MIN_WEEKS = 30
MAX_WEEKS = 52
# Older weekends, read only to break a tie between rules on the last MAX_WEEKS.
MAX_TIE_BREAK_WEEKS = 4 * MAX_WEEKS
MATCH_PERCENT = 80
TIE_PERCENT = 2
PERCENT = 100
FX_CLOSE_HOUR = 17
NY_TO_FX_DAY = 7 * HOUR
SATURDAY = 5
CHRISTMAS_EVE = (12, 24)
NEW_YEARS_DAY = (1, 1)
FIT_LOOKAHEAD = 5 * DAY
MILLISECONDS_PER_SECOND = 1000
Row = TypeVar("Row")


class ClockUnavailable(Exception):
    """The broker's historical offset cannot be established."""


class InvalidClockRange(ValueError):
    """The requested range exceeds supported calendar bounds."""


class IncompleteClockRead(Exception):
    """MT5 failed to read one segment of a historical query."""


def utc_datetime(seconds: int) -> datetime:
    try:
        return datetime.fromtimestamp(seconds, timezone.utc)
    except (ValueError, OSError, OverflowError) as err:
        raise InvalidClockRange from err


@lru_cache(maxsize=len(DST_ZONES))
def _zone(dst: str) -> ZoneInfo:
    return ZoneInfo(DST_ZONES[dst])


@dataclass(frozen=True)
class OffsetSpan:
    start: int
    end: int
    offset: int


@dataclass(frozen=True)
class ClockRule:
    base: int
    dst: str = STANDARD

    def offset_at(self, utc: int) -> int:
        if self.dst == STANDARD:
            return self.base
        daylight = utc_datetime(utc).astimezone(_zone(self.dst)).dst()
        return self.base + (HOUR if daylight else 0)

    def spans(self, start: int, end: int) -> list[OffsetSpan]:
        if end - start > MAX_QUERY_SECONDS:
            raise InvalidClockRange
        utc_datetime(start)
        utc_datetime(end)
        if self.dst == STANDARD:
            return [OffsetSpan(start, end, self.base)]
        offset = self.offset_at(start)
        left = start
        spans = []
        # The supported seasonal rules have at most one switch in a week.
        while left < end:
            right = min(left + WEEK, end)
            next_offset = self.offset_at(right)
            if next_offset != offset:
                lo, hi = left, right
                while hi - lo > 1:
                    middle = (lo + hi) // 2
                    if self.offset_at(middle) == offset:
                        lo = middle
                    else:
                        hi = middle
                spans.append(OffsetSpan(start, hi - 1, offset))
                start, offset = hi, next_offset
            left = right
        return [*spans, OffsetSpan(start, end, offset)]


@dataclass(frozen=True)
class Clock:
    rule: ClockRule | None
    periods: tuple[OffsetSpan, ...] = ()
    verified_from: int | None = None

    def spans(self, start: int, end: int) -> list[OffsetSpan]:
        if start > end:
            return []
        result = []
        cursor = start
        for period in self.periods:
            if period.end < cursor:
                continue
            if period.start > end:
                break
            if cursor < period.start:
                result.extend(self._rule_spans(cursor, period.start - 1))
            right = min(period.end, end)
            result.append(OffsetSpan(max(cursor, period.start), right, period.offset))
            cursor = right + 1
        if cursor <= end:
            result.extend(self._rule_spans(cursor, end))
        return result

    def _rule_spans(self, start: int, end: int) -> list[OffsetSpan]:
        if self.rule is None or (self.verified_from is not None and start < self.verified_from):
            raise ClockUnavailable
        return self.rule.spans(start, end)

    def offset_at(self, utc: int) -> int:
        for period in self.periods:
            if period.start <= utc <= period.end:
                return period.offset
        if self.rule is None or (self.verified_from is not None and utc < self.verified_from):
            raise ClockUnavailable
        return self.rule.offset_at(utc)

    def _instants(self, wall: int) -> list[int]:
        """Every UTC second the broker's clock showed as wall, oldest first."""
        offsets = {period.offset for period in self.periods}
        if self.rule is not None:
            offsets.add(self.rule.base)
            if self.rule.dst != STANDARD:
                offsets.add(self.rule.base + HOUR)
        possible = []
        for offset in offsets:
            candidate = wall - offset
            try:
                actual = self.offset_at(candidate)
            except ClockUnavailable:
                continue
            if offset == actual:
                possible.append(candidate)
        return sorted(possible)

    def to_utc(self, wall: int) -> int:
        possible = self._instants(wall)
        if len(possible) != 1:
            raise ClockUnavailable
        return possible[0]

    def to_utc_ms(self, wall: int) -> int:
        seconds, milliseconds = divmod(int(wall), MILLISECONDS_PER_SECOND)
        return self.to_utc(seconds) * MILLISECONDS_PER_SECOND + milliseconds

    # A count request gives the SDK one broker wall-clock anchor. When the clock
    # goes back, an hour of wall time repeats, so an anchor inside it is moved
    # to the edge that covers every row on the requested side. A row that really
    # falls in the repeated hour is still refused by to_utc.
    def forward_anchor(self, utc: int) -> datetime:
        """Lowest wall time the broker's clock shows at or after utc."""
        last = self._instants(utc + self.offset_at(utc))[-1]
        return utc_datetime(min(span.start + span.offset for span in self.spans(utc, last)))

    def backward_anchor(self, utc: int) -> datetime:
        """Highest wall time the broker's clock shows at or before utc."""
        first = self._instants(utc + self.offset_at(utc))[0]
        return utc_datetime(max(span.end + span.offset for span in self.spans(first, utc)))

    def fetch_range(
        self, start: int, end: int,
        fetch: Callable[[datetime, datetime], Iterable[Row] | None],
        wall_time: Callable[[Row], int] | None = None,
    ) -> list[Row] | None:
        spans = self.spans(start, end)
        result = []
        for span in spans:
            left, right = span.start + span.offset, span.end + span.offset
            rows = fetch(utc_datetime(left), utc_datetime(right))
            if rows is None:
                if len(spans) == 1:
                    return None
                raise IncompleteClockRead
            # Some MT5 builds return the first available bar for a window
            # entirely before their history.
            if wall_time is None:
                result.extend(rows)
            else:
                result.extend(row for row in rows if left <= wall_time(row) <= right)
        return result


def parse_rule(name: str) -> ClockRule:
    base, dst = NAMED_RULES[name]
    return ClockRule(base * HOUR, dst)


def _ny7_offset(utc: int) -> int:
    ny = utc_datetime(utc).astimezone(_zone("us"))
    return int(ny.utcoffset().total_seconds()) + NY_TO_FX_DAY


def _weekend_readings(times: list[int]) -> list[tuple[int, int]]:
    readings = []
    for last, first in zip(times, times[1:]):
        if first - last <= WEEKEND_GAP:
            continue
        close = last + HOUR
        day = utc_datetime(close).replace(hour=0, minute=0, second=0, microsecond=0)
        saturday = day - timedelta(days=(day.weekday() - SATURDAY) % 7)
        if close - int(saturday.timestamp()) > WEEK // 2:
            saturday += timedelta(days=7)
        friday = saturday - timedelta(days=1)
        if friday.month == CHRISTMAS_EVE[0] and friday.day >= CHRISTMAS_EVE[1]:
            continue
        if (friday.month, friday.day) == NEW_YEARS_DAY:
            continue
        close_edge = close - int(saturday.timestamp())
        open_edge = first - int(saturday.timestamp()) - 2 * DAY
        if max(abs(close_edge), abs(open_edge)) > MAX_WEEKEND_EDGE or close_edge < 0 < open_edge:
            continue
        ny_close = friday.replace(hour=FX_CLOSE_HOUR, tzinfo=_zone("us"))
        readings.append((int(ny_close.timestamp()), min(close_edge, 0) or max(open_edge, 0)))
    return readings[-MAX_TIE_BREAK_WEEKS:]


def _relative(readings: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return [(utc, _ny7_offset(utc) + edge) for utc, edge in readings]


def _hits(rule: ClockRule, readings: list[tuple[int, int]]) -> int:
    return sum(rule.offset_at(utc) == offset for utc, offset in readings)


def _leaders(rules: list[ClockRule], readings: list[tuple[int, int]]) -> list[ClockRule]:
    """The rules within TIE_PERCENT of the best one, best first."""
    scored = sorted(((_hits(rule, readings), rule) for rule in rules),
                    key=lambda match: match[0], reverse=True)
    best = scored[0][0]
    return [rule for hits, rule in scored
            if (best - hits) * PERCENT <= TIE_PERCENT * len(readings)]


def _agree(rules: list[ClockRule], start: int, end: int) -> bool:
    expected = rules[0].spans(start, end)
    return all(rule.spans(start, end) == expected for rule in rules[1:])


def fit_clock(times: list[int], now: int, live_offset: int) -> Clock | None:
    history = _weekend_readings(times)
    readings = history[-MAX_WEEKS:]
    if len(readings) < MIN_WEEKS:
        return None
    relative = _relative(readings)
    matches = []
    for hours in range(MIN_OFFSET_HOURS, MAX_OFFSET_HOURS + 1):
        for dst in (STANDARD, *DST_ZONES):
            rule = ClockRule(hours * HOUR, dst)
            if rule.offset_at(now) != live_offset:
                continue
            if _hits(rule, relative) * PERCENT >= MATCH_PERCENT * len(relative):
                matches.append(rule)
    if not matches:
        return None
    start = relative[0][0]
    end = now + FIT_LOOKAHEAD
    leaders = _leaders(matches, relative)
    if not _agree(leaders, start, end):
        leaders = _leaders(leaders, _relative(history))
        if not _agree(leaders, start, end):
            return None
    return Clock(leaders[0], verified_from=start)
