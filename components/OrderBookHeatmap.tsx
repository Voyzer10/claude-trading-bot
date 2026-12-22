"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { errText, getJSON } from "@/lib/api";

type Cell = { bid: Record<string, number>; ask: Record<string, number>; buy: Record<string, number>; sell: Record<string, number>; ltp?: number | null };
type Absorption = { minute: string; confirmed: string; kind: "sell_absorption" | "buy_absorption"; level: number; volume: number; vol_x: number; share: number; wall_before: number; wall_after: number; ltp_confirmed?: number | null; hvn?: boolean | null; paper?: Paper | null };
type Paper = { status: string; side?: string; entry?: number; stop?: number; target?: number; exit?: number; exit_reason?: string; exit_minute?: string; net_bps?: number; gross_bps?: number; reason?: string };

function paperSummary(ev: Absorption[], hvnOnly: boolean) {
  const t = ev.filter((e) => e.paper?.status === "closed" && (!hvnOnly || e.hvn));
  const net = t.map((e) => e.paper!.net_bps ?? 0);
  const sum = net.reduce((a, b) => a + b, 0);
  return { n: t.length, wins: net.filter((x) => x > 0).length, sum, avg: t.length ? sum / t.length : 0 };
}
type Payload = {
  available: boolean;
  date?: string;
  dates: string[];
  instruments?: string[];
  inst?: string | null;
  bin?: number | null;
  minutes?: Record<string, Cell>;
  absorption?: Absorption[];
  error?: string;
};

const PAD_L = 64;
const PAD_B = 22;
const MAX_ROWS = 110;
const HEIGHT = 460;
const WINDOWS: [string, number][] = [["Full day", 0], ["Last 60 min", 60], ["Last 30 min", 30]];

type Agg = { bid: number; ask: number; buy: number; sell: number };

/** Bookmap-style heatmap from Kite 5-level depth: rows = price bins, columns = minutes. Blue = resting bids,
 *  orange = resting asks (brighter = more quantity, log scale). Green / red dots = traded volume bought / sold
 *  at that price (tick rule). White line = last price. Rows are merged into a coarser bin when the day's range
 *  is wide, so the whole range fits; pre-open minutes (before 09:15) are left out. */
