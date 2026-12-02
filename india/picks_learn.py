"""Stock picks learn from EVERY alert, test simple entry rules against luck, and use a rule only once proven.

    python3 -m india.picks_learn --seed      # replay the last ~58 sessions into memory (Yahoo 5-minute limit)
    python3 -m india.picks_learn --update    # learn from today's alerts (run automatically after the scorecard)
    python3 -m india.picks_learn --report    # where each rule stands

Memory: `<state_dir>/learning/dataset.jsonl`, one row per alert (session, symbol).
Each row keeps the alert as planned and how it ended on that session's
five-minute candles three ways: the current rules, and with each candidate
rule (india.picks.RULES) applied on its own. An alert that never triggers
counts as 0R, so a rule is judged on every alert, not only the few that fill:

  gap_gate    skip when the stock opens more than 0.25 ATR against the signal close
  nifty_gate  skip when NIFTY at 09:30 is on the wrong side of its previous close
  orb_entry   enter on a break of the 09:15-09:30 range when that is nearer

The rules are fixed in advance (nothing is fitted), so each is tested on the
alerts' paired differences (rule R minus current R) with a sign-flip test:
the share of random +/- assignments of the same differences that do at least
as well is its chance of being luck. A rule is PROVEN only with at least
MIN_AFFECTED alerts changed, a positive total, that chance at or below
PROOF_P split across the rules (Bonferroni), and a gain in both the older
and the newer half of memory. With `learn_rules` "decide" a proven rule is
printed on the morning alert and applied to its paper trade; "advise" keeps
every rule in shadow. Closed alert trades in memory that were replayed (not
sent live) also feed the trait lessons (india.review), which keep their own
two-standard-error bar.

Replayed alerts come from india.picks_backtest's replay of the live scorer
(today's index list, no results/events filter, learning off), so they are
an approximation of what would have been sent. Paper research only.
"""
import argparse
import datetime as dt
import json
import os
import random
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import picks as P
from .data import IST
from .market import DEFAULT_CALENDAR

MIN_AFFECTED = 20       # alerts a rule must change before it can be proven
PROOF_P = 0.05          # family-wise chance of luck, split across the rules
SHUFFLES = 2000
SEED_DAYS = 58          # Yahoo serves five-minute candles for about 60 days
FINAL = ('CLOSED', 'NOT_TRIGGERED', 'SKIPPED')


def folder(cfg):
    return Path(cfg['state_dir']) / 'learning'


def _write(path, text):
    """Atomic write: memory must never be left half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix='.' + path.name)
    with os.fdopen(fd, 'w') as fh:
        fh.write(text)
    os.replace(tmp, path)


def load_dataset(path):
    path = Path(path) / 'dataset.jsonl'
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def save_dataset(path, rows):
    _write(Path(path) / 'dataset.jsonl', ''.join(json.dumps(r, sort_keys=True) + '\n' for r in rows))


def merge(rows, new):
    """Rows keyed by (date, symbol); a live row is never replaced by a replayed one."""
    by = {(r['date'], r['symbol']): r for r in rows}
    for r in new:
        old = by.get((r['date'], r['symbol']))
        if old and old.get('source') == 'live' and r.get('source') != 'live':
            continue
        by[(r['date'], r['symbol'])] = r
    return sorted(by.values(), key=lambda r: (r['date'], r['symbol']))


# --------------------------------------------------------------------------- one alert

def _r(trade):
    return trade['r_multiple'] if trade['status'] == 'CLOSED' and trade.get('r_multiple') is not None else 0.0


def alert_row(day, plan, bars, market, prev_close, now, source):
    """One alert's outcome now and under each rule; None while the session is not final."""
    base = P.simulate(plan, bars, now)
    if base['status'] not in FINAL:
        return None
    outcomes = {'base': dict(status=base['status'], r=_r(base))}
    for rule in P.RULES:
        t, _ = P.simulate_rules(plan, bars, now, [rule], market, prev_close)
        if t['status'] not in FINAL:
            return None
        outcomes[rule] = dict(status=t['status'], r=_r(t))
    f = plan.get('features') or {}
    gap = (P._sign(plan) * (bars[0][1] - f['close']) / f['atr']) if bars and f.get('atr') and f.get('close') else None
    before = [b for b in market or [] if b[0].time() < P.RANGE_END]
    nifty = (before[-1][4] / prev_close - 1) * 100 if before and prev_close else None
    return dict(date=day.isoformat(), symbol=plan['symbol'], side=plan['side'], score=plan['score'],
                base_score=plan.get('base_score', plan['score']), traits=plan.get('traits') or [],
                entry=plan['entry'], stop=plan['stop'], qty=plan['qty'], max_loss=plan['max_loss'], source=source,
                gap_atr=round(gap, 3) if gap is not None else None,
                nifty_0930_pct=round(nifty, 3) if nifty is not None else None,
                status=base['status'], r_multiple=base['r_multiple'], net_pnl=base['net_pnl'], outcomes=outcomes)


