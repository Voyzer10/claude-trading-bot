"use client";

import { useCallback, useEffect, useState } from "react";
import { errText, getJSON } from "@/lib/api";
import { timeIST } from "@/lib/format";

type Trade = {
  trade_id: string;
  date: string;
  root: string;
  side: number;
  z: number;
  entry_utc: string;
  exit_utc: string;
  entry_px: number;
  exit_px: number;
  gross_bps: number;
  cost_bps: number;
  net_bps: number;
  random_net_bps: number;
};

type Row = { root: string; ok: boolean; reason?: string | null; move_bps: number | null; scale_bps: number | null; z: number | null };
type Day = { type: "DAY"; date: string; k: number; rows: Row[]; blocked: string | null; signals: number; taken: string[] };

type Summary = {
  k: number;
  roots: string[];
  trades: number;
  days_evaluated: number;
  started?: string;
  net_bps_sum: number;
  net_bps_avg: number | null;
  gross_bps_sum: number;
  random_net_bps_sum: number;
  win_rate: number | null;
  by_day: Record<string, { net_bps: number; random_net_bps: number; trades: number }>;
  spend_usd: Record<string, number>;
  blocked: string | null;
};

type Heartbeat = { utc?: string; status?: string; detail?: string; age_sec?: number | null };
type Payload = { available: boolean; summary: Summary; trades: Trade[]; decisions: Day[]; errors: string[]; heartbeat?: Heartbeat };

function bps(v: number | null | undefined, d = 2): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(d)}`;
}
function cls(v: number | null | undefined): string {
  return v === null || v === undefined || v === 0 ? "" : v > 0 ? "pos" : "neg";
}

function HeartbeatLine({ hb }: { hb?: Heartbeat }) {
  if (!hb || !hb.utc) return <p className="neg">Service heartbeat: none yet (trader-ml-futures has not written one).</p>;
  const stale = (hb.age_sec ?? 9999) > 180;
  const nokey = hb.status === "NO_API_KEY";
  return (
    <p className={stale || nokey || hb.status === "ERROR" ? "neg" : "muted"}>
      Service heartbeat {timeIST(hb.utc, true)} ({hb.age_sec ?? "?"} s ago{stale ? ", STALE" : ""}) · status {hb.status ?? "—"}
      {hb.detail ? ` · ${hb.detail}` : ""}
    </p>
  );
}

export default function MlFuturesPanel({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<Payload | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setData(await getJSON<Payload>("/api/py/ml/futures?limit=300"));
      setErr(null);
    } catch (e) {
      setErr(errText(e));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  if (err) return <div className="notice bad" role="alert">Futures 8:30: {err}</div>;
  if (!data) return <p className="muted">Loading futures test…</p>;
  const s = data.summary;
  const intro = (
    <p>
      Frozen <code className="mono">macro_830</code> rule from the futures v2 research (dev FAIL, t 1.09; this is a
      forward test, not a strategy). ES, NQ, ZN front contracts (CME, Databento). If the 08:30→08:35 ET move is at least
      {` ${s?.k ?? 8}`}× its usual size, follow it from 08:35 to 09:30. Micro-contract tick + commission cost, at most 3
      trades a day. Evaluated after 09:33 ET from Databento&apos;s historical feed. Expect only a few trades a month.
    </p>
  );
  if (!data.available) {
    return (
      <section className="panel">
        <h2>US futures 8:30 (forward paper test)</h2>
        {intro}
        <HeartbeatLine hb={data.heartbeat} />
      </section>
    );
  }
  const edge = s.net_bps_sum - s.random_net_bps_sum;
  const days = [...data.decisions].reverse().slice(0, 40);
  const trades = [...data.trades].reverse();
  const spend = Object.values(s.spend_usd || {}).reduce((a, b) => a + b, 0);

  return (
    <div className="ml-wrap">
      <section className="panel" aria-labelledby="fut-h">
        <div className="panel-head">
          <div>
            <h2 id="fut-h">US futures 8:30 (forward paper test)</h2>
            {intro}
          </div>
          <span className="chip plain c-accent">SIMULATED · NO BROKER ORDERS</span>
        </div>
        <HeartbeatLine hb={data.heartbeat} />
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
            <span className="label">Days evaluated</span>
            <span className="value">{s.days_evaluated}</span>
            <span className="sub">since {s.started ?? "—"}</span>
          </div>
          <div className="stat">
            <span className="label">Data spend</span>
            <span className="value">${spend.toFixed(2)}</span>
            <span className="sub">capped at $5 a month</span>
          </div>
        </div>
        {data.errors.length > 0 && (
          <details style={{ marginTop: 10 }}>
            <summary className="neg">Recent errors ({data.errors.length})</summary>
            <pre className="mono small">{data.errors.join("\n")}</pre>
          </details>
        )}
      </section>

      <section className="panel" aria-labelledby="fut-days-h">
        <h2 id="fut-days-h">Each morning: the 08:30 move vs its usual size</h2>
        <div className="tablewrap scroll" style={{ maxHeight: 460 }}>
          <table className="rtable">
            <thead><tr><th>Date</th><th>Contract</th><th>Move bps</th><th>Usual bps</th><th>z</th><th>Result</th></tr></thead>
            <tbody>
              {days.length === 0 ? (
                <tr><td colSpan={6} className="muted">No sessions evaluated yet.</td></tr>
              ) : days.flatMap((d) => d.rows.map((r) => (
                <tr key={`${d.date}-${r.root}`}>
                  <td className="mono">{d.date}</td>
                  <td><b>{r.root}</b></td>
                  <td className={`mono ${cls(r.move_bps)}`}>{bps(r.move_bps, 1)}</td>
                  <td className="mono">{r.scale_bps?.toFixed(1) ?? "—"}</td>
                  <td className="mono">{r.z?.toFixed(1) ?? "—"}</td>
                  <td className="muted">{!r.ok ? r.reason : d.taken.includes(r.root) ? "TRADE" : r.z !== null && Math.abs(r.z) >= d.k ? (d.blocked ?? "signal") : "below k"}</td>
                </tr>
              )))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="fut-tr-h">
        <h2 id="fut-tr-h">Trades</h2>
        <div className="tablewrap">
          <table className="rtable">
            <thead><tr><th>Date</th><th>Contract</th><th>Side</th><th>z</th><th>Entry → Exit</th><th>Gross</th><th>Cost</th><th>Net bps</th><th>Coin-flip</th></tr></thead>
            <tbody>
              {trades.length === 0 ? (
                <tr><td colSpan={9} className="muted">No trades yet (the rule fires a few times a month).</td></tr>
              ) : trades.map((t) => (
                <tr key={t.trade_id}>
                  <td className="mono">{t.date}</td>
                  <td><b>{t.root}</b></td>
                  <td className={t.side > 0 ? "pos" : "neg"}>{t.side > 0 ? "LONG" : "SHORT"}</td>
                  <td className="mono">{t.z.toFixed(1)}</td>
                  <td className="mono">{t.entry_px.toFixed(t.root === "ZN" ? 4 : 2)} @ {timeIST(t.entry_utc)} → {t.exit_px.toFixed(t.root === "ZN" ? 4 : 2)} @ {timeIST(t.exit_utc)}</td>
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
    </div>
  );
}
