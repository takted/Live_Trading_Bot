"""5-minute bar replay for the FX strategies. Places no orders and never touches live ledgers.

The configured strategy class generates the signals (its buy/sell calls are intercepted);
brackets, EOD flatten and stale-trade handling are simulated here.

Bars come from IBKR (read-only history request, disconnected before the replay) unless
--data-dir or --csv is given. CSV format: datetime (bar OPEN, UTC), open, high, low,
close[, volume]. Prices are treated as midpoints.

Examples:
    python -m itrading.scripts.run_historical_replay --symbol USDCHF --duration "30 D" --save-bars
    python -m itrading.scripts.run_historical_replay --symbol USDCHF --data-dir itrading\\backtest_results\\replay\\bars
"""
import argparse
import asyncio
import contextlib
import io
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import backtrader as bt
import pandas as pd
import pytz
from ib_async import IB, Forex, StartupFetch, util

PACKAGE_DIR = Path(__file__).resolve().parent.parent
sys.path.append(str(PACKAGE_DIR.parent))

# The runner's logger creates live log files when this is set at import time.
_saved_instrument = os.environ.pop('ITRADING_FOREX_INSTRUMENT', None)
with contextlib.redirect_stdout(io.StringIO()):
    from itrading.scripts import run_forex_live as runner
if _saved_instrument is not None:
    os.environ['ITRADING_FOREX_INSTRUMENT'] = _saved_instrument

from itrading.src.live_lifecycle_bridge import LiveLifecycleBridge, LiveTradeState, TradeAgePolicy

SYMBOLS = ['AUDUSD', 'EURGBP', 'EURJPY', 'EURUSD', 'GBPJPY', 'GBPUSD', 'NZDUSD', 'USDCAD', 'USDCHF', 'USDJPY']
DEFAULT_OUTPUT_DIR = PACKAGE_DIR / 'backtest_results' / 'replay'
DEFAULT_CLIENT_ID = 90  # live configs use 11 and 13-21
FETCH_TIMEOUT_SECONDS = 120
BAR = timedelta(minutes=5)
MIN_BARS = 100
SUMMARY_COLUMNS = ['symbol', 'trades', 'wins', 'losses', 'win_rate', 'pips', 'gross_pnl',
                   'est_costs', 'net_pnl', 'eod_flattens']


@dataclass
class Signal:
    time: datetime  # naive UTC open of the signal bar
    direction: str
    units: float
    stop_loss: float
    take_profit: float


@dataclass
class Trade:
    direction: str
    units: float
    signal_time: datetime
    entry_time: datetime  # aware UTC
    entry_price: float
    stop_loss: float
    take_profit: float
    initial_stop: float
    exit_time: datetime = None
    exit_price: float = None
    exit_reason: str = ''
    pips: float = 0.0
    gross_pnl: float = 0.0
    costs: float = 0.0
    net_pnl: float = 0.0


@dataclass
class SimSettings:
    symbol: str
    params: dict
    spread_pips: float
    commission_bps: float = 0.2
    commission_min: float = 2.0
    quote_rates: dict = field(default_factory=dict)  # quote currency -> USD

    @property
    def pip(self) -> float:
        return float(self.params.get('STRATEGY_PARAMS', {}).get(
            'forex_pip_value', 0.01 if self.symbol.endswith('JPY') else 0.0001))

    def usd_rate(self, price: float) -> float:
        quote = self.symbol[3:]
        if quote == 'USD':
            return 1.0
        if self.symbol[:3] == 'USD':
            return 1.0 / price
        return self.quote_rates[quote]


class _NullLogger:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None


# ---------------------------------------------------------------- signals

class ReplayCaptureMixin:
    """Turns backtest-mode buy/sell calls into signals without creating orders or positions."""

    captured = None

    def start(self):
        super().start()
        self.captured = []
        self.hours_blocked = 0

    def _capture(self, direction, size):
        dt = bt.num2date(self.data.datetime[0])
        if not self._is_in_trading_time_range(dt):
            self.hours_blocked += 1
            return None
        self.captured.append(Signal(dt, direction, float(size), float(self.stop_level), float(self.take_level)))
        return None

    def buy(self, *args, **kwargs):
        return self._capture('LONG', kwargs.get('size'))

    def sell(self, *args, **kwargs):
        return self._capture('SHORT', kwargs.get('size'))