export default function OrderBookHeatmap({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<Payload | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [date, setDate] = useState<string>("");
  const [inst, setInst] = useState<string>("");
  const [win, setWin] = useState<number>(0);
  const [width, setWidth] = useState<number>(900);
  const box = useRef<HTMLDivElement | null>(null);
  const canvas = useRef<HTMLCanvasElement | null>(null);
  const [hover, setHover] = useState<string>("");

  const load = useCallback(async () => {
    try {
      const q = new URLSearchParams();
      if (date) q.set("date", date);
      if (inst) q.set("inst", inst);
      setData(await getJSON<Payload>(`/api/py/ml/india/heatmap?${q.toString()}`));
      setErr(null);
    } catch (e) {
      setErr(errText(e));
    }
  }, [date, inst]);

  useEffect(() => {
    load();
  }, [load, refreshKey]);

  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setWidth(Math.max(320, el.clientWidth)));
    ro.observe(el);
    return () => ro.disconnect();
  }, [data?.available]);

  const grid = useMemo(() => {
    if (!data?.available || !data.minutes || !data.bin) return null;
    let mins = Object.keys(data.minutes).filter((m) => m >= "09:15").sort();
    if (win > 0) mins = mins.slice(-win);
    const ltps = mins.map((m) => data.minutes![m].ltp).filter((p): p is number => !!p);
    if (!mins.length || !ltps.length) return null;
    const pad = Math.max(8 * data.bin, (Math.max(...ltps) - Math.min(...ltps)) * 0.08);
    const lo0 = Math.min(...ltps) - pad;
    const hi0 = Math.max(...ltps) + pad;
    const step = data.bin * Math.max(1, Math.ceil((hi0 - lo0) / data.bin / MAX_ROWS));
    const hi = Math.ceil(hi0 / step) * step;
    const lo = Math.floor(lo0 / step) * step;
    const rows = Math.round((hi - lo) / step) + 1;
    const cells: Map<number, Agg>[] = [];
    let maxQ = 1;
    let maxV = 1;
    for (const m of mins) {
      const c = data.minutes[m];
      const col = new Map<number, Agg>();
      for (const side of ["bid", "ask", "buy", "sell"] as const) {
        for (const [k, v] of Object.entries(c[side] || {})) {
          const p = Number(k);
          if (p < lo - step / 2 || p > hi + step / 2) continue;
          const r = Math.round((hi - p) / step);
          const a = col.get(r) ?? { bid: 0, ask: 0, buy: 0, sell: 0 };
          a[side] += v;
          col.set(r, a);
        }
      }
      col.forEach((a) => {
        maxQ = Math.max(maxQ, a.bid, a.ask);
        maxV = Math.max(maxV, a.buy, a.sell);
      });
      cells.push(col);
    }
    return { mins, hi, lo, rows, step, cells, maxQ, maxV };
  }, [data, win]);

  const geom = useMemo(() => {
    if (!grid) return null;
    const colPx = Math.max(1, (width - PAD_L - 8) / grid.mins.length);
    const rowPx = (HEIGHT - PAD_B) / grid.rows;
    return { colPx, rowPx, W: width, H: HEIGHT };
  }, [grid, width]);

  useEffect(() => {
    const cv = canvas.current;
    if (!cv || !grid || !geom || !data?.minutes) return;
    const { colPx, rowPx, W, H } = geom;
    const dpr = window.devicePixelRatio || 1;
    cv.width = W * dpr;
    cv.height = H * dpr;
    cv.style.width = `${W}px`;
    cv.style.height = `${H}px`;
    const ctx = cv.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = "#0b0f14";
    ctx.fillRect(0, 0, W, H);
    const yOf = (p: number) => ((grid.hi - p) / grid.step) * rowPx + rowPx / 2;
    const lq = Math.log1p(grid.maxQ);
    grid.cells.forEach((col, i) => {
      const x = PAD_L + i * colPx;
      col.forEach((a, r) => {
        const y = r * rowPx;
        for (const [q, rgb] of [[a.bid, "64,140,255"], [a.ask, "255,150,40"]] as const) {
          if (!q) continue;
          const t = Math.min(1, Math.log1p(q) / lq);
          ctx.fillStyle = `rgba(${rgb},${0.12 + 0.88 * t})`;
          ctx.fillRect(x, y, Math.ceil(colPx), Math.ceil(rowPx));
        }
      });
    });
    const rMax = Math.max(1.5, Math.min(colPx, rowPx) * 0.9);
    grid.cells.forEach((col, i) => {
      const x = PAD_L + i * colPx + colPx / 2;
      col.forEach((a, r) => {
        const y = r * rowPx + rowPx / 2;
        for (const [v, c] of [[a.buy, "#3ddc84"], [a.sell, "#ff5c5c"]] as const) {
          if (!v) continue;
          ctx.globalAlpha = 0.8;
          ctx.fillStyle = c;
          ctx.beginPath();
          ctx.arc(x, y, 0.8 + rMax * Math.sqrt(v / grid.maxV), 0, Math.PI * 2);
          ctx.fill();
        }
      });
    });
    ctx.globalAlpha = 1;
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    let started = false;
    grid.mins.forEach((m, i) => {
      const p = data.minutes![m].ltp;
      if (!p) return;
      const x = PAD_L + i * colPx + colPx / 2;
      if (!started) {
        ctx.moveTo(x, yOf(p));
        started = true;
      } else ctx.lineTo(x, yOf(p));
    });
    ctx.stroke();
    const idx = new Map(grid.mins.map((m, i) => [m, i] as [string, number]));
    for (const e of data.absorption ?? []) {
      const i = idx.get(e.minute);
      if (i === undefined) continue;
      const x = PAD_L + i * colPx + colPx / 2;
      const y = yOf(e.level);
      const bear = e.kind === "sell_absorption";
      const dy = bear ? -9 : 9;
      ctx.beginPath();
      ctx.moveTo(x - 6, y + dy - (bear ? 5 : -5));
      ctx.lineTo(x + 6, y + dy - (bear ? 5 : -5));
      ctx.lineTo(x, y + dy + (bear ? 4 : -4));
      ctx.closePath();
      ctx.fillStyle = bear ? "#ff3b6b" : "#2ee59d";
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1;
      ctx.fill();
      ctx.stroke();
    }
    ctx.fillStyle = "#0b0f14";
    ctx.fillRect(0, 0, PAD_L - 2, H);
    ctx.fillStyle = "#9aa4b2";
    ctx.font = "10px ui-monospace, monospace";
    const every = Math.max(1, Math.ceil(16 / rowPx));
    for (let r = 0; r < grid.rows; r += every) ctx.fillText((grid.hi - r * grid.step).toFixed(grid.step < 1 ? 1 : 0), 4, r * rowPx + rowPx / 2 + 3);
    const tickEvery = grid.mins.length > 90 ? 30 : grid.mins.length > 40 ? 15 : 5;
    grid.mins.forEach((m, i) => {
      if (Number(m.slice(3)) % tickEvery === 0) ctx.fillText(m, PAD_L + i * colPx - 12, H - 6);
    });
  }, [grid, geom, data]);

  const onMove = (e: React.MouseEvent<HTMLCanvasElement>) => {
    if (!grid || !geom || !data?.minutes) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const i = Math.floor((e.clientX - rect.left - PAD_L) / geom.colPx);
    const r = Math.floor((e.clientY - rect.top) / geom.rowPx);
    const m = grid.mins[i];
    if (!m || r < 0 || r >= grid.rows) return setHover("");
    const a = grid.cells[i].get(r) ?? { bid: 0, ask: 0, buy: 0, sell: 0 };
    const px = grid.hi - r * grid.step;
    const ab = (data.absorption ?? []).filter((x) => x.minute === m).map((x) => `${x.kind === "sell_absorption" ? "▼ buyers absorbed" : "▲ sellers absorbed"} @ ${x.level} (${x.vol_x}x vol)`);
    setHover(`${ab.length ? ab.join(" · ") + " · " : ""}${m} · ${px.toFixed(1)}${grid.step > data.bin! ? ` (±${grid.step / 2})` : ""} · bid ${Math.round(a.bid)} · ask ${Math.round(a.ask)} · bought ${a.buy} · sold ${a.sell} · last ${data.minutes[m].ltp ?? "—"}`);
  };

  return (
    <section className="panel" aria-labelledby="obh-h">
      <div className="panel-head">
        <div>
          <h2 id="obh-h">Order book heatmap (futures, Kite 5-level depth)</h2>
          <p className="muted">
            Blue = resting bids, orange = resting asks (brighter = more quantity, average per minute). Green / red dots =
            volume bought / sold at that price (tick rule). White line = last price. ▼ = absorption at a high (heavy buying
            that did not get through while the asks stayed), ▲ = absorption at a low. Kite shows only 5 levels a side,
            so this is a thin band around the price, not a full book. Data only: no trading uses it yet.
          </p>
        </div>
      </div>
      {err && <div className="notice bad" role="alert">{err}</div>}
      {data && (
        <div className="row-wrap" style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 8 }}>
          <select value={data.date ?? ""} onChange={(e) => setDate(e.target.value)} aria-label="Day">
            {data.dates.map((d) => <option key={d} value={d}>{d}</option>)}
          </select>
          <select value={data.inst ?? ""} onChange={(e) => setInst(e.target.value)} aria-label="Contract">
            {(data.instruments ?? []).map((i) => <option key={i} value={i}>{i.replace("NFO:", "")}</option>)}
          </select>
          <select value={win} onChange={(e) => setWin(Number(e.target.value))} aria-label="Window">
            {WINDOWS.map(([l, v]) => <option key={v} value={v}>{l}</option>)}
          </select>
          <button className="btn small-btn" onClick={load}>Refresh</button>
        </div>
      )}
      {!data ? (
        <p className="muted">Loading…</p>
      ) : !data.available || !grid ? (
        <p className="muted">No heatmap yet. It fills while trader-india-ticks records (09:00–15:35 IST, needs today&apos;s Zerodha login).</p>
      ) : (
        <>
          <div ref={box} style={{ width: "100%" }}>
            <canvas ref={canvas} onMouseMove={onMove} onMouseLeave={() => setHover("")} style={{ display: "block", cursor: "crosshair" }} />
          </div>
          <p className="mono small muted" style={{ minHeight: 18 }}>{hover || `${grid.mins.length} minutes · row = ${grid.step} pt · hover for numbers`}</p>
          {(data.absorption ?? []).length > 0 && (
            <div className="tablewrap">
              <table className="rtable">
                <thead>
                  <tr><th>Time</th><th>Absorption</th><th>Level</th><th>At HVN</th><th>Volume</th><th>Side share</th><th>Wall before → after</th><th>Paper trade (entry → exit)</th><th>Net bps</th></tr>
                </thead>
                <tbody>
                  {[...(data.absorption ?? [])].reverse().slice(0, 12).map((e) => (
                    <tr key={e.minute + e.kind}>
                      <td className="mono">{e.minute}</td>
                      <td className={e.kind === "sell_absorption" ? "neg" : "pos"}>{e.kind === "sell_absorption" ? "▼ buyers absorbed" : "▲ sellers absorbed"}</td>
                      <td className="mono">{e.level}</td>
                      <td>{e.hvn === true ? "yes" : e.hvn === false ? "no" : "—"}</td>
                      <td className="mono">{e.volume} ({e.vol_x}x)</td>
                      <td className="mono">{Math.round(e.share * 100)}%</td>
                      <td className="mono">{e.wall_before} → {e.wall_after}</td>
                      <td className="mono">
                        {!e.paper ? `open from ${e.ltp_confirmed ?? "—"} @ ${e.confirmed}` : e.paper.status !== "closed" ? `skipped (${e.paper.reason})` :
                          `${e.paper.side} ${e.paper.entry} @ ${e.confirmed} → ${e.paper.exit} @ ${e.paper.exit_minute} (${e.paper.exit_reason})`}
                      </td>
                      <td className={`mono ${(e.paper?.net_bps ?? 0) > 0 ? "pos" : (e.paper?.net_bps ?? 0) < 0 ? "neg" : ""}`}>{e.paper?.net_bps ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {[false, true].map((h) => {
                const p = paperSummary(data.absorption ?? [], h);
                return (
                  <p key={String(h)} className="mono small">
                    {h ? "At HVN only" : "All events"} (this day, this contract): {p.n} paper trades · {p.wins} won · net {p.sum.toFixed(1)} bps total ({p.avg.toFixed(1)} avg)
                  </p>
                );
              })}
              <p className="muted small">Paper simulation only (fade at confirmation, stop 3 bins beyond the level, target 2R, max 30 min, costs included). One day proves nothing: the pre-registered test runs after 40 recorded sessions.</p>
            </div>
          )}
        </>
      )}
    </section>
  );
}
