"use client";

import { useCallback, useEffect, useState } from "react";
import { errText, getJSON } from "@/lib/api";
import { timeIST } from "@/lib/format";
import ZerodhaConnect from "@/components/ZerodhaConnect";
import OrderBookHeatmap from "@/components/OrderBookHeatmap";

type Trade = {
  trade_id: string;
  date: string;
  sym: string;
  side: number;
  or_high: number;
  or_low: number;
  signal_utc: string;
  entry_utc: string;
  exit_utc: string;
  entry_px: number;
  exit_px: number;
  gross_bps: number;
  cost_bps: number;
  net_bps: number;
  random_net_bps: number;
};

type Row = { sym: string; bars: number; ok: boolean; reason?: string | null; or_high?: number | null; or_low?: number | null; side?: number; signal_time?: string };
type Day = { type: "DAY"; date: string; k: number; session: boolean; rows: Row[]; blocked: string | null; taken: string[] };

type Summary = {
  k: number;
  symbols: string[];
  trades: number;
  days_evaluated: number;
  started?: string;
  net_bps_sum: number;
  net_bps_avg: number | null;
  gross_bps_sum: number;
  random_net_bps_sum: number;
  win_rate: number | null;
  cost_bps_typical: number;
  blocked: string | null;
};

type Heartbeat = { utc?: string; status?: string; detail?: string; age_sec?: number | null };
type TickRec = { heartbeat?: Heartbeat; summary?: { days_recorded?: number; ticks_today?: number; disk_mb?: number } };
type Recorder = { heartbeat?: Heartbeat; summary?: { days_recorded?: number; snapshots_today?: number; disk_mb?: number; last_day?: string | null }; ticks?: TickRec };
type Payload = { available: boolean; summary: Summary; trades: Trade[]; decisions: Day[]; errors: string[]; heartbeat?: Heartbeat; recorder?: Recorder };

function RecorderLine({ r }: { r?: Recorder }) {
  const hb = r?.heartbeat;
  if (!hb || !hb.utc) return <p className="muted">F&amp;O data recorder: no heartbeat yet (trader-india-recorder).</p>;
  const s = r?.summary ?? {};
  const bad = (hb.age_sec ?? 9999) > 180 || ["NO_SESSION", "NO_KITE", "ERROR"].includes(hb.status ?? "");
  return (
    <p className={bad ? "neg" : "muted"}>
      F&amp;O data recorder: {hb.status ?? "—"} · {s.snapshots_today ?? 0} option-chain snapshots today ·{" "}
      {s.days_recorded ?? 0} days recorded ({s.disk_mb ?? 0} MB){hb.detail ? ` · ${hb.detail}` : ""}
    </p>
  );
}

function TickLine({ r }: { r?: TickRec }) {
  const hb = r?.heartbeat;
  if (!hb || !hb.utc) return <p className="muted">Futures tick recorder: no heartbeat yet (trader-india-ticks).</p>;
  const s = r?.summary ?? {};
  const bad = (hb.age_sec ?? 9999) > 120 || ["NO_SESSION", "ERROR"].includes(hb.status ?? "");
  return (
    <p className={bad ? "neg" : "muted"}>
      Futures tick recorder (order flow): {hb.status ?? "—"} · {(s.ticks_today ?? 0).toLocaleString()} ticks today ·{" "}
      {s.days_recorded ?? 0} days ({s.disk_mb ?? 0} MB){hb.detail ? ` · ${hb.detail}` : ""}
    </p>
  );
}