# --------------------------------------------------------------------------- is a rule better than luck?

def evidence(rows, rule, shuffles=SHUFFLES, seed=7):
    rows = sorted((r for r in rows if rule in (r.get('outcomes') or {})), key=lambda r: (r['date'], r['symbol']))
    d = [r['outcomes'][rule]['r'] - r['outcomes']['base']['r'] for r in rows]
    moved = [x for x in d if abs(x) > 1e-9]
    total = sum(d)
    out = dict(label=P.RULES[rule], alerts=len(rows), affected=len(moved), total_r=round(total, 2),
               per_alert_r=round(total / len(rows), 3) if rows else None,
               helped=sum(x > 0 for x in moved), hurt=sum(x < 0 for x in moved),
               p_value=None, halves=None, proven=False)
    if not moved:
        return out
    rng = random.Random(seed)
    hits = sum(sum(x if rng.random() < 0.5 else -x for x in moved) >= total - 1e-9 for _ in range(shuffles))
    half = len(d) // 2
    out.update(p_value=round((hits + 1) / (shuffles + 1), 3), halves=[round(sum(d[:half]), 2), round(sum(d[half:]), 2)])
    out['proven'] = (len(moved) >= MIN_AFFECTED and total > 0 and out['p_value'] <= PROOF_P / len(P.RULES)
                     and all(h > 0 for h in out['halves']))
    return out


def save_rules(path, rows, now):
    doc = dict(updated_at=now.isoformat(timespec='seconds'), alerts=len(rows),
               live=sum(r.get('source') == 'live' for r in rows),
               first=rows[0]['date'] if rows else None, through=rows[-1]['date'] if rows else None,
               min_affected=MIN_AFFECTED, p_needed=round(PROOF_P / len(P.RULES), 4),
               rules={rule: evidence(rows, rule) for rule in P.RULES})
    _write(Path(path) / 'rules.json', json.dumps(doc, indent=2))
    return doc


# --------------------------------------------------------------------------- daily update

def update(cfg, day, now, fetch=None):
    """Learn from one finished session's live alerts. Returns a summary, or None without alerts."""
    fetch = fetch or P.fetch_yahoo_5m
    record_path = Path(cfg['state_dir']) / ('picks-%s.json' % day.isoformat())
    if not record_path.is_file():
        return None
    record = json.loads(record_path.read_text())
    if not record.get('picks'):
        return None
    prev_close = (record.get('market') or {}).get('close')
    try:
        market = fetch(P.MARKET_INDEX, day, now)
    except (ValueError, OSError, KeyError, TypeError, IndexError):
        market = None
    new = []
    for plan in record['picks']:
        bars = fetch(plan['symbol'], day, now)
        row = alert_row(day, plan, bars, market, prev_close, now, 'live')
        if row is None:
            raise ValueError('%s %s is not final yet' % (plan['symbol'], day))
        new.append(row)
    path = folder(cfg)
    rows = merge(load_dataset(path), new)
    save_dataset(path, rows)
    doc = save_rules(path, rows, now)
    _write(path / ('learned-%s' % day.isoformat()), now.isoformat())
    return dict(day=day.isoformat(), today=new, memory=len(rows), rules=doc, mode=cfg['learn_rules'])


