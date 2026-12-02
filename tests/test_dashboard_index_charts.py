"""Index charts: read-only view of the index desk's saved days; no network in tests."""
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from dashboard import index_charts
from dashboard.__main__ import handler

DAY = '2026-11-27'


def candle(symbol, hhmm, o, h, l, c, usable=True):
    return dict(symbol=symbol, time='%sT%s:00+05:30' % (DAY, hhmm), known_at='%sT15:40:00+05:30' % DAY,
                open=o, high=h, low=l, close=c, usable=usable, complete=usable)


class IndexCharts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fno, self.rec = Path(tmp.name) / 'fno', Path(tmp.name) / 'rec'
        self.fno.mkdir()
        self.rec.mkdir()
        rows = [candle('INDEX:NIFTY 50', '09:15', 100, 102, 99, 101),
                candle('INDEX:NIFTY 50', '09:20', None, None, None, None, usable=False),
                candle('INDEX:NIFTY 50', '09:30', 101, 103, 100, 102),
                candle('INDEX:INDIA VIX', '09:15', 16, 16.2, 15.9, 16.1)]
        with closing(sqlite3.connect(self.rec / 'snapshots.sqlite')) as db:
            db.execute('CREATE TABLE candles (day TEXT NOT NULL, symbol TEXT NOT NULL, time TEXT NOT NULL, '
                       'payload TEXT NOT NULL, PRIMARY KEY(day,symbol,time))')
            db.executemany('INSERT INTO candles VALUES (?,?,?,?)',
                           [(DAY, r['symbol'], r['time'], json.dumps(r)) for r in rows])
            db.commit()
        self.doc = dict(date=DAY, checked_at=DAY + 'T15:34:00+05:30', backfilled={
            'NIFTY 50': [DAY + 'T09:20:00+05:30', DAY + 'T09:25:00+05:30', DAY + 'T09:15:00+05:30']},
            context={'NIFTY 50': dict(high=110.0, low=95.0, tc=104.0, pivot=103.0, bc=102.0, r1=112.0, s1=97.0,
                                      trend='up')},
            indices={'NIFTY 50': dict(status='CLOSED', r=1.5, pnl=1200.0,
                                      range=dict(high=103.0, low=99.0, width_pct=0.4, start='a', end='b'),
                                      signal=dict(side='BUY', time=DAY + 'T09:30:00+05:30', entry=102.0, stop=100.0,
                                                  target1=104.0, target2=106.0, score=70, grade='A',
                                                  option=dict(secret='not shown'), features=dict(x=1),
                                                  events=[dict(kind='T1', spot=104.0, premium=50,
                                                               time=DAY + 'T09:30:00+05:30')]))})
        (self.fno / ('signals-%s.json' % DAY)).write_text(json.dumps(self.doc))
        (self.fno / 'signals-not-a-date.json').write_text('{}')

    def fill(self, name, day):
        self.fills.append((name, day.isoformat()))
        return [dict(time=DAY + 'T09:20:00+05:30', open=101, high=101.5, low=100.5, close=101.2),
                dict(time=DAY + 'T09:15:00+05:30', open=1, high=1, low=1, close=1),        # recorder wins
                dict(time=DAY + 'T09:35:00+05:30', open=1, high=1, low=1, close=1)]        # not backfilled

    def view(self):
        self.fills = []
        return index_charts.day_view(self.fno, self.rec, DAY, ['NIFTY 50', 'NIFTY BANK'], self.fill)

    def test_listing_skips_bad_names(self):
        self.assertEqual(index_charts.listing(self.fno, ['NIFTY 50'])['days'], [DAY])

    def test_day_merges_recorder_and_only_the_desks_backfilled_windows(self):
        v = self.view()
        nifty, bank = v['indices']
        self.assertEqual(bank, dict(bank, name='NIFTY BANK', status='NO_RECORD', candles=[]))
        self.assertEqual([(c['time'][11:16], c['source']) for c in nifty['candles']],
                         [('09:15', 'recorder'), ('09:20', 'yahoo'), ('09:30', 'recorder')])
        self.assertEqual(nifty['candles'][0]['close'], 101)
        self.assertEqual(nifty['backfilled'], [DAY + 'T09:25:00+05:30'])    # Yahoo lacked it: still a gap
        self.assertEqual(self.fills, [('NIFTY 50', DAY)])                   # no fetch without gaps
        self.assertEqual([l['label'] for l in nifty['levels']], ['PDH', 'PDL', 'CPR top', 'Pivot', 'CPR bottom', 'R1', 'S1'])
        self.assertEqual(nifty['signal']['events'], [dict(kind='T1', spot=104.0, time=DAY + 'T09:30:00+05:30')])
        self.assertNotIn('option', nifty['signal'])
        self.assertEqual((nifty['r'], nifty['pnl'], nifty['trend']), (1.5, 1200.0, 'up'))
        self.assertFalse(v['execution_enabled'])

    def test_read_only(self):
        before = {p.name: p.read_bytes() for d in (self.fno, self.rec) for p in d.iterdir()}
        self.view()
        self.assertEqual(before, {p.name: p.read_bytes() for d in (self.fno, self.rec) for p in d.iterdir()})

    def test_unknown_or_malformed_day_raises(self):
        for day in ('2026-11-28', '../x', 'signals'):
            with self.assertRaises(ValueError):
                index_charts.day_view(self.fno, self.rec, day, ['NIFTY 50'], None)

    def test_failed_yahoo_fetch_leaves_gaps_and_is_cached(self):
        index_charts._cache.clear()
        self.addCleanup(index_charts._cache.clear)
        with patch('dashboard.index_charts.yahoo_candles', side_effect=ValueError('offline')) as fetch:
            for _ in range(2):
                v = index_charts.day_view(self.fno, self.rec, DAY, ['NIFTY 50'])
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(len(v['indices'][0]['backfilled']), 2)

    def test_http_routes(self):
        try:
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler(Path(self.fno), charts=(
                self.fno, self.rec, ['NIFTY 50'], None)))
        except PermissionError:
            self.skipTest('Sandbox disallows loopback sockets')
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = 'http://127.0.0.1:%d' % server.server_port
        with urllib.request.urlopen(base + '/api/index-charts') as r:
            self.assertEqual(json.load(r)['days'], [DAY])
        with urllib.request.urlopen(base + '/api/index-charts/' + DAY) as r:
            self.assertEqual(json.load(r)['indices'][0]['status'], 'CLOSED')
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(base + '/api/index-charts/2026-01-01')
        self.assertEqual(err.exception.code, 409)


if __name__ == '__main__':
    unittest.main()
