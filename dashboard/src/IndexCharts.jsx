// Index F&O charts: the desk's saved decisions drawn over five-minute candles.
// Loaded lazily from main.jsx, so lightweight-charts is fetched only when this view opens.
import React, { useEffect, useRef, useState } from "react";
import {
  CandlestickSeries,
  createChart,
  createSeriesMarkers,
  CrosshairMode,
  LineStyle,
} from "lightweight-charts";
import "./indexcharts.css";

const IST_OFFSET = 19800; // the chart labels times in UTC; shift so they read as IST
const toTime = (iso) => Math.floor(Date.parse(iso) / 1000) + IST_OFFSET;
const fmt = (v, d = 2) =>
  Number.isFinite(v)
    ? new Intl.NumberFormat("en-IN", { maximumFractionDigits: d }).format(v)
    : "—";
const clock = (iso) => (iso ? iso.slice(11, 16) : "—");
const STATUS = {
  WAITING: ["Waiting", ""],
  ARMED: ["Armed", "amber"],
  OPEN: ["Open trade", "green"],
  CLOSED: ["Closed", ""],
  NO_RANGE: ["No range", ""],
  NO_BREAKOUT: ["No breakout", ""],
  MISSED: ["Missed (late)", "amber"],
  SKIPPED_WEAK: ["Skipped: weak", "amber"],
  SKIPPED_RANGE: ["Skipped: range", "amber"],
  SKIPPED_EVENT: ["Skipped: event day", "amber"],
  NO_RECORD: ["No record", ""],
};
const COLORS = {
  up: "#34d399",
  down: "#fb7185",
  yahooUp: "rgba(52, 211, 153, 0.35)",
  yahooDown: "rgba(251, 113, 133, 0.35)",
  range: "#fbbf24",
  entry: "#e8edf5",
  stop: "#fb7185",
  target: "#34d399",
  level: "#7c8796",
  text: "#9ba6b5",
  grid: "#1c222c",
  border: "#2b3340",
  bg: "#11151c",
};

async function getJSON(url, signal) {
  const res = await fetch(url, { signal, cache: "no-store" });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || `Request failed (${res.status})`);
  return body;
}

function nearestTime(times, iso) {
  // Markers must sit on a drawn candle: the last one at or before the event.
  if (!iso || !times.length) return null;
  const t = toTime(iso);
  let best = null;
  for (const x of times) if (x <= t) best = x;
  return best ?? times[0];
}

