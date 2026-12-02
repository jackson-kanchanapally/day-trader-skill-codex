"""Alert switches, the index options desk (grading, structure, management) and its gating; no network."""
import datetime as dt
import json
import math
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from india import alert_switches as S
from india import gold as G
from india import index_fno as F
from india import options as O
from india import picks as P
from india.data import IST
from india.market import DEFAULT_CALENDAR

DAY = dt.date(2026, 11, 20)        # a Friday NSE session; NIFTY's 24 Nov expiry moves to 23 Nov (holiday)
OPEN = dt.datetime.combine(DAY, dt.time(9, 15), IST)


def at(h, m):
    return dt.datetime.combine(DAY, dt.time(h), IST) + dt.timedelta(minutes=m)      # minutes may run past 59


def candle(h, m, o, hi, lo, c, symbol='INDEX:NIFTY 50'):
    start = at(h, m)
    return dict(symbol=symbol, time=start.isoformat(), known_at=(start + dt.timedelta(minutes=5, seconds=40)).isoformat(),
                open=o, high=hi, low=lo, close=c, usable=True)


# Opening range 24000-24080 (0.33%): three usable candles 09:15-09:30. Breakout buffer: 12.04 points.
RANGE = [candle(9, 15, 24010, 24050, 24000, 24040), candle(9, 20, 24040, 24080, 24020, 24060),
         candle(9, 25, 24060, 24070, 24030, 24050)]
BREAKOUT = candle(9, 30, 24070, 24110, 24065, 24100)      # strong close at 24100: entry 24100, stop 24000, 1R = 100


# The tests exercise the mechanics on a 15-minute range with the far-side stop and a T2 exit;
# the defaults (30-minute range, breakout-candle stop, trailing runner) are checked where named.
LEGACY = dict(range_minutes=15, stop_mode='range', runner='target', message_style='detailed')


def cfg(budget=100000, **kw):
    return dict(F.settings(dict(LEGACY, **kw)), _budget=budget)


def legacy_config():
    base = P.load_config(None)
    base['index_fno'] = dict(base['index_fno'], **LEGACY)
    return base


def run(candles, now, vix_level=13.0, rec=None, ctx=None, budget=100000, market=True, **kw):
    rec = rec if rec is not None else {}
    c = cfg(budget, **kw)
    m = O.ModelChain(c, DEFAULT_CALENDAR, vix_level) if market else None
    vix = [candle(9, 15, vix_level, vix_level, vix_level, vix_level, symbol='INDEX:INDIA VIX')]
    texts = F.process('NIFTY 50', rec, [x for x in candles if F._t(x['known_at']) <= now], vix, now, OPEN, c,
                      ctx=ctx, market=m, calendar=DEFAULT_CALENDAR)
    return rec, texts


def context(trend='up', high=24500.0, low=23700.0, close=24050.0, cpr_wide=False):
    """Yesterday's levels with chosen trend; PDH/R1 far away unless overridden."""
    ctx = F.daily_context([dict(date='2026-11-19', open=close, high=high, low=low, close=close)])
    ctx.update(trend=trend, r1=26000.0, s1=22000.0, r2=27000.0, s2=21000.0)
    if cpr_wide:
        ctx.update(cpr_pct=0.8)
    else:
        ctx.update(cpr_pct=0.1, tc=24030.0, bc=24010.0)
    return ctx


