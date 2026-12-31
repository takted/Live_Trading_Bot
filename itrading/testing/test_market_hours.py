"""Startup market-closed guard, with a mocked IB.

Run: python -m unittest itrading.testing.test_market_hours
"""

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from itrading.scripts import run_forex_live as runner
from itrading.scripts import run_fx_pair

# Entry window 07:00-12:00 UTC (02:00-07:00 ET in winter); session date 2026-12-25.
PARAMS = {'FOREX_INSTRUMENT': 'EURUSD', 'IB_CLIENT_ID': 104,
          'STRATEGY_PARAMS': {'use_time_range_filter': True, 'entry_start_hour': 7, 'entry_start_minute': 0,
                              'entry_end_hour': 12, 'entry_end_minute': 0}}
OPEN = '20261224:1715-20261225:1700;20261226:CLOSED'
HOLIDAY = '20261225:CLOSED;20261227:1715-20261228:1700'


class MarketHoursGuardTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, hours, zone='US/Eastern', position=None,
                    now=datetime(2026, 12, 25, 6, tzinfo=timezone.utc)):
        ib = MagicMock()
        details = [] if hours is None else [SimpleNamespace(tradingHours=hours, timeZoneId=zone)]
        ib.reqContractDetailsAsync = AsyncMock(return_value=details)
        ib.reqAllOpenOrdersAsync = AsyncMock(return_value=[])
        ib.openTrades.return_value = []
        self.log = MagicMock()
        for patcher in (patch.object(runner, 'ib', ib), patch.object(runner, 'logger', self.log),
                        patch.object(runner, 'live_lifecycle_bridge', None),
                        patch.object(runner, '_get_net_position_for_forex_pair', lambda _: position)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.session = run_fx_pair.PairSession(runner, 'EURUSD', now)
        return await self.session.prepare(PARAMS, [])

    def messages(self, level):
        return ' '.join(call.args[0] for call in getattr(self.log, level).call_args_list)

    async def test_open_day_starts(self):
        self.assertTrue(await self.start(OPEN))
        self.assertIsNone(self.session.exit_code)
        self.assertNotIn('[HOLIDAY]', self.messages('info') + self.messages('warning'))

    async def test_closed_day_exits_zero(self):
        self.assertFalse(await self.start(HOLIDAY))
        self.assertEqual(self.session.exit_code, run_fx_pair.EXIT_FLAT)
        self.assertIn('[HOLIDAY] Market closed per IBKR tradingHours', self.messages('info'))

    async def test_closed_day_with_leftover_position_keeps_managing_without_entries(self):
        self.assertTrue(await self.start(HOLIDAY, position={'qty': 5000.0}))
        self.assertIsNone(self.session.exit_code)
        self.assertFalse(self.session.entries_allowed(PARAMS, datetime(2026, 12, 25, 8, tzinfo=timezone.utc)))
        self.assertIn('Check TWS', self.messages('critical'))

    async def test_early_close_clamps_flatten_and_deadline(self):
        at = lambda *hm: datetime(2026, 12, 25, *hm, tzinfo=timezone.utc)
        # Closes 13:00 ET (18:00 UTC).
        self.assertTrue(await self.start('20261224:1715-20261225:1300'))
        self.assertEqual((self.session.flatten_at, self.session.deadline), (at(17, 45), at(17, 59)))
        self.assertIn('flatten moved from 16:45 to 12:45', self.messages('warning'))
        # Closes 04:00 ET, inside the entry window: entries stop at the clamped flatten.
        self.assertTrue(await self.start('20261224:1715-20261225:0400'))
        self.assertFalse(self.session.entries_allowed(PARAMS, at(8, 45)))
        # Older format, closes 01:00 ET, before the window opens.
        self.assertFalse(await self.start('20261225:1715-0100', zone='EST (Eastern Standard Time)'))

    async def test_live_ibkr_schedule_leaves_normal_days_unchanged(self):
        hours = ('20261230:1715-20261231:1700;20261231:1715-20270101:1700;20270102:CLOSED;'
                 '20270103:1715-20270104:1700')
        for day in (datetime(2026, 12, 31, 6), datetime(2027, 1, 4, 6)):
            with self.subTest(day=day):
                self.assertTrue(await self.start(hours, now=day.replace(tzinfo=timezone.utc)))
                self.assertEqual(self.session.flatten_at, day.replace(hour=21, minute=45, tzinfo=timezone.utc))
                self.assertEqual(self.session.deadline, day.replace(hour=21, minute=59, tzinfo=timezone.utc))
        self.assertFalse(await self.start(hours, now=datetime(2027, 1, 2, 6, tzinfo=timezone.utc)))

    async def test_unusable_response_continues_startup(self):
        for hours, zone in ((None, 'US/Eastern'), ('', 'US/Eastern'), ('garbage', 'US/Eastern'),
                            (HOLIDAY, 'Nowhere/Zone'), ('20261231:CLOSED', 'US/Eastern')):
            with self.subTest(hours=hours, zone=zone):
                self.assertTrue(await self.start(hours, zone))
                self.assertIsNone(self.session.exit_code)
                self.assertIn('continuing startup', self.messages('warning'))


if __name__ == '__main__':
    unittest.main()
