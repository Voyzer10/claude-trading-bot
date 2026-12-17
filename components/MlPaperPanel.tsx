"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { errText, getJSON, postJSON } from "@/lib/api";
import { money, timeIST } from "@/lib/format";
import { ChartButton, ExitCell, MarkCell, TradeDialog, useNow, type Mark } from "@/components/MlTradeView";

type Policy = {
  enabled: boolean;
  min_confidence: number;
  allow_short: boolean;
  max_open_positions: number;
  max_trades_per_day: number;
  daily_loss_cap_bps: number;
  notional_usd: number;
  cost_bps_round_trip: number;
  policy_version?: string;
};

type Stats = {
  trades: number;
  total_bps: number;
  avg_bps: number | null;
  win_rate: number | null;
  profit_factor: number | null;
  max_drawdown_bps: number;
};

type Position = {
  trade_id: string;
  symbol: string;
  side_label: "LONG" | "SHORT";
  status: string;
  confidence: number;
  signal_bar_ts: string;
  entry_bar_ts?: string;
  entry_price?: number;
  model_id: string;
  planned_exit_utc?: string;
  mark?: Mark;
};

type Trade = Position & {
  exit_bar_ts?: string;
  exit_price?: number;
  exit_reason?: string;
  gross_bps?: number;
  cost_bps?: number;
  net_bps?: number;
  pnl_usd?: number;
  baseline_side?: number;
  baseline_net_bps?: number;
  experiment_id?: string;
};

type Decision = {
  signal_id: string;
  symbol: string;
  signal_bar_ts: string;
  pred_label: string;
  confidence: number;
  decision: "OPEN" | "SKIP";
  reason: string;
  logged_at: string;
};

type PaperPayload = {
  summary: {
    experiment_id: string | null;
    policy: Policy;
    open_positions: Position[];
    model: Stats & { gross_total_bps: number; gross_avg_bps: number | null; total_cost_bps: number; pnl_usd: number };
    baseline_random: Stats;
    edge_vs_random_bps: number | null;
    last_session: Stats & { date: string | null };
    exit_reasons: Record<string, number>;
    decision_reasons: Record<string, number>;
    equity_curve: { ts: string; model_cum_net_bps: number; baseline_cum_net_bps: number }[];
  };
  trades: Trade[];
  decisions: Decision[];
};

type StatusLite = { control: { paper?: Policy; kill_switch: boolean; paused: boolean } };

const FIELDS: { key: keyof Policy; label: string; help: string; step: number; min: number; max: number }[] = [
  { key: "min_confidence", label: "Min confidence", help: "Trade only when the predicted class probability is at least this (0-1).", step: 0.01, min: 0, max: 1 },
  { key: "max_open_positions", label: "Max open positions", help: "Simultaneous simulated positions (one per symbol).", step: 1, min: 0, max: 20 },
  { key: "max_trades_per_day", label: "Max trades per day", help: "New entries per session.", step: 1, min: 0, max: 200 },
  { key: "daily_loss_cap_bps", label: "Daily loss cap (bps)", help: "No new entries once today's closed net bps sum reaches -cap.", step: 10, min: 0, max: 5000 },
  { key: "notional_usd", label: "Size per trade ($)", help: "Simulated notional used for $ P&L.", step: 500, min: 100, max: 1000000 },
  { key: "cost_bps_round_trip", label: "Cost per trade (bps)", help: "Spread + slippage charged round trip (model card hurdle: 4).", step: 0.5, min: 0, max: 100 },
];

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

function EquityChart({ points }: { points: PaperPayload["summary"]["equity_curve"] }) {
  if (points.length < 2) return <p className="muted small">The equity curve appears after two closed trades.</p>;
  const W = 640, H = 180, P = 8;
  const ys = points.flatMap((p) => [p.model_cum_net_bps, p.baseline_cum_net_bps, 0]);
  const lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
  const x = (i: number) => P + (i * (W - 2 * P)) / (points.length - 1);
  const y = (v: number) => H - P - ((v - lo) * (H - 2 * P)) / span;
  const line = (k: "model_cum_net_bps" | "baseline_cum_net_bps") => points.map((p, i) => `${x(i)},${y(p[k])}`).join(" ");
  return (
    <figure style={{ margin: 0 }}>
      <svg viewBox={`0 0 ${W} ${H}`} width="100%" height={200} preserveAspectRatio="none" role="img" aria-label="Cumulative net bps: model vs random baseline">
        <line x1={P} x2={W - P} y1={y(0)} y2={y(0)} stroke="var(--line)" strokeDasharray="4 4" vectorEffect="non-scaling-stroke" />
        <polyline points={line("baseline_cum_net_bps")} fill="none" stroke="var(--muted)" strokeWidth="1.5" vectorEffect="non-scaling-stroke" />
        <polyline points={line("model_cum_net_bps")} fill="none" stroke="var(--accent)" strokeWidth="2" vectorEffect="non-scaling-stroke" />
      </svg>
      <figcaption className="muted small">
        <span style={{ color: "var(--accent)" }}>━</span> model cumulative net bps ·{" "}
        <span>━</span> random-direction baseline (same trades, coin-flip side) · dashed = no trade (0)
      </figcaption>
    </figure>
  );
}