class Switches(unittest.TestCase):
    def test_defaults_keep_gold_on_and_fno_off(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / S.FILENAME
            self.assertEqual(S.read(path), dict(gold=True, index_fno=False, updated_at=None))
            S.write(path, 'index_fno', True)
            S.write(path, 'gold', False)
            state = S.read(path)
            self.assertTrue(state['index_fno'])
            self.assertFalse(state['gold'])
            self.assertIsNotNone(state['updated_at'])
            with self.assertRaises(ValueError):
                S.write(path, 'crypto', True)
            with self.assertRaises(ValueError):
                S.write(path, 'gold', 'yes')

    def test_corrupt_file_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / S.FILENAME
            path.write_text('{not json')
            self.assertTrue(S.enabled(path, 'gold'))
            self.assertFalse(S.enabled(path, 'index_fno'))

    def test_path_sits_beside_the_picks_state_dir(self):
        self.assertEqual(S.path_for({'state_dir': 'var/state/picks'}), Path('var/state/alert-switches.json'))


class Options(unittest.TestCase):
    def test_black_scholes_parity_and_implied_vol(self):
        t = 7 / 365
        call, put = O.bs_price(24000, 24000, t, 0.14, 'CE'), O.bs_price(24000, 24000, t, 0.14, 'PE')
        import math
        self.assertAlmostEqual(call - put, 24000 - 24000 * math.exp(-0.065 * t), places=6)
        self.assertAlmostEqual(O.implied_vol(call, 24000, 24000, t, 'CE'), 0.14, places=4)
        self.assertAlmostEqual(O.bs_delta(24000, 24000, t, 0.14, 'CE'), 0.5, delta=0.05)

    def test_expiries_move_off_holidays_and_skip_near_ones(self):
        nifty = F.settings()['contracts']['NIFTY 50']
        bank = F.settings()['contracts']['NIFTY BANK']
        self.assertEqual(O.scheduled_expiries(nifty, DAY, DEFAULT_CALENDAR, 2), [dt.date(2026, 11, 23), dt.date(2026, 12, 1)])
        self.assertEqual(O.scheduled_expiries(bank, DAY, DEFAULT_CALENDAR, 2), [dt.date(2026, 11, 23), dt.date(2026, 12, 29)])
        expiries = O.scheduled_expiries(nifty, DAY, DEFAULT_CALENDAR)
        self.assertEqual(O.pick_expiry(expiries, DAY, 2, DEFAULT_CALENDAR), dt.date(2026, 12, 1))
        self.assertEqual(O.pick_expiry(expiries, DAY, 0, DEFAULT_CALENDAR), dt.date(2026, 11, 23))

    def test_chain_summary_finds_pcr_max_pain_and_walls(self):
        rows = {23900.0: {'CE': {'oi': 10}, 'PE': {'oi': 900}}, 24000.0: {'CE': {'oi': 300}, 'PE': {'oi': 400}},
                24100.0: {'CE': {'oi': 800}, 'PE': {'oi': 50}}}
        s = O.chain_summary(rows, 24020)
        self.assertEqual((s['call_wall'], s['put_wall'], s['max_pain']), (24100.0, 23900.0, 24000.0))
        self.assertEqual(s['pcr'], round(1350 / 1110, 2))

    def test_upstox_chain_is_parsed_and_quoted(self):
        chain = [{'strike_price': 24100, 'underlying_spot_price': 24095.5, 'call_options': {
            'instrument_key': 'NSE_FO|1', 'market_data': {'ltp': 150.0, 'bid_price': 149.5, 'ask_price': 150.5, 'oi': 5000},
            'option_greeks': {'iv': 13.2, 'delta': 0.52, 'gamma': 0.0007, 'theta': -11.5, 'vega': 16.2}}, 'put_options': {
            'market_data': {'ltp': 140.0, 'bid_price': 139.0, 'ask_price': 141.0, 'oi': 7000}, 'option_greeks': {'iv': 14.0}}}]
        contracts = [{'expiry': '2026-11-23', 'lot_size': 65}, {'expiry': '2026-12-01', 'lot_size': 65}]
        calls = []

        def get(path, token):
            calls.append(path)
            return contracts if path.startswith('contract') else chain
        m = O.UpstoxChain(F.settings(), DEFAULT_CALENDAR, 'tok', get=get, clock=lambda: 0)
        self.assertEqual(m.expiry('NIFTY 50', DAY), (dt.date(2026, 12, 1), 65))
        q = m.quote('NIFTY 50', dt.date(2026, 12, 1), 24100, 'CE', 24100, at(9, 35))
        self.assertEqual((q['ask'], q['iv'], q['oi']), (150.5, 13.2, 5000))
        self.assertEqual((q['gamma'], q['theta'], q['vega']), (0.0007, -11.5, 16.2))
        m.quote('NIFTY 50', dt.date(2026, 12, 1), 24100, 'PE', 24100, at(9, 35))
        self.assertEqual(len([c for c in calls if c.startswith('chain')]), 1)      # cached for a minute
        self.assertIn('NSE_INDEX%7CNifty%2050', calls[0])

    def test_free_model_is_the_default_even_with_a_token(self):
        c = F.settings()
        self.assertEqual(c['chain_source'], 'model')
        for token in (None, 'tok'):
            market, warning = O.make_market(c, DEFAULT_CALENDAR, 14, token)
            self.assertEqual((market.source, warning), ('model', None))
        self.assertEqual(O.make_market(dict(c, chain_source='upstox'), DEFAULT_CALENDAR, 14, 'tok')[0].source, 'upstox')
        with self.assertRaises(ValueError):
            O.make_market(dict(c, chain_source='upstox'), DEFAULT_CALENDAR, 14, None)
        with self.assertRaises(ValueError):
            F.settings({'chain_source': 'auto'})

    def test_bank_nifty_iv_follows_its_realised_vol_ratio(self):
        c = F.settings()
        contexts = {'NIFTY 50': {'rv20': 12.0}, 'NIFTY BANK': {'rv20': 18.0}}
        self.assertEqual(F.iv_scales(c, contexts), {'NIFTY 50': 1.0, 'NIFTY BANK': 1.5})
        self.assertEqual(F.iv_scales(c, {'NIFTY 50': {'rv20': 10.0}, 'NIFTY BANK': {'rv20': 40.0}})['NIFTY BANK'], 2.0)
        self.assertEqual(F.iv_scales(c, {}), {'NIFTY 50': 1.0})
        m = O.ModelChain(dict(c, _iv_scale={'NIFTY BANK': 1.5}), DEFAULT_CALENDAR, 14)
        self.assertAlmostEqual(m.sigma('NIFTY BANK'), 0.21)
        self.assertAlmostEqual(O.ModelChain(c, DEFAULT_CALENDAR, 14).sigma('NIFTY BANK'), 0.14 * 1.2)


class Rules(unittest.TestCase):
    def test_waits_for_the_range_then_arms(self):
        rec, texts = run(RANGE, at(9, 31))
        self.assertEqual((rec['status'], texts), ('WAITING', []))
        rec, texts = run(RANGE, at(9, 34))
        self.assertEqual(rec['status'], 'ARMED')
        self.assertEqual((rec['range']['high'], rec['range']['low']), (24080, 24000))

    def test_missing_range_and_bad_width_and_event_days(self):
        self.assertEqual(run(RANGE[:2], at(9, 40))[0]['status'], 'NO_RANGE')
        self.assertEqual(run(RANGE, at(9, 40), max_range_pct=0.2)[0]['status'], 'SKIPPED_RANGE')
        self.assertEqual(run(RANGE, at(9, 40), event_dates=[DAY.isoformat()])[0]['status'], 'SKIPPED_EVENT')

    def test_close_inside_the_buffer_is_not_a_breakout(self):
        rec, texts = run(RANGE + [candle(9, 30, 24070, 24095, 24065, 24090)], at(9, 36))
        self.assertEqual((rec['status'], texts), ('ARMED', []))

    def test_cheap_iv_buys_the_atm_call_sized_to_risk(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context())
        self.assertEqual(rec['status'], 'OPEN', rec.get('note'))
        sig, opt = rec['signal'], rec['signal']['option']
        self.assertEqual((sig['side'], sig['entry'], sig['stop'], sig['grade']), ('BUY', 24100, 24000, 'A'))
        self.assertEqual((opt['kind'], opt['expiry'], opt['legs'][0]['strike'], opt['legs'][0]['type']),
                         ('LONG', '2026-12-01', 24100, 'CE'))
        self.assertTrue(opt['stop'] < opt['net'] < opt['t1'] < opt['t2'])
        self.assertGreaterEqual(opt['lots'], 1)
        self.assertLessEqual(opt['risk'], 100000)
        text = texts[0]
        self.assertIn('NIFTY 01 DEC 24100 CE · BULLISH', text)
        self.assertIn('Grade A', text)
        self.assertIn('with the daily uptrend', text)
        self.assertIn('narrow CPR', text)
        self.assertIn('Time stop 10:35', text)
        self.assertIn('🛑 Stop: NIFTY below 24,000.0 (premium ≈₹', text)
        self.assertIn('Premiums are estimates (IV 13.0%, Δ0.5', text)
        self.assertIn('per NIFTY point', text)
        gk = opt['greeks']
        self.assertEqual(gk['source'], 'model')
        self.assertAlmostEqual(gk['delta'], 0.54, places=2)
        self.assertGreater(gk['delta_at_t1'], gk['delta'])                 # long gamma: delta grows into T1
        self.assertLess(gk['theta_day'], 0)
        self.assertLess(gk['theta_share'], 0.25)
        self.assertAlmostEqual(gk['rs_per_point'], gk['delta'] * opt['lots'] * opt['lot'], delta=2)
        self.assertIn('📐 Greeks (model): Δ0.54 → 0.6', text)
        self.assertIn('by the time stop', text)
        self.assertIn('a 5% IV drop (priced in) costs', text)
        self.assertIn('pts/hr your way to cover theta', text)
        self.assertNotIn('UPSTOX', text.upper())
        self.assertLess(len(text), P.TELEGRAM_LIMIT)

    def test_rich_iv_prefers_the_itm_buy_when_it_pays_better(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), vix_level=20.0, ctx=context())
        opt = rec['signal']['option']
        self.assertEqual((opt['kind'], opt['style'], opt['legs'][0]['strike']), ('LONG', 'ITM buy', 24050))
        self.assertGreaterEqual(opt['rr'], 1.5)
        self.assertIn('prefer ITM or spreads', texts[0])

    def test_debit_spread_when_only_it_fits_the_budget(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), vix_level=20.0, ctx=context(), budget=3000, min_delta=0.05)
        opt = rec['signal']['option']
        self.assertEqual(opt['kind'], 'DEBIT_SPREAD')
        self.assertEqual([(l['action'], l['strike']) for l in opt['legs']], [('BUY', 24100), ('SELL', 24300)])
        self.assertLessEqual(opt['risk'], 3000)
        self.assertIn('24100/24300 CE spread', texts[0])
        self.assertIn('max profit', texts[0])

    def test_greeks_refuse_low_delta_and_heavy_theta(self):
        # Rich IV, small budget: the only fitting structure is a 4-strike spread with net delta ~0.09.
        rec, _ = run(RANGE + [BREAKOUT], at(9, 36), vix_level=20.0, ctx=context(), budget=3000)
        self.assertEqual(rec['status'], 'SKIPPED_OPTION')
        self.assertIn('net Δ0.09, the premium barely follows NIFTY', rec['note'])
        # The ATM buy pays too much theta; the spread's sold leg collects most of it back.
        rec, _ = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), max_theta_share=0.01)
        self.assertEqual(rec['signal']['option']['kind'], 'DEBIT_SPREAD')
        self.assertLessEqual(rec['signal']['option']['greeks']['theta_share'], 0.01)
        rec, _ = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), max_theta_share=0.001)
        self.assertEqual(rec['status'], 'SKIPPED_OPTION')
        self.assertIn('ATM buy: theta by the time stop eats 4% of the T1 gain', rec['note'])

    def test_vega_cuts_iv_where_the_index_rallies(self):
        base = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), iv_shock_pct=0)[0]['signal']['option']
        call = run(RANGE + [BREAKOUT], at(9, 36), ctx=context())[0]['signal']['option']
        self.assertEqual(call['stop'], base['stop'])                       # a call's stop is a falling index
        self.assertLess(call['t2'], base['t2'])                            # its T2 is a rally: lower IV
        self.assertLess(call['rr'], base['rr'])
        self.assertGreater(call['greeks']['iv_crush_rs'], 0)
        bear = [candle(9, 30, 24010, 24015, 23960, 23970)]
        ctx = context(trend='down', low=23000.0)
        base = run(RANGE + bear, at(9, 36), ctx=ctx, iv_shock_pct=0)[0]['signal']['option']
        put = run(RANGE + bear, at(9, 36), ctx=ctx)[0]['signal']['option']
        self.assertEqual(put['option_type'], 'PE')
        self.assertLess(put['stop'], base['stop'])                         # a put's stop is a rally: lower IV
        self.assertEqual(put['t2'], base['t2'])
        self.assertGreaterEqual(put['risk'] / put['lots'], base['risk'] / base['lots'])

    def test_bs_greeks_match_finite_differences(self):
        s, k, t, v = 24100, 24050, 6 / 365, 0.14
        for kind in ('CE', 'PE'):
            g = O.bs_greeks(s, k, t, v, kind)
            px = lambda s=s, t=t, v=v: O.bs_price(s, k, t, v, kind)
            self.assertAlmostEqual(g['delta'], (px(s + 0.5) - px(s - 0.5)), places=4)
            self.assertAlmostEqual(g['gamma'], px(s + 1) - 2 * px() + px(s - 1), places=5)
            self.assertAlmostEqual(g['vega'], (px(v=v + 0.0005) - px(v=v - 0.0005)) * 10, places=2)
            self.assertAlmostEqual(g['theta'], (px(t=t - 1e-5) - px(t=t + 1e-5)) / 2e-5 / 365, places=2)

    def test_candle_stop_is_the_breakout_candle_at_least_a_quarter_inside(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), stop_mode='candle')
        # Range 24000-24080: a quarter inside is 24060; the breakout candle's low 24065 is shallower, so 24060.
        self.assertEqual(rec['signal']['stop'], 24060)
        deep = candle(9, 30, 24050, 24110, 24030, 24100)
        rec, _ = run(RANGE + [deep], at(9, 36), ctx=context(), stop_mode='candle')
        self.assertEqual(rec['signal']['stop'], 24030)

    def test_trailing_runner_follows_candle_lows_after_t1(self):
        up = [candle(9, 35, 24100, 24150, 24095, 24140), candle(9, 40, 24140, 24210, 24130, 24200),      # T1 24200
              candle(9, 45, 24200, 24260, 24190, 24250), candle(9, 50, 24250, 24330, 24240, 24320),
              candle(9, 55, 24320, 24325, 24230, 24240)]                                               # breaks 24240
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), runner='trail')
        rec, later = run(RANGE + [BREAKOUT] + up, at(10, 6), rec=rec, ctx=context(), runner='trail')
        texts += later
        self.assertEqual(rec['status'], 'CLOSED')
        self.assertIn('Runner: after T1 the rest trails each 5-min low', texts[0])
        self.assertTrue(any('the rest trails behind each 5-minute low' in t for t in texts))
        self.assertEqual(rec['signal']['events'][-1]['kind'], 'TRAIL')
        self.assertEqual(rec['signal']['events'][-1]['spot'], 24240)                 # the 09:50 candle's low
        self.assertIn('📈', texts[-1])
        self.assertGreater(rec['pnl'], 0)

    def test_poor_reward_to_risk_structures_are_refused(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), min_option_rr=5.0)
        self.assertEqual(rec['status'], 'SKIPPED_OPTION')
        self.assertIn('reward to T2 only', rec['note'])

    def test_extreme_vix_is_skipped_with_a_note(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), vix_level=27.0)
        self.assertEqual(rec['status'], 'SKIPPED_VIX')
        self.assertIn('breakout not traded', texts[0])

    def test_against_trend_on_a_wide_cpr_day_is_graded_out(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(trend='down', cpr_wide=True))
        self.assertEqual(rec['status'], 'SKIPPED_WEAK')
        self.assertIn('against the daily downtrend', rec['note'])
        self.assertIn('⚪', texts[0])
        self.assertEqual(run(RANGE + [BREAKOUT], at(9, 36), ctx=context(trend='down', cpr_wide=True),
                             send_skips=False)[1], [])

    def test_resistance_inside_1r_blocks_and_between_1_2r_caps_t2(self):
        rec, _ = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(high=24150.0))
        self.assertEqual(rec['status'], 'SKIPPED_WEAK')
        self.assertIn('PDH 24,150.0 only 0.5R away', rec['note'])
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(high=24250.0), iv_shock_pct=0)
        self.assertEqual((rec['signal']['target2'], rec['signal']['t2_level']), (24250.0, 'PDH'))
        self.assertIn('just before PDH', texts[0])

    def test_budget_too_small_for_one_lot_is_explained(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), budget=300)
        self.assertEqual(rec['status'], 'SKIPPED_OPTION')
        self.assertIn('raise index_fno.risk_per_trade', texts[0])

    def test_no_price_source_means_no_trade(self):
        rec, _ = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), market=False)
        self.assertEqual(rec['status'], 'SKIPPED_OPTION')

    def test_t1_books_half_then_t2_closes_with_rupee_pnl(self):
        bars = RANGE + [BREAKOUT]
        rec, _ = run(bars, at(9, 36), ctx=context())
        lots = rec['signal']['option']['lots']
        self.assertGreaterEqual(lots, 2)
        bars += [candle(9, 35, 24100, 24210, 24090, 24190)]
        rec, texts = run(bars, at(9, 41), rec=rec, ctx=context())
        self.assertIn('T1 reached', texts[0])
        self.assertIn('Book %d of %d lots' % (lots // 2, lots), texts[0])
        self.assertEqual(rec['signal']['stop'], 24100)
        bars += [candle(9, 40, 24190, 24320, 24180, 24300)]
        rec, texts = run(bars, at(9, 46), rec=rec, ctx=context())
        self.assertIn('T2 reached', texts[0])
        self.assertEqual(rec['status'], 'CLOSED')
        self.assertGreater(rec['pnl'], 0)
        self.assertGreater(rec['charges'], 0)

    def test_stop_loss_closes_at_a_loss_near_the_planned_risk(self):
        bars = RANGE + [BREAKOUT, candle(9, 35, 24100, 24105, 23990, 23995)]
        rec, texts = run(bars, at(9, 36), ctx=context())
        rec, texts = run(bars, at(9, 41), rec=rec, ctx=context())
        self.assertIn('stop-loss hit', texts[-1])
        self.assertLess(rec['pnl'], 0)
        self.assertLess(abs(rec['pnl']), rec['signal']['option']['risk'] * 1.3)

    def test_time_stop_exits_when_t1_does_not_come(self):
        bars = RANGE + [BREAKOUT]
        rec, _ = run(bars, at(9, 36), ctx=context())
        bars += [candle(h, m, 24100, 24130, 24080, 24110) for h, m in ((9, 35), (10, 0), (10, 30))]
        rec, texts = run(bars, at(10, 36), rec=rec, ctx=context())
        self.assertIn('time stop', texts[-1])
        self.assertEqual(rec['status'], 'CLOSED')

    def test_square_off_closes_what_is_left_after_t1(self):
        bars = RANGE + [BREAKOUT, candle(9, 35, 24100, 24210, 24090, 24190)]
        rec, _ = run(bars, at(9, 36), ctx=context())
        rec, _ = run(bars, at(9, 41), rec=rec, ctx=context())
        bars += [candle(15, 10, 24180, 24200, 24170, 24190)]
        rec, texts = run(bars, at(15, 16), rec=rec, ctx=context())
        self.assertIn('square-off', texts[-1])
        self.assertEqual(rec['status'], 'CLOSED')

    def test_settings_are_validated(self):
        for bad in ({'range_minutes': 7}, {'target_r': [2, 1]}, {'contracts': {'NIFTY 50': {'lot': 0}}},
                    {'entry_deadline': '15:20'}, {'unknown': 1}, {'chain_source': 'nse'}, {'indices': ['NIFTY IT']},
                    {'event_dates': ['soon']}):
            with self.assertRaises(ValueError, msg=bad):
                F.settings(bad)
        self.assertEqual(F.settings({'contracts': {'NIFTY 50': {'lot': 75}}})['contracts']['NIFTY 50']['step'], 50)
        self.assertEqual(P.load_config(None)['index_fno']['indices'], ['NIFTY 50', 'NIFTY BANK'])
        d = F.settings()
        self.assertEqual((d['range_minutes'], d['stop_mode'], d['runner'], d['one_loss_a_day']), (30, 'candle', 'trail', True))


class RiskGuard(unittest.TestCase):
    def doc(self, **recs):
        return dict(indices=recs)

    def fno(self, **kw):
        return dict(F.settings(kw), _budget=3000)

    def open_trade(self, risk):
        return dict(status='OPEN', signal=dict(option=dict(risk=risk)))

    def test_one_open_trade_at_a_time(self):
        guard = F.risk_guard(self.doc(**{'NIFTY 50': self.open_trade(2500)}), self.fno(), 'NIFTY BANK')
        self.assertIn('NIFTY trade already open', guard['_block'])
        self.assertEqual(F.risk_guard(self.doc(**{'NIFTY 50': self.open_trade(2500)}), self.fno(), 'NIFTY 50'), {})

    def test_room_under_the_daily_cap_sizes_the_next_trade(self):
        guard = F.risk_guard(self.doc(**{'NIFTY 50': self.open_trade(2500)}), self.fno(max_open_trades=2), 'NIFTY BANK')
        self.assertEqual(guard, {})          # cap 6000 (2 x 3000) - 2500 at risk = 3500 room >= 3000 budget: full size
        guard = F.risk_guard(self.doc(**{'NIFTY 50': self.open_trade(4000)}), self.fno(max_open_trades=2), 'NIFTY BANK')
        self.assertEqual(guard['_budget'], 2000)
        self.assertIn('daily loss cap', guard['_budget_why'])

    def test_losses_stop_new_trades(self):
        lost = dict(status='CLOSED', pnl=-3200)
        guard = F.risk_guard(self.doc(**{'NIFTY 50': lost}), self.fno(max_daily_loss=3000, one_loss_a_day=False), 'NIFTY BANK')
        self.assertIn('daily loss cap ₹3,000 reached (lost ₹3,200', guard['_block'])
        guard = F.risk_guard(self.doc(**{'NIFTY 50': dict(status='CLOSED', pnl=-400)}), self.fno(), 'NIFTY BANK')
        self.assertIn('one loss a day: NIFTY already lost today', guard['_block'])
        won = dict(status='CLOSED', pnl=900)
        self.assertEqual(F.risk_guard(self.doc(**{'NIFTY 50': won}), self.fno(), 'NIFTY BANK'), {})

    def test_discipline_weekly_stop_streak_and_drawdown(self):
        fno = F.settings()
        mon = dt.date(2026, 11, 23)
        day = lambda n: mon + dt.timedelta(days=n)
        # Last week +6R, then this week three losers: -1, -1, -1.2R.
        hist = [(day(-7), 3.0, 3000), (day(-6), 3.0, 3000), (day(0), -1.0, -1000), (day(1), -1.0, -1000), (day(2), -1.2, -1200)]
        d = F.discipline(fno, day(3), hist)
        self.assertEqual((d['week_r'], d['streak'], d['drawdown_r'], d['equity_r']), (-3.2, 3, 3.2, 2.8))
        self.assertIn('weekly stop: -3.2R this week', d['block'])
        self.assertEqual(d['mult'], 0.5)
        self.assertIsNone(F.discipline(fno, day(7), hist)['block'])            # a new week starts flat
        self.assertEqual(F.discipline(fno, day(7), hist + [(day(3), 0.4, 400)])['mult'], 1.0)   # a winner resets
        deep = [(day(-9), 2.0, 0)] + [(day(i), -0.9, 0) for i in range(-8, 0, 2)] + [(day(i), 0.1, 0) for i in range(-7, 0, 2)]
        d = F.discipline(fno, day(0), deep)
        self.assertEqual((d['streak'], d['mult']), (0, 1.0))                  # 3.2R below the peak: under 5R
        d = F.discipline(dict(fno, drawdown_half_r=3.0), day(0), deep)
        self.assertIn('below the equity peak: half size', d['notes'][0])
        off = F.discipline(dict(fno, weekly_loss_limit_r=None, streak_half_after=None, drawdown_half_r=None), day(3), hist)
        self.assertEqual((off['block'], off['mult']), (None, 1.0))

    def test_trade_history_reads_closed_desk_trades_before_today(self):
        with tempfile.TemporaryDirectory() as d:
            for day, recs in (('2026-11-19', {'NIFTY 50': dict(status='CLOSED', r=-1.0, pnl=-900, signal=dict(time='a'))}),
                              ('2026-11-20', {'NIFTY 50': dict(status='SKIPPED_WEAK'),
                                              'NIFTY BANK': dict(status='CLOSED', r=0.6, pnl=500, signal=dict(time='b'))}),
                              ('2026-11-23', {'NIFTY 50': dict(status='CLOSED', r=2.0, pnl=2000, signal=dict(time='c'))})):
                F.save_state(d, dict(date=day, indices=recs))
            hist = F.trade_history(d, dt.date(2026, 11, 23))
            self.assertEqual(hist, [(dt.date(2026, 11, 19), -1.0, -900), (dt.date(2026, 11, 20), 0.6, 500)])

    def test_global_read_marks_the_overnight_mood(self):
        self.assertEqual(F.global_read({'S&P 500': -1.4, 'Nikkei': -0.3})[1], 'risk-off')
        self.assertEqual(F.global_read({'S&P 500': 0.2, 'US VIX': 12.0})[1], 'risk-off')
        line, mood = F.global_read({'S&P 500': 1.1, 'Crude': 2.0})
        self.assertEqual((line, mood), ('Global: S&P 500 +1.1% · Crude +2.0%', 'risk-on'))
        self.assertEqual(F.global_read({}), (None, 'unknown'))

    def test_second_index_breaking_out_together_is_blocked(self):
        rows = RANGE + [BREAKOUT] + [candle(int(x['time'][11:13]), int(x['time'][14:16]), x['open'] * 2.5, x['high'] * 2.5,
                                            x['low'] * 2.5, x['close'] * 2.5, symbol='INDEX:NIFTY BANK')
                                     for x in RANGE + [BREAKOUT]]
        rows.append(candle(9, 15, 13.0, 13.0, 13.0, 13.0, symbol='INDEX:INDIA VIX'))
        with tempfile.TemporaryDirectory() as d:
            base = legacy_config()
            base['risk_per_trade'] = 20000
            base['index_fno'] = dict(base['index_fno'], state_dir=str(Path(d) / 'fno'))
            contexts = {'NIFTY 50': dict(context(), rv20=12.0),
                        'NIFTY BANK': dict(context(high=61250.0, low=59250.0, close=60125.0), rv20=12.0,
                                           tc=60075.0, bc=60025.0)}
            doc, texts = F.tick(base, at(9, 36), calendar=DEFAULT_CALENDAR,
                                candle_loader=lambda *a, **k: [r for r in rows if F._t(r['known_at']) <= at(9, 36)],
                                context_loader=lambda *a: contexts,
                                market_factory=lambda fno, cal, vix: O.make_market(fno, cal, vix))
        self.assertEqual(doc['indices']['NIFTY 50']['status'], 'OPEN')
        self.assertEqual(doc['indices']['NIFTY BANK']['status'], 'SKIPPED_RISK')
        self.assertIn('NIFTY trade already open', texts[-1])


class Backtest(unittest.TestCase):
    def test_replay_uses_the_live_engine_without_look_ahead(self):
        from india import index_fno_backtest as B
        bank = [(F._t(x['time']), x['open'] * 2.5, x['high'] * 2.5, x['low'] * 2.5, x['close'] * 2.5) for x in RANGE]
        nifty = [(F._t(x['time']), x['open'], x['high'], x['low'], x['close']) for x in RANGE + [BREAKOUT]]
        flat = [(at(9, 35) + dt.timedelta(minutes=5 * i), 24100.0, 24130.0, 24080.0, 24110.0) for i in range(70)]
        quiet = [(OPEN + dt.timedelta(minutes=5 * i), 60100.0, 60110.0, 60090.0, 60100.0) for i in range(3, 75)]
        vix = [(OPEN + dt.timedelta(minutes=5 * i), 13.0, 13.0, 13.0, 13.0) for i in range(75)]
        intraday = {'NIFTY 50': {DAY: nifty + flat}, 'NIFTY BANK': {DAY: bank + quiet}, 'INDIA VIX': {DAY: vix}}
        bars = lambda close: [dict(date='2026-%02d-%02d' % (8 + i // 28, 1 + i % 28), open=close, high=close * 1.01,
                                   low=close * 0.99, close=close) for i in range(60)]
        future = dict(date=DAY.isoformat(), open=1.0, high=1.0, low=1.0, close=1.0)    # must never be used
        daily = {'NIFTY 50': bars(24050.0) + [future], 'NIFTY BANK': bars(60100.0) + [future],
                 'INDIA VIX': bars(13.0) + [future]}
        cfg = legacy_config()
        cfg['risk_per_trade'] = 50000
        cfg['index_fno'] = dict(cfg['index_fno'], min_score=0)
        rep = B.run(cfg, dt.datetime.combine(DAY + dt.timedelta(days=1), dt.time(9), IST), DEFAULT_CALENDAR,
                    daily=daily, intraday=intraday)
        self.assertEqual(rep['sessions'], 1)
        self.assertEqual(F.contexts_for(daily, DAY)['NIFTY 50']['close'], 24050.0)
        live = rep['passes']['live']
        self.assertEqual(live['summary']['trades'], 1)
        trade = live['trades'][0]
        self.assertEqual((trade['index'], trade['side'], trade['exit']), ('NIFTY 50', 'BUY', 'TIME_STOP'))
        self.assertAlmostEqual(trade['spot_r'], 0.1)
        self.assertIn('LIVE RULES', B.format_report(rep))
        from india import index_fno_learn as L
        by_day = L.collect(cfg, [DAY], daily, intraday, DEFAULT_CALENDAR)
        (day, trades), = by_day
        self.assertEqual(len(trades), 1)
        feats = trades[0]['features']
        self.assertEqual(set(feats), set(L.FEATURES))
        self.assertEqual((feats['is_buy'], feats['is_bank'], feats['trend_aligned']), (1.0, 0.0, 0.0))
        self.assertEqual(feats['minutes_after_range'], 0.0)                  # first candle after the 09:15-09:30 range
        # An account too small for one lot refuses the live trade, but learning and the
        # every-breakout pass still need the breakout's outcome.
        small = dict(cfg, capital=1000)
        rep = B.run(small, dt.datetime.combine(DAY + dt.timedelta(days=1), dt.time(9), IST), DEFAULT_CALENDAR,
                    daily=daily, intraday=intraday)
        self.assertEqual(rep['passes']['live']['summary']['trades'], 0)
        self.assertEqual(rep['passes']['all']['summary']['trades'], 1)
        (day, trades), = L.collect(small, [DAY], daily, intraday, DEFAULT_CALENDAR)
        self.assertEqual(len(trades), 1)

    def test_walk_forward_learns_only_from_earlier_days(self):
        import random
        from india import index_fno_learn as L
        rng = random.Random(1)
        by_day = []
        for i in range(60):
            day = dt.date(2026, 8, 1) + dt.timedelta(days=i)
            trades = []
            for _ in range(2):
                f = {k: rng.gauss(0, 1) for k in L.FEATURES}
                win = int(f['trend_aligned'] + 0.5 * rng.gauss(0, 1) > 0)      # a learnable pattern
                trades.append(dict(date=day.isoformat(), features=f, win=win, r=0.5 if win else -0.5, rule_take=True))
            by_day.append((day, trades))
        ledger = L.walk(by_day, warmup=20)
        self.assertEqual([t['trained_on'] for t in ledger], [2 * (i // 2) for i in range(len(ledger))])
        self.assertEqual({t['decision'] for t in ledger[:20]}, {'WARMUP'})
        res = L.evaluate(ledger, 1000)
        self.assertGreater(res['prediction']['accuracy'], 70)
        self.assertLess(res['prediction']['brier'], res['prediction']['base_brier'])
        self.assertGreater(res['model']['avg_r'], res['model_skipped']['avg_r'])
        self.assertEqual(L.shuffled_control(by_day, 20, 0.55, 1.0, res['model']['avg_r'], n=10)['p_value'], 0.0)
        # Tomorrow's outcomes must not change today's predictions.
        flipped = by_day[:30] + [(d, [dict(t, win=1 - t['win']) for t in ts]) for d, ts in by_day[30:]]
        self.assertEqual([t['p_win'] for t in L.walk(flipped, warmup=20)[:62]], [t['p_win'] for t in ledger[:62]])
        self.assertIn('model TAKE', L.format_report(dict(sessions=60, first='a', last='b', warmup=20, threshold=0.55,
                                                         budget=1000, result=res, ledger=[], model=None), trades=False))


def replay_data():
    """One synthetic session (NIFTY breaks out up at 09:30, BANK NIFTY stays quiet) as Yahoo-shaped data."""
    bank = [(F._t(x['time']), x['open'] * 2.5, x['high'] * 2.5, x['low'] * 2.5, x['close'] * 2.5) for x in RANGE]
    nifty = [(F._t(x['time']), x['open'], x['high'], x['low'], x['close']) for x in RANGE + [BREAKOUT]]
    flat = [(at(9, 35) + dt.timedelta(minutes=5 * i), 24100.0, 24130.0, 24080.0, 24110.0) for i in range(70)]
    quiet = [(OPEN + dt.timedelta(minutes=5 * i), 60100.0, 60110.0, 60090.0, 60100.0) for i in range(3, 75)]
    vix = [(OPEN + dt.timedelta(minutes=5 * i), 13.0, 13.0, 13.0, 13.0) for i in range(75)]
    intraday = {'NIFTY 50': {DAY: nifty + flat}, 'NIFTY BANK': {DAY: bank + quiet}, 'INDIA VIX': {DAY: vix}}
    bars = lambda close: [dict(date='2026-%02d-%02d' % (8 + i // 28, 1 + i % 28), open=close, high=close * 1.01,
                               low=close * 0.99, close=close) for i in range(60)]
    daily = {'NIFTY 50': bars(24050.0), 'NIFTY BANK': bars(60100.0), 'INDIA VIX': bars(13.0)}
    return intraday, daily


def fake_model(p, trained_on=100, proven=True):
    """A saved-model document whose P(win) is `p` for any breakout."""
    from india import index_fno_learn as L
    z = math.log(p / (1 - p))
    return dict(features=list(L.FEATURES), w=[z] + [0.0] * len(L.FEATURES), mu=[0.0] * len(L.FEATURES),
                sd=[1.0] * len(L.FEATURES), trained_on=trained_on, weights=[], proven=proven)


def synthetic_rows(days=40, seed=1):
    import random
    from india import index_fno_learn as L
    rng = random.Random(seed)
    rows = []
    for i in range(days):
        day = (dt.date(2026, 8, 1) + dt.timedelta(days=i)).isoformat()
        for name in ('NIFTY 50', 'NIFTY BANK'):
            f = {k: rng.gauss(0, 1) for k in L.FEATURES}
            win = int(f['trend_aligned'] + 0.5 * rng.gauss(0, 1) > 0)
            rows.append(dict(date=day, index=name, time=day + 'T10:00:00+05:30', side='BUY', features=f, win=win,
                             r=0.5 if win else -0.5, rule_take=True, exit='TIME_STOP'))
    return rows


class Learning(unittest.TestCase):
    def setUp(self):
        from india import index_fno_learn as L
        patcher = mock.patch.object(L, 'PROOF_RUNS', 10)
        patcher.start()
        self.addCleanup(patcher.stop)

    def decide(self, p, learning='decide', ctx=None, proven=True):
        c = cfg(learning=learning)
        c['_model'] = fake_model(p, proven=proven)
        rec = {}
        vix = [candle(9, 15, 13.0, 13.0, 13.0, 13.0, symbol='INDEX:INDIA VIX')]
        texts = F.process('NIFTY 50', rec, RANGE + [BREAKOUT], vix, at(9, 36), OPEN, c, ctx=ctx or context(),
                          market=O.ModelChain(c, DEFAULT_CALENDAR, 13.0), calendar=DEFAULT_CALENDAR)
        return rec, texts

    def test_model_skips_a_breakout_the_grade_rule_would_take(self):
        rec, texts = self.decide(0.40)
        self.assertEqual(rec['status'], 'SKIPPED_MODEL')
        self.assertIn('learned model P(win) 0.40 is below 0.55 (from 100 past breakouts)', rec['note'])
        self.assertIn('the grade rule alone would have taken it', rec['note'])
        self.assertTrue(texts[0].startswith('⚪'))
        self.assertEqual(rec['signal']['decided_by'], 'model')

    def test_model_takes_a_breakout_the_grade_rule_would_skip(self):
        rec, texts = self.decide(0.70, ctx=context(trend='down', cpr_wide=True))
        self.assertEqual(rec['status'], 'OPEN', rec.get('note'))
        self.assertFalse(rec['signal']['rules_take'])
        self.assertIn('🧠 Learned model: P(win) 0.70 from 100 past breakouts · decides (take at 0.55+); '
                      'the grade rule alone would have skipped', texts[0])

    def test_unproven_model_is_on_probation_and_the_rules_decide(self):
        rec, texts = self.decide(0.20, proven=False)
        self.assertEqual(rec['status'], 'OPEN')
        self.assertEqual(rec['signal']['decided_by'], 'rules')
        self.assertIn('P(win) 0.20 from 100 past breakouts · on probation until it beats luck', texts[0])

    def test_evidence_proves_a_real_pattern_and_not_noise(self):
        from india import index_fno_learn as L
        real = L.evidence(synthetic_rows(60))
        self.assertTrue(real['proven'], real)
        noise = synthetic_rows(60, seed=3)
        for i, r in enumerate(noise):
            r['win'] = i % 2
            r['r'] = 0.5 if r['win'] else -0.5
        self.assertFalse(L.evidence(noise)['proven'])
        self.assertFalse(L.evidence(synthetic_rows(10))['proven'])            # too few test trades
        self.assertIn('of 30 test trades', L.probation_reason(L.evidence(synthetic_rows(10))))

    def test_advise_shows_the_model_but_the_rules_decide(self):
        rec, texts = self.decide(0.40, learning='advise')
        self.assertEqual(rec['status'], 'OPEN')
        self.assertIn('P(win) 0.40 from 100 past breakouts · advisory only', texts[0])
        rec, _ = self.decide(0.90, learning='advise', ctx=context(trend='down', cpr_wide=True))
        self.assertEqual(rec['status'], 'SKIPPED_WEAK')

    def test_model_is_loaded_only_when_on_and_trained_enough(self):
        with tempfile.TemporaryDirectory() as d:
            fno = F.settings(dict(state_dir=d))
            self.assertIsNone(F.load_model(fno))
            folder = F.learning_dir(fno)
            folder.mkdir()
            (folder / 'model.json').write_text(json.dumps(fake_model(0.6, trained_on=10)))
            self.assertIsNone(F.load_model(fno))                               # under learn_min_trades
            (folder / 'model.json').write_text(json.dumps(fake_model(0.6)))
            self.assertAlmostEqual(F.model_p(F.load_model(fno), {}), 0.6)
            self.assertIsNone(F.load_model(dict(fno, learning='off')))
            (folder / 'model.json').write_text('{broken')
            self.assertIsNone(F.load_model(fno))

    def test_saved_model_predicts_like_the_fitted_one(self):
        from india import index_fno_learn as L
        rows = synthetic_rows()
        with tempfile.TemporaryDirectory() as d:
            doc = L.train(d, rows)
            m = L.Logit().fit([r['features'] for r in rows], [r['win'] for r in rows])
            for r in rows[:5]:
                self.assertAlmostEqual(F.model_p(doc, r['features']), m.predict(r['features']), places=9)
            self.assertEqual(json.loads((Path(d) / 'model.json').read_text())['trained_on'], 80)

    def test_seed_then_daily_update_grows_memory_and_retrains(self):
        from india import index_fno_learn as L
        intraday, daily = replay_data()
        with tempfile.TemporaryDirectory() as d:
            base = legacy_config()
            base['risk_per_trade'] = 50000
            base['index_fno'] = dict(base['index_fno'], state_dir=d)
            rows, model = L.seed(base, report=dict(ledger=[dict(r, p_win=0.5, decision='TAKE') for r in synthetic_rows()]))
            self.assertEqual((len(rows), model['trained_on']), (80, 80))
            self.assertNotIn('decision', L.load_dataset(F.learning_dir(base['index_fno']))[0])
            # The live desk traded NIFTY that day with the model deciding.
            F.save_state(d, dict(date=DAY.isoformat(), indices={'NIFTY 50': dict(status='CLOSED', pnl=900, r=0.3, signal=dict(
                side='BUY', time=at(9, 30).isoformat(), p_win=0.61, decided_by='model'))}))
            with self.assertRaises(ValueError):                                # never learn a half-finished day
                L.update(base, DAY, at(14, 0), DEFAULT_CALENDAR, intraday=intraday, daily=daily)
            now = at(15, 45)
            res = L.update(base, DAY, now, DEFAULT_CALENDAR, intraday=intraday, daily=daily)
            self.assertEqual((res['added'], res['memory'], res['source']), (1, 81, 'Yahoo'))
            (t,) = res['trades']
            self.assertEqual((t['index'], t['live']['p_win'], t['live']['taken']), ('NIFTY 50', 0.61, True))
            self.assertEqual(res['model']['trained_on'], 81)
            self.assertTrue((F.learning_dir(base['index_fno']) / ('learned-%s' % DAY.isoformat())).exists())
            self.assertEqual(L.forward_record(L.load_dataset(F.learning_dir(base['index_fno'])))['taken']['trades'], 1)
            text = L.update_text(res, base['index_fno'])
            self.assertIn('Options desk learned from Fri 20 Nov', text)
            self.assertIn('NIFTY BUY 09:35 · model 0.61 → TAKEN', text)
            self.assertIn('Memory: 81 breakouts', text)
            self.assertIn('Live model record: taken 1', text)
            self.assertIn('📓 Journal: today ₹900 (+0.30R) on 1 trade · week +0.3R · equity +0.3R over 1 trades', text)
            self.assertIn('➡️ next session risk ₹50,000 per trade', text)
            # Learning the same day again replaces, never duplicates.
            self.assertEqual(L.update(base, DAY, now, DEFAULT_CALENDAR, intraday=intraday, daily=daily)['memory'], 81)
            rep = L.memory_report(base, warmup=20, shuffles=0)
            self.assertEqual(rep['sessions'], 41)
            self.assertIn('live model decisions: taken 1', L.format_report(rep, trades=False))

    def test_serve_learns_once_after_the_square_off(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = legacy_config()
            cfg['state_dir'] = str(Path(d) / 'picks')
            cfg['index_fno'] = dict(cfg['index_fno'], state_dir=str(Path(d) / 'fno'))
            S.write(Path(d) / S.FILENAME, 'index_fno', True)
            stamps = iter([at(15, 30), at(15, 40), at(15, 41), at(16, 5)])
            clock, learned = [None], []

            def learn(args):
                learned.append((clock[0].strftime('%H:%M'), args))
                folder = Path(d) / 'fno' / 'learning'
                folder.mkdir(parents=True, exist_ok=True)
                (folder / ('learned-%s' % DAY.isoformat())).write_text('x')

            def now_fn():
                clock[0] = next(stamps)
                return clock[0]

            class FakeRecorder:
                def tick(self, now): return dict(feed='indices', status='WAITING')
                def stocks_tick(self, now): return dict(feed='stocks', status='DISABLED')
                def close(self): pass
            with mock.patch('india.picks.make_recorder', lambda *a, **k: FakeRecorder()):
                P.serve(['--config', 'x.json'], cfg, DEFAULT_CALENDAR, now_fn=now_fn, sleep=lambda s: None,
                        main_fn=lambda a: None, iterations=4, log=lambda m: None, gold_fn=lambda a: None,
                        fno_fn=lambda a: None, learn_fn=learn)
            self.assertEqual(learned, [('15:40', ['--config', 'x.json', '--update'])])


class Offline(unittest.TestCase):
    """The laptop has no internet until 10:15."""

    def base(self, d):
        cfg = legacy_config()
        cfg['risk_per_trade'] = 50000
        cfg['recorder'] = dict(cfg['recorder'], state_dir=str(Path(d) / 'rec'))
        cfg['index_fno'] = dict(cfg['index_fno'], state_dir=str(Path(d) / 'fno'), indices=['NIFTY 50'])
        return cfg

    def contexts(self):
        return {'NIFTY 50': dict(context(), rv20=12.0), 'INDIA VIX': dict(close=13.0)}

    def yahoo(self, candles):
        """A backfill loader serving only candles complete by `now`."""
        return lambda name, day, now: [dict(x, known_at=now.isoformat(), source='yahoo') for x in candles
                                       if name == 'NIFTY 50' and F._t(x['time']) + dt.timedelta(minutes=5) <= now]

    def tick(self, cfg, now, contexts=None, recorder=(), yahoo=None, error=None):
        def ctx(*a):
            if error:
                raise OSError(error)
            return contexts or self.contexts()
        doc, out = F.tick(cfg, now, DEFAULT_CALENDAR, candle_loader=lambda *a, **k: list(recorder),
                          context_loader=ctx, market_factory=lambda fno, cal, vix: O.make_market(fno, cal, vix or 13.0),
                          backfill_loader=yahoo, tagged=True)
        F.save_state(cfg['index_fno']['state_dir'], doc)
        return doc, out

    def test_brief_waits_for_the_data_and_is_sent_late(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self.base(d)
            doc, out = self.tick(cfg, at(9, 6), error='no route to host')
            self.assertEqual(out, [])
            self.assertIn('no route', doc['context_error'])
            yahoo = self.yahoo(RANGE + [candle(9, 30 + 5 * i, 24040, 24070, 24020, 24050) for i in range(9)])
            doc, out = self.tick(cfg, at(10, 16), yahoo=yahoo)
            briefs = [t for _, k, t in out if k == 'brief']
            self.assertEqual(len(briefs), 1)
            self.assertIn('LATE 10:16', briefs[0])
            self.assertIn('NIFTY opening range 24,000.0-24,080.0', briefs[0])
            self.assertEqual(self.tick(cfg, at(10, 21), yahoo=yahoo)[1], [])
            self.assertEqual(F.load_state(cfg['index_fno']['state_dir'], DAY)['indices']['NIFTY 50']['status'], 'ARMED')

    def test_no_brief_after_the_entry_deadline(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual([k for _, k, _ in self.tick(self.base(d), at(13, 40))[1]], [])

    def test_breakout_during_the_outage_is_not_chased(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self.base(d)
            later = [candle(9, 35 + 5 * i, 24100, 24130, 24090, 24110) for i in range(8)]
            doc, out = self.tick(cfg, at(10, 16), yahoo=self.yahoo(RANGE + [BREAKOUT] + later))
            rec = doc['indices']['NIFTY 50']
            self.assertEqual(rec['status'], 'MISSED')
            self.assertIn('BUY breakout at 09:35', rec['note'])
            self.assertFalse([k for _, k, _ in out if k == 'signal'])
            self.assertTrue(doc['backfilled']['NIFTY 50'])

    def test_fresh_breakout_after_reconnecting_is_traded(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self.base(d)
            quiet = [candle(9, 30 + 5 * i, 24040, 24070, 24020, 24050) for i in range(9)]     # 09:30-10:10 inside
            breakout = candle(10, 15, 24070, 24110, 24065, 24100)
            yahoo = self.yahoo(RANGE + quiet + [breakout])
            doc, _ = self.tick(cfg, at(10, 16), yahoo=yahoo)
            self.assertEqual(doc['indices']['NIFTY 50']['status'], 'ARMED')
            # The 10:15 candle closes at 10:20; the recorder gets 3 minutes first, then Yahoo fills it.
            doc, out = self.tick(cfg, at(10, 24), yahoo=yahoo)
            self.assertEqual(doc['indices']['NIFTY 50']['status'], 'OPEN')
            self.assertEqual([k for _, k, _ in out], ['signal'])

    def test_recorder_candles_win_over_yahoo(self):
        doc, by = {}, {'INDEX:NIFTY 50': [dict(RANGE[0], close=1.0)]}
        F.backfill(doc, by, ['NIFTY 50'], OPEN, at(9, 34), self.yahoo(RANGE), until=at(9, 34))
        series = by['INDEX:NIFTY 50']
        self.assertEqual([r['close'] for r in series], [1.0, 24060, 24050])
        self.assertEqual(len(doc['backfilled']['NIFTY 50']), 2)


class Outbox(unittest.TestCase):
    fno = F.settings()

    def test_failed_sends_stay_queued_and_are_marked_delayed(self):
        doc = dict(indices={})
        F.enqueue(doc, [('NIFTY 50', 'signal', '🟢 entry'), ('NIFTY 50', 'update', '🎯 T1')], at(10, 0), self.fno)

        def down(text):
            raise OSError('offline')
        self.assertEqual(F.flush(doc, at(10, 0), down), 0)
        self.assertEqual(len(doc['outbox']), 2)
        sent = []
        self.assertEqual(F.flush(doc, at(10, 4), sent.append), 2)
        self.assertTrue(sent[0].startswith('⌛ <i>Delayed 4 min'))
        self.assertTrue(sent[0].endswith('🟢 entry'))
        self.assertEqual(doc['outbox'], [])

    def test_stale_signal_is_dropped_with_its_follow_ups_and_a_note(self):
        doc = dict(indices={})
        F.enqueue(doc, [('NIFTY 50', 'signal', '🟢 entry'), (None, 'brief', '🧭 brief')], at(10, 0), self.fno)
        lost = F.enqueue(doc, [('NIFTY 50', 'update', '🎯 T1')], at(10, 11), self.fno)
        self.assertEqual(len(lost), 1)
        kinds = [m['kind'] for m in doc['outbox']]
        self.assertEqual(kinds, ['brief', 'note'])
        self.assertIn('1 options signal expired undelivered', doc['outbox'][-1]['text'])
        self.assertIn('NIFTY 10:00', doc['outbox'][-1]['text'])
        F.enqueue(doc, [('NIFTY 50', 'update', '🛑 stop')], at(10, 20), self.fno)
        self.assertNotIn('update', [m['kind'] for m in doc['outbox']])

    def test_brief_expires_at_the_entry_deadline(self):
        doc = dict(indices={})
        F.enqueue(doc, [(None, 'brief', '🧭 brief')], at(9, 6), self.fno)
        F.enqueue(doc, [], at(13, 29), self.fno)
        self.assertEqual(len(doc['outbox']), 1)
        F.enqueue(doc, [], at(13, 30), self.fno)
        self.assertEqual(doc['outbox'], [])


class Desk(unittest.TestCase):
    def test_daily_context_marks_pivots_cpr_and_trend(self):
        bars = [dict(date='2026-%02d-%02d' % (9 + i // 28, 1 + i % 28), open=100 + i, high=101 + i, low=99 + i,
                     close=100 + i) for i in range(60)]
        ctx = F.daily_context(bars)
        self.assertEqual(ctx['trend'], 'up')
        self.assertAlmostEqual(ctx['pivot'], (160 + 158 + 159) / 3, places=2)
        self.assertLessEqual(ctx['bc'], ctx['tc'])
        self.assertAlmostEqual(ctx['atr'], 2.0)
        self.assertIsNotNone(ctx['rv20'])

    def test_old_cached_levels_without_realised_vol_are_refetched(self):
        with tempfile.TemporaryDirectory() as d:
            base = legacy_config()
            base['index_fno'] = dict(base['index_fno'], state_dir=str(Path(d) / 'fno'))
            F.save_state(base['index_fno']['state_dir'], dict(date=DAY.isoformat(), indices={}, brief_sent='x',
                                                              context={'NIFTY 50': {'close': 1.0}}))
            fetched = []
            fresh = {'NIFTY 50': dict(context(), rv20=12.0), 'NIFTY BANK': dict(context(), rv20=18.0)}
            doc, _ = F.tick(base, at(9, 6), calendar=DEFAULT_CALENDAR, candle_loader=lambda *a, **k: [],
                            context_loader=lambda *a: fetched.append(1) or fresh)
            self.assertEqual(fetched, [1])
            self.assertEqual(doc['context']['NIFTY BANK']['rv20'], 18.0)

    def test_brief_goes_out_once_before_the_open(self):
        with tempfile.TemporaryDirectory() as d:
            base = legacy_config()
            base['recorder'] = dict(base['recorder'], state_dir=str(Path(d) / 'rec'))
            base['index_fno'] = dict(base['index_fno'], state_dir=str(Path(d) / 'fno'))
            contexts = {'NIFTY 50': dict(context(), atr=250.0), 'NIFTY BANK': context(close=52000.0, high=52500.0, low=51500.0),
                        'INDIA VIX': dict(close=13.4)}
            kw = dict(calendar=DEFAULT_CALENDAR, candle_loader=lambda *a, **k: [],
                      context_loader=lambda *a: contexts,
                      market_factory=lambda fno, cal, vix: O.make_market(fno, cal, vix, None),
                      global_loader=lambda now: {'S&P 500': -1.3, 'Crude': 0.4})
            doc, texts = F.tick(base, at(9, 6), **kw)
            self.assertIn('Global: S&P 500 -1.3% · Crude +0.4% → risk-off overnight', texts[0])
            self.assertIn('📒 Desk: no closed trades yet · capital ₹1,00,000 · risk today ₹1,000 per trade (full size)', texts[0])
            self.assertIn('One trade at a time, one loss and done', texts[0])
            self.assertEqual(len(texts), 1)
            self.assertIn('Index options desk', texts[0])
            self.assertIn('VIX 13.4: premiums cheap', texts[0])
            self.assertIn('Expiry used: 01 Dec', texts[0])
            self.assertIn('PDH 24,500.0', texts[0])
            self.assertIn('ATM 24050: CE ≈₹', texts[0])
            self.assertIn('Γ 0.000', texts[0])
            self.assertIn('theta needs 3.0 pts/hr vs ~40 pts/hr ATR pace: buying is cheap', texts[0])
            self.assertIn('ATM 52000: CE ≈₹', texts[0])
            F.save_state(base['index_fno']['state_dir'], doc)
            self.assertEqual(F.tick(base, at(9, 8), **kw)[1], [])


class Gating(unittest.TestCase):
    def config(self, d, **extra):
        conf = Path(d) / 'picks.json'
        conf.write_text(json.dumps(dict({'state_dir': str(Path(d) / 'picks'), 'risk_per_trade': 50000,
                                         'recorder': {'state_dir': str(Path(d) / 'rec')},
                                         'index_fno': dict(LEGACY, state_dir=str(Path(d) / 'fno'), indices=['NIFTY 50'])},
                                        **extra)))
        return conf

    def test_fno_main_is_muted_until_switched_on(self):
        with tempfile.TemporaryDirectory() as d:
            conf = self.config(d)
            bars = RANGE + [BREAKOUT]
            sent = []
            env = {'TELEGRAM_BOT_TOKEN': 't', 'TELEGRAM_CHAT_ID': 'c'}
            args = ['--config', str(conf), '--as-of', at(9, 36).isoformat()]
            contexts = {'NIFTY 50': context(), 'NIFTY BANK': None, 'INDIA VIX': dict(close=13.0)}
            with mock.patch.object(F, 'load_candles', lambda *a, **k: bars), \
                    mock.patch.object(F, 'fetch_context', lambda *a: contexts), \
                    mock.patch.object(F, 'yahoo_candles', lambda *a: []), \
                    mock.patch.object(F, 'fetch_global', lambda now: {}), \
                    mock.patch.object(P, 'send_telegram', lambda t, c, text: sent.append(text)), \
                    mock.patch('sys.stdout'), mock.patch('sys.stderr'), mock.patch.dict('os.environ', env):
                self.assertEqual(F.main(args), 0)
                self.assertEqual(sent, [])
                self.assertFalse((Path(d) / 'fno').exists())
                S.write(Path(d) / S.FILENAME, 'index_fno', True)
                self.assertEqual(F.main(args), 0)
                self.assertEqual(F.main(args), 0)      # saved state: not sent twice
            self.assertEqual(len(sent), 2)                 # the late brief, then the signal
            self.assertIn('LATE 09:36', sent[0])
            self.assertIn('NIFTY 01 DEC 24100 CE · BULLISH', sent[1])
            self.assertIn('at ≈₹', sent[1])
            saved = json.loads((Path(d) / 'fno' / ('signals-%s.json' % DAY)).read_text())
            self.assertEqual(saved['indices']['NIFTY 50']['status'], 'OPEN')

    def test_gold_off_sends_nothing_but_lets_the_lab_run(self):
        with tempfile.TemporaryDirectory() as d:
            conf = self.config(d, gold={'enabled': True, 'state_dir': str(Path(d) / 'gold')})
            S.write(Path(d) / S.FILENAME, 'gold', False)
            sent = []
            now = dt.datetime(2026, 11, 20, 8, 30, tzinfo=IST)
            with mock.patch.object(G, 'run', side_effect=AssertionError('muted gold must not run')), \
                    mock.patch.object(P, 'send_telegram', lambda t, c, text: sent.append(text)), \
                    mock.patch('sys.stdout'), mock.patch('sys.stderr'), \
                    mock.patch.dict('os.environ', {'TELEGRAM_BOT_TOKEN': 't', 'TELEGRAM_CHAT_ID': 'c'}):
                self.assertEqual(G.main(['--config', str(conf), '--as-of', now.isoformat()]), 0)
                with mock.patch.object(G, 'watch', return_value=['🎯 T1']):
                    self.assertEqual(G.main(['--config', str(conf), '--watch', '--as-of', now.isoformat()]), 0)
            self.assertEqual(sent, [])
            self.assertTrue((Path(d) / 'gold' / 'ran-2026-11-20').exists())


class Scheduler(unittest.TestCase):
    def test_switch_starts_recorder_and_runs_fno_only_in_session(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = legacy_config()
            cfg['state_dir'] = str(Path(d) / 'picks')
            calls, made = [], []

            class FakeRecorder:
                closed = False
                def tick(self, now): return dict(feed='indices', status='WAITING')
                def stocks_tick(self, now): return dict(feed='stocks', status='DISABLED')
                def close(self): self.closed = True
            stamps = iter([at(9, 0), at(9, 20), at(9, 21), at(16, 0)])
            clock = [None]

            def now_fn():
                clock[0] = next(stamps)
                if clock[0] == at(9, 20):
                    S.write(Path(d) / S.FILENAME, 'index_fno', True)
                if clock[0] == at(16, 0):
                    S.write(Path(d) / S.FILENAME, 'index_fno', False)
                return clock[0]
            with mock.patch('india.picks.make_recorder', lambda c, *a, **k: made.append(c['recorder']) or FakeRecorder()):
                P.serve([], cfg, P.DEFAULT_CALENDAR, now_fn=now_fn, sleep=lambda s: None, main_fn=lambda a: None,
                        iterations=4, log=lambda m: None, gold_fn=lambda a: None,
                        fno_fn=lambda a: calls.append(clock[0].strftime('%H:%M')))
            self.assertEqual(calls, ['09:20', '09:21'])
            self.assertEqual(len(made), 1)               # started once, on the first tick with the switch on
            rec_cfg = made[0]
            self.assertEqual(rec_cfg['feeds'], ['indices'])
            self.assertEqual(rec_cfg['stock_source'], 'off')
            self.assertIn('INDIA VIX', rec_cfg['indices'])


class OfflineScheduler(unittest.TestCase):
    def test_morning_alert_waits_for_the_connection_instead_of_spending_attempts(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = legacy_config()
            cfg['state_dir'] = d
            clock, calls, logs = [at(8, 40)], [], []

            def fake_main(args):
                if '--settle' not in args:
                    calls.append(clock[0].strftime('%H:%M'))
                    (Path(d) / ('sent-%s' % DAY.isoformat())).write_text('x')

            def step(_):
                clock[0] += dt.timedelta(minutes=5)
            P.serve([], cfg, DEFAULT_CALENDAR, now_fn=lambda: clock[0], sleep=step, main_fn=fake_main,
                    iterations=24, log=logs.append, gold_fn=lambda a: None,
                    online_fn=lambda: clock[0] >= at(10, 15))
        self.assertEqual(calls, ['10:15'])
        self.assertEqual(len([m for m in logs if 'morning alert waits for the connection' in m]), 1)

    def test_internet_check_reports_failure_as_offline(self):
        with mock.patch('india.picks.socket.create_connection', side_effect=OSError('no route')):
            self.assertFalse(P.internet_ok())


class DashboardSwitch(unittest.TestCase):
    def test_get_and_post_require_origin_and_token(self):
        from dashboard.__main__ import handler
        with tempfile.TemporaryDirectory() as d:
            picks = Path(d) / 'state' / 'picks'
            try:
                server = ThreadingHTTPServer(('127.0.0.1', 0), handler(Path(d), picks_dir=picks))
            except PermissionError:
                self.skipTest('Sandbox disallows loopback sockets')
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            base = 'http://127.0.0.1:%d' % server.server_port
            with urllib.request.urlopen(base + '/api/alert-switches') as r:
                view = json.load(r)
            self.assertEqual({s['name']: s['enabled'] for s in view['switches']}, {'gold': True, 'index_fno': False})

            def post(body, token=view['token'], origin=base):
                req = urllib.request.Request(base + '/api/alert-switches', data=json.dumps(body).encode(), method='POST',
                                             headers={'Content-Type': 'application/json', 'X-Trader-Token': token,
                                                      'Origin': origin})
                return urllib.request.urlopen(req)
            for kwargs in (dict(token='wrong'), dict(origin='http://evil.example')):
                with self.assertRaises(urllib.error.HTTPError) as e:
                    post({'name': 'index_fno', 'enabled': True}, **kwargs)
                self.assertEqual(e.exception.code, 403)
                e.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as e:
                post({'name': 'index_fno', 'enabled': 'yes'})
            self.assertEqual(e.exception.code, 409)
            e.exception.close()
            with post({'name': 'index_fno', 'enabled': True}) as r:
                self.assertTrue({s['name']: s['enabled'] for s in json.load(r)['switches']}['index_fno'])
            self.assertTrue(S.read(Path(d) / 'state' / S.FILENAME)['index_fno'])


class SimpleMessages(unittest.TestCase):
    def base(self, d, **fno):
        base = legacy_config()
        base['capital'] = 5000
        base['risk_per_trade'] = 250
        base['recorder'] = dict(base['recorder'], state_dir=str(Path(d) / 'rec'))
        base['index_fno'] = dict(base['index_fno'], state_dir=str(Path(d) / 'fno'), message_style='simple', **fno)
        return base

    def kw(self, candles):
        contexts = {'NIFTY 50': dict(context(), atr=250.0), 'NIFTY BANK': context(close=52000.0, high=52500.0, low=51500.0),
                    'INDIA VIX': dict(close=13.4)}
        return dict(calendar=DEFAULT_CALENDAR, candle_loader=lambda *a, **k: [c for c in candles if F._t(c['known_at']) <= k.get('as_of_dt', at(23, 0))],
                    context_loader=lambda *a: contexts,
                    market_factory=lambda fno, cal, vix: O.make_market(fno, cal, vix, None),
                    global_loader=lambda now: {'S&P 500': -1.3})

    def test_brief_is_plain_and_warns_when_capital_cannot_buy_a_lot(self):
        with tempfile.TemporaryDirectory() as d:
            doc, texts = F.tick(self.base(d), at(9, 6), **self.kw([]))
            brief = texts[0]
            self.assertIn('Options desk · Fri 20 Nov', brief)
            self.assertIn('Mood: weak overnight (global markets fell) · options are cheap today (VIX 13.4).', brief)
            self.assertIn('Your money: ₹5,000 · max loss per trade ₹250', brief)
            self.assertIn('<b>NIFTY</b> closed 24,050 yesterday · trend up', brief)
            self.assertIn('Support 23,700 · resistance 24,500', brief)
            self.assertIn('1 lot = 65, about ₹', brief)
            self.assertIn('⚠️ ₹5,000 cannot buy 1 lot of either', brief)
            self.assertIn('How today works: at 09:30 you get the levels.', brief)
            for jargon in ('Γ', 'Θ', 'CPR', 'vega', 'ATR', 'R1'):
                self.assertNotIn(jargon, brief)
            self.assertLessEqual(len([l for l in brief.splitlines() if l.strip()]), 12)

    def test_levels_message_once_the_range_is_set(self):
        with tempfile.TemporaryDirectory() as d:
            base = self.base(d)
            bank = [dict(c, symbol='INDEX:NIFTY BANK', open=c['open'] * 2.2, high=c['high'] * 2.2, low=c['low'] * 2.2,
                         close=c['close'] * 2.2) for c in RANGE]
            candles = RANGE + bank
            kw = self.kw(candles)
            doc, texts = F.tick(base, at(9, 6), **kw)
            F.save_state(base['index_fno']['state_dir'], doc)
            doc, texts = F.tick(base, at(9, 34), **kw)
            levels = [t for t in texts if "Today's levels" in t]
            self.assertEqual(len(levels), 1, texts)
            # NIFTY range 24000-24080, buffer max(12.04, 8) = 12.04.
            self.assertIn('NIFTY: above <b>24,092</b> → buy a call · below <b>23,988</b> → buy a put', levels[0])
            F.save_state(base['index_fno']['state_dir'], doc)
            self.assertFalse([t for t in F.tick(base, at(9, 40), **kw)[1] if "Today's levels" in t])

    def test_levels_used_up_are_not_announced(self):
        # A restart at 13:18 found the levels unsent, but both breakouts had happened at 10:10.
        cfg = dict(F.settings(None), contracts=F.CONTRACTS)
        rng = dict(high=25808.95, low=25646.15, width_pct=0.63)
        doc = dict(indices={'NIFTY 50': dict(status='MISSED', range=rng, note='SELL breakout at 10:10 seen at 10:29'),
                            'NIFTY BANK': dict(status='SKIPPED_WEAK', range=rng, note='SELL grade C: S1 only 0.2R away')})
        text = F.levels_text(cfg, doc, at(9, 15))
        self.assertNotIn('buy a put', text)
        self.assertIn('NIFTY: already broke down at 10:10 and was seen too late. No trade today.', text)
        self.assertIn('BANKNIFTY: broke out but was not traded: a support or resistance level is too close', text)
        with tempfile.TemporaryDirectory() as d:
            base = self.base(d)
            bank = [dict(c, symbol='INDEX:NIFTY BANK') for c in RANGE]
            kw = self.kw(RANGE + bank)
            doc, _ = F.tick(base, at(9, 6), **kw)
            for name in ('NIFTY 50', 'NIFTY BANK'):
                doc['indices'][name] = dict(status='MISSED', range=rng, note='SELL breakout at 09:50 seen at 10:20')
            F.save_state(base['index_fno']['state_dir'], doc)
            doc, texts = F.tick(base, at(10, 30), **kw)
            self.assertFalse([t for t in texts if "Today's levels" in t])
            self.assertTrue(doc['levels_sent'])

    def test_late_brief_carries_the_levels(self):
        with tempfile.TemporaryDirectory() as d:
            bank = [dict(c, symbol='INDEX:NIFTY BANK') for c in RANGE]
            doc, texts = F.tick(self.base(d), at(10, 52), **self.kw(RANGE + bank))
            self.assertIn('sent late 10:52', texts[0])
            self.assertIn('⏰ Sent late: market data was unavailable at 09:05', texts[0])
            self.assertIn('NIFTY: above <b>24,092</b>', texts[0])
            self.assertTrue(doc['levels_sent'])

    def test_signal_and_skip_in_plain_words(self):
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), message_style='simple')
        text = texts[0]
        self.assertIn('🟢 <b>BUY NIFTY 01 DEC 24100 CE</b> · bullish · grade A', text)
        self.assertIn("at ≈₹", text)
        self.assertIn("don't pay more than", text)
        self.assertIn('🛑 Exit if NIFTY goes below 24,000', text)
        self.assertIn('🎯 At NIFTY 24,200', text)
        self.assertIn('move the stop to your entry', text)
        self.assertIn('Not at target by 10:35? Exit. Everything out by 15:15.', text)
        for jargon in ('Δ', 'Vega', 'theta', 'CPR', 'IV '):
            self.assertNotIn(jargon, text)
        rec, texts = run(RANGE + [BREAKOUT], at(9, 36), ctx=context(), budget=300, message_style='simple')
        self.assertEqual(rec['status'], 'SKIPPED_OPTION')
        self.assertIn('NIFTY closed above 24,100 at 09:35 (bullish), but no trade: even the cheapest choice would lose ₹', texts[0])
        self.assertIn('your limit is ₹300 per trade', texts[0])
        self.assertIn('index_fno.risk_per_trade', rec['note'])                       # the details stay in the state

    def test_plain_reasons(self):
        c = dict(cfg(), _budget=250)
        self.assertIn('too high', F.plain_reason('SKIPPED_VIX', 'x', c))
        self.assertIn('40% chance', F.plain_reason('SKIPPED_MODEL', 'BUY grade A: learned model P(win) 0.40 is below', c))
        self.assertIn('one loss and done', F.plain_reason('SKIPPED_RISK', 'BUY grade A: one loss a day: NIFTY already lost', c))
        self.assertIn('too close', F.plain_reason('SKIPPED_WEAK', 'BUY grade C (40/60): PDH 24,150.0 only 0.5R away', c))
        self.assertIn('against the daily trend', F.plain_reason('SKIPPED_WEAK', 'grade C: against the daily downtrend', c))
        self.assertIn('too small for the risk', F.plain_reason('SKIPPED_OPTION', 'ATM buy: reward to T2 only 1.2x', c))
        self.assertIn('more than your capital', F.plain_reason('SKIPPED_OPTION', 'ATM buy: 1 lot costs ₹15,000 in premium, more than the ₹5,000 capital', c))


class Account(unittest.TestCase):
    def test_parse_and_minimum(self):
        from india import account as A
        self.assertEqual([A.parse_capital(v) for v in (5000, '5k', '50,000', '₹1.5L', '2 lakh', '25k', 5000.4)],
                         [5000, 5000, 50000, 150000, 200000, 25000, 5000])
        for bad in (4999, '4.9k', 'abc', True, None, float('nan')):
            with self.assertRaises(ValueError):
                A.parse_capital(bad)
        self.assertEqual(A.risk_for(50000), 500)
        self.assertEqual([A.parse_risk(v) for v in (1.5, '2%', ' 0.5 ', 5)], [1.5, 2.0, 0.5, 5.0])
        self.assertEqual(A.parse_risk('₹750', 50000), 1.5)
        for bad in (0.05, 6, '1500', 'abc', True):
            with self.assertRaises(ValueError):
                A.parse_risk(bad)
        with self.assertRaises(ValueError):
            A.parse_risk('₹750')                                                    # rupees need a capital
        self.assertIsNone(A.warning(2.0))
        self.assertIn('a run of 10 losers, normal for any strategy, costs about 26% of the capital', A.warning(3.0))

    def test_risk_alone_capital_alone_and_both(self):
        from india import account as A
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / 'picks.json'
            conf.write_text(json.dumps({'state_dir': str(Path(d) / 'state' / 'picks'), 'capital': 200000,
                                        'risk_per_trade': 1000}))
            path = Path(d) / 'state' / A.FILENAME
            A.write(path, risk_pct=2)                                                # config capital, 2%
            cfg = P.load_config(str(conf))
            self.assertEqual((cfg['capital'], cfg['risk_per_trade'], cfg['gold']['risk_per_trade']), (200000, 4000, 4000))
            A.write(path, capital=50000)                                             # keeps 2%
            self.assertEqual(P.load_config(str(conf))['risk_per_trade'], 1000)
            self.assertEqual(A.read(path)['risk_pct'], 2.0)
            A.write(path, risk_pct='₹250')                                           # rupees -> % of the saved capital
            self.assertEqual((A.read(path)['risk_pct'], P.load_config(str(conf))['risk_per_trade']), (0.5, 250))
            with self.assertRaises(ValueError):
                A.write(path, risk_pct=9)
            self.assertEqual(A.read(path)['risk_pct'], 0.5)                          # a bad value changes nothing
            d2 = A.describe(path, dict(capital=200000, risk_per_trade=1000))
            self.assertEqual((d2['capital'], d2['risk_pct'], d2['risk_per_trade']), (50000, 0.5, 250))
            self.assertEqual(A.describe(Path(d) / 'none.json', dict(capital=200000, risk_per_trade=1000))['risk_pct'], 0.5)

    def test_saved_capital_sizes_every_stream_from_the_config_file(self):
        from india import account as A
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / 'picks.json'
            conf.write_text(json.dumps({'state_dir': str(Path(d) / 'state' / 'picks')}))
            cfg = P.load_config(str(conf))
            self.assertEqual((cfg['capital'], cfg['risk_per_trade']), (100000, 1000))      # config decides when unset
            A.write(Path(d) / 'state' / A.FILENAME, '2.5L')
            cfg = P.load_config(str(conf))
            self.assertEqual((cfg['capital'], cfg['risk_per_trade']), (250000, 2500))
            self.assertEqual((cfg['gold']['capital'], cfg['gold']['risk_per_trade']), (250000, 2500))
            self.assertIsNone(cfg['index_fno']['risk_per_trade'])                         # follows the picks risk
            self.assertEqual(P.load_config(None)['capital'], 100000)                      # no file: defaults only
            (Path(d) / 'state' / A.FILENAME).write_text('{"capital": 500}')               # below the minimum: ignored
            self.assertEqual(P.load_config(str(conf))['capital'], 100000)

    def test_option_premium_must_fit_the_capital(self):
        rec, _ = run(RANGE + [BREAKOUT], at(9, 36), ctx=context())
        lots = rec['signal']['option']['lots']
        c = cfg()
        c['_capital'] = 20000
        vix = [candle(9, 15, 13.0, 13.0, 13.0, 13.0, symbol='INDEX:INDIA VIX')]
        rec2 = {}
        F.process('NIFTY 50', rec2, RANGE + [BREAKOUT], vix, at(9, 36), OPEN, c, ctx=context(),
                  market=O.ModelChain(c, DEFAULT_CALENDAR, 13.0), calendar=DEFAULT_CALENDAR)
        opt = rec2['signal']['option']
        self.assertGreater(lots, opt['lots'])
        self.assertLessEqual(opt['net'] * opt['lot'] * opt['lots'], 20000)
        c['_capital'] = 10000                                                             # 1 lot ≈ ₹15,900 of premium
        rec3 = {}
        F.process('NIFTY 50', rec3, RANGE + [BREAKOUT], vix, at(9, 36), OPEN, c, ctx=context(),
                  market=O.ModelChain(c, DEFAULT_CALENDAR, 13.0), calendar=DEFAULT_CALENDAR)
        if rec3['status'] == 'SKIPPED_OPTION':
            self.assertIn('more than the ₹10,000 capital', rec3['note'])
        else:
            o = rec3['signal']['option']
            self.assertLessEqual(o['net'] * o['lot'] * o['lots'], 10000)

    def test_telegram_capital_command(self):
        from india import account as A
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / A.FILENAME
            cfg = dict(G.settings(None), _account_path=str(path), _picks=dict(capital=100000, risk_per_trade=1000))
            self.assertIn('Capital ₹100,000</b> · risk per trade ₹1,000', G.handle_command('/capital', cfg, at(10, 0))[0])
            reply = G.handle_command('/capital 50,000', cfg, at(10, 0))[0]
            self.assertIn('✅ 💼 <b>Capital ₹50,000</b> · risk per trade ₹500 (1%)', reply)
            self.assertEqual(A.read(path)['capital'], 50000)
            self.assertIn('at least ₹5,000', G.handle_command('/capital 4000', cfg, at(10, 0))[0])
            self.assertEqual(A.read(path)['capital'], 50000)
            self.assertIn('/capital 50000', G.HELP)
            self.assertIn('/risk 1.5', G.HELP)
            reply = G.handle_command('/risk 2', cfg, at(10, 0))[0]
            self.assertIn('risk per trade ₹1,000 (2%)', reply)
            self.assertNotIn('⚠️', reply)
            self.assertIn('⚠️ 3% a trade is above the 2%', G.handle_command('/risk 3%', cfg, at(10, 0))[0])
            self.assertIn('risk per trade ₹750 (1.5%)', G.handle_command('/risk ₹750', cfg, at(10, 0))[0])
            self.assertIn('Risk must be 0.1-5%', G.handle_command('/risk 10', cfg, at(10, 0))[0])
            self.assertEqual(A.read(path)['risk_pct'], 1.5)

    def test_dashboard_capital_api(self):
        from dashboard.__main__ import handler
        from india import account as A
        with tempfile.TemporaryDirectory() as d:
            picks = Path(d) / 'state' / 'picks'
            try:
                server = ThreadingHTTPServer(('127.0.0.1', 0), handler(Path(d), picks_dir=picks))
            except PermissionError:
                self.skipTest('Sandbox disallows loopback sockets')
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            base = 'http://127.0.0.1:%d' % server.server_port
            with urllib.request.urlopen(base + '/api/account') as r:
                view = json.load(r)
            self.assertEqual((view['min_capital'], view['min_risk_pct'], view['max_risk_pct']), (5000, 0.1, 5.0))

            def post(body, token=view['token'], origin=base):
                req = urllib.request.Request(base + '/api/account', data=json.dumps(body).encode(), method='POST',
                                             headers={'Content-Type': 'application/json', 'X-Trader-Token': token,
                                                      'Origin': origin})
                return urllib.request.urlopen(req)
            for body, kwargs, code in (({'capital': 50000}, dict(token='wrong'), 403),
                                       ({'capital': 50000}, dict(origin='http://evil.example'), 403),
                                       ({'capital': 4000}, {}, 409), ({'capital': 50000, 'x': 1}, {}, 409),
                                       ({'risk_pct': 7}, {}, 409), ({}, {}, 409)):
                with self.assertRaises(urllib.error.HTTPError) as e:
                    post(body, **kwargs)
                self.assertEqual(e.exception.code, code)
                e.exception.close()
            with post({'capital': 75000}) as r:
                saved = json.load(r)
            self.assertEqual((saved['capital'], saved['risk_per_trade'], saved['capital_source']), (75000, 750, 'dashboard or Telegram'))
            self.assertEqual(A.read(Path(d) / 'state' / A.FILENAME)['capital'], 75000)
            with post({'risk_pct': 2.5}) as r:
                saved = json.load(r)
            self.assertEqual((saved['risk_pct'], saved['risk_per_trade']), (2.5, 1875))
            self.assertIn('above the 2%', saved['warning'])
            with post({'capital': 100000, 'risk_pct': 0.5}) as r:
                saved = json.load(r)
            self.assertEqual((saved['capital'], saved['risk_per_trade'], saved['warning']), (100000, 500, None))


if __name__ == '__main__':
    unittest.main()
