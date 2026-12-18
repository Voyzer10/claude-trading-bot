"use client";

import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { errText, getJSON, postJSON } from "@/lib/api";
import { ago, timeIST } from "@/lib/format";

export type MlTabKey = "overview" | "paper" | "event" | "futures" | "india" | "compare" | "predictions" | "performance" | "drift" | "model";

type Driver = { feature: string; contribution: number };
type Outcome = {
  prediction_id?: string;
  actual_class?: number;
  actual_label?: string;
  forward_return_bps?: number;
  entry_price?: number;
  exit_price?: number;
  settled_at?: string;
  status?: string;
};
type PredictionRow = {
  prediction_id?: string;
  symbol: string;
  model_id?: string;
  bar_ts?: string | null;
  bar_end_ts?: string | null;
  bar_open?: number;
  bar_close?: number;
  feed_lag_sec?: number | null;
  p_up?: number;
  p_down?: number;
  p_neutral?: number;
  move_prob?: number;
  pred_class?: number;
  pred_label?: string;
  confidence?: number;
  top_drivers?: Driver[];
  z_scores?: Record<string, number>;
  features?: Record<string, number>;
  status: string;
  reason?: string;
  logged_at?: string;
  manual_dry_run?: boolean;
  outcome?: Outcome;
};
type CalibrationBin = {
  bin: [number, number];
  count: number;
  avg_conf: number | null;
  avg_acc: number | null;
};
type WindowMetrics = {
  settled_count: number;
  moved_count: number;
  up_count: number;
  down_count: number;
  flat_count: number;
  accuracy: number | null;
  direction_auc_moved: number | null;
  moved_vs_flat_auc: number | null;
  backtest_direction_auc: number | null;
  backtest_moved_vs_flat_auc: number | null;
  direction_auc_delta: number | null;
  moved_vs_flat_auc_delta: number | null;
  direction_warning: boolean;
  volatility_warning: boolean;
  warning_reason: string | null;
  top5_count: number;
  top5_gross_bps: number | null;
  cost_hurdle_bps: number;
  top5_excess_vs_hurdle_bps: number | null;
  buy_hold_bps: number | null;
  top5_vs_buy_hold_bps: number | null;
  calibration_bins: CalibrationBin[];
  ece: number | null;
};
type DriftFeature = {
  feature: string;
  psi: number | null;
  status: "green" | "amber" | "red" | "insufficient_data";
  sample_count: number;
  train_mean: number;
  train_std: number;
  live_mean: number | null;
  live_std?: number | null;
  iex_vs_sip_mismatch: boolean;
};
type GapInfo = {
  received_bars_today: number;
  expected_bars_today: number;
  missing_bars_today: number;
  intraday_gaps_today: number;
  latest_bar_ts: string | null;
  feed_lag_sec: number | null;
};
type AuditRow = {
  ts: string;
  actor: string;
  action: string;
  note?: string;
  changes?: Record<string, { before: unknown; after: unknown }>;
};
type AlertRow = {
  ts: string;
  key: string;
  severity: "good" | "warn" | "bad";
  message: string;
  telegram_sent: boolean;
};
type ModelSummary = {
  model_id: string;
  display_name: string;
  neutral_threshold_bps?: number;
  run_tag?: string;
  git_commit?: string;
};
type BacktestSplitStats = {
  n_samples?: number;
  accuracy?: number;
  direction_auc_moved?: number;
  moved_vs_flat_auc?: number;
  top5_gross_bps?: number;
  buy_hold_gross_bps?: number;
  ece?: number;
};
type ModelCard = {
  model_id?: string;
  display_name?: string;
  experiment_id?: string;
  run_tag?: string;
  git_commit?: string;
  training_date_utc?: string;
  training_period?: string;
  validation_period?: string;
  test_period?: string;
  universe?: string;
  registered_as_production_model?: boolean;
  shadow_only_locked?: boolean;
  known_limits?: string[];
  features?: string[];
  iex_vs_sip_mismatch_features?: string[];
  target?: { method?: string; horizon_bars?: number; horizon_minutes?: number; neutral_threshold_bps?: number };
  backtest?: {
    cost_hurdle_bps?: number;
    val_2024?: BacktestSplitStats;
    test_2025?: BacktestSplitStats;
  };
};
type MlStatusPayload = {
  shadow_only_locked: boolean;
  health: {
    experiment_id?: string | null;
    feed_mode?: string | null;
    data_delay_minutes?: number | null;
    data_asof_utc?: string | null;
    status: string;
    session?: string | null;
    market_open: boolean;
    next_regular_open_utc?: string | null;
    heartbeat_utc: string | null;
    heartbeat_age_sec: number | null;
    heartbeat_stale: boolean;
    last_prediction_utc: string | null;
    next_expected_utc: string | null;
    max_feed_lag_sec: number | null;
    feed_stale: boolean;
    model: {
      model_id?: string;
      display_name?: string;
      run_tag?: string;
      git_commit?: string;
      training_date_utc?: string;
      neutral_threshold_bps?: number;
    };
    error_count: number;
    cycle_error_count: number;
    consecutive_failures: number;
    recent_errors: string[];
    log_lines: string[];
    confirmed_control?: Record<string, unknown>;
  };
  control: {
    paused: boolean;
    kill_switch: boolean;
    model_id: string;
    enabled_symbols: string[];
    shadow_only: boolean;
    updated_at: string | null;
    updated_by: string;
  };
  available_models: ModelSummary[];
  latest_by_symbol: Record<string, PredictionRow>;
  rejected_rows: PredictionRow[];
  recent_predictions: PredictionRow[];
  gaps_by_symbol: Record<string, GapInfo>;
  scorecard: {
    windows: Record<"1d" | "7d" | "all", WindowMetrics>;
    backtest_reference?: {
      split?: string;
      direction_auc_moved?: number | null;
      moved_vs_flat_auc?: number | null;
      top5_gross_bps?: number | null;
      buy_hold_gross_bps?: number | null;
      cost_hurdle_bps?: number;
      ece?: number | null;
      calibration_bins?: CalibrationBin[];
    };
    total_predictions: number;
    pending_outcomes: number;
    settled_outcomes: number;
    expired_outcomes: number;
  };
  drift: {
    sample_size: number;
    min_samples_required?: number;
    summary: { red: number; non_iex_red: number; amber: number; green: number };
    iex_warning?: string;
    features: DriftFeature[];
  };
  model_card: ModelCard;
  audit: AuditRow[];
  alerts: AlertRow[];
};