def collect_signals(df: pd.DataFrame, params: dict, strategy_cls, ignore_trading_hours=False):
    """Run the live strategy class over the bars and return (signals, blocked_by_hours)."""
    replay_cls = type(f'Replay{strategy_cls.__name__}', (ReplayCaptureMixin, strategy_cls), {})
    strategy_params = runner._strategy_params_without_runtime_overrides(params)
    strategy_params.update(live_trading=False, export_trade_reports=False, print_signals=False,
                           verbose_debug=False, lifecycle_logging=False)
    if ignore_trading_hours:
        strategy_params['use_time_range_filter'] = False

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=df))
    cerebro.broker.setcash(float(params['STARTING_CASH']))
    cerebro.addstrategy(replay_cls, **strategy_params)
    with contextlib.redirect_stdout(io.StringIO()):
        strategy = cerebro.run()[0]
    return strategy.captured, strategy.hours_blocked


# ---------------------------------------------------------------- execution simulation

def bracket_exit(trade: Trade, open_: float, high: float, low: float, half_spread: float):
    """Return (fill_price, reason) or None. If SL and TP are both inside the bar, SL wins."""
    sign = 1.0 if trade.direction == 'LONG' else -1.0
    offset = sign * half_spread  # longs exit on the bid, shorts on the ask
    bar_open = open_ - offset
    adverse = (low if sign > 0 else high) - offset
    favorable = (high if sign > 0 else low) - offset
    if sign * (bar_open - trade.stop_loss) <= 0:
        return bar_open, 'STOP_LOSS'
    if sign * (bar_open - trade.take_profit) >= 0:
        return bar_open, 'TAKE_PROFIT'
    if sign * (adverse - trade.stop_loss) <= 0:
        return trade.stop_loss, 'STOP_LOSS'
    if sign * (favorable - trade.take_profit) >= 0:
        return trade.take_profit, 'TAKE_PROFIT'
    return None


def _close(trade: Trade, price: float, when: datetime, reason: str, cfg: SimSettings):
    sign = 1.0 if trade.direction == 'LONG' else -1.0
    half = cfg.spread_pips * cfg.pip / 2.0
    trade.exit_price, trade.exit_time, trade.exit_reason = price, when, reason
    exit_mid = price + sign * half
    entry_mid = trade.entry_price - sign * half
    rate = cfg.usd_rate(exit_mid)
    spread_cost = trade.units * 2 * half * rate
    commission = sum(
        max(cfg.commission_min, trade.units * p * cfg.usd_rate(p) * cfg.commission_bps / 1e4)
        for p in (trade.entry_price, price))
    trade.pips = sign * (price - trade.entry_price) / cfg.pip
    trade.gross_pnl = sign * (exit_mid - entry_mid) * trade.units * rate
    trade.costs = spread_cost + commission
    trade.net_pnl = trade.gross_pnl - trade.costs


def _gbpusd_exit(trade: Trade, price: float, now: datetime, cfg: SimSettings):
    """Mirror of the live GBPUSD time-exit / break-even / trailing plugin."""
    if cfg.symbol != 'GBPUSD':
        return None
    sp = cfg.params.get('STRATEGY_PARAMS', {})
    pip = cfg.pip
    sign = 1.0 if trade.direction == 'LONG' else -1.0
    move = sign * (price - trade.entry_price) / pip

    time_exit_bars = int(sp.get('time_exit_bars', 0) or 0)
    if sp.get('enable_time_exit') and time_exit_bars > 0 and (now - trade.entry_time) // BAR >= time_exit_bars:
        return ('CLOSE', None)

    candidates = []
    be_trigger = float(sp.get('break_even_trigger_pips', 0) or 0)
    if sp.get('enable_break_even_stop') and be_trigger > 0 and move >= be_trigger:
        candidates.append(trade.entry_price + sign * float(sp.get('break_even_plus_pips', 0) or 0) * pip)
    trail_trigger = float(sp.get('trailing_stop_trigger_pips', 0) or 0)
    trail_distance = float(sp.get('trailing_stop_distance_pips', 0) or 0)
    if sp.get('enable_trailing_stop') and trail_trigger > 0 and trail_distance > 0 and move >= trail_trigger:
        candidates.append(price - sign * trail_distance * pip)
    if not candidates:
        return None

    min_distance = 2 * pip
    step = max(max(float(sp.get('trailing_stop_step_pips', 0) or 0), 0.5) * pip, min_distance)
    candidate = sign * max(sign * c for c in candidates)
    candidate = sign * min(sign * candidate, sign * (price - sign * min_distance))
    if sign * (candidate - trade.stop_loss) <= step:
        return None
    return ('MOVE_STOP', candidate)


