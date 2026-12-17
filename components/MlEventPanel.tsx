"use client";

import { useCallback, useEffect, useState } from "react";
import { errText, getJSON } from "@/lib/api";
import { money, timeIST } from "@/lib/format";
import { ChartButton, ExitCell, MarkCell, TradeDialog, useNow, type Mark } from "@/components/MlTradeView";

type Trade = {
  trade_id: string;
  date: string;
  tod_min: number;
  symbol: string;
  side: number;
  pred: number;
  cost_side: number;
  entry_px: number;
  exit_px: number;
  gross_bps: number;
  net_bps: number;
  random_net_bps: number;
  pnl_usd: number;
  exit_reason: string;
  closed_data_utc: string;
};

type Position = {
  trade_id: string;
  date: string;
  tod_min: number;
  symbol: string;
  side: number;
  pred: number;
  cost_side: number;
  entry_px?: number;
  status: "OPEN" | "PENDING_ENTRY";
  entry_utc?: string;
  planned_exit_utc?: string;
  mark?: Mark;
};

type Round = {
  date: string;
  tod_min: number;
  decision: "ROUND" | "MISSED" | "BLOCKED" | "SKIP";
  reason?: string;
  events?: number;
  scored?: number;
  taken?: [string, number, number][];
  symbol?: string;
};

type Summary = {
  model_id?: string;
  model_sha?: string;
  margin?: number;
  k_per_side?: number;
  universe_size?: number;
  trades: number;
  net_bps_sum: number;
  net_bps_avg: number | null;
  random_net_bps_sum: number;
  gross_bps_sum: number;
  win_rate: number | null;
  long_trades: number;
  short_trades: number;
  by_day: Record<string, { net_bps: number; random_net_bps: number; trades: number }>;
  blocked: string | null;
  updated_utc?: string;
  state?: { date?: string; events?: Record<string, number> | null; open?: unknown[]; pending?: unknown[]; missed_rounds?: number[] };
};

type Heartbeat = { utc?: string; status?: string; data_clock_utc?: string; age_sec?: number | null };
type Payload = { available: boolean; summary: Summary; trades: Trade[]; decisions: Round[]; errors: string[]; heartbeat?: Heartbeat; positions?: Position[] };

function HeartbeatLine({ hb }: { hb?: Heartbeat }) {
  if (!hb || !hb.utc) return <p className="neg">Service heartbeat: none yet (trader-ml-event has not written one).</p>;
  const stale = (hb.age_sec ?? 9999) > 180;
  return (
    <p className={stale ? "neg" : "muted"}>
      Service heartbeat {timeIST(hb.utc, true)} ({hb.age_sec ?? "?"} s ago{stale ? ", STALE" : ""}) · status {hb.status ?? "—"}
    </p>
  );
}

function bps(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(2)}`;
}
function cls(v: number | null | undefined): string {
  return v === null || v === undefined || v === 0 ? "" : v > 0 ? "pos" : "neg";
}
function pct(v: number | null | undefined): string {
  return v === null || v === undefined ? "—" : `${(v * 100).toFixed(1)}%`;
}
function etTime(tod: number): string {
  const m = 9 * 60 + 30 + tod;
  return `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")} ET`;
}

