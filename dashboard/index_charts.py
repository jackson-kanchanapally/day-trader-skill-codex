"""Read-only index F&O charts: the desk's saved decisions over the recorder's candles.

Reads the index desk's daily state (`signals-<day>.json`) and the recorder's
SQLite database opened read-only. It writes nothing and never runs the desk's
decision code, so the alert flow is unaffected whether or not the dashboard is
open.

The desk stores only the TIMES of candles it backfilled from Yahoo (recorder
gaps). Those windows, and only those, are re-read from Yahoo when a day is
viewed, cached in memory and marked `source: "yahoo"`; if Yahoo is unreachable
they stay gaps and are listed in `backfilled`.
"""
import datetime as dt
import json
import threading
import time
from pathlib import Path

from india.data import IST
from india.index_fno import yahoo_candles
from india.recorder import load_candles

MAX_DAYS = 90
LEVELS = (('high', 'PDH'), ('low', 'PDL'), ('tc', 'CPR top'), ('pivot', 'Pivot'),
          ('bc', 'CPR bottom'), ('r1', 'R1'), ('s1', 'S1'))
SIGNAL_KEYS = ('side', 'time', 'entry', 'stop', 'initial_stop', 'target1', 'target2', 'risk',
               'score', 'grade', 'why', 'blockers', 'decided_by', 'p_win', 'regime', 'vix')


CACHE_TODAY = 300           # seconds a fetched intraday day stays fresh
CACHE_FAILED = 120          # seconds before a failed fetch is retried
CACHE_MAX = 24
_cache, _lock = {}, threading.Lock()


def yahoo_loader(name, day):
    """The desk's own Yahoo backfill source, cached per (index, day)."""
    now = dt.datetime.now(IST)
    key = (name, day)
    with _lock:
        hit = _cache.get(key)
    if hit:
        at, rows = hit
        ttl = CACHE_FAILED if rows is None else None if day < now.date() else CACHE_TODAY
        if ttl is None or time.monotonic() - at < ttl:
            return rows or []
    try:
        end = now if day >= now.date() else dt.datetime.combine(day, dt.time(23, 59), IST)
        rows = yahoo_candles(name, day, end)
    except (ValueError, OSError, KeyError, TypeError):
        rows = None
    with _lock:
        if len(_cache) >= CACHE_MAX:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]))
        _cache[key] = (time.monotonic(), rows)
    return rows or []


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


def days(fno_dir):
    """Saved desk days, newest first."""
    out = []
    for path in Path(fno_dir).glob('signals-*.json'):
        try:
            out.append(dt.date.fromisoformat(path.stem[len('signals-'):]).isoformat())
        except ValueError:
            continue
    return sorted(out, reverse=True)[:MAX_DAYS]


def listing(fno_dir, indices):
    return dict(days=days(fno_dir), indices=list(indices), paper=True, execution_enabled=False)


def _candle(row, source='recorder'):
    values = [_number(row.get(k)) for k in ('open', 'high', 'low', 'close')]
    if any(v is None for v in values):
        return None
    return dict(time=row['time'], open=values[0], high=values[1], low=values[2], close=values[3], source=source)


def _signal(sig):
    if not isinstance(sig, dict):
        return None
    out = {k: sig.get(k) for k in SIGNAL_KEYS if k in sig}
    out['events'] = [dict(kind=e.get('kind'), spot=_number(e.get('spot')), time=e.get('time'))
                     for e in sig.get('events') or [] if isinstance(e, dict) and e.get('time')]
    return out


def day_view(fno_dir, recorder_dir, day, indices, backfill=yahoo_loader):
    """One day's chart data per index. Raises ValueError for an unknown day.

    `backfill(name, date)` returns recorder-shaped candles for the windows the
    desk backfilled; None skips it."""
    day = dt.date.fromisoformat(day)
    path = Path(fno_dir) / ('signals-%s.json' % day.isoformat())
    if not path.is_file():
        raise ValueError('No saved index desk day %s' % day)
    doc = json.loads(path.read_text())
    by = {}
    for row in load_candles(recorder_dir, day, usable_only=True):
        candle = _candle(row)
        if candle and row.get('symbol', '').startswith('INDEX:'):
            by.setdefault(row['symbol'][len('INDEX:'):], []).append(candle)
    records = doc.get('indices') or {}
    contexts = doc.get('context') or {}
    names = list(indices) + [n for n in records if n not in indices]
    out = []
    for name in names:
        rec = records.get(name) or {}
        ctx = contexts.get(name) or {}
        rng = rec.get('range') or {}
        candles = by.get(name, [])
        have = {c['time'] for c in candles}
        wanted = set((doc.get('backfilled') or {}).get(name, [])) - have
        if wanted and backfill:
            for row in backfill(name, day):
                candle = _candle(row, 'yahoo')
                if candle and candle['time'] in wanted:
                    candles.append(candle)
                    have.add(candle['time'])
        candles = sorted(candles, key=lambda c: c['time'])
        out.append(dict(
            name=name,
            status=rec.get('status', 'NO_RECORD'),
            note=rec.get('note'),
            candles=candles,
            range=dict(high=_number(rng.get('high')), low=_number(rng.get('low')),
                       start=rng.get('start'), end=rng.get('end'),
                       width_pct=_number(rng.get('width_pct'))) if rng else None,
            levels=[dict(label=label, price=_number(ctx.get(key)))
                    for key, label in LEVELS if _number(ctx.get(key)) is not None],
            trend=ctx.get('trend'),
            signal=_signal(rec.get('signal')),
            r=_number(rec.get('r')),
            pnl=_number(rec.get('pnl')),
            backfilled=sorted(t for t in (doc.get('backfilled') or {}).get(name, []) if t not in have),
        ))
    return dict(date=day.isoformat(), checked_at=doc.get('checked_at'), indices=out,
                source='Recorder five-minute candles sampled from NSE delayed snapshots; not exchange candles.',
                paper=True, execution_enabled=False)