def _manage_open_trade(trade: Trade, price: float, now: datetime, cfg: SimSettings,
                       policy: TradeAgePolicy, bridge: LiveLifecycleBridge):
    """Bar-close management; returns a close reason or None."""
    precision = int(cfg.params.get('PRICE_PRECISION', 5))
    if not runner._eod_submission_blocked(cfg.params, now):
        action = _gbpusd_exit(trade, price, now, cfg)
        if action:
            if action[0] == 'CLOSE':
                return 'TIME_EXIT'
            trade.stop_loss = round(action[1], precision)

    if policy.max_trade_age_minutes <= 0 and not policy.eod_tighten_time:
        return None
    force = False
    if policy.eod_tighten_time:
        now_et = now.astimezone(pytz.timezone('US/Eastern'))
        force = now_et.strftime('%H:%M') >= policy.eod_tighten_time.zfill(5) and now_et.hour < 17
    state = LiveTradeState(
        trade_id='REPLAY', symbol=cfg.symbol, direction=trade.direction, intended_size=trade.units,
        stop_loss=trade.stop_loss, take_profit=trade.take_profit, decision_time=trade.entry_time,
        entry_time=trade.entry_time, entry_price=trade.entry_price, filled_size=trade.units, status='OPEN')
    action = bridge.evaluate_stale_trade(state, price, now, policy, force)
    if action is None:
        return None
    if action[0] == 'CLOSE':
        return 'STALE_EXIT'
    trade.stop_loss = round(action[1], precision)
    return None


def simulate(df: pd.DataFrame, signals: list, cfg: SimSettings):
    """Replay signals against the bars, one position at a time. Returns (trades, skip_counts)."""
    by_time = {s.time: s for s in signals}
    policy = TradeAgePolicy.from_params(cfg.params)
    bridge = LiveLifecycleBridge(_NullLogger())
    half = cfg.spread_pips * cfg.pip / 2.0
    precision = int(cfg.params.get('PRICE_PRECISION', 5))
    flatten_on = runner._eod_flatten_enabled(cfg.params)
    trades, skipped = [], Counter()
    trade = pending = flatten_at = None

    for bar in df.itertuples():
        naive = bar.Index.to_pydatetime()
        opened = naive.replace(tzinfo=timezone.utc)
        closed = opened + BAR

        if pending is not None:
            signal, pending = pending, None
            if opened - (signal.time.replace(tzinfo=timezone.utc) + BAR) > BAR:
                skipped['data_gap_after_signal'] += 1
            else:
                sign = 1.0 if signal.direction == 'LONG' else -1.0
                stop = round(signal.stop_loss, precision)
                trade = Trade(signal.direction, signal.units, signal.time, opened, bar.open + sign * half,
                              stop, round(signal.take_profit, precision), stop)
                flatten_at = runner._get_eod_cutoff_dt(cfg.symbol, opened) - timedelta(minutes=15)

        if trade is not None:
            sign = 1.0 if trade.direction == 'LONG' else -1.0
            if flatten_on and opened >= flatten_at:
                _close(trade, bar.open - sign * half, opened, 'EOD_FLATTEN', cfg)
            else:
                hit = bracket_exit(trade, bar.open, bar.high, bar.low, half)
                if hit:
                    _close(trade, hit[0], closed, hit[1], cfg)
                else:
                    reason = _manage_open_trade(trade, bar.close, closed, cfg, policy, bridge)
                    if reason:
                        _close(trade, bar.close - sign * half, closed, reason, cfg)
            if trade.exit_time is not None:
                trades.append(trade)
                trade = None

        signal = by_time.get(naive)
        if signal is not None:
            if trade is not None:
                skipped['position_already_open'] += 1
            elif runner._eod_submission_blocked(cfg.params, closed):
                skipped['eod_submission_blocked'] += 1
            else:
                pending = signal

    if trade is not None:
        sign = 1.0 if trade.direction == 'LONG' else -1.0
        _close(trade, float(df['close'].iloc[-1]) - sign * half,
               df.index[-1].to_pydatetime().replace(tzinfo=timezone.utc) + BAR, 'END_OF_DATA', cfg)
        trades.append(trade)
    if pending is not None:
        skipped['no_bar_after_signal'] += 1
    return trades, skipped


