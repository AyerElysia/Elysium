"""Recurring opportunity windows defined in local civil time."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MINUTES_PER_DAY = 24 * 60
_DAY = timedelta(days=1)
_MINUTE = timedelta(minutes=1)
_WINDOW = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])-([01][0-9]|2[0-4]):([0-5][0-9])")


@dataclass(frozen=True, slots=True)
class WindowSlot:
    """An occurrence of a recurring window, identified by its local start date."""

    key: str
    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class _DailyRange:
    start_minute: int
    end_minute: int

    @classmethod
    def parse(cls, value: str) -> _DailyRange:
        match = _WINDOW.fullmatch(value)
        if match is None:
            raise ValueError(f"时间段须为 HH:MM-HH:MM：{value!r}")
        start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
        if end_hour == 24 and end_minute:
            raise ValueError("时间段结束的 24 点须写成 24:00")
        start = start_hour * 60 + start_minute
        end = end_hour * 60 + end_minute
        if start == end:
            raise ValueError(f"时间段起止不能相同：{value!r}")
        if end < start:
            end += _MINUTES_PER_DAY
        return cls(start, end)

    def day_segments(self) -> Iterable[tuple[int, int]]:
        yield self.start_minute, min(self.end_minute, _MINUTES_PER_DAY)
        if self.end_minute > _MINUTES_PER_DAY:
            yield 0, self.end_minute - _MINUTES_PER_DAY


def _clock_label(minute: int) -> str:
    hours, minutes = divmod(minute % _MINUTES_PER_DAY, 60)
    return f"{hours:02d}:{minutes:02d}"


class DailyWindows:
    """Resolve a set of recurring half-open intervals into UTC instants."""

    def __init__(
        self,
        timezone: str,
        ranges: Iterable[str],
        *,
        allow_full_day: bool = False,
        reject_overlap: bool = False,
    ) -> None:
        try:
            self._timezone = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"未知 IANA 时区：{timezone!r}") from exc
        self._ranges = tuple(_DailyRange.parse(value) for value in ranges)

        segments = sorted(
            segment for window in self._ranges for segment in window.day_segments()
        )
        covered_until = 0
        has_gap = False
        for start, end in segments:
            if reject_overlap and start < covered_until:
                raise ValueError("每日时间段不能重叠")
            has_gap |= start > covered_until
            covered_until = max(covered_until, end)
        self._covers_full_day = not has_gap and covered_until == _MINUTES_PER_DAY
        if self._covers_full_day and not allow_full_day:
            raise ValueError("回望屏蔽时段须留出每天至少一个可回望时间段")

    def __bool__(self) -> bool:
        return bool(self._ranges)

    def _boundary(self, day: date, minute: int) -> datetime:
        wall_time = datetime.combine(day, time()) + minute * _MINUTE
        # For a repeated clock time use its first occurrence for both boundaries
        # so adjoining windows share one cutoff. For a skipped time use the
        # first valid instant after the gap, preserving the order of boundaries.
        while True:
            instant = wall_time.replace(tzinfo=self._timezone).astimezone(UTC)
            if instant.astimezone(self._timezone).replace(tzinfo=None) == wall_time:
                return instant
            wall_time += _MINUTE

    def active(self, at: datetime) -> WindowSlot | None:
        """Return the active slot, keeping yesterday's anchor through midnight."""
        if at.utcoffset() is None:
            raise ValueError("时间段查询须使用带时区的时间")
        instant = at.astimezone(UTC)
        local_date = instant.astimezone(self._timezone).date()
        for day in (local_date - _DAY, local_date):
            for window in self._ranges:
                start = self._boundary(day, window.start_minute)
                end = self._boundary(day, window.end_minute)
                if start <= instant < end:
                    key = (
                        f"{day.isoformat()}:{_clock_label(window.start_minute)}"
                        f"-{_clock_label(window.end_minute)}"
                    )
                    return WindowSlot(key, start, end)
        return None

    def next_open(self, at: datetime) -> datetime:
        """Return the first instant outside all ranges, including adjacent ones."""
        if self._covers_full_day:
            raise ValueError("全天都有时间段，找不到下一个开放时间")
        while (slot := self.active(at)) is not None:
            at = slot.end
        return at.astimezone(UTC)
