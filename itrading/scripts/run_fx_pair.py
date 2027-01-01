"""Run one FX pair for one intraday session: trade its entry window, flatten at EOD, exit.

    python -m itrading.scripts.run_fx_pair --pair EURUSD --client-id 104

Exit codes: 0 flat, 1 startup/runtime error, 2 not flat at the deadline,
3 not connected, 4 orders for the pair owned by another API client,
or a stop order with no matching trade.

At the flatten time the stop is not cancelled while quotes are frozen, or after two
failed market closes; the session then exits 2 with the GTC stop still working.

Actual orders and fills: itrading/reports/<PAIR>/<PAIR>_trades_live_<trading day>.txt
(the <PAIR>_historical_warmup_*.txt files are simulated, not executions).
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent.parent
CONFIG_DIR = ROOT / 'itrading' / 'config'
REPORTS_DIR = ROOT / 'itrading' / 'reports'
LOG_DIR = ROOT / 'logs'
LOG_RETENTION_DAYS = 30
CLIENT_IDS = range(101, 111)

ET = ZoneInfo('America/New_York')
UTC = ZoneInfo('UTC')

EXIT_FLAT, EXIT_ERROR, EXIT_NOT_FLAT, EXIT_NOT_CONNECTED, EXIT_FOREIGN_ORDERS = range(5)
_TERMINAL_TRADE = {'CLOSED', 'CANCELLED', 'REJECTED'}
_DONE_ORDER = {'Filled', 'Cancelled', 'ApiCancelled', 'Inactive'}
_MAX_BACKOFF_SECONDS = 60


class PairSession:
    """Session hooks for run_forex_live.run_bot."""

    def __init__(self, runner, pair: str, started_utc: datetime):
        self.runner = runner
        self.pair = pair
        now_et = started_utc.astimezone(ET)
        # IBKR's trading day rolls at 17:00 ET.
        day = now_et.date() + timedelta(days=1 if now_et.hour >= 17 else 0)
        self.trading_day = day
        self.report = None
        midnight = datetime(day.year, day.month, day.day, tzinfo=ET).astimezone(timezone.utc)
        self.flatten_at = runner._get_eod_cutoff_dt(pair, midnight) - timedelta(minutes=15)
        self.deadline = datetime(day.year, day.month, day.day, 16, 59, tzinfo=ET).astimezone(timezone.utc)
        self.state_file = REPORTS_DIR / pair / 'session_state.json'
        self.exit_code = None
        self._management = {}
        self._signature = None
        self._backoff = 1
        self._next_connect = started_utc
        self._flatten_retry_at = started_utc
        self._flatten_submitted = False
        self._flatten_logged = False
        self._executions = {}
        self._mismatch_logged = False
        self.market_closed = False

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    @property
    def log(self):
        return self.runner.logger

    def entries_allowed(self, params: dict, now_utc: datetime) -> bool:
        if self.market_closed or now_utc >= self.flatten_at:
            return False
        strategy = params.get('STRATEGY_PARAMS', {})
        if not strategy.get('use_time_range_filter'):
            return True
        start = strategy['entry_start_hour'] * 60 + strategy['entry_start_minute']
        # The bar opening at entry_end is submitted when it closes, five minutes later.
        end = (strategy['entry_end_hour'] * 60 + strategy['entry_end_minute'] + 5) % 1440
        utc = now_utc.astimezone(UTC)
        minute = utc.hour * 60 + utc.minute
        return start <= minute <= end if start <= end else minute >= start or minute <= end

    async def _try_connect(self, params: dict) -> bool:
        ib = self.runner.ib
        try:
            await ib.connectAsync(params['IB_HOST'], params['IB_PORT'], clientId=params['IB_CLIENT_ID'])
        except Exception as exc:
            ib.disconnect()
            self.log.warning(
                f"[SESSION] Connect failed (clientId={params['IB_CLIENT_ID']}): {exc}; "
                f"retrying in {self._backoff}s")
            self._next_connect = self._now() + timedelta(seconds=self._backoff)
            self._backoff = min(self._backoff * 2, _MAX_BACKOFF_SECONDS)
            return False
        self._backoff = 1
        return True

    async def connect(self, params: dict) -> bool:
        if self.report:
            self.report.attach()
        while not await self._try_connect(params):
            if self._now() >= self.flatten_at:
                self.exit_code = EXIT_NOT_CONNECTED
                self.log.critical(f"[SESSION] {self.pair} never connected; check positions in TWS.")
                await self._report_protection(params)
                return False
            await asyncio.sleep(max((self._next_connect - self._now()).total_seconds(), 0))
        if self.report:
            self.report.open()
        return True

    async def reconnect(self, params: dict) -> bool:
        """One backoff-paced attempt, so the caller keeps checking the flatten deadline."""
        if self._now() < self._next_connect or not await self._try_connect(params):
            return False
        self.log.info(f"[SESSION] {self.pair} reconnected; re-syncing fills and orders.")
        try:
            fills = await self.runner._await_with_timeout(
                self.runner.ib.reqExecutionsAsync(),
                self.runner._ib_request_timeout_seconds(params),
                f"reqExecutionsAsync[{self.pair}]-reconnect", default=[])
            self._record_executions(fills)
            fills = [f for f in fills or []
                     if self.runner._is_own_client(getattr(f.execution, 'clientId', None))]
            for fill in fills:
                self.runner._on_ib_exec_details_event(None, fill)
            self.runner._adopt_working_brackets_on_restart(params, fills)
        except Exception as exc:
            self.log.error(f"[SESSION] Re-sync after reconnect failed: {exc}", exc_info=True)
        if self.report:
            self.report.open()
            self.report.note('SESSION', 'reconnected')
            self.report.sync()
        return True

    async def _open_orders(self, params: dict):
        """Working orders for the pair across all API clients, or None if unknown."""
        ib = self.runner.ib
        requested = await self.runner._await_with_timeout(
            ib.reqAllOpenOrdersAsync(), self.runner._ib_request_timeout_seconds(params),
            f"reqAllOpenOrdersAsync[{self.pair}]", default=None)
        if requested is None:
            return None
        trades = {id(t): t for t in list(requested) + list(ib.openTrades())}
        return [
            t for t in trades.values()
            if self.runner._contract_matches_forex_pair(t.contract, self.pair)
            and t.orderStatus.status not in _DONE_ORDER
        ]

    async def prepare(self, params: dict, fills: list) -> bool:
        """Called after startup reconciliation and bracket adoption."""
        orders = await self._open_orders(params)
        if orders is None:
            self.log.warning(f"[SESSION] {self.pair} could not check for other clients' orders.")
        foreign = [t for t in orders or [] if t.order.clientId != params['IB_CLIENT_ID']]
        if foreign:
            details = ', '.join(f"clientId={t.order.clientId} orderId={t.order.orderId}" for t in foreign)
            self.log.critical(
                f"[SESSION] {self.pair} has orders owned by other clients ({details}). "
                f"Not trading; resolve in TWS.")
            self.exit_code = EXIT_FOREIGN_ORDERS
            return False
        self._restore_state(fills)
        orphans = self._orphan_stops(orders or [])
        if orphans:
            details = ', '.join(f"orderId={t.order.orderId}" for t in orphans)
            message = (f"[SESSION] {self.pair} has stop orders with no matching trade ({details}); "
                       f"they could open a position. Not trading; check TWS.")
            self.log.critical(message)
            if self.report:
                self.report.note('ALERT', message)
            self.exit_code = EXIT_FOREIGN_ORDERS
            return False
        self.log.info(
            f"[SESSION] {self.pair} clientId={params['IB_CLIENT_ID']} flatten at "
            f"{self.flatten_at.astimezone(ET):%Y-%m-%d %H:%M %Z} ({self.flatten_at:%H:%M} UTC)")
        return await self._check_market_hours(params)

    def _entry_windows(self, params: dict) -> list:
        """UTC (start, end) stretches of this trading day in which entries are allowed."""
        day = self.trading_day
        previous = day - timedelta(days=1)
        opens = datetime(previous.year, previous.month, previous.day, 17, tzinfo=ET).astimezone(timezone.utc)
        strategy = params.get('STRATEGY_PARAMS', {})
        if not strategy.get('use_time_range_filter'):
            return [(opens, self.flatten_at)]
        start = strategy['entry_start_hour'] * 60 + strategy['entry_start_minute']
        end = strategy['entry_end_hour'] * 60 + strategy['entry_end_minute']
        length = timedelta(minutes=(end - start) % 1440 + 5)
        windows = []
        for date_ in (previous, day):
            begin = datetime(date_.year, date_.month, date_.day, tzinfo=timezone.utc) + timedelta(minutes=start)
            clipped = max(begin, opens), min(begin + length, self.flatten_at)
            if clipped[0] < clipped[1]:
                windows.append(clipped)
        return windows

    def _clamp_to_early_close(self, closes) -> None:
        """Flatten 15 minutes before an early close; normal days are left unchanged."""
        if closes is None:
            return
        self.deadline = min(self.deadline, closes - timedelta(minutes=1))
        flatten_at = min(self.flatten_at, closes - timedelta(minutes=15))
        if flatten_at == self.flatten_at:
            return
        self.log.warning(
            f"[HOLIDAY] {self.pair} early close {closes.astimezone(ET):%H:%M %Z}: EOD flatten moved from "
            f"{self.flatten_at.astimezone(ET):%H:%M} to {flatten_at.astimezone(ET):%H:%M}.")
        self.flatten_at = flatten_at
        if self.report:
            self.report.flatten_at = flatten_at
            self.report.note('SESSION', f"early close; EOD flatten at {flatten_at.astimezone(ET):%H:%M %Z}")

    async def _check_market_hours(self, params: dict) -> bool:
        """False ends a flat session on a closed market. Any doubt continues startup."""
        from itrading.src.market_hours import market_status
        try:
            details = await self.runner._await_with_timeout(
                self.runner.ib.reqContractDetailsAsync(self.runner.Forex(self.pair)),
                self.runner._ib_request_timeout_seconds(params),
                f"reqContractDetailsAsync[{self.pair}]", default=None)
            if not details:
                raise ValueError('no contract details returned')
            is_open, reason, closes = market_status(
                details[0].tradingHours, details[0].timeZoneId, self.trading_day, self._entry_windows(params))
        except Exception as exc:
            self.log.warning(
                f"[HOLIDAY] {self.pair} could not check IBKR tradingHours ({exc}); continuing startup.")
            return True
        if is_open:
            self._clamp_to_early_close(closes)
            return True
        self.market_closed = True
        self._clamp_to_early_close(closes)
        message = f"[HOLIDAY] Market closed per IBKR tradingHours: {self.pair} {reason}."
        if self.report:
            self.report.note('SESSION', message)
        if not await self.is_flat(params):
            self.log.critical(
                f"{message} Position or orders not confirmed flat; no new entries, "
                f"continuing to manage them. Check TWS.")
            return True
        self.log.info(f"{message} Exiting.")
        self.exit_code = EXIT_FLAT
        return False

    def _open_ledger_trades(self) -> list:
        bridge = self.runner.live_lifecycle_bridge
        if bridge is None:
            return []
        return [t for t in bridge.trades.values()
                if t.symbol.upper() == self.pair and t.status not in _TERMINAL_TRADE]

    def _restore_state(self, fills: list) -> None:
        """Recover entry times, and positions whose bracket is gone, from the previous run."""
        bridge = self.runner.live_lifecycle_bridge
        if bridge is None or not self.state_file.exists():
            return
        saved = type(bridge).load_from_file(self.state_file, self.log)
        live = {t.parent_order_id: t for t in self._open_ledger_trades()}
        filled_ids = {getattr(f.execution, 'orderId', None) for f in fills or []}
        position = self.runner._get_net_position_for_forex_pair(self.pair)
        unclaimed = abs(position['qty']) if position else 0.0
        for old in saved.trades.values():
            if old.symbol.upper() != self.pair or old.status in _TERMINAL_TRADE or old.remaining_size <= 0:
                continue
            current = live.get(old.parent_order_id)
            if current is not None:
                current.entry_time = old.entry_time or current.entry_time
                current.entry_price = current.entry_price or old.entry_price
                continue
            exit_ids = {old.take_profit_order_id, old.stop_loss_order_id, old.manual_exit_order_id} - {None}
            sign = 1 if old.direction == 'LONG' else -1
            # Restoring a position the broker no longer holds would later open a reverse one.
            if exit_ids & filled_ids or position is None or position['qty'] * sign <= 0 \
                    or unclaimed < old.remaining_size:
                self.log.warning(
                    f"[SESSION] Saved trade for parent {old.parent_order_id} not confirmed by broker; ignored.")
                continue
            unclaimed -= old.remaining_size
            old.trade_id = f"LIVE-{bridge._next_trade_id:06d}"
            bridge._next_trade_id += 1
            bridge.trades[old.trade_id] = old
            for order_id in (old.parent_order_id, *exit_ids):
                if order_id:
                    bridge.order_to_trade[int(order_id)] = old.trade_id
            self.log.critical(
                f"[SESSION] Restored {old.trade_id} without a bracket; unless a restored stop is "
                f"working it is unprotected until the EOD flatten. Check TWS.")

    def _save_state(self) -> None:
        bridge = self.runner.live_lifecycle_bridge
        if bridge is None:
            return
        signature = [
            (t.trade_id, t.status, t.remaining_size, t.entry_time,
             t.take_profit_order_id, t.stop_loss_order_id, t.manual_exit_order_id)
            for t in bridge.trades.values()]
        if signature != self._signature and bridge.save_to_file(self.state_file):
            self._signature = signature

    def _orphan_stops(self, orders: list) -> list:
        """Working stops that belong to no open trade and no working parent order."""
        if self._open_ledger_trades():
            return []
        working = {t.order.orderId for t in orders}
        return [t for t in orders
                if str(getattr(t.order, 'orderType', '')).startswith('STP')
                and getattr(t.order, 'parentId', 0) not in working]

    def _record_executions(self, fills=None) -> None:
        """Keep the pair's signed fills; ib_async forgets them on disconnect."""
        for fill in list(self.runner.ib.fills()) + list(fills or []):
            if not self.runner._contract_matches_forex_pair(fill.contract, self.pair):
                continue
            execution = fill.execution
            # A corrected execution repeats the id with a new suffix.
            key = execution.execId.rsplit('.', 1)[0]
            self._executions[key] = execution.shares if execution.side == 'BOT' else -execution.shares

    def _flat_by_executions(self) -> bool:
        """True when this session saw a trade close and its fills net to zero."""
        self._record_executions()
        bridge = self.runner.live_lifecycle_bridge
        return (bool(self._executions) and abs(sum(self._executions.values())) < 0.5
                and bridge is not None
                and any(t.symbol.upper() == self.pair and t.status == 'CLOSED' for t in bridge.trades.values()))

    async def is_flat(self, params: dict) -> bool:
        orders = await self._open_orders(params)
        if orders != [] or any(t.remaining_size > 0 for t in self._open_ledger_trades()):
            return False
        position = self.runner._get_net_position_for_forex_pair(self.pair)
        if position is None:
            return True
        if not self._flat_by_executions():
            return False
        if not self._mismatch_logged:
            self.log.warning(
                f"[SESSION] {self.pair} positions() shows {position['qty']} but this session's fills net "
                f"to zero; treating as flat. Check TWS.")
            self._mismatch_logged = True
        return True

    async def _flatten(self, params: dict) -> None:
        # Include trades whose bracket expired or was rejected, if the broker confirms the side.
        position = self.runner._get_net_position_for_forex_pair(self.pair)
        if position is not None:
            for trade in self._open_ledger_trades():
                sign = 1 if trade.direction == 'LONG' else -1
                if trade.remaining_size > 0 and position['qty'] * sign > 0:
                    self.runner._eod_protected_trade_ids.add(trade.trade_id)
        self._flatten_submitted = await self.runner._graceful_flatten_positions_and_orders(self.pair, params)

    async def tick(self, params: dict) -> bool:
        """One main-loop pass. True ends the session."""
        # Read fills before returning True: disconnecting clears them.
        try:
            self._record_executions()
            done = await self._tick(params)
            if self.report:
                self.report.sync()
                self.report.finished = done
            return done
        except Exception as exc:
            self.log.error(f"[SESSION] {self.pair} loop error: {exc}", exc_info=True)
            if self._now() < self.deadline:
                return False
            self.exit_code = EXIT_NOT_FLAT
            await self._report_protection(params)
            return True

    async def _tick(self, params: dict) -> bool:
        now = self._now()
        connected = self.runner.ib.isConnected()
        if now < self.flatten_at:
            if connected:
                await self.runner._run_order_management_cycle(params, self._management, now)
                self._save_state()
            return False

        if not self._flatten_logged:
            self.log.info(f"[SESSION] {self.pair} EOD flatten started.")
            if self.report:
                self.report.note('FLATTEN', 'EOD flatten started')
            self._flatten_logged = True
        if connected:
            if now >= self._flatten_retry_at:
                # Never stack a second market order on one that is still working.
                orders = await self._open_orders(params) if self._flatten_submitted else []
                if orders is not None and not any(t.order.orderType == 'MKT' for t in orders):
                    if not await self.is_flat(params):
                        await self._flatten(params)
                self._flatten_retry_at = self._now() + timedelta(seconds=self.runner._EOD_RETRY_SECONDS)
            flat = await self.is_flat(params)
            self._save_state()
            if flat:
                self.log.info(f"[SESSION] {self.pair} FLAT: position=0, open orders=[]. Exiting.")
                self.exit_code = EXIT_FLAT
                return True
        if self._now() >= self.deadline:
            self.exit_code = EXIT_NOT_FLAT if connected else EXIT_NOT_CONNECTED
            self.log.critical(f"[SESSION] {self.pair} NOT confirmed flat by the deadline; check TWS now.")
            await self._report_protection(params)
            return True
        return False

    async def _report_protection(self, params: dict) -> None:
        """Say whether the broker shows a working stop, for the exit 2/3 log."""
        confirmed = False
        try:
            if self.runner.ib.isConnected():
                orders = await self._open_orders(params) or []
                position = self.runner._get_net_position_for_forex_pair(self.pair)
                signed = position['qty'] if position else sum(
                    t.remaining_size * (1 if t.direction == 'LONG' else -1) for t in self._open_ledger_trades())
                exit_action = 'SELL' if signed > 0 else 'BUY'
                covered = sum(
                    t.order.totalQuantity - t.orderStatus.filled for t in orders
                    if t.order.orderType == 'STP' and t.order.action == exit_action
                    and t.orderStatus.status in {'PreSubmitted', 'Submitted'})
                confirmed = signed != 0 and covered >= abs(signed) - 0.5
        except Exception as exc:
            self.log.error(f"[SESSION] Protection check failed: {exc}", exc_info=True)
        verdict = ('CONFIRMED working; close the position and cancel the stop manually.' if confirmed
                   else 'UNCONFIRMED; check TWS immediately.')
        self.log.critical(f"[SESSION] {self.pair} protective stop: {verdict}")
        if self.report:
            self.report.note('ALERT', f"not flat; protective stop {verdict}")