# ---------------------------------------------------------------- inputs

def load_symbol_params(symbol: str) -> dict:
    """load_params() for one symbol without letting it create or write live log files."""
    previous_env = os.environ.get('ITRADING_FOREX_INSTRUMENT')
    previous_log_setter = runner._set_logging_instrument
    previous_params = runner.last_loaded_params
    os.environ['ITRADING_FOREX_INSTRUMENT'] = symbol
    runner._set_logging_instrument = lambda instrument: None
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return runner.load_params()
    finally:
        runner._set_logging_instrument = previous_log_setter
        runner.last_loaded_params = previous_params
        if previous_env is None:
            os.environ.pop('ITRADING_FOREX_INSTRUMENT', None)
        else:
            os.environ['ITRADING_FOREX_INSTRUMENT'] = previous_env


def find_csv(symbol: str, data_dir: Path) -> Path:
    exact = data_dir / f'{symbol}.csv'
    if exact.is_file():
        return exact
    matches = sorted(p for p in data_dir.glob('*.csv') if p.name.upper().startswith(symbol))
    if len(matches) != 1:
        found = ', '.join(p.name for p in matches) or 'none'
        raise FileNotFoundError(f'need exactly one {symbol}*.csv in {data_dir} (found: {found})')
    return matches[0]


async def fetch_ibkr_bars(args: argparse.Namespace):
    """Fetch bars the way the live warm-up does. Returns ({symbol: df}, {symbol: error}).

    Only contract qualification and history requests are sent; the session is closed on return.
    """
    frames, errors = {}, {}
    ib = IB()
    ib_errors = []

    def on_error(req_id, code, message, *_):
        if code not in (2104, 2106, 2107, 2108, 2158):  # data farm status notices
            ib_errors.append(f'{code} {message}')

    ib.errorEvent += on_error
    try:
        for number, symbol in enumerate(args.symbols):
            try:
                params = load_symbol_params(symbol)
                if not ib.isConnected():
                    await ib.connectAsync(
                        args.host or params['IB_HOST'], args.port or params['IB_PORT'],
                        clientId=args.client_id, timeout=10, readonly=True, fetchFields=StartupFetch(0))
                if number and args.pacing_seconds:
                    await asyncio.sleep(args.pacing_seconds)
                ib_errors.clear()
                contract = Forex(symbol)
                await asyncio.wait_for(ib.qualifyContractsAsync(contract), FETCH_TIMEOUT_SECONDS)
                bars = await ib.reqHistoricalDataAsync(
                    contract,
                    endDateTime=args.end_datetime,
                    durationStr=args.duration or params['HIST_DURATION'],
                    barSizeSetting='5 mins',
                    whatToShow='MIDPOINT',
                    useRTH=bool(params.get('IB_USE_RTH_HISTORICAL', False)),
                    formatDate=2,  # UTC bar-open times
                    timeout=FETCH_TIMEOUT_SECONDS,
                )
                if not bars:
                    raise RuntimeError('no historical data returned ' + '; '.join(ib_errors))
                df = runner._normalize_ib_bars_df(util.df(bars), 'replay')
                df = runner._completed_bars_only(df, pd.Timestamp.now(tz='UTC').tz_localize(None))
                df = df[['open', 'high', 'low', 'close']]
                df.index.name = 'datetime'
                frames[symbol] = df[~df.index.duplicated(keep='last')]
                print(f'{symbol}: fetched {len(frames[symbol])} bars from IBKR')
            except Exception as exc:
                errors[symbol] = f'IBKR fetch failed - {type(exc).__name__}: {exc}'
    finally:
        ib.disconnect()
    return frames, errors


