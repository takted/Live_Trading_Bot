"""Parse IBKR ContractDetails.tradingHours.

Segments are ';' separated: 'YYYYMMDD:CLOSED', 'YYYYMMDD:HHMM-YYYYMMDD:HHMM' or the
older 'YYYYMMDD:HHMM-HHMM,HHMM-HHMM', in the exchange time zone (timeZoneId).
"""

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

_RANGE = re.compile(r'(?:(\d{8}):)?(\d{4})-(?:(\d{8}):)?(\d{4})')
# Fixed-offset names would be an hour off in summer.
_ZONE_ALIASES = {'EST': 'America/New_York', 'EDT': 'America/New_York'}


def parse_trading_hours(hours: str, zone_id: str):
    """Return (covered dates, closed dates, open UTC intervals). Raises if unparseable."""
    name = (zone_id or '').split(' (')[0].strip()
    zone = ZoneInfo(_ZONE_ALIASES.get(name, name))
    covered, closed, intervals = set(), set(), []

    def to_utc(day: str, hhmm: str) -> datetime:
        local = datetime.strptime(day + hhmm, '%Y%m%d%H%M').replace(tzinfo=zone)
        return local.astimezone(timezone.utc)

    for segment in filter(None, (s.strip() for s in (hours or '').split(';'))):
        day, _, ranges = segment.partition(':')
        session_date = datetime.strptime(day, '%Y%m%d').date()
        covered.add(session_date)
        if ranges == 'CLOSED':
            closed.add(session_date)
            continue
        for part in ranges.split(','):
            match = _RANGE.fullmatch(part)
            if not match:
                raise ValueError(f'unrecognised trading hours segment: {segment!r}')
            start_day, start_time, end_day, end_time = match.groups()
            start = to_utc(start_day or day, start_time)
            end = to_utc(end_day or day, end_time)
            if end <= start:
                if start_day or end_day:
                    raise ValueError(f'trading hours end before start: {segment!r}')
                start -= timedelta(days=1)  # old format: the session opened the evening before
            covered.add(datetime.strptime(end_day or day, '%Y%m%d').date())
            intervals.append((start, end))
    if not covered:
        raise ValueError('empty trading hours')
    return covered, closed, intervals


def market_status(hours: str, zone_id: str, trading_day: date, windows: list):
    """Return (is_open, reason, session close) for the entry windows, a list of UTC (start, end).

    The session close is the last UTC time the market is open in the trading day (which
    ends at 17:00 ET), or None if it never is.
    Raises if the schedule is unparseable or does not cover `trading_day`.
    """
    covered, closed, intervals = parse_trading_hours(hours, zone_id)
    if trading_day not in covered:
        raise ValueError(f'trading hours do not cover {trading_day}')
    day_end = datetime(trading_day.year, trading_day.month, trading_day.day, 17,
                       tzinfo=ZoneInfo('America/New_York')).astimezone(timezone.utc)
    close = max((min(end, day_end) for start, end in intervals
                 if start < day_end and end > day_end - timedelta(days=1)), default=None)
    if trading_day in closed:
        return False, f'{trading_day} is marked CLOSED', close
    if not any(open_ < end and start < shut for open_, shut in intervals for start, end in windows):
        return False, f'no open session overlaps the entry window on {trading_day}', close
    return True, '', close
