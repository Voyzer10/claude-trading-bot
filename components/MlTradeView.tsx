"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  LineSeries,
  LineStyle,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type SeriesMarker,
  type UTCTimestamp,
} from "lightweight-charts";
import { errText, getJSON } from "@/lib/api";
import { timeIST } from "@/lib/format";

export type Bot = "paper" | "event";

export type Mark = { price: number; bar_end_utc: string; gross_bps: number; net_bps: number } | null;

type WhyItem = { feature: string; label: string; value: number | null; z?: number; contribution: number };
type Why = {
  kind: "linear" | "trees";
  target: string;
  bias: number;
  total: number;
  items: WhyItem[];
  other?: number;
  probabilities?: { UP?: number; DOWN?: number; NEUTRAL?: number };
};

type Detail = {
  bot: Bot;
  trade_id: string;
  symbol: string;
  side: number;
  status: string;
  date: string | null;
  signal_utc?: string;
  entry_utc?: string;
  planned_exit_utc?: string;
  exit_utc?: string | null;
  entry_px?: number | null;
  exit_px?: number | null;
  exit_reason?: string | null;
  gross_bps?: number | null;
  net_bps?: number | null;
  cost_bps?: number | null;
  prediction: { label?: string; confidence?: number; p_up?: number; p_down?: number; p_neutral?: number; pred_bps?: number };
  candles: [number, number, number, number, number, number][];
  vwap: [number, number][];
  data_through_utc?: string | null;
  why: Why | null;
  why_note?: string | null;
  note?: string | null;
};

const DATA_DELAY_MS = 16 * 60 * 1000;