def load_bars(path: Path) -> pd.DataFrame:
    """Load bars indexed by naive UTC bar-open time."""
    df = pd.read_csv(path)
    df.columns = [str(c).strip().lower() for c in df.columns]
    time_col = next((c for c in ('datetime', 'date', 'time', 'timestamp') if c in df.columns), None)
    missing = [c for c in ('open', 'high', 'low', 'close') if c not in df.columns]
    if time_col is None or missing:
        raise ValueError(f'{path.name}: need a datetime column and open,high,low,close (missing {missing})')
    index = pd.DatetimeIndex(pd.to_datetime(df[time_col], utc=True)).tz_localize(None)
    df = df[['open', 'high', 'low', 'close'] + (['volume'] if 'volume' in df.columns else [])]
    df.index = index.rename('datetime')
    df = df[~df.index.duplicated(keep='last')].sort_index().dropna(subset=['open', 'high', 'low', 'close'])
    if len(df) > 1 and df.index.to_series().diff().median() != pd.Timedelta(BAR):
        raise ValueError(f'{path.name}: bars are not 5-minute bars')
    return df


# ---------------------------------------------------------------- reporting

def summarize(symbol: str, trades: list) -> dict:
    wins = sum(t.net_pnl > 0 for t in trades)
    return {
        'symbol': symbol, 'trades': len(trades), 'wins': wins, 'losses': len(trades) - wins,
        'win_rate': f'{100.0 * wins / len(trades):.1f}%' if trades else '-',
        'pips': round(sum(t.pips for t in trades), 1),
        'gross_pnl': round(sum(t.gross_pnl for t in trades), 2),
        'est_costs': round(sum(t.costs for t in trades), 2),
        'net_pnl': round(sum(t.net_pnl for t in trades), 2),
        'eod_flattens': sum(t.exit_reason == 'EOD_FLATTEN' for t in trades),
    }


def format_summary(rows: list) -> str:
    table = [SUMMARY_COLUMNS] + [[str(row.get(c, '-')) for c in SUMMARY_COLUMNS] for row in rows]
    widths = [max(len(line[i]) for line in table) for i in range(len(SUMMARY_COLUMNS))]
    return '\n'.join('  '.join(v.rjust(w) for v, w in zip(line, widths)) for line in table)


def format_report(header: list, stats: dict, trades: list, skipped: Counter) -> str:
    lines = header + ['', format_summary([stats]), '']
    lines.append('Signals not traded: ' + (', '.join(f'{k}={v}' for k, v in sorted(skipped.items())) or 'none'))
    lines.append('Exit reasons: ' + (', '.join(
        f'{k}={v}' for k, v in sorted(Counter(t.exit_reason for t in trades).items())) or 'none'))
    lines += ['', 'Trades (UTC; prices include spread):']
    for t in trades:
        lines.append(
            f'{t.entry_time:%Y-%m-%d %H:%M} {t.direction:<5} units={t.units:,.0f} entry={t.entry_price:.5f} '
            f'SL={t.initial_stop:.5f} final_SL={t.stop_loss:.5f} TP={t.take_profit:.5f} | '
            f'exit {t.exit_time:%Y-%m-%d %H:%M} {t.exit_price:.5f} {t.exit_reason} | '
            f'pips={t.pips:.1f} gross={t.gross_pnl:.2f} costs={t.costs:.2f} net={t.net_pnl:.2f}')
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- run