const COHORT1 = [
  "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "ADBE", "TSLA", "AVGO", "COST", "AMD",
  "JPM", "V", "MA", "UNH", "HD", "PG", "JNJ", "XOM", "WMT", "BAC",
];

function fmtNum(v: number | null | undefined, digits = 3): string {
  return v === null || v === undefined || !Number.isFinite(v) ? "—" : v.toFixed(digits);
}

function fmtPct(v: number | null | undefined, digits = 1): string {
  return v === null || v === undefined || !Number.isFinite(v) ? "—" : `${(v * 100).toFixed(digits)}%`;
}

function fmtBps(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v > 0 ? "+" : ""}${v.toFixed(2)} bps`;
}

function statusChipClass(status: string): string {
  if (status === "RUNNING") return "c-good";
  if (status === "PAUSED") return "c-warn";
  if (status === "PRE-MARKET" || status === "POST-MARKET" || status === "MARKET CLOSED" || status === "OFFLINE" || status === "WAITING_FOR_DATA") return "c-off";
  return "c-bad";
}

function psiChipClass(status: DriftFeature["status"]): string {
  if (status === "green") return "c-good";
  if (status === "amber") return "c-warn";
  if (status === "red") return "c-bad";
  return "c-off";
}

export default function MlShadowPanel({
  refreshKey,
  activeTab,
  onHealthChange,
  alertsConfigNode,
}: {
  refreshKey: number;
  activeTab: MlTabKey;
  onHealthChange?: (health: { status: string; stale: boolean; modelId: string } | null) => void;
  alertsConfigNode?: ReactNode;
}) {
  const [data, setData] = useState<MlStatusPayload | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ text: string; bad?: boolean } | null>(null);

  const [win, setWin] = useState<"1d" | "7d" | "all">("all");
  const [selectedPred, setSelectedPred] = useState<PredictionRow | null>(null);
  const [histFilter, setHistFilter] = useState<"all" | "scored" | "settled" | "rejected">("all");
  const [symQuery, setSymQuery] = useState("");
  const [modelPick, setModelPick] = useState<string>("");
  const [showSymbols, setShowSymbols] = useState(false);
  const [showLogs, setShowLogs] = useState(true);
  const [showAudit, setShowAudit] = useState(false);
  const [confirmKill, setConfirmKill] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await getJSON<MlStatusPayload>("/api/py/ml/status");
      setData(res);
      setErr(null);
      setModelPick((prev) => prev || res.control.model_id);
      onHealthChange?.({
        status: res.health.status,
        stale: res.health.heartbeat_stale || res.health.feed_stale,
        modelId: res.health.model.model_id ?? res.control.model_id,
      });
    } catch (e) {
      setErr(errText(e));
      onHealthChange?.(null);
    }
  }, [onHealthChange]);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  async function sendControl(tag: string, payload: Record<string, unknown>, successMsg: string) {
    setBusy(tag);
    setNotice(null);
    try {
      await postJSON("/api/py/ml/control", payload);
      await load();
      setNotice({ text: successMsg });
    } catch (e) {
      setNotice({ text: `Control rejected: ${errText(e)}`, bad: true });
    } finally {
      setBusy(null);
    }
  }

  async function runDryNow() {
    setBusy("run-once");
    setNotice(null);
    try {
      const r = await postJSON<{ status: string; error_count: number }>("/api/py/ml/run-once", {});
      await load();
      setNotice({ text: `Dry shadow cycle finished (${r.status}; cumulative errors: ${r.error_count}).` });
    } catch (e) {
      setNotice({ text: `Dry check failed: ${errText(e)}`, bad: true });
    } finally {
      setBusy(null);
    }
  }

  const latestRows = useMemo(() => {
    if (!data) return [];
    const q = symQuery.trim().toUpperCase();
    return COHORT1
      .map((sym) => data.latest_by_symbol[sym])
      .filter((r): r is PredictionRow => Boolean(r))
      .filter((r) => !q || r.symbol.includes(q));
  }, [data, symQuery]);

  const historyRows = useMemo(() => {
    if (!data) return [];
    const q = symQuery.trim().toUpperCase();
    return (data.recent_predictions ?? []).filter((r) => {
      if (q && !r.symbol.toUpperCase().includes(q)) return false;
      if (histFilter === "scored") return r.status === "SCORED";
      if (histFilter === "settled") return r.outcome?.status === "SETTLED";
      if (histFilter === "rejected") return r.status === "REJECTED";
      return true;
    });
  }, [data, histFilter, symQuery]);

  const activeRow = useMemo(() => {
    if (selectedPred) {
      const latest = data?.latest_by_symbol[selectedPred.symbol];
      if (latest && latest.prediction_id === selectedPred.prediction_id) {
        return latest;
      }
      return selectedPred;
    }
    return latestRows.find((r) => r.status === "SCORED") ?? latestRows[0] ?? null;
  }, [data, selectedPred, latestRows]);

  if (err && !data) {
    return (
      <section className="panel" aria-label="ML Shadow Monitor">
        <div className="panel-head">
          <div>
            <h2>ML Shadow Monitor</h2>
            <p className="muted">Could not reach /api/py/ml/status: {err}</p>
          </div>
        </div>
      </section>
    );
  }
  if (!data) return <div className="notice">Loading ML model telemetry…</div>;

  const h = data.health;
  const ctl = data.control;
  const w: WindowMetrics =
    data.scorecard?.windows?.[win] ?? {
      settled_count: 0,
      moved_count: 0,
      up_count: 0,
      down_count: 0,
      flat_count: 0,
      accuracy: null,
      direction_auc_moved: null,
      moved_vs_flat_auc: null,
      backtest_direction_auc: data.scorecard?.backtest_reference?.direction_auc_moved ?? null,
      backtest_moved_vs_flat_auc: data.scorecard?.backtest_reference?.moved_vs_flat_auc ?? null,
      direction_auc_delta: null,
      moved_vs_flat_auc_delta: null,
      direction_warning: false,
      volatility_warning: false,
      warning_reason: null,
      top5_count: 0,
      top5_gross_bps: null,
      cost_hurdle_bps: 4.0,
      top5_excess_vs_hurdle_bps: null,
      buy_hold_bps: null,
      top5_vs_buy_hold_bps: null,
      calibration_bins: [],
      ece: null,
    };

  const btCal = data.scorecard?.backtest_reference?.calibration_bins ?? [];
  const enabledSet = new Set(ctl.enabled_symbols);
  const gapRows = COHORT1.filter((s) => data.gaps_by_symbol[s]).map((s) => ({ symbol: s, ...data.gaps_by_symbol[s] }));

  return (
    <div className="ml-wrap">
      {notice && (
        <div className={`notice ${notice.bad ? "bad" : "ok"}`} role="status">
          {notice.text}
        </div>
      )}

      {/* TAB 1: OVERVIEW (Health + Controls + Quick Summary) */}
      {activeTab === "overview" && (
        <>
          <section id="ml-health" className="panel" aria-labelledby="ml-health-h">
            <div className="panel-head">
              <div>
                <div className="ml-title-row">
                  <h2 id="ml-health-h">Model Health &amp; Heartbeat</h2>
                  <span className="chip plain c-accent">PAPER SIMULATION · NO BROKER ORDERS</span>
                </div>
                <p>
                  Active model <code className="mono">{h.model.model_id}</code> ({h.model.neutral_threshold_bps ?? 10} bps, 60m horizon) ·
                  commit <code className="mono">{(h.model.git_commit ?? "—").slice(0, 7)}</code> ·
                  trained {h.model.training_date_utc ? timeIST(h.model.training_date_utc, true) : "—"}
                  {h.feed_mode ? <> · feed <code className="mono">{h.feed_mode}</code>{h.data_delay_minutes ? ` (data ${h.data_delay_minutes} min behind, matches training SIP)` : ""}</> : null}
                </p>
              </div>
              <div className="ml-head-badges">
                {h.heartbeat_stale && <span className="chip c-bad">Heartbeat stale (&gt;10m)</span>}
                {h.feed_stale && <span className="chip c-bad">Feed stale</span>}
                <span className={`chip ${statusChipClass(h.status)}`}>{h.status}</span>
              </div>
            </div>

            <div className="ml-kpi-grid">
              <div className={`stat stripe ${h.heartbeat_stale ? "s-bad" : h.heartbeat_utc ? "s-good" : "s-warn"}`}>
                <span className="label">Last heartbeat</span>
                <span className="value">{h.heartbeat_utc ? timeIST(h.heartbeat_utc, true) : "Never"}</span>
                <span className="sub">
                  {h.heartbeat_age_sec !== null
                    ? `${ago(h.heartbeat_age_sec)} (${h.market_open ? "US regular open" : h.status === "PRE-MARKET" && h.next_regular_open_utc ? `opens ${timeIST(h.next_regular_open_utc)} IST` : h.status === "POST-MARKET" ? "after-hours" : "US market closed"})`
                    : "Run worker or dry check"}
                </span>
              </div>
              <div className="stat">
                <span className="label">Last prediction / Next</span>
                <span className="value">{h.last_prediction_utc ? timeIST(h.last_prediction_utc) : "—"}</span>
                <span className="sub">next cycle ~{h.next_expected_utc ? timeIST(h.next_expected_utc) : "—"}</span>
              </div>
              <div className={`stat stripe ${h.feed_stale ? "s-bad" : ""}`}>
                <span className="label">Max 5m feed lag</span>
                <span className="value">{h.max_feed_lag_sec !== null ? `${h.max_feed_lag_sec}s` : "—"}</span>
                <span className="sub">
                  {enabledSet.size}/20 symbols enabled · {data.rejected_rows.length} rejected
                </span>
              </div>
              <div className={`stat stripe ${h.error_count > 0 ? "s-warn" : "s-good"}`}>
                <span className="label">Errors / Drift</span>
                <span className="value">{h.error_count}</span>
                <span className="sub">
                  {h.consecutive_failures} consec fail · PSI red: {data.drift.summary.red}
                </span>
              </div>
            </div>

            {/* Quick Snapshot KPIs linking Model Performance + Outcome Ledger */}
            <div className="ml-kpi-grid" style={{ marginTop: 10 }}>
              <div className="stat">
                <span className="label">Live Moved-vs-Flat AUC</span>
                <span className="value">{fmtNum(w.moved_vs_flat_auc)}</span>
                <span className="sub">Backtest 2025: <b>{fmtNum(w.backtest_moved_vs_flat_auc)}</b></span>
              </div>
              <div className="stat">
                <span className="label">Live Direction AUC (moved)</span>
                <span className="value">{fmtNum(w.direction_auc_moved)}</span>
                <span className="sub">Backtest 2025: <b>{fmtNum(w.backtest_direction_auc)}</b></span>
              </div>
              <div className="stat">
                <span className="label">1h Outcome Ledger</span>
                <span className="value">{data.scorecard.settled_outcomes} / {data.scorecard.total_predictions}</span>
                <span className="sub">{data.scorecard.pending_outcomes} awaiting 60m settle</span>
              </div>
              <div className="stat">
                <span className="label">ML Alerts Fired</span>
                <span className="value">{data.alerts.length}</span>
                <span className="sub">{data.alerts[0] ? `${data.alerts[0].key} (${ago(Math.max(0, (Date.now() - new Date(data.alerts[0].ts).getTime()) / 1000))})` : "All clear"}</span>
              </div>
            </div>
          </section>

          {/* Controls */}
          <section id="ml-controls" className="panel" aria-labelledby="ml-ctl-h">
            <div className="panel-head">
              <div>
                <h2 id="ml-ctl-h">Model Controls &amp; Governance Lock</h2>
                <p>Writes <code className="mono">ml_control.json</code> and records every action in <code className="mono">ml_audit.jsonl</code>.</p>
              </div>
              <span className="chip plain c-accent">No broker / no real orders</span>
            </div>

            <div className="ml-ctl-bar">
              <button
                className="btn"
                disabled={busy !== null}
                onClick={() => sendControl("pause", { paused: !ctl.paused, kill_switch: false }, ctl.paused ? "Predictions resumed." : "Predictions paused.")}
              >
                {ctl.paused ? "Resume predictions" : "Pause predictions"}
              </button>

              <button className="btn primary" disabled={busy !== null} onClick={runDryNow}>
                {busy === "run-once" ? "Running dry check..." : "Run dry check now"}
              </button>

              <div className="inline-row">
                <select
                  aria-label="Select deployed model"
                  value={modelPick}
                  onChange={(e) => setModelPick(e.target.value)}
                  disabled={busy !== null}
                >
                  {data.available_models.map((m) => (
                    <option key={m.model_id} value={m.model_id}>
                      {m.display_name} ({m.neutral_threshold_bps} bps)
                    </option>
                  ))}
                </select>
                <button
                  className="btn"
                  disabled={busy !== null || !modelPick || modelPick === ctl.model_id}
                  onClick={() => sendControl("model", { model_id: modelPick }, `Switched active model to ${modelPick}.`)}
                >
                  Switch / Rollback
                </button>
              </div>

              {!confirmKill ? (
                <button className="btn danger" disabled={busy !== null} onClick={() => setConfirmKill(true)}>
                  {ctl.kill_switch ? "Kill switch ON (clear)" : "Kill switch"}
                </button>
              ) : (
                <div className="inline-row">
                  <button
                    className="btn danger"
                    disabled={busy !== null}
                    onClick={() => {
                      setConfirmKill(false);
                      const nextKill = !ctl.kill_switch;
                      sendControl(
                        "kill",
                        { kill_switch: nextKill, ...(nextKill ? { paused: true } : { paused: false }) },
                        nextKill ? "KILL SWITCH activated: service stopped immediately." : "Kill switch cleared and predictions resumed."
                      );
                    }}
                  >
                    Confirm {ctl.kill_switch ? "clear kill switch" : "stop service now"}
                  </button>
                  <button className="btn" onClick={() => setConfirmKill(false)}>Cancel</button>
                </div>
              )}

              <button className="btn" onClick={() => setShowSymbols((v) => !v)}>
                {showSymbols ? "Hide symbols" : `Symbols (${enabledSet.size}/20)`}
              </button>
              <button className="btn" onClick={() => setShowLogs((v) => !v)}>
                {showLogs ? "Hide logs" : "Last 20 logs"}
              </button>
              <button className="btn" onClick={() => setShowAudit((v) => !v)}>
                {showAudit ? "Hide audit" : `Audit log (${data.audit.length})`}
              </button>
            </div>

            <p className="muted small" style={{ margin: "8px 0 0" }}>
              Broker lock is enforced in backend code: the model trades only in the internal paper simulator (Paper Trades tab); sending real or broker orders would need a code change and PR, not a click.
              Confirmed in <code className="mono">ml_state.json</code>: paused={String(ctl.paused)}, kill_switch={String(ctl.kill_switch)}.
            </p>

            {showSymbols && (
              <div style={{ marginTop: 12 }}>
                <div className="actions" style={{ marginTop: 0, marginBottom: 8 }}>
                  <button className="btn small-btn" disabled={busy !== null} onClick={() => sendControl("syms-all", { enabled_symbols: COHORT1 }, "Enabled all 20 symbols.")}>
                    All 20 on
                  </button>
                  <button className="btn small-btn" disabled={busy !== null} onClick={() => sendControl("syms-none", { enabled_symbols: [] }, "Turned all symbols off.")}>
                    All off
                  </button>
                </div>
                <div className="ml-sym-pills">
                  {COHORT1.map((sym) => {
                    const on = enabledSet.has(sym);
                    return (
                      <button
                        key={sym}
                        className={`btn small-btn ${on ? "primary" : ""}`}
                        disabled={busy !== null}
                        onClick={() => {
                          const next = on ? ctl.enabled_symbols.filter((s) => s !== sym) : [...ctl.enabled_symbols, sym];
                          sendControl(`sym-${sym}`, { enabled_symbols: next }, `${sym} ${on ? "disabled" : "enabled"}.`);
                        }}
                      >
                        {sym}
                      </button>
                    );
                  })}
                </div>
              </div>
            )}

            {showLogs && (
              <div style={{ marginTop: 12 }}>
                <div className="small muted" style={{ marginBottom: 4 }}>Last 20 service log lines (<code className="mono">ml_shadow.log</code>)</div>
                <div className="logs" style={{ maxHeight: 220 }}>
                  {h.log_lines.length === 0 ? (
                    <div className="muted small" style={{ padding: 10 }}>No ml_shadow log lines yet.</div>
                  ) : (
                    h.log_lines.slice().reverse().map((ln, idx) => (
                      <div key={idx} className="ln" style={{ gridTemplateColumns: "1fr" }}>
                        <span>{ln}</span>
                      </div>
                    ))
                  )}
                </div>
              </div>
            )}

            {showAudit && (
              <div className="tablewrap scroll" style={{ marginTop: 12, maxHeight: 240 }}>
                <table>
                  <thead>
                    <tr><th>Time (IST)</th><th>Actor</th><th>Action</th><th>Note</th></tr>
                  </thead>
                  <tbody>
                    {data.audit.length === 0 ? (
                      <tr><td colSpan={4} className="muted">No control changes recorded yet.</td></tr>
                    ) : (
                      data.audit.map((a, idx) => (
                        <tr key={idx}>
                          <td className="mono">{timeIST(a.ts, true)}</td>
                          <td>{a.actor}</td>
                          <td className="mono">{a.action}</td>
                          <td className="muted">{a.note || "—"}</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}

      {/* TAB 2: LIVE PREDICTIONS + 23-FEATURE INSPECTOR + PREDICTION HISTORY */}
      {activeTab === "predictions" && (
        <>
          <section id="ml-predictions" className="panel" aria-labelledby="ml-pred-h">
            <div className="panel-head">
              <div>
                <h2 id="ml-pred-h">Live Predictions &amp; 23-Feature Inspector</h2>
                <p>Click any stock row (latest cycle or historical) to inspect all 23 causal 5m features and top weighted drivers.</p>
              </div>
              <div className="filters">
                <input
                  type="search"
                  placeholder="Filter symbol (e.g. AAPL)"
                  value={symQuery}
                  onChange={(e) => setSymQuery(e.target.value)}
                />
                <span className="chip plain">{latestRows.length} symbols</span>
              </div>
            </div>

            {data.rejected_rows.length > 0 && (
              <div className="notice bad" style={{ marginBottom: 12 }}>
                <b>Rejected by validation ({data.rejected_rows.length}):</b>{" "}
                {data.rejected_rows.map((r) => `${r.symbol} (${r.reason})`).join(" · ")}
              </div>
            )}

            <div className="ml-split">
              <div className="tablewrap scroll" style={{ maxHeight: 460 }}>
                <table>
                  <thead>
                    <tr>
                      <th>Symbol</th>
                      <th>Bar (IST)</th>
                      <th>Lag</th>
                      <th>P(Up)</th>
                      <th>P(Down)</th>
                      <th>P(Neutral)</th>
                      <th>Move Prob</th>
                      <th>Pred</th>
                      <th>Conf</th>
                      <th>1h Actual</th>
                    </tr>
                  </thead>
                  <tbody>
                    {latestRows.length === 0 ? (
                      <tr>
                        <td colSpan={10} className="muted">No shadow predictions matching filter. Click <b>Run dry check now</b> on Overview.</td>
                      </tr>
                    ) : (
                      latestRows.map((row) => {
                        const isSel = activeRow?.symbol === row.symbol && activeRow?.bar_ts === row.bar_ts;
                        const rej = row.status !== "SCORED";
                        return (
                          <tr
                            key={row.symbol}
                            onClick={() => setSelectedPred(row)}
                            style={{
                              cursor: "pointer",
                              background: isSel ? "var(--accent-soft)" : undefined,
                              opacity: rej ? 0.72 : 1,
                            }}
                          >
                            <td className="mono"><b>{row.symbol}</b></td>
                            <td className="mono">{row.bar_ts ? timeIST(row.bar_ts, true) : "—"}</td>
                            <td className="mono">{row.feed_lag_sec !== null && row.feed_lag_sec !== undefined ? `${row.feed_lag_sec}s` : "—"}</td>
                            {rej ? (
                              <td colSpan={7} className="neg mono small">REJECTED: {row.reason}</td>
                            ) : (
                              <>
                                <td className="mono pos">{fmtPct(row.p_up)}</td>
                                <td className="mono neg">{fmtPct(row.p_down)}</td>
                                <td className="mono">{fmtPct(row.p_neutral)}</td>
                                <td className="mono">{fmtPct(row.move_prob)}</td>
                                <td>
                                  <span className={`chip plain ${row.pred_class === 1 ? "c-good" : row.pred_class === -1 ? "c-bad" : "c-off"}`}>
                                    {row.pred_label}
                                  </span>
                                </td>
                                <td className="mono">{fmtPct(row.confidence)}</td>
                                <td className="mono">
                                  {row.outcome?.status === "SETTLED"
                                    ? `${row.outcome.actual_label} (${fmtBps(row.outcome.forward_return_bps)})`
                                    : "Pending"}
                                </td>
                              </>
                            )}
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>

              <div className="formblock" style={{ maxHeight: 460, overflow: "auto" }}>
                <h3 className="h3">
                  {activeRow ? `${activeRow.symbol} · 23 Features` : "Feature Inspector"}
                </h3>
                {!activeRow || activeRow.status !== "SCORED" || !activeRow.features ? (
                  <p className="muted small">
                    {activeRow?.reason ? `Symbol rejected: ${activeRow.reason}` : "Select a scored prediction row to inspect its 23 feature values."}
                  </p>
                ) : (
                  <>
                    <p className="small muted" style={{ marginTop: 0 }}>
                      Bar {activeRow.bar_ts ? timeIST(activeRow.bar_ts, true) : "—"} · Close ${fmtNum(activeRow.bar_close, 2)} · Move Prob <b>{fmtPct(activeRow.move_prob)}</b>
                    </p>
                    {activeRow.top_drivers && activeRow.top_drivers.length > 0 && (
                      <div style={{ marginBottom: 10 }}>
                        <div className="small" style={{ fontWeight: 600, marginBottom: 4 }}>Top weighted drivers</div>
                        <div className="ml-sym-pills">
                          {activeRow.top_drivers.map((d) => (
                            <span key={d.feature} className="chip plain c-off mono">
                              {d.feature}: {d.contribution >= 0 ? "+" : ""}{d.contribution.toFixed(4)}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}
                    <table className="small">
                      <thead>
                        <tr><th>Feature</th><th>Value</th><th>Train Z</th></tr>
                      </thead>
                      <tbody>
                        {Object.entries(activeRow.features).map(([k, v]) => {
                          const mismatch = k === "rel_volume_20" || k === "vol_delta_ratio";
                          return (
                            <tr key={k}>
                              <td className="mono">
                                {k} {mismatch && <span className="chip plain c-warn" style={{ fontSize: 10, padding: "0 5px" }}>IEX</span>}
                              </td>
                              <td className="mono">{v.toFixed(6)}</td>
                              <td className="mono muted">{activeRow.z_scores?.[k]?.toFixed(2) ?? "—"}</td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </>
                )}
              </div>
            </div>
          </section>

          <section id="ml-pred-history" className="panel" aria-labelledby="ml-hist-h">
            <div className="panel-head">
              <div>
                <h2 id="ml-hist-h">Recent Prediction &amp; Outcome Log (Last 60)</h2>
                <p>Click any historical prediction to inspect the 23 features that generated it and its settled <code className="mono">t+12</code> result.</p>
              </div>
              <div className="seg-ctl" role="group" aria-label="History filter">
                {(["all", "scored", "settled", "rejected"] as const).map((k) => (
                  <button key={k} aria-pressed={histFilter === k} onClick={() => setHistFilter(k)}>
                    {k[0].toUpperCase() + k.slice(1)}
                  </button>
                ))}
              </div>
            </div>
            <div className="tablewrap scroll" style={{ maxHeight: 360 }}>
              <table>
                <thead>
                  <tr><th>Logged (IST)</th><th>Symbol</th><th>Model</th><th>Pred</th><th>Conf</th><th>Move Prob</th><th>Outcome Status</th><th>Actual Return</th></tr>
                </thead>
                <tbody>
                  {historyRows.length === 0 ? (
                    <tr><td colSpan={8} className="muted">No matching prediction history entries.</td></tr>
                  ) : (
                    historyRows.map((row, idx) => (
                      <tr
                        key={`${row.prediction_id ?? row.symbol}-${idx}`}
                        onClick={() => setSelectedPred(row)}
                        style={{ cursor: "pointer" }}
                      >
                        <td className="mono">{row.logged_at ? timeIST(row.logged_at, true) : "—"}</td>
                        <td className="mono"><b>{row.symbol}</b></td>
                        <td className="mono muted">{row.model_id ?? "—"}</td>
                        <td>{row.status === "SCORED" ? row.pred_label : <span className="neg mono">{row.reason}</span>}</td>
                        <td className="mono">{fmtPct(row.confidence)}</td>
                        <td className="mono">{fmtPct(row.move_prob)}</td>
                        <td className="mono">{row.outcome?.status ?? (row.status === "SCORED" ? "AWAITING_1H" : "REJECTED")}</td>
                        <td className={`mono ${(row.outcome?.forward_return_bps ?? 0) > 0 ? "pos" : (row.outcome?.forward_return_bps ?? 0) < 0 ? "neg" : ""}`}>
                          {row.outcome?.status === "SETTLED"
                            ? `${row.outcome.actual_label} (${fmtBps(row.outcome.forward_return_bps)})`
                            : "—"}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      {/* TAB 3: PERFORMANCE (Live vs Backtest + Paper P&L + Calibration Chart) */}
      {activeTab === "performance" && (
        <section id="ml-scorecard" className="panel" aria-labelledby="ml-score-h">
          <div className="panel-head">
            <div>
              <h2 id="ml-score-h">Is the Model Actually Working? (1-Hour Horizon Settlement)</h2>
              <p>
                Each prediction auto-settles once its <code className="mono">t+12</code> (60m) bar closes. Side-by-side comparison vs 2025 out-of-sample backtest.
              </p>
            </div>
            <div className="seg-ctl" role="group" aria-label="Evaluation window">
              {(["1d", "7d", "all"] as const).map((k) => (
                <button key={k} aria-pressed={win === k} onClick={() => setWin(k)}>
                  {k === "1d" ? "1 Day" : k === "7d" ? "1 Week" : "All Time"}
                </button>
              ))}
            </div>
          </div>

          {(w.volatility_warning || w.direction_warning) && (
            <div className="notice bad" style={{ marginBottom: 12 }}>
              <b>Live vs Backtest Warning:</b> {w.warning_reason}
            </div>
          )}

          <div className="ml-kpi-grid">
            <div className={`stat stripe ${w.direction_warning ? "s-bad" : ""}`}>
              <span className="label">Direction AUC (moved bars only)</span>
              <span className="value">{fmtNum(w.direction_auc_moved)}</span>
              <span className="sub">
                Backtest 2025: <b>{fmtNum(w.backtest_direction_auc)}</b> ({w.moved_count} moved settled)
              </span>
            </div>
            <div className={`stat stripe ${w.volatility_warning ? "s-bad" : w.moved_vs_flat_auc !== null && w.moved_vs_flat_auc >= 0.6 ? "s-good" : ""}`}>
              <span className="label">Moved-vs-Flat AUC (volatility skill)</span>
              <span className="value">{fmtNum(w.moved_vs_flat_auc)}</span>
              <span className="sub">
                Backtest 2025: <b>{fmtNum(w.backtest_moved_vs_flat_auc)}</b> ({w.settled_count} total settled)
              </span>
            </div>
            <div className={`stat stripe ${w.top5_excess_vs_hurdle_bps !== null ? (w.top5_excess_vs_hurdle_bps > 0 ? "s-good" : "s-bad") : ""}`}>
              <span className="label">Top 5% Confident Paper P&amp;L</span>
              <span className="value">{fmtBps(w.top5_gross_bps)}</span>
              <span className="sub">
                vs {w.cost_hurdle_bps.toFixed(1)} bps cost: <b>{fmtBps(w.top5_excess_vs_hurdle_bps)}</b> · Buy&amp;Hold: <b>{fmtBps(w.buy_hold_bps)}</b>
              </span>
            </div>
            <div className="stat">
              <span className="label">Prediction Settlement Counts</span>
              <span className="value">{data.scorecard.settled_outcomes} / {data.scorecard.total_predictions}</span>
              <span className="sub">
                {data.scorecard.pending_outcomes} awaiting 60m · {data.scorecard.expired_outcomes} session-boundary expired
              </span>
            </div>
          </div>

          <div className="formblock" style={{ marginTop: 14 }}>
            <div className="panel-head" style={{ marginBottom: 8 }}>
              <div>
                <h3 className="h3" style={{ margin: 0 }}>Calibration Chart (Predicted Confidence vs Realized Hit Rate)</h3>
                <p className="small muted">Dashed diagonal = perfect calibration (60% predicted = 60% realized). Live ECE: {fmtNum(w.ece, 4)} · Backtest ECE: {fmtNum(data.scorecard.backtest_reference?.ece, 4)}</p>
              </div>
            </div>
            <div className="ml-split" style={{ alignItems: "start" }}>
              <svg viewBox="0 0 320 140" className="ml-cal-svg" role="img" aria-label="Calibration reliability diagram">
                <line x1="34" y1="118" x2="298" y2="14" stroke="var(--line-2)" strokeWidth="1.5" strokeDasharray="4 4" />
                <line x1="34" y1="118" x2="298" y2="118" stroke="var(--line)" strokeWidth="1" />
                <line x1="34" y1="14" x2="34" y2="118" stroke="var(--line)" strokeWidth="1" />
                {[0.2, 0.4, 0.6, 0.8, 1.0].map((v) => {
                  const x = 34 + (v - 0.15) * (264 / 0.85);
                  const y = 118 - v * 104;
                  return (
                    <g key={v}>
                      <text x={x} y="132" fontSize="9" fill="var(--muted)" textAnchor="middle">{Math.round(v * 100)}%</text>
                      <text x="28" y={y + 3} fontSize="9" fill="var(--muted)" textAnchor="end">{Math.round(v * 100)}%</text>
                    </g>
                  );
                })}
                {btCal.map((bb, i) => {
                  if (bb.avg_conf === null || bb.avg_acc === null) return null;
                  const x = 34 + (bb.avg_conf - 0.15) * (264 / 0.85);
                  const y = 118 - bb.avg_acc * 104;
                  return <circle key={`bt-${i}`} cx={x} cy={y} r="4.5" fill="var(--muted)" opacity="0.65" />;
                })}
                {w.calibration_bins.map((lb, i) => {
                  if (lb.avg_conf === null || lb.avg_acc === null) return null;
                  const x = 34 + (lb.avg_conf - 0.15) * (264 / 0.85);
                  const y = 118 - lb.avg_acc * 104;
                  return <circle key={`live-${i}`} cx={x} cy={y} r="5.5" fill="var(--accent)" stroke="var(--panel)" strokeWidth="1.5" />;
                })}
                <text x="195" y="18" fontSize="9" fill="var(--accent)">● Live</text>
                <text x="240" y="18" fontSize="9" fill="var(--muted)">● Backtest</text>
              </svg>
              <div className="tablewrap">
                <table>
                  <thead>
                    <tr><th>Confidence Bin</th><th>Live Count</th><th>Live Pred</th><th>Live Actual</th><th>Backtest Actual</th></tr>
                  </thead>
                  <tbody>
                    {[0, 1, 2, 3].map((i) => {
                      const lb = w.calibration_bins[i];
                      const bb = btCal[i];
                      const label = lb ? `${Math.round(lb.bin[0] * 100)}–${Math.round(lb.bin[1] * 100)}%` : `${20 + i * 20}–${40 + i * 20}%`;
                      return (
                        <tr key={label}>
                          <td className="mono">{label}</td>
                          <td className="mono">{lb?.count ?? 0}</td>
                          <td className="mono">{fmtPct(lb?.avg_conf)}</td>
                          <td className="mono">{fmtPct(lb?.avg_acc)}</td>
                          <td className="mono muted">{fmtPct(bb?.avg_acc)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        </section>
      )}

      {/* TAB 4: DATA QUALITY & FEATURE DRIFT */}
      {activeTab === "drift" && (
        <section id="ml-drift" className="panel" aria-labelledby="ml-drift-h">
          <div className="panel-head">
            <div>
              <h2 id="ml-drift-h">Data Quality &amp; Feature Drift (PSI)</h2>
              <p>
                Population Stability Index across all 23 features vs training baseline (Green &lt; 0.10, Amber 0.10–0.25, Red ≥ 0.25 · sample={data.drift.sample_size}).
              </p>
            </div>
            <div className="ml-head-badges">
              <span className="chip plain c-good">{data.drift.summary.green} Green</span>
              <span className="chip plain c-warn">{data.drift.summary.amber} Amber</span>
              <span className="chip plain c-bad">{data.drift.summary.red} Red</span>
            </div>
          </div>

          <div className="notice" style={{ marginBottom: 12 }}>
            <b>IEX vs SIP Feed Mismatch Notice:</b> {data.drift.iex_warning}
          </div>

          <div className="ml-split">
            <div className="tablewrap scroll" style={{ maxHeight: 460 }}>
              <table>
                <thead>
                  <tr><th>Feature</th><th>PSI</th><th>Status</th><th>Live Mean</th><th>Train Mean</th></tr>
                </thead>
                <tbody>
                  {data.drift.features.map((f) => (
                    <tr key={f.feature}>
                      <td className="mono">
                        {f.feature}
                        {f.iex_vs_sip_mismatch && (
                          <span className="chip plain c-warn" style={{ marginLeft: 6, fontSize: 10, padding: "0 5px" }}>IEX/SIP</span>
                        )}
                      </td>
                      <td className="mono">{f.psi !== null ? f.psi.toFixed(3) : "—"}</td>
                      <td>
                        <span className={`chip plain ${psiChipClass(f.status)}`}>
                          {f.status === "insufficient_data" ? `<${data.drift.min_samples_required ?? 50} (${f.sample_count})` : f.status.toUpperCase()}
                        </span>
                      </td>
                      <td className="mono">{fmtNum(f.live_mean, 5)}</td>
                      <td className="mono muted">{fmtNum(f.train_mean, 5)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="tablewrap scroll" style={{ maxHeight: 460 }}>
              <table>
                <thead>
                  <tr><th>Symbol</th><th>Expected Today</th><th>Received</th><th>Missing</th><th>Gaps</th><th>Feed Lag</th></tr>
                </thead>
                <tbody>
                  {gapRows.length === 0 ? (
                    <tr><td colSpan={6} className="muted">No bar completeness telemetry recorded yet.</td></tr>
                  ) : (
                    gapRows.map((g) => (
                      <tr key={g.symbol}>
                        <td className="mono"><b>{g.symbol}</b></td>
                        <td className="mono">{g.expected_bars_today}</td>
                        <td className="mono">{g.received_bars_today}</td>
                        <td className={`mono ${g.missing_bars_today > 0 ? "neg" : ""}`}>{g.missing_bars_today}</td>
                        <td className={`mono ${g.intraday_gaps_today > 0 ? "neg" : ""}`}>{g.intraday_gaps_today}</td>
                        <td className="mono">{g.feed_lag_sec !== null ? `${g.feed_lag_sec}s` : "—"}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </section>
      )}

      {/* TAB 5: MODEL CARD, AVAILABLE MODELS & ALERTS */}
      {activeTab === "model" && (
        <>
          <div className="grid-2">
            <section id="ml-card" className="panel" aria-labelledby="ml-card-h">
              <div className="panel-head">
                <div>
                  <h2 id="ml-card-h">Deployed Model Card (Portable JSON)</h2>
                  <p>Bundled in-repo (<code className="mono">model_card.json</code>) so the VPS renders all metrics without PC MLflow (<code className="mono">:5001</code>).</p>
                </div>
                <span className="chip plain c-warn">RESEARCH ONLY</span>
              </div>
              <dl className="kv">
                <dt>Model ID</dt><dd>{data.model_card.model_id ?? "—"}</dd>
                <dt>Display Name</dt><dd>{data.model_card.display_name ?? "—"}</dd>
                <dt>Run / Commit</dt><dd>{data.model_card.run_tag ?? "—"} · {(data.model_card.git_commit ?? "—").slice(0, 10)}</dd>
                <dt>Train Period</dt><dd>{data.model_card.training_period ?? "—"}</dd>
                <dt>Val Period</dt><dd>{data.model_card.validation_period ?? "—"}</dd>
                <dt>Test Period</dt><dd>{data.model_card.test_period ?? "—"}</dd>
                <dt>Target</dt><dd>{data.model_card.target?.method ?? "FIXED_HORIZON"} · {data.model_card.target?.horizon_minutes ?? 60}m · ±{data.model_card.target?.neutral_threshold_bps ?? 10} bps</dd>
                <dt>Backtest 2025</dt>
                <dd>
                  Move AUC {fmtNum(data.model_card.backtest?.test_2025?.moved_vs_flat_auc)} · Dir AUC {fmtNum(data.model_card.backtest?.test_2025?.direction_auc_moved)} · Top5 {fmtBps(data.model_card.backtest?.test_2025?.top5_gross_bps)}
                </dd>
                <dt>Prod Registered</dt><dd>{String(data.model_card.registered_as_production_model ?? false)}</dd>
              </dl>
              {data.model_card.known_limits && data.model_card.known_limits.length > 0 && (
                <div style={{ marginTop: 12 }}>
                  <div className="small" style={{ fontWeight: 600 }}>Known Limits</div>
                  <ul className="small muted" style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                    {data.model_card.known_limits.map((lim, idx) => (
                      <li key={idx}>{lim}</li>
                    ))}
                  </ul>
                </div>
              )}
              {data.model_card.features && (
                <div style={{ marginTop: 12 }}>
                  <div className="small" style={{ fontWeight: 600, marginBottom: 4 }}>23 Core 5m Features</div>
                  <div className="ml-sym-pills">
                    {data.model_card.features.map((f) => (
                      <span key={f} className={`chip plain mono ${f === "rel_volume_20" || f === "vol_delta_ratio" ? "c-warn" : "c-off"}`}>
                        {f}
                      </span>
                    ))}
                  </div>
                </div>
              )}
            </section>

            <section id="ml-alerts" className="panel" aria-labelledby="ml-alerts-h">
              <div className="panel-head">
                <div>
                  <h2 id="ml-alerts-h">ML Alerts Log</h2>
                  <p>Triggers on service down, feed stale (&gt;10m), RED non-IEX drift, AUC collapse, or error spike (1h cooldown).</p>
                </div>
                <span className="chip plain">{data.alerts.length} recorded</span>
              </div>
              <div className="tablewrap scroll" style={{ maxHeight: 320 }}>
                <table>
                  <thead>
                    <tr><th>Time (IST)</th><th>Alert</th><th>Telegram</th><th>Message</th></tr>
                  </thead>
                  <tbody>
                    {data.alerts.length === 0 ? (
                      <tr><td colSpan={4} className="muted">No ML alerts fired.</td></tr>
                    ) : (
                      data.alerts.map((al, i) => (
                        <tr key={i}>
                          <td className="mono">{timeIST(al.ts, true)}</td>
                          <td><span className={`chip plain ${al.severity === "bad" ? "c-bad" : "c-warn"}`}>{al.key}</span></td>
                          <td className="mono">{al.telegram_sent ? "Sent" : "Local log"}</td>
                          <td>{al.message}</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>

              <h3 className="subhead">Available Registry Versions</h3>
              <div className="tablewrap">
                <table>
                  <thead>
                    <tr><th>Model ID</th><th>Threshold</th><th>Commit</th><th>Status</th></tr>
                  </thead>
                  <tbody>
                    {data.available_models.map((m) => (
                      <tr key={m.model_id}>
                        <td className="mono"><b>{m.model_id}</b></td>
                        <td className="mono">±{m.neutral_threshold_bps} bps</td>
                        <td className="mono">{(m.git_commit ?? "—").slice(0, 8)}</td>
                        <td>
                          {m.model_id === ctl.model_id
                            ? <span className="chip plain c-good">Active</span>
                            : <button className="btn small-btn" disabled={busy !== null} onClick={() => sendControl(`sw-${m.model_id}`, { model_id: m.model_id }, `Switched active model to ${m.model_id}.`)}>Activate</button>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          </div>
          {alertsConfigNode}
        </>
      )}
    </div>
  );
}