export default function MlEventPanel({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<Payload | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [view, setView] = useState<string | null>(null);
  const now = useNow();

  const load = useCallback(async () => {
    try {
      setData(await getJSON<Payload>("/api/py/ml/event?limit=300"));
      setErr(null);
    } catch (e) {
      setErr(errText(e));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  if (err) return <div className="notice bad" role="alert">Event h60: {err}</div>;
  if (!data) return <p className="muted">Loading event-days strategy…</p>;
  if (!data.available) {
    return (
      <section className="panel">
        <h2>Event days h60</h2>
        <p className="muted">No trades yet: the first summary is written at the first 10:00 ET round.</p>
        <HeartbeatLine hb={data.heartbeat} />
      </section>
    );
  }
  const s = data.summary;
  const edge = s.net_bps_sum - s.random_net_bps_sum;
  const days = Object.entries(s.by_day).sort((a, z) => (a[0] < z[0] ? 1 : -1));
  const trades = [...data.trades].reverse();
  const rounds = [...data.decisions].filter((d) => d.decision !== "SKIP").reverse().slice(0, 60);
  const ev = s.state?.events ? Object.keys(s.state.events).length : null;
  const positions = data.positions ?? [];

  return (
    <div className="ml-wrap">
      <section className="panel" aria-labelledby="ev-h">
        <div className="panel-head">
          <div>
            <h2 id="ev-h">Event days h60 (forward paper test)</h2>
            <p>
              Frozen intraday v1.2 model. Trades only stocks with a 2%+ gap or 3x early volume, at 10:00–15:00 ET on
              closed bars, entry next bar open, 60-minute hold, per-stock cost charged. Margin {s.margin ?? "—"} ×
              cost, up to {s.k_per_side ?? "—"} per side, universe {s.universe_size ?? "—"}. Model{" "}
              <code className="mono">{(s.model_sha ?? "").slice(0, 12)}</code>
            </p>
          </div>
          <span className="chip plain c-accent">SIMULATED · NO BROKER ORDERS</span>
        </div>
        <HeartbeatLine hb={data.heartbeat} />
        {s.blocked && <div className="notice bad" role="status">No new entries: {s.blocked}</div>}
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
            <span className="value">{pct(s.win_rate)}</span>
            <span className="sub">{s.long_trades} long · {s.short_trades} short</span>
          </div>
          <div className="stat">
            <span className="label">Gross</span>
            <span className={`value ${cls(s.gross_bps_sum)}`}>{bps(s.gross_bps_sum)} bps</span>
            <span className="sub">costs {(s.gross_bps_sum - s.net_bps_sum).toFixed(1)} bps</span>
          </div>
          <div className="stat">
            <span className="label">Today {s.state?.date ?? ""}</span>
            <span className="value">{ev === null ? "—" : `${ev} events`}</span>
            <span className="sub">open {s.state?.open?.length ?? 0} · pending {s.state?.pending?.length ?? 0}
              {s.state?.missed_rounds?.length ? ` · missed ${s.state.missed_rounds.length}` : ""}</span>
          </div>
        </div>
        {data.errors.length > 0 && (
          <details style={{ marginTop: 10 }}>
            <summary className="neg">Recent errors ({data.errors.length})</summary>
            <pre className="mono small">{data.errors.join("\n")}</pre>
          </details>
        )}
      </section>

      <section className="panel" aria-labelledby="ev-open-h">
        <div className="panel-head">
          <div>
            <h2 id="ev-open-h">Open positions</h2>
            <p>No target or stop: each trade is held 60 minutes and exits at the close of its last bar (or at 16:00 ET).
              &quot;Exit at&quot; is that bar&apos;s close; the countdown runs on the bot&apos;s clock (prices 16 min late).
              &quot;Now&quot; is the latest delayed price and the P&amp;L after this stock&apos;s cost.</p>
          </div>
        </div>
        <div className="tablewrap">
          <table className="rtable">
            <thead><tr><th>Symbol</th><th>Side</th><th>Pred bps</th><th>Entry</th><th>Now / P&amp;L</th><th>Exit at</th><th>Chart</th></tr></thead>
            <tbody>
              {positions.length === 0 ? (
                <tr><td colSpan={7} className="muted">No open positions.</td></tr>
              ) : positions.map((p) => (
                <tr key={p.trade_id}>
                  <td data-label="Symbol"><b>{p.symbol}</b>{p.status === "PENDING_ENTRY" && <span className="muted small"> · waiting for entry bar</span>}</td>
                  <td data-label="Side" className={p.side > 0 ? "pos" : "neg"}>{p.side > 0 ? "LONG" : "SHORT"}</td>
                  <td data-label="Pred bps" className="mono">{(p.pred * 1e4).toFixed(1)}</td>
                  <td data-label="Entry" className="mono">{p.entry_px ? `${p.entry_px.toFixed(2)} @ ${timeIST(p.entry_utc)}` : `at ${timeIST(p.entry_utc)}`}</td>
                  <td data-label="Now / P&L"><MarkCell mark={p.mark} /></td>
                  <td data-label="Exit at"><ExitCell iso={p.planned_exit_utc} now={now} /></td>
                  <td data-label="Action"><ChartButton onClick={() => setView(p.trade_id)} label={`Chart and reasons for ${p.symbol}`} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="ev-days-h">
        <div className="panel-head"><div><h2 id="ev-days-h">By day</h2></div></div>
        <div className="tablewrap">
          <table>
            <thead><tr><th>Date</th><th>Trades</th><th>Net bps</th><th>Coin-flip bps</th><th>Edge</th></tr></thead>
            <tbody>
              {days.length === 0 ? (
                <tr><td colSpan={5} className="muted">No closed trades yet.</td></tr>
              ) : days.map(([d, v]) => (
                <tr key={d}>
                  <td className="mono">{d}</td>
                  <td className="mono">{v.trades}</td>
                  <td className={`mono ${cls(v.net_bps)}`}><b>{bps(v.net_bps)}</b></td>
                  <td className={`mono ${cls(v.random_net_bps)}`}>{bps(v.random_net_bps)}</td>
                  <td className={`mono ${cls(v.net_bps - v.random_net_bps)}`}>{bps(v.net_bps - v.random_net_bps)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="ev-trades-h">
        <div className="panel-head"><div><h2 id="ev-trades-h">Closed trades</h2></div></div>
        <div className="tablewrap scroll" style={{ maxHeight: 460 }}>
          <table>
            <thead>
              <tr><th>Closed (IST)</th><th>Round</th><th>Symbol</th><th>Side</th><th>Pred bps</th><th>Entry → Exit</th><th>Gross</th><th>Cost</th><th>Net bps</th><th>$</th><th>Coin-flip</th><th>Reason</th><th>Chart</th></tr>
            </thead>
            <tbody>
              {trades.length === 0 ? (
                <tr><td colSpan={13} className="muted">No closed trades yet.</td></tr>
              ) : trades.map((t) => (
                <tr key={t.trade_id}>
                  <td className="mono">{timeIST(t.closed_data_utc, true)}</td>
                  <td className="mono">{t.date} {etTime(t.tod_min)}</td>
                  <td><b>{t.symbol}</b></td>
                  <td className={t.side > 0 ? "pos" : "neg"}>{t.side > 0 ? "LONG" : "SHORT"}</td>
                  <td className="mono">{(t.pred * 1e4).toFixed(1)}</td>
                  <td className="mono">{t.entry_px?.toFixed(2)} → {t.exit_px?.toFixed(2)}</td>
                  <td className={`mono ${cls(t.gross_bps)}`}>{bps(t.gross_bps)}</td>
                  <td className="mono">{(2 * t.cost_side * 1e4).toFixed(1)}</td>
                  <td className={`mono ${cls(t.net_bps)}`}><b>{bps(t.net_bps)}</b></td>
                  <td className={`mono ${cls(t.pnl_usd)}`}>{money(t.pnl_usd)}</td>
                  <td className={`mono ${cls(t.random_net_bps)}`}>{bps(t.random_net_bps)}</td>
                  <td className="muted">{t.exit_reason}</td>
                  <td data-label="Action"><ChartButton onClick={() => setView(t.trade_id)} label={`Chart and reasons for ${t.symbol}`} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="ev-rounds-h">
        <div className="panel-head"><div><h2 id="ev-rounds-h">Rounds</h2><p>Every decision time: how many event names, how many were traded, or why the round was skipped.</p></div></div>
        <div className="tablewrap scroll" style={{ maxHeight: 360 }}>
          <table>
            <thead><tr><th>Date</th><th>Time</th><th>Decision</th><th>Events</th><th>Trades (symbol, side, pred bps)</th></tr></thead>
            <tbody>
              {rounds.length === 0 ? (
                <tr><td colSpan={5} className="muted">No rounds yet.</td></tr>
              ) : rounds.map((r, i) => (
                <tr key={`${r.date}-${r.tod_min}-${i}`}>
                  <td className="mono">{r.date}</td>
                  <td className="mono">{etTime(r.tod_min)}</td>
                  <td className={r.decision === "ROUND" ? "" : "neg"}>{r.decision}{r.reason ? ` (${r.reason})` : ""}</td>
                  <td className="mono">{r.events ?? "—"}</td>
                  <td className="mono small">{(r.taken ?? []).map(([s, side, p]) => `${s} ${side > 0 ? "L" : "S"} ${p}`).join(" · ") || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      {view && <TradeDialog bot="event" tradeId={view} onClose={() => setView(null)} />}
    </div>
  );
}
