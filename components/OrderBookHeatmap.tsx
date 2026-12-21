"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { errText, getJSON } from "@/lib/api";

type Cell = { bid: Record<string, number>; ask: Record<string, number>; buy: Record<string, number>; sell: Record<string, number>; ltp?: number | null };
type Payload = {
  available: boolean;
  date?: string;
  dates: string[];
  instruments?: string[];
  inst?: string | null;
  bin?: number | null;
  minutes?: Record<string, Cell>;
  error?: string;
};

const ROW_PX = 6;
const COL_PX = 3;
const PAD_L = 64;
const PAD_B = 22;

/** Bookmap-style heatmap from Kite 5-level depth: rows = price bins, columns = minutes. Blue = resting bids,
 *  orange = resting asks (brighter = more quantity, log scale). Green / red dots = traded volume bought / sold
 *  at that price (tick rule). White line = last price. */
export default function OrderBookHeatmap({ refreshKey }: { refreshKey: number }) {
  const [data, setData] = useState<Payload | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [date, setDate] = useState<string>("");
  const [inst, setInst] = useState<string>("");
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

  const grid = useMemo(() => {
    if (!data?.available || !data.minutes || !data.bin) return null;
    const mins = Object.keys(data.minutes).sort();
    let lo = Infinity, hi = -Infinity, maxQ = 1, maxV = 1;
    for (const m of mins) {
      const c = data.minutes[m];
      for (const side of ["bid", "ask", "buy", "sell"] as const) {
        for (const [k, v] of Object.entries(c[side] || {})) {
          const p = Number(k);
          lo = Math.min(lo, p);
          hi = Math.max(hi, p);
          if (side === "bid" || side === "ask") maxQ = Math.max(maxQ, v);
          else maxV = Math.max(maxV, v);
        }
      }
      if (c.ltp) {
        lo = Math.min(lo, c.ltp);
        hi = Math.max(hi, c.ltp);
      }
    }
    if (!Number.isFinite(lo)) return null;
    const rows = Math.round((hi - lo) / data.bin) + 1;
    return { mins, lo, hi, rows, maxQ, maxV, bin: data.bin };
  }, [data]);

  useEffect(() => {
    const cv = canvas.current;
    if (!cv || !grid || !data?.minutes) return;
    const W = PAD_L + grid.mins.length * COL_PX + 8;
    const H = grid.rows * ROW_PX + PAD_B;
    const dpr = window.devicePixelRatio || 1;
    cv.width = W * dpr;
    cv.height = H * dpr;
    cv.style.width = `${W}px`;
    cv.style.height = `${H}px`;
    const ctx = cv.getContext("2d");
    if (!ctx) return;
    ctx.scale(dpr, dpr);
    ctx.fillStyle = "#0b0f14";
    ctx.fillRect(0, 0, W, H);
    const y = (p: number) => (grid.hi - p) / grid.bin * ROW_PX;
    const lq = Math.log1p(grid.maxQ);
    grid.mins.forEach((m, i) => {
      const c = data.minutes![m];
      const x = PAD_L + i * COL_PX;
      for (const [side, rgb] of [["bid", "64,140,255"], ["ask", "255,150,40"]] as const) {
        for (const [k, q] of Object.entries(c[side] || {})) {
          const a = Math.min(1, Math.log1p(q) / lq);
          ctx.fillStyle = `rgba(${rgb},${0.15 + 0.85 * a})`;
          ctx.fillRect(x, y(Number(k)), COL_PX, ROW_PX);
        }
      }
    });
    grid.mins.forEach((m, i) => {
      const c = data.minutes![m];
      const x = PAD_L + i * COL_PX + COL_PX / 2;
      for (const [side, col] of [["buy", "#3ddc84"], ["sell", "#ff5c5c"]] as const) {
        for (const [k, v] of Object.entries(c[side] || {})) {
          const r = 0.8 + 3.2 * Math.sqrt(v / grid.maxV);
          ctx.fillStyle = col;
          ctx.globalAlpha = 0.75;
          ctx.beginPath();
          ctx.arc(x, y(Number(k)) + ROW_PX / 2, r, 0, Math.PI * 2);
          ctx.fill();
          ctx.globalAlpha = 1;
        }
      }
    });
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    let started = false;
    grid.mins.forEach((m, i) => {
      const p = data.minutes![m].ltp;
      if (!p) return;
      const x = PAD_L + i * COL_PX + COL_PX / 2;
      const yy = y(p) + ROW_PX / 2;
      if (!started) {
        ctx.moveTo(x, yy);
        started = true;
      } else ctx.lineTo(x, yy);
    });
    ctx.stroke();
    ctx.fillStyle = "#9aa4b2";
    ctx.font = "10px ui-monospace, monospace";
    const step = Math.max(1, Math.round(20 / ROW_PX));
    for (let r = 0; r < grid.rows; r += step * 4) ctx.fillText((grid.hi - r * grid.bin).toFixed(1), 4, r * ROW_PX + 9);
    grid.mins.forEach((m, i) => {
      if (m.endsWith(":00") || m.endsWith(":30")) ctx.fillText(m, PAD_L + i * COL_PX - 12, H - 6);
    });
  }, [grid, data]);

  const onMove = (e: React.MouseEvent<HTMLCanvasElement>) => {
    if (!grid || !data?.minutes) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const i = Math.floor((e.clientX - rect.left - PAD_L) / COL_PX);
    const r = Math.floor((e.clientY - rect.top) / ROW_PX);
    const m = grid.mins[i];
    if (!m || r < 0 || r >= grid.rows) return setHover("");
    const key = (grid.hi - r * grid.bin).toFixed(2);
    const c = data.minutes[m];
    setHover(`${m} · ${key} · bid ${c.bid?.[key] ?? 0} · ask ${c.ask?.[key] ?? 0} · bought ${c.buy?.[key] ?? 0} · sold ${c.sell?.[key] ?? 0} · last ${c.ltp ?? "—"}`);
  };

  return (
    <section className="panel" aria-labelledby="obh-h">
      <div className="panel-head">
        <div>
          <h2 id="obh-h">Order book heatmap (futures, Kite 5-level depth)</h2>
          <p className="muted">
            Blue = resting bids, orange = resting asks (brighter = more quantity, average per minute). Green / red dots =
            volume bought / sold at that price (tick rule). White line = last price. Kite shows only 5 levels a side,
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
          <button className="btn small-btn" onClick={load}>Refresh</button>
        </div>
      )}
      {!data ? (
        <p className="muted">Loading…</p>
      ) : !data.available || !grid ? (
        <p className="muted">No heatmap yet. It fills while trader-india-ticks records (09:00–15:35 IST, needs today&apos;s Zerodha login).</p>
      ) : (
        <>
          <div className="tablewrap" style={{ overflow: "auto", maxHeight: 560 }}>
            <canvas ref={canvas} onMouseMove={onMove} onMouseLeave={() => setHover("")} />
          </div>
          <p className="mono small muted" style={{ minHeight: 18 }}>{hover || `${grid.mins.length} minutes · bin ${grid.bin} pt`}</p>
        </>
      )}
    </section>
  );
}