export function bps(v: number | null | undefined, digits = 1): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(digits)}`;
}
export function tone(v: number | null | undefined): string {
  return v === null || v === undefined || v === 0 ? "" : v > 0 ? "pos" : "neg";
}

/** Minutes until a market-time instant, measured on the bot's data clock (16 minutes behind real time). */
export function minutesLeft(iso: string | null | undefined, nowMs: number): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return null;
  return Math.round((t - (nowMs - DATA_DELAY_MS)) / 60000);
}

function leftText(m: number | null): string {
  if (m === null) return "";
  if (m <= 0) return "closing now";
  return m >= 60 ? `in ${Math.floor(m / 60)}h ${m % 60}m` : `in ${m} min`;
}

/** Exit column for an open position: the exit bar's time (IST) and how long until the bot books it. */
export function ExitCell({ iso, now }: { iso?: string | null; now: number }) {
  if (!iso) return <span className="muted">—</span>;
  return (
    <span className="exit-cell">
      <b className="mono">{timeIST(iso)}</b>
      <span className="muted small">{leftText(minutesLeft(iso, now))}</span>
    </span>
  );
}

export function MarkCell({ mark }: { mark: Mark | undefined }) {
  if (!mark) return <span className="muted">—</span>;
  return (
    <span className="exit-cell">
      <span className="mono">{mark.price.toFixed(2)}</span>
      <b className={`mono ${tone(mark.net_bps)}`}>{bps(mark.net_bps)} bps</b>
    </span>
  );
}

/** A clock that ticks every 30 s so countdowns move between data refreshes. */
export function useNow(ms = 30_000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(id);
  }, [ms]);
  return now;
}

const PCT_FEATURES = /^(ret_|gap$|abs_gap|dist_|vwap_dev|rel_ret|mkt_ret|range_so_far|or_width|hl_range|atr_14_pct|realized_vol|d_vol20|d_mom20|spread_est|close_vs|ema_)/;

function fmtVal(v: number | null | undefined, feature = ""): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "missing";
  if (PCT_FEATURES.test(feature)) return `${v > 0 ? "+" : ""}${(v * 100).toFixed(Math.abs(v) < 0.001 ? 3 : 2)}%`;
  const a = Math.abs(v);
  if (a >= 100) return v.toFixed(0);
  if (a >= 1) return v.toFixed(2);
  if (a === 0) return "0";
  return v.toPrecision(3);
}

function cssVar(name: string, fallback: string): string {
  if (typeof window === "undefined") return fallback;
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}

const istFmt = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false });

function Chart({ d }: { d: Detail }) {
  const box = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);

  useEffect(() => {
    const el = box.current;
    if (!el || d.candles.length === 0) return;
    const ink = cssVar("--ink", "#f1ebe1");
    const muted = cssVar("--muted", "#a89e90");
    const line = cssVar("--line", "#3a332c");
    const good = cssVar("--good", "#6fcf97");
    const bad = cssVar("--bad", "#f0807a");
    const accent = cssVar("--accent", "#f0b541");
    const chart = createChart(el, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: muted, fontSize: 11,
        attributionLogo: false },
      grid: { vertLines: { color: line }, horzLines: { color: line } },
      rightPriceScale: { borderColor: line },
      timeScale: { borderColor: line, timeVisible: true, secondsVisible: false,
        tickMarkFormatter: (t: number) => istFmt.format(new Date(t * 1000)) },
      localization: { timeFormatter: (t: number) => istFmt.format(new Date(t * 1000)) + " IST" },
      crosshair: { mode: 0 },
    });
    chartRef.current = chart;
    const candles = chart.addSeries(CandlestickSeries, {
      upColor: good, downColor: bad, borderUpColor: good, borderDownColor: bad, wickUpColor: good, wickDownColor: bad,
    });
    candles.setData(d.candles.map(([t, o, h, l, c]) => ({ time: t as UTCTimestamp, open: o, high: h, low: l, close: c })));
    if (d.vwap.length) {
      const vw = chart.addSeries(LineSeries, { color: accent, lineWidth: 1, lineStyle: LineStyle.Solid,
        priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
      vw.setData(d.vwap.map(([t, v]) => ({ time: t as UTCTimestamp, value: v })));
    }
    const long = d.side > 0;
    const sideCol = long ? good : bad;
    if (d.entry_px) {
      candles.createPriceLine({ price: d.entry_px, color: sideCol, lineWidth: 1, lineStyle: LineStyle.Dashed,
        axisLabelVisible: true, title: "entry" });
    }
    if (d.exit_px) {
      candles.createPriceLine({ price: d.exit_px, color: ink, lineWidth: 1, lineStyle: LineStyle.Dotted,
        axisLabelVisible: true, title: "exit" });
    }
    const bar = (iso?: string | null, endOfBar = false) => {
      if (!iso) return null;
      let t = Math.floor(Date.parse(iso) / 1000);
      if (endOfBar) t -= 300;                     // a bar's end time -> its start (the candle's time)
      t -= t % 300;
      const first = d.candles[0][0];
      const last = d.candles[d.candles.length - 1][0];
      return t >= first && t <= last ? (t as UTCTimestamp) : null;
    };
    const markers: SeriesMarker<UTCTimestamp>[] = [];
    // The linear bot signals on the bar that starts at signal_utc; event h60 decides on the bars closed by signal_utc.
    const sigT = bar(d.signal_utc, d.bot === "event");
    if (sigT) markers.push({ time: sigT, position: long ? "belowBar" : "aboveBar", shape: "circle", color: accent, size: 0.8 });
    const entT = bar(d.entry_utc);
    if (entT) markers.push({ time: entT, position: long ? "belowBar" : "aboveBar", shape: long ? "arrowUp" : "arrowDown",
      color: sideCol, text: long ? "BUY" : "SELL" });
    const exT = bar(d.exit_utc ?? null, true);
    if (exT) markers.push({ time: exT, position: long ? "aboveBar" : "belowBar", shape: "square", color: ink, text: "exit" });
    markers.sort((a, z) => (a.time as number) - (z.time as number));
    createSeriesMarkers(candles, markers);
    chart.timeScale().fitContent();
    return () => {
      chart.remove();
      chartRef.current = null;
    };
  }, [d]);

  if (d.candles.length === 0) {
    return <p className="muted">{d.note ?? "No price bars for this day yet."}</p>;
  }
  return <div ref={box} className="chart-box trade-chart-box" role="img" aria-label={`${d.symbol} 5-minute chart with the trade's signal, entry and exit`} />;
}

