"""Calendar arithmetic for scheduled purchases, contributions and calendar rebalances."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from trading_ai.modes.config import Schedule


def _at(d: date, hour: int, tz: ZoneInfo) -> float:
    return datetime(d.year, d.month, d.day, hour, tzinfo=tz).timestamp()


def period_key(s: Schedule, ts: float, tz_name: str) -> str:
    """Identifier of the schedule period containing `ts`. Used in idempotency keys so that one
    period produces at most one purchase / contribution, however often the scheduler runs."""
    d = datetime.fromtimestamp(ts, ZoneInfo(tz_name)).date()
    if s.cadence == "daily":
        return d.isoformat()
    if s.cadence == "weekly":
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    if s.cadence == "biweekly":
        y, w, _ = d.isocalendar()
        return f"{y}-B{(w - 1) // 2:02d}"
    if s.cadence == "monthly":
        return f"{d.year}-{d.month:02d}"
    return "none"


def next_run(s: Schedule, after_ts: float, tz_name: str) -> float | None:
    """First scheduled time strictly after `after_ts`; None when the cadence is 'none'."""
    if s.cadence == "none":
        return None
    tz = ZoneInfo(tz_name)
    start = datetime.fromtimestamp(after_ts, tz).date()
    for add in range(0, 400):
        d = start + timedelta(days=add)
        if s.cadence == "daily":
            ok = True
        elif s.cadence == "weekly":
            ok = d.weekday() == s.weekday
        elif s.cadence == "biweekly":
            ok = d.weekday() == s.weekday and ((d.isocalendar()[1] - 1) // 2) * 2 + 1 == d.isocalendar()[1]
        else:
            ok = d.day == s.day_of_month
        if ok:
            t = _at(d, s.hour, tz)
            if t > after_ts:
                return t
    return None


def due(s: Schedule, last_run_ts: float | None, now: float, tz_name: str) -> bool:
    """A run is due if a scheduled time has passed since the last run (or since never)."""
    if s.cadence == "none":
        return False
    base = last_run_ts if last_run_ts is not None else now - 40 * 86400
    nxt = next_run(s, base, tz_name)
    return nxt is not None and nxt <= now