def run_symbol(symbol: str, args: argparse.Namespace, timestamp: str, bars: pd.DataFrame = None) -> dict:
    params = load_symbol_params(symbol)
    for key in ('max_trade_age_minutes', 'stale_loss_action', 'stale_trail_distance_pips', 'eod_tighten_time'):
        if getattr(args, key) is not None:
            params[key] = getattr(args, key)
    sp = params['STRATEGY_PARAMS']

    if bars is None:
        csv_path = Path(args.csv) if args.csv else find_csv(symbol, Path(args.data_dir))
        df, source, name = load_bars(csv_path), str(csv_path), csv_path.name
    else:
        df, source, name = bars, 'IBKR MIDPOINT 5 mins', f'{symbol} IBKR bars'
    # Bars before --start are kept so indicators warm up; only later signals are traded.
    if args.end:
        df = df[df.index < args.end]
    if len(df) < MIN_BARS:
        raise ValueError(f'{name}: only {len(df)} bars, need at least {MIN_BARS}')

    with contextlib.redirect_stdout(io.StringIO()):
        strategy_cls, label = runner.resolve_strategy_class(params)
    signals, hours_blocked = collect_signals(df, params, strategy_cls, args.ignore_trading_hours)
    if args.start:
        df = df[df.index >= args.start]
        signals = [s for s in signals if s.time >= args.start]
    if df.empty:
        raise ValueError(f'{name}: no bars in the requested date range')
    if args.units:
        for signal in signals:
            signal.units = float(args.units)

    cfg = SimSettings(
        symbol=symbol, params=params,
        spread_pips=float(sp.get('forex_spread_pips', 2.0)) if args.spread_pips is None else args.spread_pips,
        commission_bps=args.commission_bps, commission_min=args.commission_min,
        quote_rates={'JPY': 1.0 / args.usdjpy_rate, 'GBP': args.gbpusd_rate})
    trades, skipped = simulate(df, signals, cfg)
    if hours_blocked:
        skipped['outside_trading_hours'] += hours_blocked

    policy = TradeAgePolicy.from_params(params)
    hours = 'ignored' if args.ignore_trading_hours or not sp.get('use_time_range_filter') else (
        f"{sp.get('entry_start_hour', 0):02d}:{sp.get('entry_start_minute', 0):02d}-"
        f"{sp.get('entry_end_hour', 0):02d}:{sp.get('entry_end_minute', 0):02d} UTC")
    header = [
        f'HISTORICAL REPLAY {symbol} (simulated - not live or paper results)',
        f'Strategy: {label}',
        f'Data: {source} | {df.index[0]} to {df.index[-1]} UTC | bars={len(df)}',
        f'Sizing: ' + (f'fixed {args.units:,.0f} units' if args.units else
                       f"strategy sizing, allocation_usd={sp.get('instrument_capital_allocation_usd', 'n/a')} "
                       f"risk_usd={sp.get('portfolio_risk_amount_usd', 'n/a')}"),
        f'Costs: spread={cfg.spread_pips} pips commission={cfg.commission_bps}bps '
        f'min={cfg.commission_min} USD per side',
        f'Trading hours: {hours} | EOD flatten: {runner._eod_flatten_enabled(params)}',
        f'Stale policy: age={policy.max_trade_age_minutes:g}m action={policy.stale_loss_action} '
        f"trail={policy.trail_distance_pips:g} pips eod_tighten={policy.eod_tighten_time or 'off'}",
    ]
    if symbol[3:] == 'GBP':
        header.append(f'USD conversion: GBPUSD={args.gbpusd_rate} (fixed)')
    elif symbol[3:] == 'JPY' and symbol[:3] != 'USD':
        header.append(f'USD conversion: USDJPY={args.usdjpy_rate} (fixed)')

    stats = summarize(symbol, trades)
    report_dir = Path(args.output_dir) / symbol
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f'replay_report_{symbol}_{timestamp}.txt'
    report_path.write_text(format_report(header, stats, trades, skipped), encoding='utf-8')
    print(f'{symbol}: {stats["trades"]} trades, net {stats["net_pnl"]:.2f} USD -> {report_path}')
    return stats


def _utc_date(value: str) -> datetime:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is not None:
        stamp = stamp.tz_convert('UTC').tz_localize(None)
    return stamp.to_pydatetime()