function Chart({ item, showLevels }) {
  const box = useRef(null);
  useEffect(() => {
    if (!box.current || !item.candles.length) return undefined;
    const chart = createChart(box.current, {
      autoSize: true,
      layout: {
        background: { type: "solid", color: COLORS.bg },
        textColor: COLORS.text,
        fontSize: 11,
        // The logo injects a <style> the dashboard CSP blocks; the license's notice and
        // tradingview.com link are in the page footnote instead (keep them there).
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: COLORS.grid },
        horzLines: { color: COLORS.grid },
      },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: COLORS.border },
      timeScale: {
        borderColor: COLORS.border,
        timeVisible: true,
        secondsVisible: false,
      },
    });
    const sig = item.signal;
    const rng = item.range;
    // Keep the opening range and the trade's levels in view; daily levels may sit off-screen.
    const keep = [rng?.high, rng?.low, sig?.entry, sig?.stop, sig?.target1, sig?.target2].filter(
      Number.isFinite,
    );
    const series = chart.addSeries(CandlestickSeries, {
      upColor: COLORS.up,
      downColor: COLORS.down,
      borderVisible: false,
      wickUpColor: COLORS.up,
      wickDownColor: COLORS.down,
      priceLineVisible: false,
      autoscaleInfoProvider: (base) => {
        const r = base();
        if (!r || !keep.length) return r;
        return {
          ...r,
          priceRange: {
            minValue: Math.min(r.priceRange.minValue, ...keep),
            maxValue: Math.max(r.priceRange.maxValue, ...keep),
          },
        };
      },
    });
    series.setData(
      item.candles.map((c) => {
        const up = c.close >= c.open;
        const row = { time: toTime(c.time), open: c.open, high: c.high, low: c.low, close: c.close };
        if (c.source === "yahoo") {
          const col = up ? COLORS.yahooUp : COLORS.yahooDown;
          Object.assign(row, { color: col, wickColor: col });
        }
        return row;
      }),
    );
    const line = (price, color, title, style = LineStyle.Solid, width = 1) =>
      Number.isFinite(price) &&
      series.createPriceLine({
        price,
        color,
        title,
        lineStyle: style,
        lineWidth: width,
        axisLabelVisible: true,
      });
    if (rng) {
      line(rng.high, COLORS.range, "OR high", LineStyle.Dashed);
      line(rng.low, COLORS.range, "OR low", LineStyle.Dashed);
    }
    if (sig) {
      line(sig.entry, COLORS.entry, "Entry", LineStyle.Solid, 2);
      line(sig.stop, COLORS.stop, "Stop", LineStyle.Solid, 2);
      if (Number.isFinite(sig.initial_stop) && sig.initial_stop !== sig.stop)
        line(sig.initial_stop, COLORS.stop, "Initial stop", LineStyle.Dotted);
      line(sig.target1, COLORS.target, "T1", LineStyle.Dashed);
      line(sig.target2, COLORS.target, "T2", LineStyle.Dashed);
    }
    if (showLevels)
      for (const l of item.levels) line(l.price, COLORS.level, l.label, LineStyle.Dotted);

    const times = item.candles.map((c) => toTime(c.time));
    const markers = [];
    if (sig?.time) {
      const buy = sig.side === "BUY";
      markers.push({
        time: nearestTime(times, sig.time),
        position: buy ? "belowBar" : "aboveBar",
        color: buy ? COLORS.up : COLORS.down,
        shape: buy ? "arrowUp" : "arrowDown",
        text: `${sig.side}${sig.grade ? " " + sig.grade : ""}`,
      });
    }
    // A breakout seen too late saves no signal, only its note: mark where it happened.
    const missed = !sig && /^(BUY|SELL) breakout at (\d\d:\d\d)/.exec(item.note || "");
    if (missed) {
      const buy = missed[1] === "BUY";
      markers.push({
        time: nearestTime(times, `${item.candles[0].time.slice(0, 11)}${missed[2]}:00+05:30`),
        position: buy ? "belowBar" : "aboveBar",
        color: COLORS.range,
        shape: buy ? "arrowUp" : "arrowDown",
        text: `${missed[1]} (missed)`,
      });
    }
    for (const e of sig?.events || [])
      markers.push({
        time: nearestTime(times, e.time),
        position: "inBar",
        color: COLORS.entry,
        shape: "circle",
        text: (e.kind || "").toLowerCase().replace(/_/g, " "),
      });
    if (markers.length)
      createSeriesMarkers(
        series,
        markers.filter((m) => m.time !== null).sort((a, b) => a.time - b.time),
      );
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [item, showLevels]);

  if (!item.candles.length)
    return (
      <div className="ic-empty">
        No candles for this day: the recorder was off and Yahoo had nothing for the gaps.
      </div>
    );
  return <div className="ic-chart" ref={box} />;
}