function WhyPanel({ d }: { d: Detail }) {
  const w = d.why;
  if (!w) return <p className="muted small">{d.why_note ?? "Reasons not available for this trade."}</p>;
  const long = d.side > 0;
  const unit = w.kind === "trees" ? " bps" : "";
  const items = w.items.filter((i) => Math.abs(i.contribution) > 0);
  const top = items.slice(0, 8);
  const rest = items.slice(8);
  const maxAbs = Math.max(...top.map((i) => Math.abs(i.contribution)), 1e-9);
  const forSide = items.filter((i) => (long ? i.contribution > 0 : i.contribution < 0)).slice(0, 3);
  const against = items.filter((i) => (long ? i.contribution < 0 : i.contribution > 0)).slice(0, 2);

  const row = (i: WhyItem) => {
    const up = i.contribution > 0;
    const pct = (Math.abs(i.contribution) / maxAbs) * 50;
    return (
      <li key={i.feature} className="why-row">
        <span className="why-label">
          {i.label}
          <span className="muted small mono"> {fmtVal(i.value, i.feature)}</span>
        </span>
        <span className="why-bar" aria-hidden="true">
          <span className={up ? "why-fill up" : "why-fill down"} style={up ? { left: "50%", width: `${pct}%` } : { right: "50%", width: `${pct}%` }} />
        </span>
        <span className={`why-num mono ${up ? "pos" : "neg"}`}>{bps(i.contribution, w.kind === "trees" ? 1 : 2)}{unit}</span>
      </li>
    );
  };

  return (
    <div className="why">
      <div className="why-head">
        {w.kind === "linear" && w.probabilities ? (
          <p>
            Model said <b className={long ? "pos" : "neg"}>{long ? "UP" : "DOWN"}</b>: UP {((w.probabilities.UP ?? 0) * 100).toFixed(0)}% ·
            DOWN {((w.probabilities.DOWN ?? 0) * 100).toFixed(0)}% · NEUTRAL {((w.probabilities.NEUTRAL ?? 0) * 100).toFixed(0)}%
          </p>
        ) : (
          <p>
            Model predicted <b className={tone(w.total)}>{bps(w.total)} bps</b> over the next 60 min, so it went{" "}
            <b className={long ? "pos" : "neg"}>{long ? "LONG" : "SHORT"}</b> (cost {bps(d.cost_bps, 1)} bps round trip).
          </p>
        )}
        <p className="muted small">
          {forSide.length > 0 && <>Main reasons: {forSide.map((i) => i.label).join(", ")}. </>}
          {against.length > 0 && <>Against it: {against.map((i) => i.label).join(", ")}.</>}
        </p>
      </div>
      <div className="why-legend muted small">
        <span><i className="why-dot down" /> towards DOWN / short</span>
        <span><i className="why-dot up" /> towards UP / long</span>
      </div>
      <ul className="why-list">{top.map(row)}</ul>
      {rest.length > 0 && (
        <details className="why-more">
          <summary className="muted small">{rest.length} smaller factors</summary>
          <ul className="why-list">{rest.map(row)}</ul>
        </details>
      )}
      <p className="muted small">
        {w.kind === "linear"
          ? `Each bar is the feature's push on UP vs DOWN (weight × standardised value); with the model's base level (${bps(w.bias, 2)}) they add up exactly to ${bps(w.total, 2)}.`
          : `Each bar is the feature's share of the predicted move, from the model's decision trees; with the base level (${bps(w.bias)} bps)${w.other ? ` and ${bps(w.other)} bps from smaller factors` : ""} they add up exactly to ${bps(w.total)} bps.`}
        {" "}The model has no target or stop: it always exits on time (60 min, or at the close).
      </p>
    </div>
  );
}

