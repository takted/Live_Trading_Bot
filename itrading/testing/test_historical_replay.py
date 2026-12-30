"""Offline tests for run_historical_replay (no TWS, no live logs)."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import backtrader as bt
import pandas as pd
from ib_async import BarData

from itrading.scripts import run_historical_replay as replay
from itrading.src.strategy import ITradingStrategy


def bars(start, rows):
    index = pd.date_range(start, periods=len(rows), freq='5min')
    return pd.DataFrame(rows, columns=['open', 'high', 'low', 'close'], index=index)


FLAT = (1.1000, 1.1002, 1.0998, 1.1000)


def settings(symbol='EURUSD', **params):
    params.setdefault('FOREX_INSTRUMENT', symbol)
    params.setdefault('STRATEGY_PARAMS', {'forex_pip_value': 0.0001})
    return replay.SimSettings(symbol, params, spread_pips=0.0, commission_bps=0.0, commission_min=0.0)


def long_signal(time, stop=1.0950, take=1.1050):
    return replay.Signal(pd.Timestamp(time).to_pydatetime(), 'LONG', 10000, stop, take)


class SimulationTests(unittest.TestCase):
    # 2026-01-15 is winter: ET = UTC-5.

    def test_stop_fills_first_when_both_levels_are_inside_one_bar(self):
        df = bars('2026-01-15 10:00', [FLAT, (1.1000, 1.1060, 1.0940, 1.1000)])
        trades, _ = replay.simulate(df, [long_signal('2026-01-15 10:00')], settings())
        self.assertEqual('STOP_LOSS', trades[0].exit_reason)
        self.assertAlmostEqual(-50.0, trades[0].net_pnl)

    def test_submission_blocked_is_judged_at_bar_close(self):
        # AUDUSD 15:55 ET bar closes at 16:00 ET: allowed. NZDUSD lockout starts 14:45 ET.
        for symbol, start, blocked in (('AUDUSD', '2026-01-15 20:55', 0),
                                       ('EURUSD', '2026-01-15 21:40', 1),
                                       ('NZDUSD', '2026-01-15 19:40', 1)):
            df = bars(start, [FLAT, FLAT])
            _, skipped = replay.simulate(df, [long_signal(start)], settings(symbol))
            self.assertEqual(blocked, skipped['eod_submission_blocked'], symbol)

    def test_eod_flatten_at_per_symbol_time(self):
        for symbol, start, exit_time in (('EURUSD', '2026-01-15 21:30', '21:45'),
                                         ('NZDUSD', '2026-01-15 19:30', '19:45')):
            df = bars(start, [FLAT] * 6)
            trades, _ = replay.simulate(df, [long_signal(start)], settings(symbol))
            self.assertEqual('EOD_FLATTEN', trades[0].exit_reason, symbol)
            self.assertEqual(exit_time, f'{trades[0].exit_time:%H:%M}', symbol)

    def test_max_trade_age_moves_stop_to_breakeven_only_after_age(self):
        winning = (1.1010, 1.1012, 1.1008, 1.1010)
        back = (1.1010, 1.1010, 1.0990, 1.0995)
        df = bars('2026-01-15 10:00', [FLAT, FLAT, winning, winning, back])
        signal = [long_signal('2026-01-15 10:00')]
        trades, _ = replay.simulate(df, signal, settings(max_trade_age_minutes=10))
        self.assertEqual('STOP_LOSS', trades[0].exit_reason)
        self.assertAlmostEqual(1.10005, trades[0].exit_price, places=4)
        trades, _ = replay.simulate(df, signal, settings())
        self.assertEqual('END_OF_DATA', trades[0].exit_reason)

    def test_stale_losing_trade_closes_when_configured(self):
        losing = (1.0990, 1.0992, 1.0988, 1.0990)
        df = bars('2026-01-15 10:00', [FLAT, FLAT, losing, losing])
        cfg = settings(max_trade_age_minutes=10, stale_loss_action='close')
        trades, _ = replay.simulate(df, [long_signal('2026-01-15 10:00')], cfg)
        self.assertEqual('STALE_EXIT', trades[0].exit_reason)


class TradingHoursTests(unittest.TestCase):
    def _captured(self, when, start, end, enabled=True):
        params = SimpleNamespace(
            use_time_range_filter=enabled, entry_start_hour=start[0], entry_start_minute=start[1],
            entry_end_hour=end[0], entry_end_minute=end[1])
        fake = SimpleNamespace(
            p=params, data=SimpleNamespace(datetime=[bt.date2num(when)]),
            captured=[], hours_blocked=0, stop_level=1.0, take_level=1.2)
        fake._is_in_trading_time_range = ITradingStrategy._is_in_trading_time_range.__get__(fake)
        replay.ReplayCaptureMixin._capture(fake, 'LONG', 1000)
        return len(fake.captured) == 1

    def test_end_boundary_is_inclusive(self):
        day = datetime(2026, 1, 15)
        self.assertTrue(self._captured(day.replace(hour=16, minute=30), (7, 0), (16, 30)))
        self.assertFalse(self._captured(day.replace(hour=16, minute=35), (7, 0), (16, 30)))

    def test_midnight_wrap_and_filter_off(self):
        day = datetime(2026, 1, 15)
        for hour, expected in ((23, True), (0, True), (6, True), (7, False), (12, False)):
            self.assertEqual(expected, self._captured(day.replace(hour=hour), (21, 0), (6, 0)), hour)
        self.assertTrue(self._captured(day.replace(hour=12), (21, 0), (6, 0), enabled=False))


class AtrChangeParityTests(unittest.TestCase):
    def test_filters_never_see_previous_trades_atr_change(self):
        class Strategy:
            entry_atr_increment = 0.5  # left over from an earlier entry

            def _validate_all_entry_filters(self):
                return self.entry_atr_increment is None

            _validate_all_short_entry_filters = _validate_all_entry_filters

        probe = type('Probe', (replay.ReplayCaptureMixin, Strategy), {})
        for name in ('_validate_all_entry_filters', '_validate_all_short_entry_filters'):
            self.assertTrue(getattr(probe(), name)())


class DispatchTests(unittest.TestCase):
    def _run(self, argv):
        calls = []

        def fake(symbol, args, timestamp, bars=None):
            calls.append(symbol)
            return replay.summarize(symbol, [])

        with tempfile.TemporaryDirectory() as tmp, patch.object(replay, 'run_symbol', fake), \
                patch('builtins.print'):
            self.assertEqual(0, replay.main(argv + ['--data-dir', tmp, '--output-dir', tmp]))
            summaries = list(Path(tmp).glob('replay_summary_*.txt'))
        return calls, summaries

    def test_single_symbol(self):
        calls, summaries = self._run(['--symbol', 'usdchf'])
        self.assertEqual((['USDCHF'], []), (calls, summaries))

    def test_all_is_the_default(self):
        for argv in ([], ['--all']):
            calls, summaries = self._run(argv)
            self.assertEqual(replay.SYMBOLS, calls)
            self.assertEqual(1, len(summaries))


class FakeIB:
    """Records every IB method the fetch path touches; order methods simply do not exist."""

    def __init__(self, log):
        self.log, self.connected = log, False
        self.errorEvent = MagicMock()

    def isConnected(self):
        return self.connected

    async def connectAsync(self, host, port, **kwargs):
        self.connected = True
        self.log.append(('connect', kwargs))

    async def qualifyContractsAsync(self, contract):
        self.log.append(('qualify', contract.symbol + contract.currency))
        return [contract]

    async def reqHistoricalDataAsync(self, contract, **kwargs):
        self.log.append(('history', kwargs))
        if contract.symbol == 'EUR':
            return []
        start = datetime(2026, 1, 15, 5, 0, tzinfo=timezone(timedelta(hours=-5)))
        return [BarData(date=start + timedelta(minutes=5 * i), open=1.0, high=1.1, low=0.9, close=1.0)
                for i in range(3)]

    def disconnect(self):
        self.connected = False
        self.log.append(('disconnect', None))


class IbkrFetchTests(unittest.TestCase):
    def test_fetch_is_read_only_and_disconnects_before_replay(self):
        log, received = [], {}

        def fake_run(symbol, args, timestamp, bars=None):
            log.append(('replay', symbol))
            received[symbol] = bars
            return replay.summarize(symbol, [])

        with tempfile.TemporaryDirectory() as tmp, patch.object(replay, 'IB', lambda: FakeIB(log)), \
                patch.object(replay, 'run_symbol', fake_run), patch('builtins.print'):
            code = replay.main(['--symbols', 'USDCHF', 'EURUSD', 'GBPUSD', '--pacing-seconds', '0',
                                '--save-bars', '--output-dir', tmp])
            saved = replay.load_bars(replay.find_csv('USDCHF', Path(tmp) / 'bars'))

        self.assertEqual(1, code)  # EURUSD returned no data
        self.assertEqual(['USDCHF', 'GBPUSD'], list(received))
        # Nothing beyond these calls: any order method would be an AttributeError/unknown entry.
        self.assertEqual(['connect'] + ['qualify', 'history'] * 3 + ['disconnect'] + ['replay'] * 2,
                         [name for name, _ in log])
        connect = log[0][1]
        self.assertTrue(connect['readonly'])
        self.assertNotIn(connect['clientId'], replay.configured_client_ids())
        request = log[2][1]
        self.assertEqual(('MIDPOINT', '5 mins', '', 2), tuple(
            request[k] for k in ('whatToShow', 'barSizeSetting', 'endDateTime', 'formatDate')))
        self.assertEqual('3 D', request['durationStr'])
        self.assertEqual(pd.Timestamp('2026-01-15 10:00'), received['USDCHF'].index[0])
        self.assertIsNone(received['USDCHF'].index.tz)
        self.assertEqual(list(received['USDCHF'].index), list(saved.index))

    def test_client_id_used_by_a_bot_is_rejected(self):
        with self.assertRaises(SystemExit), patch('sys.stderr'):
            replay.parse_args(['--client-id', '16'])


class EndToEndTests(unittest.TestCase):
    def test_real_strategy_runs_offline_and_writes_only_to_output_dir(self):
        logs = replay.PACKAGE_DIR / 'logs'
        reports = replay.PACKAGE_DIR / 'reports'

        def listing():
            # Names only: a running live bot may append to its own files during the test.
            return {p for root in (logs, reports) for p in root.rglob('*') if p.is_file()}

        before = listing()
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'):
            start = datetime(2026, 1, 15)
            lines = ['datetime,open,high,low,close']
            for i in range(400):
                price = 0.8600 + (i % 40) * 0.0001
                lines.append(f'{start + timedelta(minutes=5 * i)},{price},{price + 0.0004},'
                             f'{price - 0.0004},{price + 0.0001}')
            csv = Path(tmp) / 'USDCHF.csv'
            csv.write_text('\n'.join(lines), encoding='utf-8')
            code = replay.main(['--symbol', 'USDCHF', '--data-dir', tmp, '--output-dir', tmp])
            self.assertEqual(0, code)
            self.assertEqual(1, len(list(Path(tmp, 'USDCHF').glob('replay_report_USDCHF_*.txt'))))
        self.assertEqual(before, listing())


class CandidateTests(unittest.TestCase):
    CONFIG = replay.PACKAGE_DIR / 'config'

    def _config_bytes(self):
        # Bridge/snapshot state is excluded: a running bot rewrites it.
        return {p.name: p.read_bytes()
                for pattern in ('parameters*.json', 'portfolio_risk.json') for p in self.CONFIG.glob(pattern)}

    def _strategy(self, params):
        return replay.runner.resolve_strategy_class(params)[0]

    def test_overlay_equals_loading_the_promoted_file_for_every_pair(self):
        overrides = {'max_trade_age_minutes': 45, 'eod_tighten_time': '15:30',
                     'STRATEGY_PARAMS': {'long_atr_sl_multiplier': 2.75, 'use_time_range_filter': False}}
        for symbol in replay.SYMBOLS:
            baseline = replay.load_symbol_params(symbol)
            merged = replay.apply_overrides(symbol, baseline, overrides, self._strategy(baseline))
            live = json.loads((self.CONFIG / f'parameters_live_{symbol.lower()}.json').read_text(encoding='utf-8'))
            with tempfile.TemporaryDirectory() as tmp:
                promoted = Path(tmp) / 'promoted.json'
                promoted.write_text(json.dumps(replay.merge_overrides(live, overrides)), encoding='utf-8')
                with patch.dict(os.environ, {'ITRADING_PARAMS_FILE': str(promoted)}):
                    self.assertEqual(replay.load_symbol_params(symbol), merged, symbol)
            self.assertNotIn('max_trade_age_minutes', baseline, symbol)

    def test_overrides_that_live_would_ignore_are_rejected(self):
        baseline = replay.load_symbol_params('EURUSD')
        for overrides in (
                {'long_atr_sl_multiplier': 2.0},
                {'IB_PORT': 7496},
                {'eod_tighten_time': '3pm'},
                {'stale_loss_action': 'flatten'},
                {'STRATEGY_PARAMS': {'long_atr_sl_multipler': 2.0}},
                {'STRATEGY_PARAMS': {'max_trade_age_minutes': 30}},
                {'STRATEGY_PARAMS': {'risk_percent': 0.02}},
                {'STRATEGY_PARAMS': {'portfolio_risk_amount_usd': 100}},
                {'STRATEGY_PARAMS': {'enable_trailing_stop': True}},
                {'STRATEGY_PARAMS': {'use_time_range_filter': 'false'}},
                {'STRATEGY_PARAMS': {'atr_length': 10.5}}):
            with self.assertRaises(ValueError, msg=overrides):
                replay.apply_overrides('EURUSD', baseline, overrides, self._strategy(baseline))

    def test_candidate_run_exports_diff_and_leaves_live_files_alone(self):
        before = self._config_bytes()
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'):
            df = bars('2026-01-15 00:00', [FLAT] * 200)
            df.index.name = 'datetime'
            df.to_csv(Path(tmp) / 'USDJPY.csv')
            candidate = Path(tmp) / 'candidate.json'
            candidate.write_text(json.dumps({'USDJPY': {
                'max_trade_age_minutes': 60, 'STRATEGY_PARAMS': {'long_atr_sl_multiplier': 3.0}}}), encoding='utf-8')
            argv = ['--symbol', 'USDJPY', '--data-dir', tmp, '--output-dir', tmp]
            self.assertEqual(0, replay.main(argv + ['--candidate', str(candidate), '--max-trade-age-minutes', '30']))
            artifact_path, = Path(tmp, 'USDJPY').glob('candidate_USDJPY_*.json')
            artifact = json.loads(artifact_path.read_text(encoding='utf-8'))
            reloaded = replay.load_candidate(artifact_path)

        self.assertEqual(before, self._config_bytes())
        self.assertEqual(artifact['USDJPY'], reloaded['USDJPY'])
        self.assertEqual({'max_trade_age_minutes': ('<absent>', 30.0),
                          'STRATEGY_PARAMS.long_atr_sl_multiplier': (3.5, 3.0)},
                         {d['key']: (d['live_file'], d['candidate']) for d in artifact['_meta']['diff']})

    def test_unsafe_arguments_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch('sys.stderr'):
            candidate = Path(tmp) / 'candidate.json'
            candidate.write_text('{"USDJPY": {}}', encoding='utf-8')
            with self.assertRaises(SystemExit):
                replay.parse_args(['--output-dir', str(self.CONFIG)])
            with self.assertRaises(SystemExit):
                replay.parse_args(['--symbol', 'EURUSD', '--candidate', str(candidate)])
            with self.assertRaises(SystemExit), patch.dict(os.environ, {'ITRADING_PARAMS_FILE': str(candidate)}):
                replay.parse_args(['--candidate', str(candidate)])


if __name__ == '__main__':
    unittest.main()