function IndexPanel({ item, showLevels }) {
  const [label, tone] = STATUS[item.status] || [item.status, ""];
  const sig = item.signal;
  const yahoo = item.candles.filter((c) => c.source === "yahoo").length;
  return (
    <section className="panel ic-panel">
      <div className="panel-head">
        <h2>{item.name}</h2>
        <span className={`badge ${tone}`}>
          <i />
          {label}
        </span>
      </div>
      {item.note && <p className="ic-note">{item.note}</p>}
      <Chart item={item} showLevels={showLevels} />
      <div className="ic-facts">
        {item.range && (
          <span>
            Opening range <b>{fmt(item.range.low)} – {fmt(item.range.high)}</b> (
            {fmt(item.range.width_pct)}%)
          </span>
        )}
        {item.trend && (
          <span>
            Daily trend <b>{item.trend}</b>
          </span>
        )}
        {sig && (
          <>
            <span>
              {sig.side} at <b>{clock(sig.time)}</b> · entry <b>{fmt(sig.entry)}</b> · stop{" "}
              <b>{fmt(sig.stop)}</b> · T1 <b>{fmt(sig.target1)}</b> · T2 <b>{fmt(sig.target2)}</b>
            </span>
            {Number.isFinite(sig.score) && (
              <span>
                Grade <b>{sig.grade}</b> ({sig.score}/100)
                {Number.isFinite(sig.p_win) && <> · model p(win) {fmt(sig.p_win * 100, 0)}%</>}
              </span>
            )}
          </>
        )}
        {Number.isFinite(item.r) && (
          <span>
            Result <b className={item.r >= 0 ? "positive" : "op-negative"}>{fmt(item.r)}R</b>
            {Number.isFinite(item.pnl) && <> · ₹{fmt(item.pnl, 0)}</>}
          </span>
        )}
        <span className="ic-source">
          {item.candles.length} candles
          {yahoo > 0 && <> · {yahoo} faded = Yahoo backfill</>}
          {item.backfilled.length > 0 && <> · {item.backfilled.length} gaps</>}
        </span>
      </div>
      {sig?.blockers?.length > 0 && (
        <p className="ic-why ic-block">Blocked: {sig.blockers.join("; ")}</p>
      )}
      {sig?.why?.length > 0 && <p className="ic-why">{sig.why.join(" · ")}</p>}
    </section>
  );
}

export default function IndexCharts() {
  const [days, setDays] = useState(null);
  const [day, setDay] = useState("");
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [showLevels, setShowLevels] = useState(true);

  useEffect(() => {
    const ctl = new AbortController();
    getJSON("/api/index-charts", ctl.signal)
      .then((d) => {
        setDays(d.days);
        setDay((cur) => cur || d.days[0] || "");
      })
      .catch((e) => e.name !== "AbortError" && setError(e.message));
    return () => ctl.abort();
  }, []);

  useEffect(() => {
    if (!day) return undefined;
    const ctl = new AbortController();
    const load = () =>
      getJSON(`/api/index-charts/${encodeURIComponent(day)}`, ctl.signal)
        .then((d) => {
          setData(d);
          setError("");
        })
        .catch((e) => e.name !== "AbortError" && setError(e.message));
    setData(null);
    load();
    // Only today's chart moves; refresh it once a minute while this view is open.
    const today = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
    const timer = day === today ? setInterval(load, 60000) : null;
    return () => {
      ctl.abort();
      if (timer) clearInterval(timer);
    };
  }, [day]);

  return (
    <section className="journal-page index-charts">
      <div className="page-title">
        <div>
          <span className="eyebrow">NIFTY · BANK NIFTY · PAPER ONLY</span>
          <h1>
            Index charts<span>.</span>
          </h1>
          <p>
            The index desk's opening range, breakout and trade levels drawn over the day's
            five-minute candles. Read-only: viewing this page changes nothing the desk does.
          </p>
        </div>
      </div>
      <div className="ic-controls">
        <label>
          Day{" "}
          <select value={day} onChange={(e) => setDay(e.target.value)} disabled={!days?.length}>
            {(days || []).map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
        </label>
        <label>
          <input
            type="checkbox"
            checked={showLevels}
            onChange={(e) => setShowLevels(e.target.checked)}
          />{" "}
          Daily levels (PDH/PDL, CPR, R1/S1)
        </label>
        {data?.checked_at && <span className="micro">Desk checked {clock(data.checked_at)} IST</span>}
      </div>
      {error && (
        <p className="notice error" role="alert">
          {error}
        </p>
      )}
      {days && !days.length ? (
        <section className="panel empty">
          No index desk days saved yet. They appear after the index F&amp;O desk runs.
        </section>
      ) : !data ? (
        !error && <section className="panel empty">Reading index charts…</section>
      ) : (
        <>
          {data.indices.map((item) => (
            <IndexPanel key={item.name} item={item} showLevels={showLevels} />
          ))}
          <p className="ic-footnote">
            {data.source} Charts by TradingView Lightweight Charts™, Copyright © TradingView, Inc.{" "}
            <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer">
              tradingview.com
            </a>
          </p>
        </>
      )}
    </section>
  );
}