def _client_id(value: str) -> int:
    client_id = int(value)
    if client_id not in CLIENT_IDS:
        raise argparse.ArgumentTypeError('client id must be 101-110')
    return client_id


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--pair', type=str.upper)
    target.add_argument('--config', type=Path)
    parser.add_argument('--client-id', type=_client_id, required=True)
    args = parser.parse_args(argv)
    args.config = (args.config or CONFIG_DIR / f'parameters_live_{args.pair.lower()}.json').resolve()
    if not args.config.is_file():
        parser.error(f'config not found: {args.config}')
    configured = str(json.loads(args.config.read_text(encoding='utf-8')).get('FOREX_INSTRUMENT', '')).upper()
    if args.pair and args.pair != configured:
        parser.error(f'{args.config.name} is for {configured}, not {args.pair}')
    args.pair = configured
    return args


def _redirect_output(pair: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    cutoff = datetime.now().timestamp() - LOG_RETENTION_DAYS * 86400
    for old in LOG_DIR.glob(f'{pair}_*.log'):
        if old.stat().st_mtime < cutoff:
            old.unlink()
    stream = open(LOG_DIR / f'{pair}_{datetime.now():%Y%m%d}.log', 'a',
                  encoding='utf-8', errors='replace', buffering=1)
    sys.stdout = sys.stderr = stream


def main(argv=None) -> int:
    args = parse_args(argv)
    # Must precede the runner import, which creates its log handlers immediately.
    _redirect_output(args.pair)
    os.environ['ITRADING_PARAMS_FILE'] = str(args.config)
    os.environ['ITRADING_FOREX_INSTRUMENT'] = args.pair
    os.environ['ITRADING_IB_CLIENT_ID'] = str(args.client_id)

    sys.path.insert(0, str(ROOT))
    from itrading.scripts import run_forex_live as runner
    from itrading.src.live_trade_report import LiveTradeReport

    params = runner.load_params()
    if not runner._eod_flatten_enabled(params):
        runner.logger.critical(f"[SESSION] enable_eod_flatten is off for {args.pair}; refusing to start.")
        return EXIT_ERROR
    session = PairSession(runner, args.pair, datetime.now(timezone.utc))
    runner.entry_guard = session.entries_allowed
    session.report = LiveTradeReport(
        runner.ib, args.pair, args.client_id, session.trading_day, session.flatten_at,
        REPORTS_DIR / args.pair, runner._contract_matches_forex_pair,
        lambda: (runner._get_net_position_for_forex_pair(args.pair) or {}).get('qty'), runner.logger)
    runner.util.patchAsyncio()
    try:
        asyncio.run(runner.main(session))
    except KeyboardInterrupt:
        runner.logger.warning("[SESSION] Interrupted; positions are NOT flattened.")
    code = EXIT_ERROR if session.exit_code is None else session.exit_code
    session.report.close('FLAT' if code == EXIT_FLAT else f'NOT CONFIRMED FLAT (exit {code})')
    runner.logger.info(f"[SESSION] {args.pair} exit code {code}")
    return code


if __name__ == '__main__':
    sys.exit(main())
