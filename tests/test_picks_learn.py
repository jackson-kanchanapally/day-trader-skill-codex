"""Stock-pick entry rules: decided by 09:30 from known candles, learned from every alert, used only once proven."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from india import picks as P
from india import picks_learn as L
from india import review as R
from india.data import IST

DAY = dt.date(2026, 11, 13)
AFTER = dt.datetime(2026, 11, 13, 16, 0, tzinfo=IST)
FEAT = {'close': 100.0, 'atr': 2.0, 'ema20': 99.0, 'rsi': 60.0, 'change_pct': 1.0, 'rel_volume': 1.5,
        'atr_pct': 2.0, 'macd_cross': 'bullish', 'macd': 1.0, 'macd_signal': 0.5}


def plan(side='BUY', **kw):
    p = dict(symbol='DEMO.NS', side=side, score=70, qty=10, max_loss=100.0, tick=0.05, features=dict(FEAT),
             traits=['side:' + side], entry_after='09:30', entry_deadline='11:30', square_off='15:10')
    p.update(dict(entry=100.5, stop=99.5, target1=101.5, target2=102.5, no_chase=101.0) if side == 'BUY' else
             dict(entry=99.5, stop=100.5, target1=98.5, target2=97.5, no_chase=99.0))
    p.update(kw)
    return p


def session(rows, day=DAY):
    return [(dt.datetime.combine(day, dt.time.fromisoformat(t), IST), o, h, l, c) for t, o, h, l, c in rows]


def flat(start, end, price, day=DAY):
    t = dt.datetime.combine(day, dt.time.fromisoformat(start), IST)
    stop = dt.datetime.combine(day, dt.time.fromisoformat(end), IST)
    out = []
    while t < stop:
        out.append((t.strftime('%H:%M'), price, price + .05, price - .05, price))
        t += dt.timedelta(minutes=5)
    return out


def nifty(close_0930, prev=25000.0):
    return session([('09:15', prev, prev + 5, prev - 5, prev), ('09:20', prev, prev + 5, prev - 5, prev),
                    ('09:25', prev, prev + 5, close_0930 - 5, close_0930)] + flat('09:30', '15:30', close_0930))


class Gates(unittest.TestCase):
    def test_gap_gate(self):
        self.assertIsNotNone(P.rule_gate('gap_gate', plan(), session([('09:15', 99.4, 99.6, 99.3, 99.5)])))
        self.assertIsNone(P.rule_gate('gap_gate', plan(), session([('09:15', 99.6, 99.7, 99.5, 99.6)])))
        self.assertIsNotNone(P.rule_gate('gap_gate', plan('SELL'), session([('09:15', 100.6, 100.7, 100.5, 100.6)])))
        self.assertIsNone(P.rule_gate('gap_gate', plan(), session([('09:20', 90, 90, 90, 90)])))   # no 09:15 open

    def test_nifty_gate_uses_only_the_candle_ending_0930(self):
        self.assertIn('-0.40%', P.rule_gate('nifty_gate', plan(), [], nifty(24900), 25000.0))
        self.assertIsNone(P.rule_gate('nifty_gate', plan('SELL'), [], nifty(24900), 25000.0))
        self.assertIsNone(P.rule_gate('nifty_gate', plan(), [], nifty(25100), 25000.0))
        self.assertIsNone(P.rule_gate('nifty_gate', plan(), [], nifty(24900)[:2], 25000.0))      # 09:25 missing
        self.assertIsNone(P.rule_gate('nifty_gate', plan(), [], nifty(24900), None))

    def test_orb_entry_only_when_nearer_and_keeps_the_risk(self):
        moved = P.orb_plan(plan(), session(flat('09:15', '09:30', 99.55)))           # range high 99.60
        self.assertEqual((moved['entry'], moved['stop'], moved['target1'], moved['target2'], moved['no_chase']),
                         (99.7, 98.7, 100.7, 101.7, 100.2))
        self.assertIsNone(P.orb_plan(plan(), session(flat('09:15', '09:30', 100.6))))   # range above the entry
        self.assertIsNone(P.orb_plan(plan(), session(flat('09:15', '09:25', 99.0))))    # range not complete
        short = P.orb_plan(plan('SELL'), session(flat('09:15', '09:30', 100.45)))       # range low 100.40
        self.assertEqual((short['entry'], short['stop']), (100.25, 101.25))   # rounded down to the tick


class Simulation(unittest.TestCase):
    def test_gate_skips_and_orb_trades_the_nearer_break(self):
        gap = session([('09:15', 99.0, 99.2, 98.9, 99.1)] + flat('09:20', '15:30', 99.1))
        t, used = P.simulate_rules(plan(), gap, AFTER, ['gap_gate'])
        self.assertEqual((t['status'], t['rule'], used['entry']), ('SKIPPED', 'gap_gate', 100.5))
        rally = session(flat('09:15', '09:30', 99.55) + [('09:30', 99.6, 99.9, 99.6, 99.8)]
                        + [('09:35', 99.8, 101.8, 99.8, 100.4)] + flat('09:40', '15:30', 100.4))
        self.assertEqual(P.simulate(plan(), rally, AFTER)['status'], 'NOT_TRIGGERED')
        t, used = P.simulate_rules(plan(), rally, AFTER, ['orb_entry'])
        self.assertEqual((t['status'], t['rule'], t['entry_price'], t['exit_reason']),
                         ('CLOSED', 'orb_entry', 99.8, 'Target 1 + Target 2'))
        self.assertGreater(t['r_multiple'], 0)

    def test_rules_wait_for_0930(self):
        early = session([('09:15', 99.0, 99.2, 98.9, 99.1)])
        t, _ = P.simulate_rules(plan(), early, dt.datetime(2026, 11, 13, 9, 21, tzinfo=IST), ['gap_gate'])
        self.assertEqual(t['status'], 'WAITING')

    def test_settle_applies_the_plans_rules(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'picks-2026-11-13.json').write_text(json.dumps(dict(
                trade_date='2026-11-13', market=dict(close=25000.0), picks=[plan(rules=['nifty_gate'])])))
            bars = session(flat('09:15', '09:30', 100.4) + [('09:30', 100.4, 100.8, 100.4, 100.7)] + flat('09:35', '15:30', 100.7))
            fetch = lambda sym, day, now: nifty(24900) if sym == P.MARKET_INDEX else bars
            doc = P.settle(dict(P.DEFAULTS, state_dir=d), DAY, AFTER, fetch)
            self.assertEqual(doc['trades'][0]['status'], 'SKIPPED')
            self.assertIn('NIFTY', doc['trades'][0]['note'])


def rows_with(deltas, rule='gap_gate'):
    out = []
    for i, x in enumerate(deltas):
        o = {r: dict(status='CLOSED', r=0.0) for r in ['base'] + list(P.RULES)}
        o[rule] = dict(status='CLOSED', r=x)
        out.append(dict(date=(DAY + dt.timedelta(days=i)).isoformat(), symbol='S%d.NS' % i, outcomes=o))
    return out


class Evidence(unittest.TestCase):
    def test_consistent_gain_is_proven(self):
        ev = L.evidence(rows_with([0.5] * 22 + [-0.2] * 3), 'gap_gate')
        self.assertTrue(ev['proven'])
        self.assertEqual((ev['affected'], ev['helped'], ev['hurt']), (25, 22, 3))
        self.assertLess(ev['p_value'], L.PROOF_P / len(P.RULES))

    def test_too_few_noise_or_one_half_is_not_proof(self):
        self.assertFalse(L.evidence(rows_with([0.5] * 12), 'gap_gate')['proven'])                  # < MIN_AFFECTED
        self.assertFalse(L.evidence(rows_with([0.5, -0.5] * 15 + [0.5]), 'gap_gate')['proven'])     # noise
        ev = L.evidence(rows_with([-0.1] * 20 + [1.0] * 20), 'gap_gate')                            # newer half only
        self.assertEqual(ev['halves'][0] < 0, True)
        self.assertFalse(ev['proven'])
        self.assertIsNone(L.evidence(rows_with([0.0] * 30), 'gap_gate')['p_value'])

    def test_live_rows_are_never_replaced_by_replayed_ones(self):
        live = dict(date='2026-11-13', symbol='A.NS', source='live', status='CLOSED')
        got = L.merge([live], [dict(live, source='replay', status='SKIPPED'), dict(live, symbol='B.NS', source='replay')])
        self.assertEqual([(r['symbol'], r['source']) for r in got], [('A.NS', 'live'), ('B.NS', 'replay')])


class Memory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.cfg = dict(P.DEFAULTS, state_dir=str(self.d))

    def test_update_learns_every_alert_once_per_session(self):
        (self.d / 'picks-2026-11-13.json').write_text(json.dumps(dict(
            trade_date='2026-11-13', market=dict(close=25000.0),
            picks=[plan(), plan(symbol='GAP.NS')])))
        gap = session([('09:15', 99.0, 99.2, 98.9, 99.1)] + flat('09:20', '15:30', 99.1))
        fine = session(flat('09:15', '09:30', 100.4) + [('09:30', 100.4, 100.8, 100.4, 100.7)]
                       + [('09:35', 100.7, 102.6, 100.7, 102.5)] + flat('09:40', '15:30', 102.5))
        fetch = lambda sym, day, now: nifty(25100) if sym == P.MARKET_INDEX else gap if sym == 'GAP.NS' else fine
        res = L.update(self.cfg, DAY, AFTER, fetch)
        rows = {r['symbol']: r for r in res['today']}
        self.assertEqual(rows['GAP.NS']['outcomes']['gap_gate']['status'], 'SKIPPED')
        self.assertEqual(rows['GAP.NS']['outcomes']['base']['status'], 'NOT_TRIGGERED')
        self.assertEqual(rows['DEMO.NS']['outcomes']['base']['status'], 'CLOSED')
        self.assertEqual(rows['DEMO.NS']['nifty_0930_pct'], 0.4)
        self.assertTrue((self.d / 'learning' / 'learned-2026-11-13').is_file())
        doc = json.loads((self.d / 'learning' / 'rules.json').read_text())
        self.assertEqual((doc['alerts'], doc['live']), (2, 2))
        self.assertFalse(any(r['proven'] for r in doc['rules'].values()))
        self.assertIn('Gap gate', L.note(res))
        self.assertEqual(L.update(self.cfg, DAY, AFTER, fetch)['memory'], 2)
        self.assertEqual(P.load_rules(self.d), [])

    def test_unfinished_session_is_not_learned(self):
        (self.d / 'picks-2026-11-13.json').write_text(json.dumps(dict(trade_date='2026-11-13', picks=[plan()])))
        noon = dt.datetime(2026, 11, 13, 10, 0, tzinfo=IST)
        with self.assertRaises(ValueError):
            L.update(self.cfg, DAY, noon, lambda s, d, n: session(flat('09:15', '10:00', 100.0)))
        self.assertFalse((self.d / 'learning' / 'dataset.jsonl').exists())

    def test_learning_failure_never_blocks_the_scorecard(self):
        logs = []
        (self.d / 'picks-2026-11-13.json').write_text('not json')
        self.assertIsNone(P.learn_session(self.cfg, DAY, AFTER, logs.append))
        self.assertIn('stock-pick learning failed', logs[0])
        self.assertIsNone(P.learn_session(dict(self.cfg, learn_rules='off'), DAY, AFTER, logs.append))

    def test_proven_rules_reach_the_morning_alert(self):
        (self.d / 'learning').mkdir()
        (self.d / 'learning' / 'rules.json').write_text(json.dumps({'rules': {
            'gap_gate': {'proven': True}, 'nifty_gate': {'proven': False}, 'bogus': {'proven': True}}}))
        self.assertEqual(P.load_rules(self.d), ['gap_gate'])
        p = plan(rules=['gap_gate', 'nifty_gate', 'orb_entry'], reasons=['x'], risk_per_share=1.0, exposure=1005.0,
                 risk_rating='Low', est_costs_at_stop=5.0, net_plan=10.0, net_t1=5.0, net_t2=15.0, support=99.0,
                 resistance=102.0, flags=[])
        text = P.format_pick(1, p)
        self.assertIn('skip if it opens below ₹99.50', text)
        self.assertIn('skip if NIFTY at 09:30 is below', text)
        self.assertIn('09:15-09:30 high', text)
        self.assertLess(text.index('Learned rule'), text.index('<b>Exit plan</b>'))

    def test_replayed_trades_feed_lessons_without_doubling_live_sessions(self):
        (self.d / 'results-2026-11-13.json').write_text(json.dumps({'session': '2026-11-13', 'final': True, 'trades': [
            dict(symbol='L.NS', status='CLOSED', r_multiple=1.0, net_pnl=10.0, traits=['side:BUY'])]}))
        (self.d / 'learning').mkdir()
        L.save_dataset(self.d / 'learning', [
            dict(date='2026-11-12', symbol='R.NS', source='replay', status='CLOSED', r_multiple=-0.5, net_pnl=-5.0,
                 traits=['side:BUY']),
            dict(date='2026-11-13', symbol='R2.NS', source='replay', status='CLOSED', r_multiple=-0.5, net_pnl=-5.0,
                 traits=['side:BUY']),
            dict(date='2026-11-11', symbol='N.NS', source='replay', status='NOT_TRIGGERED', r_multiple=None,
                 traits=['side:BUY'])])
        got = R.closed_trades(self.d)
        self.assertEqual(sorted(t['symbol'] for t in got), ['L.NS', 'R.NS'])
        self.assertEqual(R.lessons(self.d)['replayed'], 1)

    def test_config_validates_the_mode(self):
        path = self.d / 'picks.json'
        path.write_text(json.dumps({'learn_rules': 'always'}))
        with self.assertRaises(ValueError):
            P.load_config(path)


if __name__ == '__main__':
    unittest.main()