/** ML paper trading: internal simulator only (no broker, no orders). */
export default function MlPaperPanel({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<PaperPayload | null>(null);
  const [ctl, setCtl] = useState<StatusLite["control"] | null>(null);
  const [form, setForm] = useState<Policy | null>(null);
  const [dirty, setDirty] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ text: string; bad?: boolean } | null>(null);
  const [confirmFlatten, setConfirmFlatten] = useState(false);
  const [showSkips, setShowSkips] = useState(false);
  const [view, setView] = useState<string | null>(null);
  const now = useNow();

  const load = useCallback(async () => {
    try {
      const [p, s] = await Promise.all([
        getJSON<PaperPayload>("/api/py/ml/paper?limit=300"),
        getJSON<StatusLite>("/api/py/ml/status"),
      ]);
      setData(p);
      setCtl(s.control);
      setErr(null);
      if (!dirty && s.control.paper) setForm(s.control.paper);
    } catch (e) {
      setErr(errText(e));
    }
  }, [dirty]);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  async function send(tag: string, payload: Record<string, unknown>, ok: string) {
    setBusy(tag);
    setNotice(null);
    try {
      await postJSON("/api/py/ml/control", payload);
      setDirty(false);
      await load();
      setNotice({ text: ok });
    } catch (e) {
      setNotice({ text: `Rejected: ${errText(e)}`, bad: true });
    } finally {
      setBusy(null);
    }
  }

  const decisions = useMemo(
    () => (data?.decisions ?? []).filter((d) => showSkips || d.decision === "OPEN").slice(0, 150),
    [data, showSkips],
  );

  if (err && !data) return <div className="notice bad">Could not load paper trading data: {err}</div>;
  if (!data || !form || !ctl) return <div className="notice">Loading paper trading…</div>;

  const s = data.summary;
  const m = s.model;
  const b = s.baseline_random;
  const closed = data.trades.filter((t) => t.status === "CLOSED");
  const reasons = Object.entries(s.decision_reasons).sort((a, z) => z[1] - a[1]);

  return (
    <div className="ml-wrap">
      {notice && <div className={`notice ${notice.bad ? "bad" : "ok"}`} role="status">{notice.text}</div>}

      <section className="panel" aria-labelledby="paper-h">
        <div className="panel-head">
          <div>
            <h2 id="paper-h">ML Paper Trading</h2>
            <p>
              The model decides every trade: signal on a closed 5m bar, entry at the next bar&apos;s open, exit after the
              model horizon (60m) or at the session end, cost charged on every trade. Experiment{" "}
              <code className="mono">{s.experiment_id ?? "—"}</code>
            </p>
          </div>
          <span className="chip plain c-accent">SIMULATED · NO BROKER ORDERS</span>
        </div>

        <div className="ml-kpi-grid">
          <div className={`stat stripe ${m.total_bps > 0 ? "s-good" : m.trades ? "s-bad" : ""}`}>
            <span className="label">Model net (after costs)</span>
            <span className={`value ${cls(m.total_bps)}`}>{bps(m.total_bps)} bps</span>
            <span className="sub">{m.trades} trades · {money(m.pnl_usd)} simulated · avg {bps(m.avg_bps)} bps</span>
          </div>
          <div className="stat">
            <span className="label">Random baseline net</span>
            <span className={`value ${cls(b.total_bps)}`}>{bps(b.total_bps)} bps</span>
            <span className="sub">Edge vs random: <b className={cls(s.edge_vs_random_bps)}>{bps(s.edge_vs_random_bps)} bps</b> · no-trade = 0</span>
          </div>
          <div className="stat">
            <span className="label">Win rate / Profit factor</span>
            <span className="value">{pct(m.win_rate)}</span>
            <span className="sub">PF {m.profit_factor ?? "—"} · max DD {m.max_drawdown_bps.toFixed(1)} bps</span>
          </div>
          <div className="stat">
            <span className="label">Gross vs cost</span>
            <span className={`value ${cls(m.gross_total_bps)}`}>{bps(m.gross_total_bps)} bps</span>
            <span className="sub">costs {m.total_cost_bps.toFixed(1)} bps · gross avg {bps(m.gross_avg_bps)}</span>
          </div>
          <div className="stat">
            <span className="label">Last session {s.last_session.date ?? ""}</span>
            <span className={`value ${cls(s.last_session.total_bps)}`}>{bps(s.last_session.total_bps)} bps</span>
            <span className="sub">{s.last_session.trades} trades · win {pct(s.last_session.win_rate)}</span>
          </div>
          <div className="stat">
            <span className="label">Open positions</span>
            <span className="value">{s.open_positions.length} / {form.max_open_positions}</span>
            <span className="sub">{form.enabled ? (ctl.paused || ctl.kill_switch ? "paused: no new entries" : "trading (paper)") : "paper trading OFF"}</span>
          </div>
        </div>
        <div style={{ marginTop: 12 }}>
          <EquityChart points={s.equity_curve} />
        </div>
      </section>

      <section className="panel" aria-labelledby="paper-ctl-h">
        <div className="panel-head">
          <div>
            <h2 id="paper-ctl-h">Trading Controls</h2>
            <p>Saved to <code className="mono">ml_control.json</code>; every change is in the audit log. Each trade records the policy it was opened with.</p>
          </div>
        </div>
        <div className="ml-ctl-bar" style={{ marginBottom: 12 }}>
          <label className="inline-row">
            <input
              type="checkbox"
              role="switch"
              checked={form.enabled}
              disabled={busy !== null}
              onChange={(e) => send("enabled", { paper: { enabled: e.target.checked } }, e.target.checked ? "Paper trading ON." : "Paper trading OFF (open positions still exit normally).")}
            />
            <span>Paper trading {form.enabled ? "ON" : "OFF"}</span>
          </label>
          <label className="inline-row">
            <input
              type="checkbox"
              role="switch"
              checked={form.allow_short}
              disabled={busy !== null}
              onChange={(e) => send("short", { paper: { allow_short: e.target.checked } }, e.target.checked ? "Shorts allowed." : "Long only.")}
            />
            <span>Allow shorts</span>
          </label>
          {!confirmFlatten ? (
            <button className="btn danger" disabled={busy !== null || s.open_positions.length === 0} onClick={() => setConfirmFlatten(true)}>
              Flatten all ({s.open_positions.length})
            </button>
          ) : (
            <span className="inline-row">
              <button className="btn danger" disabled={busy !== null} onClick={() => { setConfirmFlatten(false); send("flatten", { flatten_now: true, note: "flatten from dashboard" }, "Flatten requested: positions close on the next cycle (within ~5 s)."); }}>
                Confirm flatten
              </button>
              <button className="btn" onClick={() => setConfirmFlatten(false)}>Cancel</button>
            </span>
          )}
        </div>
        <div className="form-grid">
          {FIELDS.map((f) => (
            <label key={f.key} className="field">
              <span className="field-label">{f.label}</span>
              <input
                type="number"
                step={f.step}
                min={f.min}
                max={f.max}
                value={String(form[f.key])}
                onChange={(e) => { setDirty(true); setForm({ ...form, [f.key]: e.target.value === "" ? "" : Number(e.target.value) } as Policy); }}
              />
              <span className="field-help">{f.help}</span>
            </label>
          ))}
        </div>
        <div className="ml-ctl-bar">
          <button
            className="btn primary"
            disabled={busy !== null || !dirty}
            onClick={() => {
              const patch: Record<string, number> = {};
              for (const f of FIELDS) patch[f.key] = Number(form[f.key]);
              send("policy", { paper: patch }, "Trading policy saved; it applies to new entries.");
            }}
          >
            {busy === "policy" ? "Saving…" : "Save policy"}
          </button>
          <button className="btn" disabled={!dirty} onClick={() => { setDirty(false); if (ctl.paper) setForm(ctl.paper); }}>Reset</button>
        </div>
      </section>

      <section className="panel" aria-labelledby="paper-open-h">
        <div className="panel-head">
          <div>
            <h2 id="paper-open-h">Open positions</h2>
            <p>No target or stop: every trade exits on time, at the close of the bar 60 minutes after the signal (or at the
              session end). &quot;Exit at&quot; is that bar&apos;s close; the bot sees prices 16 min late, so the countdown runs on its clock.
              &quot;Now&quot; is the latest delayed price and the P&amp;L after the {form.cost_bps_round_trip} bps cost.</p>
          </div>
        </div>
        <div className="tablewrap">
          <table className="rtable">
            <thead><tr><th>Symbol</th><th>Side</th><th>Conf</th><th>Entry</th><th>Now / P&amp;L</th><th>Exit at</th><th>Chart</th></tr></thead>
            <tbody>
              {s.open_positions.length === 0 ? (
                <tr><td colSpan={7} className="muted">No open positions.</td></tr>
              ) : s.open_positions.map((p) => (
                <tr key={p.trade_id}>
                  <td data-label="Symbol"><b>{p.symbol}</b>{p.status === "PENDING_ENTRY" && <span className="muted small"> · waiting for next bar</span>}</td>
                  <td data-label="Side" className={p.side_label === "LONG" ? "pos" : "neg"}>{p.side_label}</td>
                  <td data-label="Conf" className="mono">{pct(p.confidence)}</td>
                  <td data-label="Entry" className="mono">{p.entry_price ? `${p.entry_price.toFixed(2)} @ ${timeIST(p.entry_bar_ts)}` : "—"}</td>
                  <td data-label="Now / P&L"><MarkCell mark={p.mark} /></td>
                  <td data-label="Exit at"><ExitCell iso={p.planned_exit_utc} now={now} /></td>
                  <td data-label="Action"><ChartButton onClick={() => setView(p.trade_id)} label={`Chart and reasons for ${p.symbol}`} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="paper-trades-h">
        <div className="panel-head">
          <div>
            <h2 id="paper-trades-h">Closed trades</h2>
            <p>Exit reasons: {Object.entries(s.exit_reasons).map(([k, v]) => `${k} ${v}`).join(" · ") || "—"}</p>
          </div>
        </div>
        <div className="tablewrap scroll" style={{ maxHeight: 460 }}>
          <table className="rtable">
            <thead>
              <tr><th>Exit (IST)</th><th>Symbol</th><th>Side</th><th>Conf</th><th>Entry → Exit</th><th>Gross</th><th>Net bps</th><th>$</th><th>Random</th><th>Reason</th><th>Chart</th></tr>
            </thead>
            <tbody>
              {closed.length === 0 ? (
                <tr><td colSpan={11} className="muted">No closed trades yet.</td></tr>
              ) : closed.map((t) => (
                <tr key={t.trade_id}>
                  <td className="mono">{timeIST(t.exit_bar_ts, true)}</td>
                  <td><b>{t.symbol}</b></td>
                  <td className={t.side_label === "LONG" ? "pos" : "neg"}>{t.side_label}</td>
                  <td className="mono">{pct(t.confidence)}</td>
                  <td className="mono">{t.entry_price?.toFixed(2)} → {t.exit_price?.toFixed(2)}</td>
                  <td className={`mono ${cls(t.gross_bps)}`}>{bps(t.gross_bps)}</td>
                  <td className={`mono ${cls(t.net_bps)}`}><b>{bps(t.net_bps)}</b></td>
                  <td className={`mono ${cls(t.pnl_usd)}`}>{money(t.pnl_usd)}</td>
                  <td className={`mono ${cls(t.baseline_net_bps)}`}>{bps(t.baseline_net_bps)}</td>
                  <td className="muted">{t.exit_reason}</td>
                  <td data-label="Action"><ChartButton onClick={() => setView(t.trade_id)} label={`Chart and reasons for ${t.symbol}`} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel" aria-labelledby="paper-dec-h">
        <div className="panel-head">
          <div>
            <h2 id="paper-dec-h">Model decisions</h2>
            <p>Why each signal was traded or skipped: {reasons.map(([k, v]) => `${k} ${v}`).join(" · ") || "—"}</p>
          </div>
          <label className="inline-row">
            <input type="checkbox" role="switch" checked={showSkips} onChange={(e) => setShowSkips(e.target.checked)} />
            <span>Show skipped</span>
          </label>
        </div>
        <div className="tablewrap scroll" style={{ maxHeight: 360 }}>
          <table>
            <thead><tr><th>Time (IST)</th><th>Symbol</th><th>Prediction</th><th>Conf</th><th>Decision</th><th>Reason</th></tr></thead>
            <tbody>
              {decisions.length === 0 ? (
                <tr><td colSpan={6} className="muted">No decisions yet.</td></tr>
              ) : decisions.map((d) => (
                <tr key={d.signal_id}>
                  <td className="mono">{timeIST(d.signal_bar_ts, true)}</td>
                  <td><b>{d.symbol}</b></td>
                  <td>{d.pred_label}</td>
                  <td className="mono">{pct(d.confidence)}</td>
                  <td className={d.decision === "OPEN" ? "pos" : "muted"}>{d.decision}</td>
                  <td className="muted">{d.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      {view && <TradeDialog bot="paper" tradeId={view} onClose={() => setView(null)} />}
    </div>
  );
}