/** Trade view: the day's 5-minute chart with the trade marked, and why the model took it. */
export function TradeDialog({ bot, tradeId, onClose }: { bot: Bot; tradeId: string; onClose: () => void }) {
  const ref = useRef<HTMLDialogElement | null>(null);
  const [d, setD] = useState<Detail | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setD(await getJSON<Detail>(`/api/py/ml/trade?bot=${bot}&trade_id=${encodeURIComponent(tradeId)}`));
      setErr(null);
    } catch (e) {
      setErr(errText(e));
    }
  }, [bot, tradeId]);

  useEffect(() => {
    const dlg = ref.current;
    if (dlg && !dlg.open) dlg.showModal();
    load();
  }, [load]);

  const live = d !== null && d.status !== "CLOSED" && d.status !== "CANCELLED";
  useEffect(() => {
    if (!live) return;
    const id = setInterval(load, 60_000);
    return () => clearInterval(id);
  }, [live, load]);

  const long = (d?.side ?? 0) > 0;
  return (
    <dialog ref={ref} className="chart-dialog trade-dialog" onClose={onClose} onClick={(e) => { if (e.target === ref.current) ref.current?.close(); }}
      aria-labelledby="trade-dlg-h">
      <div className="chart-head">
        <div className="trade-title">
          <h2 id="trade-dlg-h">
            {d?.symbol ?? "Trade"}{" "}
            {d && <span className={`chip plain ${long ? "c-good" : "c-bad"}`}>{long ? "LONG" : "SHORT"}</span>}{" "}
            {d && <span className="chip plain">{d.status === "PENDING_ENTRY" ? "waiting for entry" : d.status.toLowerCase()}</span>}
          </h2>
          {d && (
            <p className="muted small">
              {bot === "paper" ? "Linear paper bot" : "Event h60"} · {d.date} · signal {timeIST(d.signal_utc)} · entry{" "}
              {d.entry_px ? `${d.entry_px.toFixed(2)} @ ` : ""}{timeIST(d.entry_utc)} ·{" "}
              {d.exit_utc ? `exit ${d.exit_px?.toFixed(2) ?? ""} @ ${timeIST(d.exit_utc)} (${d.exit_reason ?? ""})` : `planned exit ${timeIST(d.planned_exit_utc)}`}
              {d.net_bps !== null && d.net_bps !== undefined && <> · net <b className={tone(d.net_bps)}>{bps(d.net_bps, 2)} bps</b></>}
              {live && <> · <span className="chart-live-dot" />updates every minute</>}
            </p>
          )}
        </div>
        <button className="iconbtn" onClick={() => ref.current?.close()} aria-label="Close">✕</button>
      </div>
      {err && <div className="notice bad" role="alert">Could not load the trade: {err}</div>}
      {!d && !err && <p className="muted">Loading chart…</p>}
      {d && (
        <div className="trade-body">
          <Chart d={d} />
          <p className="muted small trade-legend">
            Times in IST. <span style={{ color: "var(--accent)" }}>●</span> signal · arrow = entry (next bar open) · ■ exit ·
            dashed line = entry price · yellow line = VWAP. Prices are the bot&apos;s feed (SIP, 16 min late)
            {d.data_through_utc ? `, up to ${timeIST(d.data_through_utc)}` : ""}.
          </p>
          <section aria-label="Why the model took this trade">
            <h3 className="subhead">Why the bot took this trade</h3>
            <WhyPanel d={d} />
          </section>
        </div>
      )}
    </dialog>
  );
}

/** Small "Chart" button that opens the trade view. */
export function ChartButton({ onClick, label }: { onClick: () => void; label?: string }) {
  return (
    <button className="btn small-btn chart-btn" onClick={onClick} aria-label={label ?? "Open chart and reasons"}>
      <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
        <path d="M4 19V5M4 19h16M8 15l3-4 3 2 5-6" />
      </svg>
      Chart
    </button>
  );
}