function bps(v: number | null | undefined, d = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(d)}`;
}
function cls(v: number | null | undefined): string {
  return v === null || v === undefined || v === 0 ? "" : v > 0 ? "pos" : "neg";
}
const px = (v: number | null | undefined) => (v === null || v === undefined ? "—" : v.toFixed(2));

function HeartbeatLine({ hb }: { hb?: Heartbeat }) {
  if (!hb || !hb.utc) return <p className="neg">Service heartbeat: none yet (trader-ml-india has not written one).</p>;
  const stale = (hb.age_sec ?? 9999) > 180;
  const bad = stale || ["NO_SESSION", "NO_KITE", "ERROR"].includes(hb.status ?? "");
  return (
    <p className={bad ? "neg" : "muted"}>
      Service heartbeat {timeIST(hb.utc, true)} ({hb.age_sec ?? "?"} s ago{stale ? ", STALE" : ""}) · status {hb.status ?? "—"}
      {hb.detail ? ` · ${hb.detail}` : ""}
    </p>
  );
}

export default function MlIndiaPanel({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<Payload | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setData(await getJSON<Payload>("/api/py/ml/india?limit=300"));
      setErr(null);
    } catch (e) {
      setErr(errText(e));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  if (err) return <div className="notice bad" role="alert">India ORB: {err}</div>;
  if (!data) return <p className="muted">Loading India test…</p>;
  const s = data.summary;
  const intro = (
    <p>
      Frozen <code className="mono">orb</code> rule from the India index v1 research (dev FAIL, t −0.84: gross +4.8 bp a
      trade did not cover the ~7 bp cost; this is a forward test, not a strategy). Nifty 50 and Bank Nifty 5-minute
      index bars from Kite. Opening range 09:15–09:30; the first 5-minute close from 09:30 to 11:55 beyond the range by
      {` ${s?.k ?? 0.25}`}× its width is followed from the next bar to 15:20. Cost: today&apos;s NSE futures charges (STT
      0.05%, ~{(s?.cost_bps_typical ?? 7).toFixed(1)} bp a round trip). Evaluated after 15:30 IST; needs the day&apos;s
      Zerodha login on the dashboard (it catches up 5 days).
    </p>
  );
  if (!data.available) {
    return (
      <div className="ml-wrap">
      <ZerodhaConnect onChange={load} />
      <section className="panel">
        <h2>India ORB (forward paper test)</h2>
        {intro}
        <HeartbeatLine hb={data.heartbeat} />
        <RecorderLine r={data.recorder} />
        <TickLine r={data.recorder?.ticks} />
      </section>
      <OrderBookHeatmap refreshKey={refreshKey} />
      </div>
    );
  }
  const edge = s.net_bps_sum - s.random_net_bps_sum;
  const days = [...data.decisions].reverse().slice(0, 40);
  const trades = [...data.trades].reverse();

  return (
    <div className="ml-wrap">
      <ZerodhaConnect onChange={load} />
      <section className="panel" aria-labelledby="ind-h">
        <div className="panel-head">
          <div>
            <h2 id="ind-h">India ORB (forward paper test)</h2>
            {intro}
          </div>
          <span className="chip plain c-accent">SIMULATED · NO BROKER ORDERS</span>
        </div>
        <HeartbeatLine hb={data.heartbeat} />
        <RecorderLine r={data.recorder} />
        <TickLine r={data.recorder?.ticks} />
        {s.blocked && <div className="notice bad" role="status">No new trades: {s.blocked}</div>}
        <div className="ml-kpi-grid">
          <div className={`stat stripe ${s.net_bps_sum > 0 ? "s-good" : s.trades ? "s-bad" : ""}`}>
            <span className="label">Net (after costs)</span>
            <span className={`value ${cls(s.net_bps_sum)}`}>{bps(s.net_bps_sum)} bps</span>
            <span className="sub">{s.trades} trades · avg {bps(s.net_bps_avg)} bps</span>
          </div>
          <div className="stat">
            <span className="label">Coin-flip baseline</span>
            <span className={`value ${cls(s.random_net_bps_sum)}`}>{bps(s.random_net_bps_sum)} bps</span>
            <span className="sub">Edge vs random: <b className={cls(edge)}>{bps(edge)} bps</b></span>
          </div>
          <div className="stat">
            <span className="label">Win rate</span>
            <span className="value">{s.win_rate === null ? "—" : `${Math.round(s.win_rate * 100)}%`}</span>
            <span className="sub">gross sum {bps(s.gross_bps_sum)} bps</span>
          </div>
          <div className="stat">
            <span className="label">Days evaluated</span>
            <span className="value">{s.days_evaluated}</span>
            <span className="sub">since {s.started ?? "—"}</span>
          </div>
        </div>
        {data.errors.length > 0 && (
          <details style={{ marginTop: 10 }}>
            <summary className="neg">Recent errors ({data.errors.length})</summary>
            <pre className="mono small">{data.errors.join("\n")}</pre>
          </details>
        )}
      </section>

      <section className="panel" aria-labelledby="ind-days-h">
        <h2 id="ind-days-h">Each day: opening range and breakout</h2>
        <div className="tablewrap scroll" style={{ maxHeight: 460 }}>
          <table className="rtable">
            <thead><tr><th>Date</th><th>Index</th><th>Range (09:15–09:30)</th><th>Breakout</th><th>Result</th></tr></thead>
            <tbody>
              {days.length === 0 ? (
                <tr><td colSpan={5} className="muted">No sessions evaluated yet.</td></tr>
              ) : days.flatMap((d) => d.rows.map((r) => (
                <tr key={`${d.date}-${r.sym}`}>
                  <td className="mono">{d.date}</td>
                  <td><b>{r.sym}</b></td>
                  <td className="mono">{r.or_low ? `${px(r.or_low)} – ${px(r.or_high)}` : "—"}</td>
                  <td className={r.side ? (r.side > 0 ? "pos" : "neg") : "muted"}>
                    {r.side ? `${r.side > 0 ? "UP" : "DOWN"} @ ${timeIST(r.signal_time ?? "")}` : "—"}
                  </td>
                  <td className="muted">{!r.ok ? r.reason : d.taken.includes(r.sym) ? "TRADE" : r.side ? (d.blocked ?? "signal") : r.reason ?? "no breakout"}</td>
                </tr>
              )))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="ind-tr-h">
        <h2 id="ind-tr-h">Trades</h2>
        <div className="tablewrap">
          <table className="rtable">
            <thead><tr><th>Date</th><th>Index</th><th>Side</th><th>Entry → Exit</th><th>Gross</th><th>Cost</th><th>Net bps</th><th>Coin-flip</th></tr></thead>
            <tbody>
              {trades.length === 0 ? (
                <tr><td colSpan={8} className="muted">No trades yet.</td></tr>
              ) : trades.map((t) => (
                <tr key={t.trade_id}>
                  <td className="mono">{t.date}</td>
                  <td><b>{t.sym}</b></td>
                  <td className={t.side > 0 ? "pos" : "neg"}>{t.side > 0 ? "LONG" : "SHORT"}</td>
                  <td className="mono">{px(t.entry_px)} @ {timeIST(t.entry_utc)} → {px(t.exit_px)} @ {timeIST(t.exit_utc)}</td>
                  <td className={`mono ${cls(t.gross_bps)}`}>{bps(t.gross_bps)}</td>
                  <td className="mono">{t.cost_bps.toFixed(2)}</td>
                  <td className={`mono ${cls(t.net_bps)}`}><b>{bps(t.net_bps)}</b></td>
                  <td className={`mono ${cls(t.random_net_bps)}`}>{bps(t.random_net_bps)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      <OrderBookHeatmap refreshKey={refreshKey} />
    </div>
  );
}
