"use client";

import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import MlShadowPanel, { type MlTabKey } from "@/components/MlShadowPanel";
import MlPaperPanel from "@/components/MlPaperPanel";
import MlEventPanel from "@/components/MlEventPanel";
import MlFuturesPanel from "@/components/MlFuturesPanel";
import MlIndiaPanel from "@/components/MlIndiaPanel";
import MlComparePanel from "@/components/MlComparePanel";
import Alerts from "@/components/Alerts";
import Icon from "@/components/Icon";

const POLL_MS = 30_000;

const TABS: [MlTabKey, string][] = [
  ["overview", "Overview"],
  ["paper", "Paper Trades"],
  ["event", "Event h60"],
  ["futures", "Futures 8:30"],
  ["india", "India ORB"],
  ["compare", "Compare"],
  ["predictions", "Predictions"],
  ["performance", "Performance"],
  ["drift", "Drift & Data"],
  ["model", "Model & Alerts"],
];
/** Labels for the phone tab bar (ten tabs share ~390 px). */
const SHORT: Record<MlTabKey, string> = {
  overview: "Home", paper: "Paper", event: "Event", futures: "Fut", india: "India", compare: "Comp", predictions: "Signals", performance: "Stats", drift: "Data", model: "Model",
};

/** Phones: every table in the dashboard turns into stacked cards (CSS .rtable) and each cell is labelled with its
 *  column header, so nothing scrolls sideways. Cells that already carry a data-label keep it. */
function useCardTables(root: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const el = root.current;
    if (!el) return;
    const label = () => {
      el.querySelectorAll("table").forEach((t) => {
        if (t.closest(".chart-box")) return;              // the chart library lays out its canvases in a table
        const heads = Array.from(t.querySelectorAll(":scope > thead th")).map((th) => (th.textContent || "").trim());
        if (!heads.length) return;
        if (!t.classList.contains("rtable")) t.classList.add("rtable");
        t.querySelectorAll("tbody tr").forEach((tr) => {
          let col = 0;
          Array.from(tr.children).forEach((td) => {
            const span = Number((td as HTMLTableCellElement).colSpan || 1);
            if (span === 1 && !td.hasAttribute("data-label") && heads[col]) td.setAttribute("data-label", heads[col]);
            col += span;
          });
        });
      });
    };
    label();
    const mo = new MutationObserver(() => label());
    mo.observe(el, { childList: true, subtree: true });
    return () => mo.disconnect();
  }, [root]);
}

const LEGACY_HASH: Record<string, MlTabKey> = {
  ml: "overview",
  "ml-model": "overview",
  bot: "overview",
  health: "overview",
  controls: "overview",
  predictions: "predictions",
  trades: "paper",
  paper: "paper",
  positions: "paper",
  event: "event",
  futures: "futures",
  india: "india",
  compare: "compare",
  performance: "performance",
  scorecard: "performance",
  drift: "drift",
  data: "drift",
  model: "model",
  alerts: "model",
};

