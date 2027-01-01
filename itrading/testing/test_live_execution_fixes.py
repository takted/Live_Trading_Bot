"""Mocked-IB tests for live data feed, window expiry, partial fills, duplicate guard and EOD/restart handling.

Run: python -m unittest itrading.testing.test_live_execution_fixes
"""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd

from itrading.scripts import run_forex_live as runner
from itrading.src.live_lifecycle_bridge import LiveLifecycleBridge, TradeAgePolicy
from itrading.src.strategy import ITradingStrategyAUDUSD

PARAMS = {'FOREX_INSTRUMENT': 'USDCHF', 'BAR_SIZE': '5 mins'}


def frame(start, periods, freq, price=0.86):
    index = pd.date_range(start, periods=periods, freq=freq)
    return pd.DataFrame(
        {'open': price, 'high': price + 0.001, 'low': price - 0.001, 'close': price, 'volume': 0.0},
        index=index)


def make_bridge(filled=False):
    bridge = LiveLifecycleBridge(MagicMock())
    trade_id = bridge.register_signal(
        'USDCHF', {'direction': 'LONG', 'size': 5000, 'stop_loss': 0.86338, 'take_profit': 0.86818})
    bridge.register_bracket_orders(trade_id, 174, 175, 176)
    if filled:
        bridge.on_order_status(174, 'Filled', filled=5000, avg_fill_price=0.86514)
    return bridge, bridge.trades[trade_id]


def order_row(order_id, order_type, parent_id=174, action='SELL', price=0.0):
    return {'order_id': order_id, 'parent_id': parent_id, 'order_type': order_type, 'action': action,
            'remaining': 5000.0, 'filled': 0.0, 'lmt_price': price, 'aux_price': price}


class CompletedBarTests(unittest.IsolatedAsyncioTestCase):
    def test_forming_and_partial_buckets_are_excluded(self):
        live = frame('2026-01-05 10:00:30', 54 + 60 + 1, '5s')

        bars = runner._to_completed_5min_bars(live)

        self.assertEqual(list(bars.index), [pd.Timestamp('2026-01-05 10:05')])

    async def test_partial_bucket_is_replaced_by_backfill(self):
        history = frame('2026-01-05 09:55', 1, '5min')
        live = frame('2026-01-05 10:04:55', 2, '5s')
        fetched = frame('2026-01-05 10:00', 2, '5min', price=0.87)

        with patch.object(runner, '_fetch_recent_bars', AsyncMock(return_value=fetched)):
            combined = await runner._extend_history_with_completed_bars(history, live, PARAMS)

        self.assertEqual(list(combined.index), list(pd.date_range('2026-01-05 09:55', periods=2, freq='5min')))
        self.assertEqual(combined['close'].iloc[-1], 0.87)

    async def test_full_bucket_needs_no_backfill_and_is_retained(self):
        history = frame('2026-01-05 09:55', 1, '5min')
        live = frame('2026-01-05 10:00', 61, '5s')

        with patch.object(runner, '_fetch_recent_bars', AsyncMock()) as fetch:
            combined = await runner._extend_history_with_completed_bars(history, live, PARAMS)

        fetch.assert_not_called()
        self.assertEqual(combined.index.max(), pd.Timestamp('2026-01-05 10:00'))

    async def test_unfillable_gap_skips_cycle(self):
        history = frame('2026-01-05 09:00', 1, '5min')
        live = frame('2026-01-05 10:00', 61, '5s')

        with patch.object(runner, '_fetch_recent_bars', AsyncMock(return_value=None)):
            self.assertIsNone(await runner._extend_history_with_completed_bars(history, live, PARAMS))


class WindowExpiryTests(unittest.TestCase):
    class FixedFrame:
        """A live cycle whose replayed frame length never changes."""

        def __init__(self, state):
            self.state_anchor_dt = self.state_anchor_bar = None
            self.window_bar_start = self.window_expiry_bar = None
            self.signal_detection_bar = self.entry_window_start = None
            self._live_state_rebased = False
            self.__dict__.update(state)

        def __len__(self):
            return 300

    def test_window_indexes_age_across_cycles(self):
        opened = datetime(2026, 1, 5, 10, 0)
        state = {'window_bar_start': 300, 'window_expiry_bar': 302,
                 'state_anchor_dt': opened.isoformat(), 'state_anchor_bar': 300}
        for cycle in range(1, 4):
            strategy = self.FixedFrame(state)
            ITradingStrategyAUDUSD._rebase_live_state(strategy, opened + timedelta(minutes=5 * cycle))
            state = {key: getattr(strategy, key) for key in state}
            self.assertEqual(state['window_expiry_bar'], 302 - cycle)

        self.assertGreater(len(strategy), state['window_expiry_bar'])

    def test_state_without_anchor_times_out(self):
        strategy = self.FixedFrame({'window_expiry_bar': 305})
        ITradingStrategyAUDUSD._rebase_live_state(strategy, datetime(2026, 1, 5, 10, 0))

        self.assertLess(strategy.window_expiry_bar, len(strategy))