def configured_client_ids() -> set:
    ids = set()
    for path in (PACKAGE_DIR / 'config').glob('parameters*.json'):
        client_id = json.loads(path.read_text(encoding='utf-8')).get('IB_CLIENT_ID')
        if client_id is not None:
            ids.add(int(client_id))
    return ids


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='FX strategy replay on 5-minute IBKR or CSV bars.')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--symbol', '--symbols', dest='symbols', nargs='+', type=str.upper, choices=SYMBOLS)
    group.add_argument('--all', action='store_true', help='all 10 pairs (default)')
    parser.add_argument('--data-dir', help='offline: directory holding <SYMBOL>*.csv')
    parser.add_argument('--csv', help='offline: bar file, single-symbol runs only')
    parser.add_argument('--client-id', type=int, default=DEFAULT_CLIENT_ID, help='IB API client id')
    parser.add_argument('--host', help='default: IB_HOST from the pair config')
    parser.add_argument('--port', type=int, help='default: IB_PORT from the pair config')
    parser.add_argument('--duration', help='IB duration such as "7 D"; default: HIST_DURATION (warm-up lookback)')
    parser.add_argument('--end-datetime', type=_utc_date, help='end of the IB request, UTC; default: now')
    parser.add_argument('--pacing-seconds', type=float, default=2.0, help='pause between IB requests')
    parser.add_argument('--save-bars', action='store_true', help='save fetched bars to <output-dir>\\bars')
    parser.add_argument('--output-dir', default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument('--start', type=_utc_date, help='first signal time, UTC (inclusive)')
    parser.add_argument('--end', type=_utc_date, help='end time, UTC (exclusive)')
    parser.add_argument('--units', type=float, help='fixed order size instead of strategy/portfolio sizing')
    parser.add_argument('--spread-pips', type=float, help="default: the pair's forex_spread_pips")
    parser.add_argument('--commission-bps', type=float, default=0.2)
    parser.add_argument('--commission-min', type=float, default=2.0, help='USD per order')
    parser.add_argument('--usdjpy-rate', type=float, default=152.0, help='JPY P&L conversion for crosses')
    parser.add_argument('--gbpusd-rate', type=float, default=1.27, help='GBP P&L conversion for EURGBP')
    parser.add_argument('--ignore-trading-hours', action='store_true',
                        help='disable the entry time window (the EOD submission lockout still applies)')
    parser.add_argument('--max-trade-age-minutes', type=float)
    parser.add_argument('--stale-loss-action', choices=['hold', 'close'])
    parser.add_argument('--stale-trail-distance-pips', type=float)
    parser.add_argument('--eod-tighten-time', help='HH:MM US/Eastern')
    args = parser.parse_args(argv)

    args.symbols = list(dict.fromkeys(args.symbols or SYMBOLS))
    if args.csv and len(args.symbols) != 1:
        parser.error('--csv requires exactly one --symbol')
    if args.units is not None and args.units <= 0:
        parser.error('--units must be positive')
    if args.client_id <= 0 or args.client_id in configured_client_ids():
        parser.error(f'--client-id {args.client_id} is reserved or used by a bot config')
    args.end_datetime = args.end_datetime.replace(tzinfo=timezone.utc) if args.end_datetime else ''
    protected = (PACKAGE_DIR / 'logs', PACKAGE_DIR / 'reports')
    output = Path(args.output_dir).resolve()
    if any(output == p or p in output.parents for p in protected):
        parser.error('--output-dir must not be inside the live logs or reports directories')
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    if os.getenv('ITRADING_PARAMS_FILE', '').strip() and len(args.symbols) > 1:
        print('WARNING: ITRADING_PARAMS_FILE is set, so every pair uses that file.')
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    rows, failed = [], []
    offline = bool(args.data_dir or args.csv)
    frames, fetch_errors = ({}, {}) if offline else asyncio.run(fetch_ibkr_bars(args))
    if args.save_bars and frames:
        bars_dir = Path(args.output_dir) / 'bars'
        bars_dir.mkdir(parents=True, exist_ok=True)
        for symbol, df in frames.items():
            df.to_csv(bars_dir / f'{symbol}.csv')
        print(f'Bars saved; re-run offline with --data-dir "{bars_dir}"')
    for symbol in args.symbols:
        if symbol in fetch_errors:
            failed.append(symbol)
            print(f'{symbol}: {fetch_errors[symbol]}')
            continue
        try:
            rows.append(run_symbol(symbol, args, timestamp, frames.get(symbol)))
        except Exception as exc:
            failed.append(symbol)
            print(f'{symbol}: FAILED - {type(exc).__name__}: {exc}')

    if len(args.symbols) > 1 and rows:
        summary = format_summary(rows)
        if failed:
            summary += f"\nNot run: {', '.join(failed)}"
        output_dir = Path(args.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        summary_path = output_dir / f'replay_summary_{timestamp}.txt'
        summary_path.write_text(summary + '\n', encoding='utf-8')
        print(f'\n{summary}\n\nSummary: {summary_path}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
