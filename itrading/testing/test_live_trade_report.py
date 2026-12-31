"""Warm-up report vs. actual trade report, with a mocked IB.

Run: python -m unittest itrading.testing.test_live_trade_report
"""

import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from eventkit import Event

from itrading.src import strategy
from itrading.src.live_trade_report import LiveTradeReport

FLATTEN_AT = datetime(2026, 1, 5, 21, 45, tzinfo=timezone.utc)


class FakeIB:
    def __init__(self):
        for name in ('newOrderEvent', 'orderModifyEvent', 'openOrderEvent', 'orderStatusEvent',
                     'execDetailsEvent', 'commissionReportEvent', 'errorEvent', 'disconnectedEvent'):
            setattr(self, name, Event(name))
        self.known_fills = []

    def managedAccounts(self):
        return ['DU000000']

    def openTrades(self):
        return []

    def fills(self):
        return self.known_fills


def order_trade(order_id, action, order_type, lmt=0.0, aux=0.0, status='Submitted', client_id=101):
    return SimpleNamespace(
        contract='AUDUSD',
        order=SimpleNamespace(orderId=order_id, clientId=client_id, action=action, orderType=order_type,
                              totalQuantity=1000, lmtPrice=lmt, auxPrice=aux),
        orderStatus=SimpleNamespace(status=status, filled=0.0))


def fill(exec_id, order_id, side, price, hour=15, client_id=101, commission=2.0):
    return SimpleNamespace(
        contract='AUDUSD',
        execution=SimpleNamespace(execId=exec_id, orderId=order_id, side=side, shares=1000.0, price=price,
                                  clientId=client_id, time=datetime(2026, 1, 5, hour, tzinfo=timezone.utc)),
        commissionReport=SimpleNamespace(execId=exec_id if commission else '', commission=commission,
                                         currency='USD', realizedPNL=0.0))


class LiveTradeReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.ib = FakeIB()
        self.position = None
        self.log = MagicMock()

    def make(self):
        report = LiveTradeReport(
            self.ib, 'AUDUSD', 101, date(2026, 1, 5), FLATTEN_AT, self.folder,
            lambda contract, pair: contract == pair, lambda: self.position, self.log)
        report._now = lambda: datetime(2026, 1, 5, 15, tzinfo=timezone.utc)
        report.attach()
        report.open()
        return report

    def lines(self, report, event):
        return [line for line in report.path.read_text(encoding='utf-8').splitlines()
                if f'| {event} ' in line]

    def test_events_are_written_as_they_happen_and_pnl_on_flatten(self):
        report = self.make()
        entry = order_trade(41, 'BUY', 'MKT')
        target = order_trade(42, 'SELL', 'LMT', lmt=0.66)
        self.ib.newOrderEvent.emit(entry)
        self.ib.newOrderEvent.emit(target)
        opened = fill('a.1', 41, 'BOT', 0.65)
        self.ib.execDetailsEvent.emit(entry, opened)
        self.assertEqual(len(self.lines(report, 'FILL')), 1)

        report._now = lambda: datetime(2026, 1, 5, 21, 46, tzinfo=timezone.utc)
        target.order.lmtPrice = 0.651
        self.ib.openOrderEvent.emit(target)
        target.orderStatus.status = 'Cancelled'
        self.ib.orderStatusEvent.emit(target)
        closed = fill('a.2', 43, 'SLD', 0.657, hour=22)
        self.ib.known_fills = [opened, closed]
        report.sync()
        report.sync()
        report.close('FLAT')

        self.assertIn('EOD', self.lines(report, 'MODIFY')[0])
        self.assertEqual(len(self.lines(report, 'CANCEL')), 1)
        self.assertIn('EOD flatten', self.lines(report, 'FILL')[1])
        self.assertEqual(len(self.lines(report, 'COMMISSION')), 2)
        pnl, = self.lines(report, 'PNL')
        self.assertIn('gross=+7.00 USD commission=4.00 USD net=+3.00 USD', pnl)
        self.assertIn('| FLAT | fills=2 net=+3.00 USD', report.path.read_text(encoding='utf-8'))

    def test_restart_appends_without_duplicates_and_keeps_entry_price(self):
        opened = fill('a.1', 41, 'BOT', 0.65)
        self.ib.known_fills = [opened]
        self.position = 1000.0
        self.make()
        self.ib = FakeIB()  # new process
        self.ib.known_fills = [opened, fill('a.2', 43, 'SLD', 0.657)]
        self.position = None

        report = self.make()

        self.assertEqual(len(self.lines(report, 'FILL')), 2)
        self.assertIn('net=+3.00 USD', self.lines(report, 'PNL')[0])
        self.assertNotIn('CARRIED', report.path.read_text(encoding='utf-8'))

    def test_other_clients_and_previous_day_are_excluded_and_carry_has_no_pnl(self):
        stale = fill('old', 1, 'BOT', 0.6)
        stale.execution.time = datetime(2026, 1, 4, 20, tzinfo=timezone.utc)
        self.ib.known_fills = [stale, fill('other', 2, 'BOT', 0.6, client_id=19),
                               fill('a.2', 43, 'SLD', 0.657, commission=0)]
        report = self.make()
        self.ib.newOrderEvent.emit(order_trade(2, 'BUY', 'MKT', client_id=19))
        report.close('FLAT')

        self.assertEqual(len(self.lines(report, 'FILL')), 1)
        self.assertEqual(self.lines(report, 'ORDER'), [])
        self.assertIn('gross=n/a commission=pending net=n/a', self.lines(report, 'PNL')[0])

    def test_write_failure_is_logged_not_raised(self):
        report = self.make()
        with patch('builtins.open', side_effect=PermissionError('locked')):
            self.ib.newOrderEvent.emit(order_trade(41, 'BUY', 'MKT'))
        self.log.error.assert_called()
        self.ib.openOrderEvent.emit(order_trade(41, 'BUY', 'MKT'))
        self.assertEqual(len(self.lines(report, 'ORDER')), 1)

    def test_warmup_report_is_a_separate_clearly_named_file(self):
        owner = MagicMock()
        owner.p.export_trade_reports = True
        owner.p.instrument_name = 'AUDUSD'
        owner._data_filename = ''
        with patch.object(strategy, '__file__', str(self.folder / 'src' / 'strategy.py')), patch('builtins.print'):
            strategy.ITradingStrategy._init_trade_reporting(owner)
        if owner.trade_report_file:
            owner.trade_report_file.close()
        live = self.make().path

        warmup, = (self.folder / 'reports' / 'AUDUSD').glob('AUDUSD_historical_warmup_*.txt')
        self.assertIn('SIMULATED - NOT EXECUTIONS', warmup.read_text(encoding='utf-8'))
        self.assertEqual(live.name, 'AUDUSD_trades_live_20260105.txt')
        self.assertNotIn('WARM-UP', live.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