class PartialFillTests(unittest.TestCase):
    def test_partial_entry_then_partial_exit_keeps_trade_open(self):
        bridge, trade = make_bridge()
        bridge.on_order_status(174, 'Submitted', filled=1000, remaining=4000, avg_fill_price=0.865)
        bridge.on_execution(174, 0.865, 1000, exec_id='e1')
        self.assertEqual((trade.status, trade.filled_size), ('OPEN', 1000))

        bridge.on_execution(174, 0.866, 4000, exec_id='e2')
        bridge.on_order_status(174, 'Filled', filled=5000, avg_fill_price=0.8658)
        self.assertEqual(trade.filled_size, 5000)
        self.assertAlmostEqual(trade.entry_price, 0.8658)

        bridge.on_execution(175, 0.868, 2000, exec_id='x1')
        bridge.on_order_status(175, 'Submitted', filled=2000, remaining=3000, avg_fill_price=0.868)
        self.assertEqual((trade.status, trade.remaining_size), ('OPEN', 3000))

        bridge.on_execution(175, 0.868, 3000, exec_id='x2')
        self.assertEqual(trade.status, 'CLOSED')
        self.assertAlmostEqual(trade.exit_price, 0.868)

    def test_cancel_after_partial_entry_stays_open(self):
        bridge, trade = make_bridge()
        bridge.on_order_status(174, 'Cancelled', filled=1000, remaining=4000, avg_fill_price=0.865)

        self.assertEqual((trade.status, trade.filled_size), ('OPEN', 1000))

    def test_commission_report_is_counted_once(self):
        bridge, trade = make_bridge(filled=True)
        bridge.on_commission(174, 2.0, 'e1')
        bridge.on_commission(174, 2.0, 'e1')

        self.assertEqual(trade.commission, 2.0)


class DuplicateGuardTests(unittest.TestCase):
    def test_bridge_trade_occupies_a_slot_when_broker_shows_nothing(self):
        bridge, _ = make_bridge(filled=True)
        with patch.object(runner, 'live_lifecycle_bridge', bridge):
            self.assertEqual(runner._count_active_live_bridge_trades_for_pair('USDCHF'), 1)


class UntrackedPositionTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_repair_places_nothing(self):
        ib = MagicMock()
        position = {'qty': -5000.0, 'abs_qty': 5000.0, 'side': 'SHORT', 'avg_cost': 0.86465}
        with patch.object(runner, 'ib', ib), \
                patch.object(runner, 'live_lifecycle_bridge', LiveLifecycleBridge(MagicMock())), \
                patch.object(runner, '_get_open_orders_for_instrument', lambda _: []), \
                patch.object(runner, '_get_net_position_for_forex_pair', lambda _: position):
            await runner._repair_expired_day_exit_orders_on_restart(
                dict(PARAMS, ENABLE_RESTART_DAY_EXIT_REPAIR=True))

        ib.qualifyContractsAsync.assert_not_called()
        ib.placeOrder.assert_not_called()


class EodFlattenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        runner._eod_protected_trade_ids.clear()
        runner._eod_close_attempts.clear()
        patcher = patch.object(runner, '_quotes_are_live', lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bridge, self.trade = make_bridge(filled=True)
        self.ib = MagicMock()
        self.ib.openOrders.return_value = [SimpleNamespace(orderId=175), SimpleNamespace(orderId=176)]
        self.ib.client.getReqId.return_value = 200
        self.working = [order_row(175, 'LMT'), order_row(176, 'STP')]

    async def flatten(self, cancel_works=True, position=None):
        if cancel_works:
            self.ib.cancelOrder.side_effect = lambda order: self.working.clear()

        def place(contract, order):
            self.bridge.on_order_status(order.orderId, 'Filled', filled=order.totalQuantity,
                                        avg_fill_price=0.864)
            return SimpleNamespace(orderStatus=SimpleNamespace(status='Filled'))

        self.ib.placeOrder.side_effect = place
        with patch.object(runner, 'ib', self.ib), \
                patch.object(runner, 'live_lifecycle_bridge', self.bridge), \
                patch.object(runner, '_get_open_orders_for_instrument', lambda _: list(self.working)), \
                patch.object(runner, '_get_net_position_for_forex_pair', lambda _: position), \
                patch.object(runner, '_EOD_CANCEL_TIMEOUT_SECONDS', 0.0):
            return await runner._graceful_flatten_positions_and_orders('USDCHF', PARAMS)

    async def test_untracked_position_is_never_traded_and_keeps_its_exits(self):
        self.bridge.trades.clear()
        # 300 is a resting entry; 301 would be the exit of the SHORT that positions() reports.
        self.working = [order_row(300, 'LMT', parent_id=0, action='SELL'),
                        order_row(301, 'STP', parent_id=0, action='BUY')]
        self.ib.openOrders.return_value = [SimpleNamespace(orderId=300), SimpleNamespace(orderId=301)]
        self.ib.cancelOrder.side_effect = lambda order: self.working.pop(0)

        result = await self.flatten(
            cancel_works=False, position={'qty': -5000.0, 'contract': SimpleNamespace(exchange='')})

        self.assertTrue(result)
        self.ib.placeOrder.assert_not_called()
        self.assertEqual([c.args[0].orderId for c in self.ib.cancelOrder.call_args_list], [300])

    async def test_no_market_order_until_cancel_confirmed(self):
        self.assertFalse(await self.flatten(cancel_works=False))
        self.ib.placeOrder.assert_not_called()

    async def test_bridge_quantity_used_when_positions_empty(self):
        self.assertTrue(await self.flatten())

        order = self.ib.placeOrder.call_args[0][1]
        self.assertEqual((order.action, order.totalQuantity), ('SELL', 5000))
        self.assertEqual((self.trade.status, self.trade.exit_reason), ('CLOSED', 'EOD_FLATTEN'))

    async def test_unprotected_bridge_trade_is_not_sold(self):
        self.working.clear()

        await self.flatten()

        self.ib.placeOrder.assert_not_called()

    async def test_broker_shortfall_closes_the_smaller_amount(self):
        await self.flatten(position={'qty': 3000.0, 'contract': SimpleNamespace(exchange='')})

        self.assertEqual(self.ib.placeOrder.call_args[0][1].totalQuantity, 3000)

    async def test_child_fill_during_cancel_sends_nothing_despite_lagging_position(self):
        def fill_stop_instead(order):
            self.working.clear()
            self.bridge.on_order_status(176, 'Filled', filled=5000, avg_fill_price=0.86338)

        self.ib.cancelOrder.side_effect = fill_stop_instead
        stale_position = {'qty': 5000.0, 'contract': SimpleNamespace(exchange='')}

        self.assertTrue(await self.flatten(cancel_works=False, position=stale_position))

        self.ib.placeOrder.assert_not_called()
        self.assertEqual(self.trade.exit_reason, 'STOP_LOSS')

    async def test_partial_child_fill_during_cancel_closes_only_the_remainder(self):
        def partial_then_cancel(order):
            self.working.clear()
            self.bridge.on_execution(175, 0.868, 2000, exec_id='x1')

        self.ib.cancelOrder.side_effect = partial_then_cancel

        await self.flatten(cancel_works=False)

        self.assertEqual(self.ib.placeOrder.call_args[0][1].totalQuantity, 3000)

    async def test_marketable_take_profit_avoids_cancelling_protection(self):
        async def reprice(params, trade, price, reason):
            self.bridge.mark_forced_exit(trade.trade_id, reason)
            self.bridge.on_order_status(175, 'Filled', filled=5000, avg_fill_price=0.864)
            self.working.clear()
            return True

        with patch.object(runner, '_close_trade_now', reprice):
            self.assertTrue(await self.flatten())

        self.ib.cancelOrder.assert_not_called()
        self.ib.placeOrder.assert_not_called()
        self.assertEqual((self.trade.status, self.trade.exit_reason), ('CLOSED', 'EOD_FLATTEN'))


class TradeAgePolicyTests(unittest.TestCase):
    def setUp(self):
        self.bridge, self.trade = make_bridge(filled=True)
        self.now = self.trade.entry_time + timedelta(minutes=61)

    def evaluate(self, price, action='hold', trail=0.0, now=None):
        policy = TradeAgePolicy(max_trade_age_minutes=60, stale_loss_action=action, trail_distance_pips=trail)
        return self.bridge.evaluate_stale_trade(self.trade, price, now or self.now, policy)

    def test_disabled_by_default(self):
        self.assertIsNone(self.bridge.evaluate_stale_trade(self.trade, 0.87, self.now, TradeAgePolicy()))

    def test_young_trade_is_untouched(self):
        self.assertIsNone(self.evaluate(0.867, now=self.trade.entry_time + timedelta(minutes=59)))

    def test_losing_trade_holds_or_closes(self):
        self.assertIsNone(self.evaluate(0.8642))
        self.assertEqual(self.evaluate(0.8642, action='close'), ('CLOSE', None))

    def test_winner_moves_to_breakeven_then_trails_without_loosening(self):
        kind, stop = self.evaluate(0.8660)
        self.assertEqual(kind, 'MOVE_STOP')
        self.assertAlmostEqual(stop, 0.86519)

        self.trade.stop_loss = self.evaluate(0.8670, trail=5)[1]
        self.assertAlmostEqual(self.trade.stop_loss, 0.8665)
        self.assertIsNone(self.evaluate(0.8668, trail=5))
        self.assertIsNone(self.evaluate(0.8652, action='close'))


class OrderModificationTests(unittest.IsolatedAsyncioTestCase):
    async def modify(self, echo):
        working = SimpleNamespace(
            order=SimpleNamespace(orderId=176, auxPrice=0.86338, transmit=True), contract=object(),
            orderStatus=SimpleNamespace(status='PreSubmitted'))
        ib = MagicMock()
        if echo:
            ib.placeOrder.side_effect = lambda contract, order: setattr(working.order, 'auxPrice', order.auxPrice)
        with patch.object(runner, 'ib', ib), \
                patch.object(runner, '_get_open_trade_snapshot_by_order_id', lambda *_: working), \
                patch.object(runner, '_ORDER_ACK_TIMEOUT_SECONDS', 0.0):
            return await runner._modify_order_and_confirm('USDCHF', 176, 'auxPrice', 0.8652), working

    async def test_acknowledged_only_after_broker_echo(self):
        self.assertTrue((await self.modify(echo=True))[0])
        confirmed, working = await self.modify(echo=False)
        self.assertFalse(confirmed)
        self.assertEqual(working.order.auxPrice, 0.86338)


class OrderManagementCycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_flattens_once_per_day_and_rearms(self):
        state = {}
        day_one = datetime(2026, 1, 5, 21, 50, tzinfo=timezone.utc)  # 16:50 ET
        with patch.object(runner, '_graceful_flatten_positions_and_orders',
                          AsyncMock(return_value=True)) as flatten, \
                patch.object(runner, '_manage_trade_age', AsyncMock()):
            for offset in (0, 1, 2):
                await runner._run_order_management_cycle(PARAMS, state, day_one + timedelta(minutes=offset))
            self.assertEqual(flatten.await_count, 1)

            for moment in (day_one + timedelta(minutes=30), day_one + timedelta(minutes=31),
                           day_one + timedelta(days=1)):
                await runner._run_order_management_cycle(PARAMS, state, moment)
            self.assertEqual(flatten.await_count, 2)

    def test_submissions_blocked_until_the_1700_roll(self):
        def blocked(hour, minute, instrument='USDCHF'):
            now = datetime(2026, 1, 5, hour + 5, minute, tzinfo=timezone.utc)  # ET = UTC-5
            return runner._eod_submission_blocked({'FOREX_INSTRUMENT': instrument}, now)

        self.assertFalse(blocked(16, 44))
        self.assertTrue(blocked(16, 45))
        self.assertFalse(blocked(17, 0))
        self.assertTrue(blocked(15, 30, 'NZDUSD'))


class RestartAdoptionTests(unittest.TestCase):
    def test_working_bracket_is_adopted_once(self):
        bridge = LiveLifecycleBridge(MagicMock())
        orders = [order_row(175, 'LMT', price=0.86818), order_row(176, 'STP', price=0.86338)]
        fills = [SimpleNamespace(
            contract=SimpleNamespace(symbol='USD', currency='CHF', secType='CASH', localSymbol='USD.CHF'),
            execution=SimpleNamespace(orderId=174, shares=5000, price=0.86514))]

        with patch.object(runner, 'live_lifecycle_bridge', bridge), \
                patch.object(runner, '_get_open_orders_for_instrument', lambda _: orders), \
                patch.object(runner, '_get_net_position_for_forex_pair', lambda _: None):
            self.assertEqual(runner._adopt_working_brackets_on_restart(PARAMS, fills), 1)
            self.assertEqual(runner._adopt_working_brackets_on_restart(PARAMS, fills), 0)

        trade = next(iter(bridge.trades.values()))
        self.assertEqual((trade.direction, trade.status), ('LONG', 'OPEN'))
        self.assertAlmostEqual(trade.entry_price, 0.86514)
        self.assertEqual((trade.take_profit_order_id, trade.stop_loss_order_id), (175, 176))


if __name__ == '__main__':
    unittest.main()