function parseHash(h: string): MlTabKey {
  const seg = h.replace(/^#/, "").split("/").filter(Boolean);
  for (const s of seg) {
    if ((TABS as [string, string][]).some(([k]) => k === s)) return s as MlTabKey;
    if (LEGACY_HASH[s]) return LEGACY_HASH[s];
  }
  return "overview";
}

function useMlNav() {
  const [tab, setTab] = useState<MlTabKey>("overview");
  useEffect(() => {
    const apply = () => setTab(parseHash(window.location.hash));
    apply();
    window.addEventListener("hashchange", apply);
    return () => window.removeEventListener("hashchange", apply);
  }, []);
  const go = useCallback((next: MlTabKey) => {
    const h = `#${next}`;
    if (window.location.hash !== h) {
      window.history.pushState(null, "", window.location.pathname + window.location.search + h);
    }
    setTab(next);
    window.scrollTo(0, 0);
  }, []);
  return { tab, go };
}

function TabIcon({ k }: { k: MlTabKey }) {
  const d: Record<MlTabKey, string> = {
    overview: "M12 3v3M7 8h10a3 3 0 0 1 3 3v6a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3v-6a3 3 0 0 1 3-3zM9 13h.01M15 13h.01M9 17h6",
    paper: "M3 7h18v12H3zM3 11h18M8 15h3M16 3l-2 4M8 3l2 4",
    event: "M13 2 4 14h7l-1 8 9-12h-7l1-8z",
    futures: "M12 7v5l3 3M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z",
    india: "M4 4v16M4 5h12l-2 4 2 4H4",
    compare: "M4 20V10M10 20V4M16 20v-8M22 20H2M4 10l6-6 6 8 6-4",
    predictions: "M4 6h16M4 12h16M4 18h10",
    performance: "M3 17l5-5 4 4 8-8M15 8h5v5",
    drift: "M4 19V9M10 19V5M16 19v-7M22 19H2",
    model: "M12 2 3 7l9 5 9-5-9-5zM3 17l9 5 9-5M3 12l9 5 9-5",
  };
  return (
    <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={d[k]} />
    </svg>
  );
}

function ThemeToggle() {
  const [theme, setTheme] = useState<"dark" | "light">("dark");
  useEffect(() => {
    let t: string | null = null;
    try { t = localStorage.getItem("theme"); } catch { /* storage blocked */ }
    const v = t === "light" ? "light" : "dark";
    setTheme(v);
    document.documentElement.setAttribute("data-theme", v);
  }, []);
  const flip = () => {
    const v = theme === "dark" ? "light" : "dark";
    setTheme(v);
    document.documentElement.setAttribute("data-theme", v);
    try { localStorage.setItem("theme", v); } catch { /* storage blocked */ }
  };
  return (
    <button className="iconbtn" onClick={flip} aria-label={`Switch to the ${theme === "dark" ? "light" : "dark"} theme`}>
      <Icon name={theme === "dark" ? "sun" : "moon"} size={20} />
    </button>
  );
}

function pillState(health: { status: string; stale: boolean } | null): { label: string; cls: string } {
  if (!health) return { label: "Loading", cls: "" };
  if (health.stale || health.status === "ERROR" || health.status === "STOPPED") return { label: health.status, cls: "warn" };
  if (health.status === "RUNNING") return { label: "Running", cls: "good" };
  if (health.status === "PAUSED") return { label: "Paused", cls: "warn" };
  return { label: health.status, cls: "" };
}

/** ML-only dashboard: the ML model is the only thing that analyses and (paper) trades; no scanner/agent panes. */
export default function Dashboard() {
  const nav = useMlNav();
  const [refreshKey, setRefreshKey] = useState(0);
  const [health, setHealth] = useState<{ status: string; stale: boolean; modelId: string } | null>(null);
  const mainRef = useRef<HTMLElement | null>(null);
  useCardTables(mainRef);

  useEffect(() => {
    const id = setInterval(() => setRefreshKey((k) => k + 1), POLL_MS);
    return () => clearInterval(id);
  }, []);

  const pill = pillState(health);

  return (
    <div className="app">
      <header className="appbar">
        <div className="titleblock">
          <h1>ML Trader</h1>
          <div className="muted small app-sub">
            <span>US 5m equities · </span>{health?.modelId ?? "exploratory_v1_10bps"}<span className="wide-sub"> · paper simulation, no broker orders</span> · IST
          </div>
        </div>
        <button className="btn small-btn refresh-btn" onClick={() => setRefreshKey((k) => k + 1)} aria-label="Refresh">
          <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
            <path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" />
          </svg>
          <span className="refresh-label">Refresh</span>
        </button>
        <span className={`runpill ${pill.cls}`} role="status">
          <span className="dot" aria-hidden="true" />
          {pill.label}
        </span>
        <ThemeToggle />
      </header>

      <nav className="tabbar" aria-label="Primary">
        {TABS.map(([k, label]) => (
          <button key={k} aria-current={nav.tab === k ? "page" : undefined} aria-label={label} onClick={() => nav.go(k)}>
            <TabIcon k={k} />
            <span className="tab-long">{label}</span>
            <span className="tab-short">{SHORT[k]}</span>
          </button>
        ))}
      </nav>

      <main className="wrap" ref={mainRef}>
        <MlShadowPanel
          refreshKey={refreshKey}
          activeTab={nav.tab}
          onHealthChange={setHealth}
          alertsConfigNode={<Alerts />}
        />
        {nav.tab === "paper" && <MlPaperPanel refreshKey={refreshKey} />}
        {nav.tab === "event" && <MlEventPanel refreshKey={refreshKey} />}
        {nav.tab === "futures" && <MlFuturesPanel refreshKey={refreshKey} />}
        {nav.tab === "india" && <MlIndiaPanel refreshKey={refreshKey} />}
        {nav.tab === "compare" && <MlComparePanel refreshKey={refreshKey} />}
      </main>
    </div>
  );
}
