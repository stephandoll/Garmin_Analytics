"""Timezone-aware day & week bucketing for Garmin Analytics.

Every "daily" and "weekly" rollup in the analytics layer goes through
this module. Two problems we solve once here so analytics never has to
think about it:

1. **Mixed-tz input.** ``garmin-health-data`` writes some timestamps as
   UTC (intraday metrics) and some as naive local (activity start times
   in certain table columns). All inputs to this module are normalized
   to a tz-aware UTC instant first, then projected into the user's
   configured local timezone.

2. **DST boundary correctness.** A naive ``floor('D')`` against a UTC
   timestamp shifts the bucket by an hour twice a year. We always
   localize to ``user.timezone`` BEFORE flooring so each calendar day is
   exactly the user's day, not a UTC day with a one-hour fudge.

Weeks are anchored to **Monday 00:00 local** by default. Callers can
pass ``week_start="sunday"`` for users who prefer it.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Final, Literal
from zoneinfo import ZoneInfo

from .config import Config, load_config

__all__ = [
    "UTC",
    "WeekStart",
    "day_range",
    "ensure_aware",
    "iter_days",
    "local_day_utc_window_naive",
    "local_iso",
    "local_today",
    "localize_fields",
    "parse_instant",
    "to_local",
    "to_local_day",
    "user_tz",
    "week_bucket",
    "week_range",
]

WeekStart = Literal["monday", "sunday"]

UTC = timezone.utc
_UTC: Final[ZoneInfo] = ZoneInfo("UTC")


def user_tz(config: Config | None = None) -> ZoneInfo:
    """Return the user's configured local timezone as a :class:`ZoneInfo`."""
    cfg = config or load_config()
    return ZoneInfo(cfg.user.timezone)


def parse_instant(value: str | datetime) -> datetime:
    """Interpret naive warehouse timestamps as UTC and respect existing offsets."""
    ts = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(value.replace("Z", "+00:00"))
    )
    return ensure_aware(ts).astimezone(UTC)


def local_iso(value: str | datetime, config: Config | None = None) -> str:
    return parse_instant(value).astimezone(user_tz(config)).isoformat()


def localize_fields(row: dict, config: Config | None, *fields: str) -> dict:
    """Present instants in local time; keep explicit UTC values for machine consumers."""
    for field in fields:
        raw = row.get(field)
        if raw is None:
            continue
        try:
            utc = parse_instant(raw)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"Invalid warehouse timestamp in {field}") from exc
        row[field + "_utc"] = utc.isoformat()
        row[field] = local_iso(utc, config)
    return row


def ensure_aware(ts: datetime, assume: tzinfo | None = None) -> datetime:
    """Return a tz-aware datetime.

    Naive inputs are assumed to be in ``assume`` (default UTC). Aware
    inputs are returned unchanged.
    """
    if ts.tzinfo is not None:
        return ts
    return ts.replace(tzinfo=assume or _UTC)


def to_local(ts: datetime, config: Config | None = None) -> datetime:
    """Convert any datetime to the user's local timezone."""
    return ensure_aware(ts).astimezone(user_tz(config))


def to_local_day(ts: datetime, config: Config | None = None) -> date:
    """Return the calendar date for ``ts`` in the user's timezone."""
    return to_local(ts, config).date()


def local_today(config: Config | None = None) -> date:
    """Return today's date in the user's configured local timezone."""
    return datetime.now(tz=user_tz(config)).date()


def week_bucket(
    ts: datetime,
    config: Config | None = None,
    *,
    week_start: WeekStart = "monday",
) -> date:
    """Return the date of the week's first day (Monday or Sunday) for ``ts``.

    The returned ``date`` represents *the local calendar day at which the
    week begins*. Useful as a `GROUP BY` key for weekly rollups.
    """
    local_day = to_local_day(ts, config)
    offset = local_day.weekday() if week_start == "monday" else (local_day.weekday() + 1) % 7
    return local_day - timedelta(days=offset)


def day_range(d: date, config: Config | None = None) -> tuple[datetime, datetime]:
    """Return ``(start, end)`` UTC-aware datetimes covering local day ``d``.

    ``end`` is exclusive (next day 00:00 local).
    """
    tz = user_tz(config)
    start_local = datetime.combine(d, time.min, tzinfo=tz)
    end_local = datetime.combine(d + timedelta(days=1), time.min, tzinfo=tz)
    return start_local.astimezone(_UTC), end_local.astimezone(_UTC)


def local_day_utc_window_naive(d: date, config: Config | None = None) -> tuple[datetime, datetime]:
    """Return naive UTC datetimes covering local day ``d`` for warehouse SQL."""
    start, end = day_range(d, config)
    return start.replace(tzinfo=None), end.replace(tzinfo=None)


def week_range(
    d: date,
    config: Config | None = None,
    *,
    week_start: WeekStart = "monday",
) -> tuple[datetime, datetime]:
    """Return ``(start, end)`` UTC instants for the local week containing ``d``."""
    first = week_bucket(
        datetime.combine(d, time.min, tzinfo=user_tz(config)), config, week_start=week_start
    )
    start, _ = day_range(first, config)
    _, end = day_range(first + timedelta(days=6), config)
    return start, end


def iter_days(start: date, end: date):
    """Yield consecutive calendar dates from ``start`` to ``end`` inclusive."""
    if end < start:
        raise ValueError(f"end ({end}) must be >= start ({start})")
    cur = start
    while cur <= end:
        yield cur
        cur += timedelta(days=1)
