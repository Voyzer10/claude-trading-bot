"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ColorType, LineSeries, createChart, type Time } from "lightweight-charts";
import { errText, getJSON } from "@/lib/api";

type Bot = {
  key: "paper" | "event" | "futures" | "india";
  name: string;
  trades: number;
  net_bps_sum: number;
  net_bps_avg: number | null;
  gross_bps_avg: number | null;
  baseline_bps_sum: number;
  edge_vs_coin_flip_bps: number;
  win_rate: number | null;
  days_with_trades: number;
  first_date: string | null;
  last_date: string | null;
  heartbeat: { status?: string; age_sec?: number | null };
};
type Cell = { net_bps: number; baseline_bps: number; trades: number };
type DayRow = { date: string } & Partial<Record<Bot["key"], Cell>>;
type Payload = { bots: Bot[]; days: DayRow[]; cumulative: Record<string, [string, number][]>; note: string };

const COLORS: Record<Bot["key"], string> = { paper: "--accent", event: "--good", futures: "--info", india: "--bad" };
const FALLBACK: Record<Bot["key"], string> = { paper: "#f0b541", event: "#6fcf97", futures: "#7aa7ff", india: "#e57373" };

function bps(v: number | null | undefined, d = 1): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(d)}`;
}
function cls(v: number | null | undefined): string {
  return v === null || v === undefined || v === 0 ? "" : v > 0 ? "pos" : "neg";
}
function color(k: Bot["key"]): string {
  if (typeof window === "undefined") return FALLBACK[k];
  return getComputedStyle(document.documentElement).getPropertyValue(COLORS[k]).trim() || FALLBACK[k];
}

function CumChart({ data, bots }: { data: Payload["cumulative"]; bots: Bot[] }) {
  const box = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const css = (n: string, f: string) => getComputedStyle(document.documentElement).getPropertyValue(n).trim() || f;
    const chart = createChart(el, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, textColor: css("--muted", "#a89e90"), fontSize: 11,
        attributionLogo: false },
      grid: { vertLines: { color: css("--line", "#3a332c") }, horzLines: { color: css("--line", "#3a332c") } },
      rightPriceScale: { borderColor: css("--line", "#3a332c") },
      timeScale: { borderColor: css("--line", "#3a332c") },
    });
    for (const b of bots) {
      const pts = data[b.key] ?? [];
      if (!pts.length) continue;
      const s = chart.addSeries(LineSeries, { color: color(b.key), lineWidth: 2, title: b.name, priceLineVisible: false });
      s.setData(pts.map(([d, v]) => ({ time: d as Time, value: v })));
    }
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [data, bots]);
  return <div ref={box} className="chart-box compare-chart" role="img" aria-label="Cumulative net bps of the three bots by date" />;
}

export default function MlComparePanel({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<Payload | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setData(await getJSON<Payload>("/api/py/ml/compare?days=60"));
      setErr(null);
    } catch (e) {
      setErr(errText(e));
    }
  }, []);
  useEffect(() => {
    load();
  }, [load, refreshKey]);

  if (err) return <div className="notice bad" role="alert">Compare: {err}</div>;
  if (!data) return <p className="muted">Loading comparison…</p>;
  const bots = data.bots;
  const anyTrades = bots.some((b) => b.trades > 0);

  return (
    <div className="ml-wrap">
      <section className="panel" aria-labelledby="cmp-h">
        <div className="panel-head">
          <div>
            <h2 id="cmp-h">Compare the paper bots</h2>
            <p>
              Linear paper bot (20 stocks, 5m signals), Event h60 (gap / volume days, 60-minute holds), Futures 8:30
              (ES / NQ / ZN after US data releases) and India ORB (Nifty / Bank Nifty opening-range breakout, IST dates). Each bot sizes trades differently, so the fair comparison is each
              bot <b>against its own coin-flip baseline</b> (same trades, random side) and its <b>net per trade</b>. A
              few days prove nothing: judge after weeks, not days.
            </p>
          </div>
          <span className="chip plain c-accent">SIMULATED · NO BROKER ORDERS</span>
        </div>
        <div className="tablewrap">
          <table className="rtable">
            <thead>
              <tr><th>Bot</th><th>Trades</th><th>Net sum bps</th><th>Coin-flip bps</th><th>Edge vs coin flip</th><th>Net / trade</th><th>Gross / trade</th><th>Win rate</th><th>Active days</th><th>Service</th></tr>
            </thead>
            <tbody>
              {bots.map((b) => (
                <tr key={b.key}>
                  <td><span className="cmp-dot" style={{ background: `var(${COLORS[b.key]}, ${FALLBACK[b.key]})` }} /> <b>{b.name}</b></td>
                  <td className="mono">{b.trades}</td>
                  <td className={`mono ${cls(b.net_bps_sum)}`}>{bps(b.net_bps_sum)}</td>
                  <td className={`mono ${cls(b.baseline_bps_sum)}`}>{bps(b.baseline_bps_sum)}</td>
                  <td className={`mono ${cls(b.edge_vs_coin_flip_bps)}`}><b>{bps(b.edge_vs_coin_flip_bps)}</b></td>
                  <td className={`mono ${cls(b.net_bps_avg)}`}>{bps(b.net_bps_avg, 2)}</td>
                  <td className={`mono ${cls(b.gross_bps_avg)}`}>{bps(b.gross_bps_avg, 2)}</td>
                  <td className="mono">{b.win_rate === null ? "—" : `${(b.win_rate * 100).toFixed(0)}%`}</td>
                  <td className="mono">{b.days_with_trades}{b.first_date ? ` (${b.first_date}…)` : ""}</td>
                  <td className={b.heartbeat.age_sec !== undefined && b.heartbeat.age_sec !== null && b.heartbeat.age_sec > 180 ? "neg" : "muted"}>
                    {b.heartbeat.status ?? (b.key === "paper" ? "see Overview" : "—")}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="cmp-chart-h">
        <h2 id="cmp-chart-h">Cumulative net bps by US trading date</h2>
        {anyTrades ? <CumChart data={data.cumulative} bots={bots} /> : <p className="muted">No closed trades yet.</p>}
        <div className="cmp-legend muted small">
          {bots.map((b) => (
            <span key={b.key}><span className="cmp-dot" style={{ background: `var(${COLORS[b.key]}, ${FALLBACK[b.key]})` }} /> {b.name}</span>
          ))}
        </div>
      </section>

      <section className="panel" aria-labelledby="cmp-days-h">
        <h2 id="cmp-days-h">Day by day</h2>
        <p className="muted small">Net bps of the day&apos;s closed trades (trades in brackets) and the coin-flip baseline. Blank = no trade that day.</p>
        <div className="tablewrap scroll" style={{ maxHeight: 520 }}>
          <table className="rtable">
            <thead><tr><th>Date</th>{bots.map((b) => <th key={b.key}>{b.name}</th>)}</tr></thead>
            <tbody>
              {data.days.length === 0 ? (
                <tr><td colSpan={bots.length + 1} className="muted">No trades yet.</td></tr>
              ) : data.days.map((d) => (
                <tr key={d.date}>
                  <td className="mono">{d.date}</td>
                  {bots.map((b) => {
                    const c = d[b.key];
                    return (
                      <td key={b.key} className="mono">
                        {c ? (
                          <>
                            <b className={cls(c.net_bps)}>{bps(c.net_bps)}</b> <span className="muted">({c.trades})</span>
                            <span className="muted small"> · coin {bps(c.baseline_bps)}</span>
                          </>
                        ) : <span className="muted">—</span>}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