# --------------------------------------------------------------------------- seeding from history

def seed(cfg, now, days=SEED_DAYS, log=lambda m: None, history=None, intraday_fetch=None):
    """Replay the scanner over the last `days` calendar days and store every alert with its outcomes.

    Sessions that had a live alert keep the live alerts instead of the replayed ones."""
    from . import picks_backtest as B
    intraday_fetch = intraday_fetch or B.fetch_intraday
    cfg = dict(cfg, learning=False)
    symbols, sectors, source, _ = P.load_universe(cfg, cfg['state_dir'])
    if history is None:
        history, failed = B.load_history(symbols + [P.MARKET_INDEX], now, cfg, log=log)
    else:
        history, failed = dict(history), {}
    market = history.pop(P.MARKET_INDEX, None)
    if not market:
        raise ValueError('NIFTY 50 history unavailable: %s' % failed.get(P.MARKET_INDEX, 'missing'))
    first = now.date() - dt.timedelta(days=days)
    _, _, plans = B.replay(cfg, history, market, sectors, since=first - dt.timedelta(days=5))
    closes = {b.time.date(): b.close for b in market}
    sessions = sorted(closes)
    prev = {d: closes[p] for p, d in zip(sessions, sessions[1:])}
    live_days = {p.stem[len('picks-'):] for p in Path(cfg['state_dir']).glob('picks-*.json')}
    wanted = [(d, p) for d, p in plans if first <= d < now.date() and d.isoformat() not in live_days]
    for name in sorted(live_days):
        try:
            d = dt.date.fromisoformat(name)
            record = json.loads((Path(cfg['state_dir']) / ('picks-%s.json' % name)).read_text())
        except (ValueError, OSError):
            continue
        if first <= d < now.date():
            wanted += [(d, dict(p, _live=True)) for p in record.get('picks') or []]
    log('alerts to learn: %d (%d sessions, %d live)' % (
        len(wanted), len({d for d, _ in wanted}), sum(1 for _, p in wanted if p.get('_live'))))
    by_symbol = {}
    for d, p in wanted:
        by_symbol.setdefault(p['symbol'], set()).add(d)
    all_days = sorted({d for d, _ in wanted})

    def one(sym, days_):
        try:
            return sym, intraday_fetch(sym, sorted(days_), now), None
        except (ValueError, OSError) as exc:
            return sym, None, str(exc)
    jobs = list(by_symbol.items()) + [(P.MARKET_INDEX, set(all_days))]
    with ThreadPoolExecutor(max_workers=cfg['workers']) as pool:
        got = {sym: (bars, err) for sym, bars, err in pool.map(lambda j: one(*j), jobs)}
    nifty = got.get(P.MARKET_INDEX, (None, None))[0] or {}
    rows, skipped = [], 0
    for d, p in wanted:
        bars = (got.get(p['symbol'], (None, None))[0] or {}).get(d) or []
        row = alert_row(d, p, bars, nifty.get(d), prev.get(d), now, 'live' if p.get('_live') else 'replay') if bars else None
        if row is None:
            skipped += 1
            continue
        rows.append(row)
    log('learned %d alerts; %d without five-minute candles' % (len(rows), skipped))
    path = folder(cfg)
    rows = merge(load_dataset(path), rows)
    save_dataset(path, rows)
    return save_rules(path, rows, now)


# --------------------------------------------------------------------------- words

