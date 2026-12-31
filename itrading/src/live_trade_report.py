"""Append-only report of actual IBKR orders and fills for one pair and trading day.

Listen-only: it never places, changes or cancels orders, and its failures are logged
rather than raised into the trading loop.
"""

import functools
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
_COLUMNS = ('Time (ET)', 'Event', 'OrderId', 'Side', 'Type', 'Qty', 'Price', 'Status', 'Detail')
_WIDTHS = (14, 10, 7, 4, 4, 7, 9, 13)
_CANCEL_STATUSES = {'PendingCancel', 'Cancelled', 'ApiCancelled'}


def _guarded(method):
    @functools.wraps(method)
    def wrapper(self, *args):
        try:
            method(self, *args)
        except Exception as exc:
            self.log.error(f"[TRADE-REPORT] {self.pair} {method.__name__} failed: {exc}", exc_info=True)
    return wrapper


def _row(values) -> str:
    cells = [f"{value:<{width}}" for value, width in zip(values, _WIDTHS)]
    return ' | '.join(cells + [values[-1]]).rstrip()


class LiveTradeReport:
    def __init__(self, ib, pair: str, client_id: int, trading_day: date, flatten_at: datetime,
                 report_dir: Path, matches_pair, position_qty, log):
        self.ib, self.pair, self.client_id, self.log = ib, pair, client_id, log
        self.trading_day, self.flatten_at = trading_day, flatten_at
        self.path = Path(report_dir) / f"{pair}_trades_live_{trading_day:%Y%m%d}.txt"
        self.matches_pair, self.position_qty = matches_pair, position_qty
        start = trading_day - timedelta(days=1)
        self.day_start = datetime(start.year, start.month, start.day, 17, tzinfo=ET)
        self._opened = self._closed = False
        self.finished = False  # the session is over, so its own disconnect is expected
        self._orders = {}       # orderId -> (price, qty, type)
        self._statuses = set()
        self._fills = {}        # execId -> signed qty
        self._commissions = {}  # execId -> (amount, currency)
        self._pnl_written = set()
        self._position = 0.0
        self._average = None    # None while the open position's entry price is unknown
        self._trip = self._new_trip()
        self._pending_trips = []
        self._net = {}          # currency -> realized net

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    @_guarded
    def attach(self):
        self.ib.newOrderEvent += self.on_order
        self.ib.orderModifyEvent += self.on_order
        self.ib.openOrderEvent += self.on_order
        self.ib.orderStatusEvent += self.on_status
        self.ib.execDetailsEvent += self.on_fill
        self.ib.commissionReportEvent += self.on_commission
        self.ib.errorEvent += self.on_error
        self.ib.disconnectedEvent += self.on_disconnected

    @_guarded
    def open(self):
        """Create or resume the day's file, then catch up with the broker."""
        if self._opened:
            return
        accounts = [a for a in self.ib.managedAccounts() if isinstance(a, str) and a]
        mode = 'UNKNOWN' if not accounts else 'PAPER' if all(a.startswith('DU') for a in accounts) else 'LIVE'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self._load()
        elif not self._append(
                f"=== {self.pair} ACTUAL {mode} TRADE REPORT (IBKR ORDERS/FILLS ONLY) ===\n"
                f"Trading day: {self.trading_day} | Mode: {mode} | clientId: {self.client_id}\n"
                f"{_row(_COLUMNS)}\n"):
            return
        self._opened = True
        self._event('SESSION', status='STARTED', detail=f"mode={mode} clientId={self.client_id}")
        self._seed_carried_position()
        for trade in self.ib.openTrades():
            self.on_order(trade, 'working at connect')
        self.sync()

    @_guarded
    def sync(self):
        """Record fills and commissions that did not arrive as events."""
        if not self._opened:
            return
        for fill in self._own_fills():
            self._record_fill(fill)
            self._record_commission(fill)
        self._write_pnl()

    @_guarded
    def note(self, event: str, detail: str):
        self._event(event, detail=detail)

    @_guarded
    def close(self, outcome: str):
        if self._closed:
            return
        self.open()
        self.sync()
        self._write_pnl(final=True)
        net = ', '.join(f"{value:+.2f} {currency}" for currency, value in self._net.items()) or '0.00'
        self._closed = self._append(
            f"--- SESSION END {self._now().astimezone(ET):%Y-%m-%d %H:%M:%S} ET | {outcome} | "
            f"fills={len(self._fills)} net={net} ---\n")

    # -- IB event handlers -------------------------------------------------

    def _is_ours(self, trade) -> bool:
        return trade.order.clientId == self.client_id and self.matches_pair(trade.contract, self.pair)

    @_guarded
    def on_order(self, trade, note=''):
        if not self._opened or not self._is_ours(trade):
            return
        order = trade.order
        price = order.lmtPrice if order.orderType == 'LMT' else order.auxPrice if order.orderType == 'STP' else None
        signature = (price, float(order.totalQuantity), order.orderType)
        previous = self._orders.get(order.orderId)
        if previous == signature:
            return
        event = 'ORDER' if previous is None else 'MODIFY'
        if self._event(event, order.orderId, order.action, order.orderType, order.totalQuantity, price,
                       trade.orderStatus.status, self._tag(note)):
            self._orders[order.orderId] = signature

    @_guarded
    def on_status(self, trade):
        if not self._opened or not self._is_ours(trade):
            return
        self.on_order(trade)
        order, status = trade.order, trade.orderStatus
        key = (order.orderId, status.status, status.filled)
        if key in self._statuses:
            return
        price, qty, _ = self._orders.get(order.orderId, (None, order.totalQuantity, order.orderType))
        event = 'CANCEL' if status.status in _CANCEL_STATUSES else 'STATUS'
        if self._event(event, order.orderId, order.action, order.orderType, qty, price, status.status,
                       self._tag(f"filled={status.filled:g}" if status.filled else '')):
            self._statuses.add(key)

    @_guarded
    def on_fill(self, trade, fill):
        if self._opened and self._is_own_fill(fill):
            self._record_fill(fill)

    @_guarded
    def on_commission(self, trade, fill, report):
        if self._opened and self._is_own_fill(fill):
            self._record_fill(fill)
            self._record_commission(fill)
            self._write_pnl()

    @_guarded
    def on_error(self, req_id, code, message, contract=None):
        if req_id in self._orders:
            self._event('ERROR', req_id, detail=f"code={code} {' '.join(str(message).split())}")

    @_guarded
    def on_disconnected(self):
        if self._opened and not self._closed and not self.finished:
            self._event('SESSION', status='DISCONNECTED')

    # -- fills and P&L -----------------------------------------------------

    def _is_own_fill(self, fill) -> bool:
        execution = fill.execution
        return (execution.clientId == self.client_id and self.matches_pair(fill.contract, self.pair)
                and execution.time >= self.day_start)

    def _own_fills(self) -> list:
        return sorted((f for f in self.ib.fills() if self._is_own_fill(f)), key=lambda f: f.execution.time)

    def _seed_carried_position(self):
        broker = self.position_qty()
        unseen = sum(f.execution.shares * (1 if f.execution.side == 'BOT' else -1)
                     for f in self._own_fills() if f.execution.execId not in self._fills)
        carried = (broker or 0.0) - unseen - self._position
        if abs(carried) >= 0.5:
            self._position += carried
            self._average = None
            self._event('SESSION', status='CARRIED', qty=carried,
                        detail='position not opened in this report; its P&L is unavailable')

    def _record_fill(self, fill):
        execution = fill.execution
        if execution.execId in self._fills:
            return
        side = 'BUY' if execution.side == 'BOT' else 'SELL'
        signed = execution.shares * (1 if side == 'BUY' else -1)
        order_type = self._orders.get(execution.orderId, (None, None, ''))[2]
        if self._position * signed >= 0:
            role = 'entry'
        else:
            role = {'LMT': 'take-profit', 'STP': 'stop-loss'}.get(order_type, 'exit')
        if execution.time >= self.flatten_at and role != 'entry':
            role = 'EOD flatten'
        if not self._event('FILL', execution.orderId, side, order_type, execution.shares, execution.price,
                           'Filled', f"{role} execId={execution.execId}", execution.time):
            return
        self._apply_fill(execution.execId, signed, execution.price)

    def _record_commission(self, fill):
        report = fill.commissionReport
        exec_id = fill.execution.execId
        if not report or report.execId != exec_id or exec_id in self._commissions:
            return
        realized = report.realizedPNL
        extra = f" ibRealized={realized:.2f}" if realized and abs(realized) < 1e12 else ''
        if self._event('COMMISSION', fill.execution.orderId,
                       detail=f"{report.commission:.2f} {report.currency} execId={exec_id}{extra}"):
            self._commissions[exec_id] = (report.commission, report.currency)

    @staticmethod
    def _new_trip():
        return {'ids': [], 'gross': 0.0, 'known': True, 'price': 0.0, 'closed': False}

    def _apply_fill(self, exec_id, signed, price):
        self._fills[exec_id] = signed
        trip = self._trip
        trip['ids'].append(exec_id)
        before = self._position
        self._position += signed
        if before * signed >= 0:
            if before == 0:
                self._average = price
            elif self._average is not None:
                self._average = (self._average * before + price * signed) / self._position
            return
        closed = min(abs(before), abs(signed))
        trip['closed'], trip['price'] = True, price
        if self._average is None:
            trip['known'] = False
        else:
            trip['gross'] += (price - self._average) * closed * (1 if before > 0 else -1)
        if abs(self._position) < 0.5:
            self._position = 0.0
        elif self._position * before < 0:
            self._average = price
        else:
            return
        self._pending_trips.append(trip)
        self._trip = self._new_trip()

    def _write_pnl(self, final=False):
        for trip in list(self._pending_trips):
            trip_id = trip['ids'][-1]
            if trip_id not in self._pnl_written:
                complete = all(i in self._commissions for i in trip['ids'])
                if not complete and not final:
                    continue
                if not self._write_trip(trip, trip_id, complete):
                    continue
                self._pnl_written.add(trip_id)
            self._pending_trips.remove(trip)

    def _trip_result(self, trip, complete):
        base, quote = self.pair[:3], self.pair[3:]
        gross, currency = trip['gross'], quote
        if base == 'USD':
            gross, currency = gross / trip['price'], 'USD'
        fees = [self._commissions[i] for i in trip['ids'] if i in self._commissions]
        net = None
        if trip['known'] and complete and all(c == currency for _, c in fees):
            net = gross - sum(amount for amount, _ in fees)
        return gross, currency, fees, net

    def _write_trip(self, trip, trip_id, complete) -> bool:
        gross, currency, fees, net = self._trip_result(trip, complete)
        totals = {}
        for amount, fee_currency in fees:
            totals[fee_currency] = totals.get(fee_currency, 0.0) + amount
        commission = '+'.join(f"{v:.2f} {c}" for c, v in totals.items()) or 'n/a'
        detail = (f"gross={f'{gross:+.2f} {currency}' if trip['known'] else 'n/a'} "
                  f"commission={commission if complete else 'pending'} "
                  f"net={f'{net:+.2f} {currency}' if net is not None else 'n/a'} trip={trip_id}")
        if not self._event('PNL', detail=detail):
            return False
        if net is not None:
            self._net[currency] = self._net.get(currency, 0.0) + net
        return True

    # -- file --------------------------------------------------------------

    def _load(self):
        """Rebuild fill, commission and P&L state after a restart on the same trading day."""
        for line in self.path.read_text(encoding='utf-8', errors='replace').splitlines():
            cells = [c.strip() for c in line.split('|', len(_WIDTHS))]
            if len(cells) != len(_COLUMNS):
                continue
            event, side, qty, price, detail = cells[1], cells[3], cells[5], cells[6], cells[8]
            exec_id = re.search(r'execId=(\S+)', detail)
            if event == 'SESSION' and cells[7] == 'CARRIED':
                self._position += float(qty)
                self._average = None
            elif event == 'FILL' and exec_id:
                signed = float(qty) * (1 if side == 'BUY' else -1)
                self._apply_fill(exec_id.group(1), signed, float(price))
            elif event == 'COMMISSION' and exec_id:
                amount, currency = detail.split()[:2]
                self._commissions[exec_id.group(1)] = (float(amount), currency)
            elif event == 'PNL':
                self._pnl_written.add(detail.rsplit('trip=', 1)[-1])
                net = re.search(r'net=(\S+) (\w+)', detail)
                if net:
                    self._net[net.group(2)] = self._net.get(net.group(2), 0.0) + float(net.group(1))

    def _tag(self, note: str) -> str:
        return f"EOD {note}".strip() if self._now() >= self.flatten_at else note

    def _event(self, event, order_id='', side='', order_type='', qty=None, price=None,
               status='', detail='', at=None) -> bool:
        if not self._opened:
            return False
        stamp = (at or self._now()).astimezone(ET)
        return self._append(_row((
            f"{stamp:%m-%d %H:%M:%S}", event, str(order_id), side, order_type,
            '' if qty is None else f"{float(qty):.10g}",
            '' if not price else f"{float(price):.10g}", status, detail)) + '\n')

    def _append(self, text: str) -> bool:
        try:
            with open(self.path, 'a', encoding='utf-8') as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            return True
        except OSError as exc:
            self.log.error(f"[TRADE-REPORT] {self.pair} write failed: {exc}")
            return False
