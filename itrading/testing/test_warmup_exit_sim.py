"""Simulated warm-up exits.

Run: python -m unittest itrading.testing.test_warmup_exit_sim
"""

import unittest
from datetime import datetime, timedelta

from itrading.src import warmup_exit_sim as sim

START = datetime(2026, 1, 5, 12)


def bars(*ohlc, start=START):
    return [(start + timedelta(minutes=5 * i), *row) for i, row in enumerate(ohlc)]


ENTRY = (100, 100, 100, 100)


class SimulatedExitTests(unittest.TestCase):
    def exit_of(self, data, direction='LONG', stop=99, take=102, cutoff=None):
        reason, _, price = sim.simulate_exit(data, 0, direction, stop, take, cutoff)
        return reason, price

    def test_stop_wins_when_one_bar_touches_both_levels(self):
        self.assertEqual(self.exit_of(bars(ENTRY, (100, 103, 98, 101))), ('SL', 99))
        self.assertEqual(self.exit_of(bars(ENTRY, (100, 102, 97, 101)), 'SHORT', 101, 98), ('SL', 101))

    def test_target_gap_stop_eod_and_open(self):
        self.assertEqual(self.exit_of(bars(ENTRY, (100, 103, 100, 101))), ('TP', 102))
        self.assertEqual(self.exit_of(bars(ENTRY, (97, 98, 96, 97))), ('SL', 97))
        flat = bars(ENTRY, (100.5, 103, 98, 101))
        self.assertEqual(self.exit_of(flat, cutoff=flat[1][0]), ('EOD', 100.5))
        self.assertEqual(self.exit_of(bars(ENTRY, (100, 101, 100, 100.5))), ('OPEN', 100.5))

    def test_flatten_time_follows_dst_day_roll_and_nzdusd(self):
        self.assertEqual(sim.flatten_time('USDJPY', datetime(2026, 1, 5, 12)), datetime(2026, 1, 5, 21, 45))
        self.assertEqual(sim.flatten_time('USDJPY', datetime(2026, 7, 5, 23)), datetime(2026, 7, 6, 20, 45))
        self.assertEqual(sim.flatten_time('NZDUSD', datetime(2026, 1, 5, 12)), datetime(2026, 1, 5, 19, 45))

    def test_report_flags_overlap_and_totals_both_ways(self):
        data = bars(ENTRY, ENTRY, (100, 103, 100, 102))
        entry = {'direction': 'LONG', 'entry_price': 100, 'stop_level': 99, 'take_level': 102}
        text = '\n'.join(sim.report_lines(
            'AUDUSD', [{**entry, 'bar_index': 0}, {**entry, 'bar_index': 1}], data, True))

        self.assertIn('overlaps trade #1', text)
        self.assertIn('Simulated P&L: +40000.00 USD', text)
        first, second = text.split('Excluding overlapping entries')
        self.assertIn('Total Trades: 2', first)
        self.assertIn('Total Trades: 1', second)


if __name__ == '__main__':
    unittest.main()