NAMES = {'gap_gate': 'Gap gate', 'nifty_gate': 'NIFTY gate', 'orb_entry': 'Opening-range entry'}


def _rule_line(name, ev, mode):
    if ev['p_value'] is None:
        return '• %s: changed no alert yet' % NAMES[name]
    state = ('in use' if mode == 'decide' else 'proven (advise mode: not used)') if ev['proven'] else 'on probation'
    return '• %s: %+.2fR over %d alerts it changed (%d better, %d worse) · luck %.0f%% · %s' % (
        NAMES[name], ev['total_r'], ev['affected'], ev['helped'], ev['hurt'], ev['p_value'] * 100, state)


def note(res, html_escape=True):
    """Telegram lines for the scorecard."""
    import html
    e = html.escape if html_escape else (lambda x: x)
    doc = res['rules']
    lines = ['🧪 <b>Entry rules learned from %d alerts</b> (%d live, the rest replayed)' % (doc['alerts'], doc['live'])]
    for name, ev in doc['rules'].items():
        lines.append(e(_rule_line(name, ev, res['mode'])))
    for row in res['today']:
        for name in P.RULES:
            o, b = row['outcomes'][name], row['outcomes']['base']
            if abs(o['r'] - b['r']) > 1e-9:
                lines.append(e('  today %s: %s %s (%+.2fR vs %+.2fR)' % (
                    row['symbol'].rsplit('.', 1)[0], NAMES[name].lower(),
                    'would skip it' if o['status'] == 'SKIPPED' else 'changes it', o['r'], b['r'])))
    lines.append('<i>A rule is used only after changing %d+ alerts with a gain in both halves of memory '
                 'and at most %.1f%% chance of luck.</i>' % (doc['min_affected'], doc['p_needed'] * 100))
    return '\n'.join(lines)


def format_report(doc, mode):
    lines = ['Stock-pick entry rules · %d alerts in memory (%d live) · %s to %s' % (
        doc['alerts'], doc['live'], doc['first'], doc['through'])]
    for name, ev in doc['rules'].items():
        lines.append(_rule_line(name, ev, mode))
        lines.append('    %s · per alert %+.3fR · halves %s' % (ev['label'], ev['per_alert_r'] or 0, ev['halves']))
    lines.append('Proof needs %d+ alerts changed, a gain in both halves, luck <= %.1f%%.' % (
        doc['min_affected'], doc['p_needed'] * 100))
    return '\n'.join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description='Stock picks: learn entry rules from every alert (paper research only).')
    ap.add_argument('--config', default='config/picks.json')
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--seed', action='store_true', help='replay the last ~58 sessions into memory')
    mode.add_argument('--update', action='store_true', help="learn from a finished session's alerts")
    mode.add_argument('--report', action='store_true', help='where each rule stands')
    ap.add_argument('--day', help='with --update: the session (YYYY-MM-DD, default today)')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    cfg = P.load_config(a.config if Path(a.config).is_file() else None)
    now = dt.datetime.now(IST)
    try:
        if a.seed:
            doc = seed(cfg, now, log=lambda m: print(m, file=sys.stderr, flush=True))
        elif a.update:
            day = dt.date.fromisoformat(a.day) if a.day else now.date()
            res = update(cfg, day, now)
            if res is None:
                print(json.dumps({'status': 'SKIPPED', 'reason': 'no alert for %s' % day}))
                return 0
            print(note(res, html_escape=False) if not a.json else json.dumps(res, indent=2, default=str))
            return 0
        else:
            path = folder(cfg) / 'rules.json'
            if not path.is_file():
                print('No memory yet: run python3 -m india.picks_learn --seed', file=sys.stderr)
                return 1
            doc = json.loads(path.read_text())
        print(json.dumps(doc, indent=2) if a.json else format_report(doc, cfg['learn_rules']))
        return 0
    except (ValueError, OSError) as exc:
        print(json.dumps({'status': 'FAIL', 'error': str(exc)}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
