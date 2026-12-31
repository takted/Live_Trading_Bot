"""Simulated exits for the historical warm-up report. These are never real executions.

Rules (all times are bar OPEN times in naive UTC, 5-minute bars):
- Entry is the signal bar's close; exits are evaluated from the next bar on.
- A bar that opens beyond the stop fills at that open.
- Worst case: if one bar touches both SL and TP, the SL is taken. TP fills at its level, never better.
- EOD: exit at the open of the first bar at/after 16:45 ET (NZDUSD 14:45 ET) of the entry's trading day.
- Gross P&L: no spread, slippage or commission.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
UNITS = 10_000  # base-currency units per simulated trade
_BAR = timedelta(minutes=5)


def flatten_time(pair: str, filled_at: datetime) -> datetime:
    """Flatten time (naive UTC) for the trading day containing `filled_at` (naive UTC)."""
    local = filled_at.replace(tzinfo=timezone.utc).astimezone(ET)
    # The trading day rolls at 17:00 ET.
    day = local.date() + timedelta(days=1 if local.hour >= 17 else 0)
    hour = 14 if pair == 'NZDUSD' else 16
    return datetime(day.year, day.month, day.day, hour, 45, tzinfo=ET).astimezone(timezone.utc).replace(tzinfo=None)


def simulate_exit(bars, start: int, direction: str, stop: float, take: float, cutoff):
    """Return (reason, bar index, price). `bars` holds (time, open, high, low, close) tuples."""
    sign = 1 if direction == 'LONG' else -1
    for index in range(start + 1, len(bars)):
        time, open_, high, low, _ = bars[index]
        if cutoff is not None and time >= cutoff:
            return 'EOD', index, open_
        if (open_ - stop) * sign <= 0:
            return 'SL', index, open_
        if ((low if sign > 0 else high) - stop) * sign <= 0:
            return 'SL', index, stop
        if ((high if sign > 0 else low) - take) * sign >= 0:
            return 'TP', index, take
    return 'OPEN', len(bars) - 1, bars[-1][4]


def pnl(pair: str, direction: str, entry: float, exit_price: float):
    """Return (amount, currency) for UNITS of the base currency."""
    base, quote = pair[:3], pair[3:]
    amount = (exit_price - entry) * UNITS * (1 if direction == 'LONG' else -1)
    if base == 'USD':
        return amount / exit_price, 'USD'
    return amount, quote


def report_lines(pair: str, entries: list, bars: list, eod_enabled: bool) -> list:
    """The SIMULATED EXITS and SIMULATED SUMMARY sections of the warm-up report."""
    rule = '=' * 80
    lines = ['', rule, 'SIMULATED EXITS (HISTORICAL WARM-UP - NOT EXECUTIONS)', rule,
             f"Assumptions: fixed {UNITS:,} {pair[:3]} per trade; entry at signal bar close; times are UTC bar opens.",
             'SL/TP are the strategy levels (bar low/high -/+ ATR x multiplier). SL wins if a bar touches both.',
             f"EOD flatten: {('14:45' if pair == 'NZDUSD' else '16:45') + ' ET' if eod_enabled else 'DISABLED'}. "
             'Gross only: no spread, slippage or commission.', '']
    results = []
    busy_until, busy_number = None, None
    for number, entry in enumerate(entries, 1):
        start, direction, price = entry['bar_index'], entry['direction'], entry['entry_price']
        filled_at = bars[start][0] + _BAR
        cutoff = flatten_time(pair, filled_at) if eod_enabled else None
        lines += [f"SIMULATED TRADE #{number} {direction}",
                  f"Entry Time: {filled_at:%Y-%m-%d %H:%M}",
                  f"Entry Price: {price:.5f} | SL: {entry['stop_level']:.5f} | TP: {entry['take_level']:.5f}"]
        if cutoff is not None and filled_at >= cutoff:
            lines += ['Not simulated: entry at/after the EOD flatten time (live blocks it).', '-' * 50]
            continue
        reason, index, exit_price = simulate_exit(
            bars, start, direction, entry['stop_level'], entry['take_level'], cutoff)
        amount, currency = pnl(pair, direction, price, exit_price)
        overlap = busy_until is not None and start < busy_until
        results.append((reason, amount, currency, overlap))
        if reason == 'OPEN':
            lines.append(f"Still open at end of data | Last Price: {exit_price:.5f} | "
                         f"Unrealized: {amount:+.2f} {currency}")
        else:
            lines.append(f"Exit Time: {bars[index][0]:%Y-%m-%d %H:%M} | Exit Price: {exit_price:.5f} | "
                         f"Exit Reason: {reason}")
            lines.append(f"Simulated P&L: {amount:+.2f} {currency}")
        if overlap:
            lines.append(f"Note: overlaps trade #{busy_number}; live one-position rule would skip it.")
        else:
            busy_until, busy_number = (len(bars) if reason == 'OPEN' else index), number
        lines.append('-' * 50)

    lines += ['', rule, 'SIMULATED SUMMARY (HISTORICAL WARM-UP - NOT EXECUTIONS)', rule]
    lines += _summary(results)
    if any(r[3] for r in results):
        lines += ['', 'Excluding overlapping entries (one position at a time):']
        lines += _summary([r for r in results if not r[3]])
    lines.append(rule)
    return lines


def _summary(results: list) -> list:
    closed = [r for r in results if r[0] != 'OPEN']
    wins = sum(r[1] > 0 for r in closed)
    totals = {}
    for _, amount, currency, _ in closed:
        totals[currency] = totals.get(currency, 0.0) + amount
    total = ', '.join(f"{value:+.2f} {currency}" for currency, value in totals.items()) or '0.00'
    return [f"Total Trades: {len(results)} (still open: {len(results) - len(closed)})",
            f"Winning Trades: {wins}",
            f"Losing Trades: {sum(r[1] < 0 for r in closed)}",
            f"Win Rate: {wins / len(closed) * 100 if closed else 0:.2f}%",
            f"Simulated P&L: {total}"]
