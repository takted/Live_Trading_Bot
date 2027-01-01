"""Mocked-IB tests for the per-pair session runner.

Run: python -m unittest itrading.testing.test_run_fx_pair
"""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from itrading.scripts import run_forex_live as runner
from itrading.scripts import run_fx_pair
from itrading.src.live_lifecycle_bridge import LiveLifecycleBridge

PARAMS = {'FOREX_INSTRUMENT': 'USDCHF', 'IB_CLIENT_ID': 109, 'IB_HOST': '127.0.0.1', 'IB_PORT': 7497,
          'STRATEGY_PARAMS': {'use_time_range_filter': True, 'entry_start_hour': 22, 'entry_start_minute': 30,
                              'entry_end_hour': 6, 'entry_end_minute': 0}}


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def session(pair='USDCHF', started=utc(2026, 1, 5, 7)):
    return run_fx_pair.PairSession(runner, pair, started)


def filled_bridge():
    bridge = LiveLifecycleBridge(MagicMock())
    trade_id = bridge.register_signal(
        'USDCHF', {'direction': 'LONG', 'size': 5000, 'stop_loss': 0.86, 'take_profit': 0.87})
    bridge.register_bracket_orders(trade_id, 174, 175, 176)
    bridge.on_order_status(174, 'Filled', filled=5000, avg_fill_price=0.865)
    return bridge


class ScheduleTests(unittest.TestCase):
    def test_flatten_time_follows_dst_and_trading_day_roll(self):
        self.assertEqual(session(started=utc(2026, 1, 5, 7)).flatten_at, utc(2026, 1, 5, 21, 45))
        self.assertEqual(session(started=utc(2026, 7, 6, 7)).flatten_at, utc(2026, 7, 6, 20, 45))
        # 17:25 ET belongs to the next trading day.
        self.assertEqual(session('NZDUSD', utc(2026, 1, 5, 22, 25)).flatten_at, utc(2026, 1, 6, 19, 45))

    def test_late_nzdusd_start_flattens_immediately_instead_of_next_day(self):
        started = utc(2026, 1, 5, 21, 0)  # 16:00 ET
        self.assertLess(session('NZDUSD', started).flatten_at, started)

    def test_entry_window_crosses_midnight_and_closes_at_flatten(self):
        pair = session(started=utc(2026, 1, 5, 22, 25))
        allowed = lambda *at: pair.entries_allowed(PARAMS, utc(*at))
        self.assertFalse(allowed(2026, 1, 5, 22, 29))
        self.assertTrue(allowed(2026, 1, 5, 23, 59))
        self.assertTrue(allowed(2026, 1, 6, 6, 5))
        self.assertFalse(allowed(2026, 1, 6, 6, 6))
        unfiltered = {'STRATEGY_PARAMS': {}}
        self.assertFalse(pair.entries_allowed(unfiltered, pair.flatten_at))

    def test_client_id_outside_range_is_rejected(self):
        with patch('sys.stderr'), self.assertRaises(SystemExit):
            run_fx_pair.parse_args(['--pair', 'EURUSD', '--client-id', '11'])


class EntryGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_vetoed_entry_places_no_order(self):
        ib = MagicMock()
        with patch.object(runner, 'ib', ib), patch.object(runner, 'entry_guard', lambda *_: False):
            await runner.execute_live_trade(MagicMock(), {}, PARAMS)
        ib.placeOrder.assert_not_called()


class RunLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_loop_survives_disconnect_and_ends_when_session_is_done(self):
        ib = MagicMock()
        state = {'connected': True}
        ib.isConnected.side_effect = lambda: state['connected']
        ib.reqExecutionsAsync = AsyncMock(return_value=[])
        ib.qualifyContractsAsync = AsyncMock(return_value=[object()])

        async def reconnect(params):
            state['connected'] = True
            return True

        ticks = []

        async def tick(params):
            ticks.append(state['connected'])
            state['connected'] = len(ticks) != 1  # drop the link after the first pass
            return len(ticks) == 3

        fake = SimpleNamespace(connect=AsyncMock(return_value=True), prepare=AsyncMock(return_value=True),
                               reconnect=reconnect, tick=tick)
        with patch.object(runner, 'ib', ib), patch.object(runner, 'logger', MagicMock()), \
                patch.object(runner, 'load_params', return_value=dict(PARAMS)), \
                patch.object(runner, '_init_bars_report'), patch.object(runner, '_set_logging_instrument'), \
                patch.object(runner, '_setup_ib_lifecycle_handlers'), \
                patch.object(runner, '_get_completed_orders_for_instrument', AsyncMock(return_value=[])), \
                patch.object(runner, '_repair_expired_day_exit_orders_on_restart', AsyncMock()), \
                patch.object(runner, '_adopt_working_brackets_on_restart', return_value=0), \
                patch.object(runner, 'run_historical_analysis', AsyncMock(side_effect=OSError('warm-up'))), \
                patch.object(runner.asyncio, 'sleep', AsyncMock()), \
                patch.object(runner, 'live_lifecycle_bridge', None):
            await runner.run_bot(fake)

        self.assertEqual(len(ticks), 3)
        self.assertEqual(ib.reqRealTimeBars.call_count, 2)


class FlattenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        runner._eod_protected_trade_ids.clear()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.ib = MagicMock()
        self.ib.isConnected.return_value = True
        self.position = None
        self.orders = []
        self.ib.reqAllOpenOrdersAsync = AsyncMock(side_effect=lambda: list(self.orders))
        self.ib.openTrades.return_value = []
        self.bridge = filled_bridge()
        for name, value in (('ib', self.ib), ('live_lifecycle_bridge', self.bridge),
                            ('logger', MagicMock()),
                            ('_get_net_position_for_forex_pair', lambda pair: self.position)):
            patcher = patch.object(runner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make(self, now):
        pair = session()
        pair.state_file = self.folder / 'state.json'
        pair._now = lambda: now
        return pair

    def working_order(self, client_id=109):
        return SimpleNamespace(
            contract=SimpleNamespace(symbol='USD', currency='CHF', secType='CASH', localSymbol='USD.CHF'),
            order=SimpleNamespace(clientId=client_id, orderId=175),
            orderStatus=SimpleNamespace(status='Submitted'))

    async def test_exits_zero_only_once_flat(self):
        pair = self.make(utc(2026, 1, 5, 21, 46))
        self.position = {'qty': 5000.0}

        async def flatten(instrument, params):
            self.assertIn('LIVE-000001', runner._eod_protected_trade_ids)
            self.position = None
            self.bridge.trades['LIVE-000001'].status = 'CLOSED'
            return True

        with patch.object(runner, '_graceful_flatten_positions_and_orders', flatten):
            self.assertTrue(await pair.tick(PARAMS))
        self.assertEqual(pair.exit_code, run_fx_pair.EXIT_FLAT)

    async def test_working_close_order_is_not_duplicated_and_deadline_reports_not_flat(self):
        pair = self.make(utc(2026, 1, 5, 21, 46))
        self.position = {'qty': 5000.0}
        self.orders = [self.working_order()]
        flatten = AsyncMock(return_value=True)
        with patch.object(runner, '_graceful_flatten_positions_and_orders', flatten):
            self.assertFalse(await pair.tick(PARAMS))
            pair._now = lambda: utc(2026, 1, 5, 21, 59)
            self.assertTrue(await pair.tick(PARAMS))
        flatten.assert_awaited_once()
        self.assertEqual(pair.exit_code, run_fx_pair.EXIT_NOT_FLAT)

    async def test_orders_from_another_client_stop_startup(self):
        pair = self.make(utc(2026, 1, 5, 7))
        self.orders = [self.working_order(client_id=19)]
        self.assertFalse(await pair.prepare(PARAMS, []))
        self.assertEqual(pair.exit_code, run_fx_pair.EXIT_FOREIGN_ORDERS)

    async def test_saved_trade_is_restored_only_when_broker_holds_it(self):
        state = self.folder / 'state.json'
        self.bridge.save_to_file(state)
        for position, expected in ((None, 0), ({'qty': -5000.0}, 0), ({'qty': 5000.0}, 1)):
            self.position = position
            fresh = LiveLifecycleBridge(MagicMock())
            with patch.object(runner, 'live_lifecycle_bridge', fresh):
                pair = self.make(utc(2026, 1, 5, 7))
                await pair.prepare(PARAMS, [])
            self.assertEqual(len(fresh.trades), expected, position)

    async def test_position_mismatch_is_flat_only_when_session_fills_net_to_zero(self):
        pair = self.make(utc(2026, 1, 5, 21, 46))
        self.position = {'qty': -5000.0}
        self.bridge.trades['LIVE-000001'].status = 'CLOSED'
        contract = self.working_order().contract
        fills = [SimpleNamespace(contract=contract, execution=SimpleNamespace(
            execId=exec_id, side=side, shares=5000.0)) for exec_id, side in (('a.01', 'BOT'), ('b.01', 'SLD'))]

        self.ib.fills.return_value = fills[:1]
        self.assertFalse(await pair.is_flat(PARAMS))
        self.ib.fills.return_value = fills
        self.assertTrue(await pair.is_flat(PARAMS))

    async def test_stop_without_a_trade_blocks_startup(self):
        pair = self.make(utc(2026, 1, 5, 7))
        self.bridge.trades.clear()
        orphan = self.working_order()
        orphan.order.orderType, orphan.order.parentId = 'STP', 0
        self.orders = [orphan]

        self.assertFalse(await pair.prepare(PARAMS, []))
        self.assertEqual(pair.exit_code, run_fx_pair.EXIT_FOREIGN_ORDERS)
        self.ib.cancelOrder.assert_not_called()

    async def test_new_stop_id_is_saved(self):
        pair = self.make(utc(2026, 1, 5, 7))
        pair._save_state()
        self.bridge.trades['LIVE-000001'].stop_loss_order_id = 999
        pair._save_state()

        saved = LiveLifecycleBridge.load_from_file(pair.state_file, MagicMock())
        self.assertEqual(saved.trades['LIVE-000001'].stop_loss_order_id, 999)

    def test_events_of_another_client_are_ignored(self):
        self.ib.client.clientId = 109
        bridge = MagicMock()
        with patch.object(runner, 'live_lifecycle_bridge', bridge):
            runner._on_ib_order_status_event(SimpleNamespace(
                order=SimpleNamespace(clientId=101, orderId=175), orderStatus=SimpleNamespace()))
            runner._on_ib_exec_details_event(None, SimpleNamespace(
                contract=None, execution=SimpleNamespace(clientId=101, orderId=175)))
        bridge.on_order_status.assert_not_called()
        bridge.on_execution.assert_not_called()

    def test_flat_bars_are_not_live_quotes(self):
        bar = SimpleNamespace(time=utc(2026, 1, 5, 21, 0), open_=1.0, high=1.0, low=1.0, close=1.0)
        with patch.object(runner, 'g_last_tick_info', None), \
                patch.object(runner, 'g_last_price_change_at', None), \
                patch.object(runner, 'last_live_bar_received_at', None), \
                patch.object(runner, 'live_bar_count', 0), \
                patch.object(runner, 'last_processed_time', bar.time), \
                patch.object(runner, '_console_print_with_instrument'):
            runner.on_bar_update([bar], True)
            runner.on_bar_update([bar], True)
            self.assertFalse(runner._quotes_are_live())
            bar.close = 1.0001
            runner.on_bar_update([bar], True)
            self.assertTrue(runner._quotes_are_live())

    async def test_restart_recovers_persisted_entry_time(self):
        entered = utc(2026, 1, 5, 3)
        self.bridge.trades['LIVE-000001'].entry_time = entered
        self.bridge.save_to_file(self.folder / 'state.json')
        self.bridge.trades['LIVE-000001'].entry_time = None

        await self.make(utc(2026, 1, 5, 7)).prepare(PARAMS, [])

        self.assertEqual(self.bridge.trades['LIVE-000001'].entry_time, entered)

    async def test_reconnect_backs_off_then_resyncs(self):
        pair = self.make(utc(2026, 1, 5, 7))
        self.ib.connectAsync = AsyncMock(side_effect=[OSError('down'), None])
        self.ib.reqExecutionsAsync = AsyncMock(return_value=[])

        self.assertFalse(await pair.reconnect(PARAMS))
        self.assertFalse(await pair.reconnect(PARAMS))  # still inside the backoff
        pair._now = lambda: utc(2026, 1, 5, 7) + timedelta(seconds=2)
        self.assertTrue(await pair.reconnect(PARAMS))

        self.assertEqual(self.ib.connectAsync.await_count, 2)
        self.ib.reqExecutionsAsync.assert_awaited_once()


class FakeBroker:
    """Minimal order book: stops rest, market orders take `market_status`."""

    def __init__(self, market_status='Cancelled', cancellable=True):
        self.market_status, self.cancellable = market_status, cancellable
        self.connected = True
        self.trades, self.placed = {}, []
        self.client = SimpleNamespace(getReqId=iter(range(900, 999)).__next__)
        for order_id, order_type in ((175, 'LMT'), (176, 'STP')):
            self._add(SimpleNamespace(orderId=order_id, orderType=order_type, action='SELL', ocaGroup='',
                                      totalQuantity=5000, clientId=109), 'Submitted')

    def _add(self, order, status):
        self.trades[order.orderId] = SimpleNamespace(
            order=order, orderStatus=SimpleNamespace(status=status, filled=0.0),
            contract=SimpleNamespace(symbol='USD', currency='CHF', secType='CASH', localSymbol='USD.CHF'))
        return self.trades[order.orderId]

    def isConnected(self):
        return self.connected

    def openOrders(self):
        return [t.order for t in self.openTrades()]

    def fills(self):
        return []

    def openTrades(self):
        return [t for t in self.trades.values() if t.orderStatus.status in ('PreSubmitted', 'Submitted')]

    async def reqAllOpenOrdersAsync(self):
        return self.openTrades()

    def cancelOrder(self, order):
        if self.cancellable:
            self.trades[order.orderId].orderStatus.status = 'Cancelled'

    def placeOrder(self, contract, order):
        if order.orderId in self.trades:  # a modification, not a new order
            return self.trades[order.orderId]
        self.placed.append(order)
        return self._add(order, self.market_status if order.orderType == 'MKT' else 'PreSubmitted')

    def open_order_rows(self, pair):
        return [{'order_id': t.order.orderId, 'order_type': t.order.orderType, 'action': t.order.action,
                 'status': t.orderStatus.status.upper(), 'remaining': t.order.totalQuantity, 'parent_id': 0}
                for t in self.openTrades()]

    def working_stops(self):
        return [t.order for t in self.openTrades() if t.order.orderType == 'STP']


class StopRestoreTests(unittest.IsolatedAsyncioTestCase):
    def start(self, broker, price=0.866, reprice=False):
        runner._eod_protected_trade_ids.clear()
        runner._eod_close_attempts.clear()
        self.broker, self.bridge, self.log = broker, filled_bridge(), MagicMock()
        patches = {
            'ib': broker, 'live_lifecycle_bridge': self.bridge, 'logger': self.log,
            '_get_open_orders_for_instrument': broker.open_order_rows,
            '_get_net_position_for_forex_pair': lambda pair: {'qty': 5000.0},
            '_current_live_price': lambda: price,
            '_quotes_are_live': lambda: price is not None,
            '_get_open_trade_snapshot_by_order_id': lambda pair, order_id: next(
                (t for t in broker.openTrades() if t.order.orderId == order_id), None),
            '_GTC_SETTLE_SECONDS': 0.01,
            '_modify_order_and_confirm': AsyncMock(return_value=reprice),
            '_EOD_CANCEL_TIMEOUT_SECONDS': 0.01, '_EOD_FILL_TIMEOUT_SECONDS': 0.01,
            '_EOD_MARKETABLE_WAIT_SECONDS': 0.01,
        }
        for name, value in patches.items():
            patcher = patch.object(runner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pair = session(started=utc(2026, 1, 5, 21, 50))  # 16:50 ET: after flatten time
        pair.state_file = Path(folder.name) / 'state.json'
        pair._now = lambda: utc(2026, 1, 5, 21, 50)
        return pair

    def logged(self):
        return ' | '.join(str(c.args[0]) for c in self.log.critical.call_args_list)

    def assert_restored(self):
        stop, = self.broker.working_stops()
        self.assertEqual((stop.action, stop.auxPrice, stop.totalQuantity, stop.tif),
                         ('SELL', 0.86, 5000, 'GTC'))
        self.assertEqual(self.bridge.trades['LIVE-000001'].stop_loss_order_id, stop.orderId)

    async def test_reprice_timeout_then_rejected_close_restores_stop_and_retries(self):
        pair = self.start(FakeBroker(), reprice=True)

        self.assertFalse(await pair.tick(PARAMS))
        runner._modify_order_and_confirm.assert_awaited()
        self.assert_restored()

        pair._now = lambda: utc(2026, 1, 5, 21, 59)
        self.assertTrue(await pair.tick(PARAMS))
        self.assertEqual([o.orderType for o in self.broker.placed], ['MKT', 'STP', 'MKT', 'STP'])
        self.assert_restored()
        self.assertEqual(pair.exit_code, run_fx_pair.EXIT_NOT_FLAT)
        self.assertIn('protective stop: CONFIRMED', self.logged())

        # Two failed closes: the stop is now left alone.
        placed, stop = len(self.broker.placed), self.broker.working_stops()[0]
        self.assertFalse(await runner._graceful_flatten_positions_and_orders('USDCHF', PARAMS))
        self.assertEqual((len(self.broker.placed), self.broker.working_stops()), (placed, [stop]))

    async def test_frozen_quotes_keep_the_original_stop_as_gtc(self):
        pair = self.start(FakeBroker(), price=None)
        original, = self.broker.working_stops()
        original.tif = 'DAY'

        await pair.tick(PARAMS)

        runner._modify_order_and_confirm.assert_not_awaited()
        self.assertEqual(self.broker.placed, [])
        self.assertEqual(self.broker.working_stops(), [original])
        self.assertEqual(original.tif, 'GTC')

    async def test_frozen_quotes_restore_a_missing_stop_without_closing(self):
        broker = FakeBroker()
        broker.trades[176].orderStatus.status = 'Cancelled'
        self.start(broker, price=None)
        runner._eod_protected_trade_ids.add('LIVE-000001')

        self.assertFalse(await runner._graceful_flatten_positions_and_orders('USDCHF', PARAMS))

        self.assertEqual([o.orderType for o in broker.placed], ['STP'])
        self.assert_restored()

    async def test_unfilled_close_is_cancelled_before_stop_is_restored(self):
        pair = self.start(FakeBroker(market_status='Submitted'))

        await pair.tick(PARAMS)

        self.assertEqual(self.broker.trades[900].orderStatus.status, 'Cancelled')
        self.assert_restored()

    async def test_partial_cancel_restores_stop_beside_surviving_take_profit(self):
        broker = FakeBroker()
        cancel = broker.cancelOrder
        broker.cancelOrder = lambda order: order.orderId == 175 or cancel(order)
        self.start(broker)

        self.assertFalse(await runner._graceful_flatten_positions_and_orders('USDCHF', PARAMS))

        self.assertEqual([o.orderType for o in broker.placed], ['STP'])
        self.assert_restored()

    async def test_unconfirmed_close_cancel_places_no_second_exit(self):
        broker = FakeBroker(market_status='Submitted')
        self.start(broker)
        cancel = broker.cancelOrder
        broker.cancelOrder = lambda order: order.orderType == 'MKT' or cancel(order)

        self.assertTrue(await runner._graceful_flatten_positions_and_orders('USDCHF', PARAMS))

        self.assertEqual([o.orderType for o in broker.placed], ['MKT'])
        self.assertIn('UNCONFIRMED', self.logged())

    async def test_disconnect_mid_flatten_alerts_unconfirmed(self):
        broker = FakeBroker()
        pair = self.start(broker)
        broker.cancelOrder = lambda order: setattr(broker, 'connected', False)

        await pair.tick(PARAMS)
        pair._now = lambda: utc(2026, 1, 5, 21, 59)
        self.assertTrue(await pair.tick(PARAMS))

        self.assertEqual(broker.placed, [])
        self.assertEqual(pair.exit_code, run_fx_pair.EXIT_NOT_CONNECTED)
        self.assertIn('protective stop: UNCONFIRMED', self.logged())


if __name__ == '__main__':
    unittest.main()
