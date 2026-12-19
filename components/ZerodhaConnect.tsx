"use client";

import { useCallback, useEffect, useState } from "react";
import { errText, getJSON, postJSON } from "@/lib/api";
import { timeIST } from "@/lib/format";

type KiteStatus = {
  configured: boolean;
  connected: boolean;
  user?: string | null;
  since?: string | null;
  expires?: string | null;
};

/** Zerodha (Kite) daily login: open the login, then paste the address of the page it lands on. The Kite session
 *  is data only (kite.py can call read-only endpoints alone) and expires ~06:00 IST every day. */
export default function ZerodhaConnect({ onChange }: { onChange?: () => void }) {
  const [st, setSt] = useState<KiteStatus | null>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const load = useCallback(async () => {
    try {
      setSt(await getJSON<KiteStatus>("/api/py/kite/status"));
    } catch (e) {
      setMsg({ ok: false, text: errText(e) });
    }
  }, []);

  useEffect(() => {
    load();
    const q = new URLSearchParams(window.location.search).get("kite");
    if (q) setMsg({ ok: q === "connected", text: q === "connected" ? "Zerodha connected." : q });
  }, [load]);

  const connect = async () => {
    setBusy(true);
    setMsg(null);
    try {
      await postJSON("/api/py/kite/token", { text });
      setText("");
      setMsg({ ok: true, text: "Zerodha connected for today." });
      await load();
      onChange?.();
    } catch (e) {
      setMsg({ ok: false, text: errText(e) });
    } finally {
      setBusy(false);
    }
  };

  const disconnect = async () => {
    setBusy(true);
    try {
      setSt(await postJSON<KiteStatus>("/api/py/kite/logout"));
      setMsg({ ok: true, text: "Disconnected." });
      onChange?.();
    } catch (e) {
      setMsg({ ok: false, text: errText(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel" id="zerodha" aria-labelledby="zerodha-h">
      <div className="panel-head">
        <div>
          <h2 id="zerodha-h">Zerodha login (Kite data)</h2>
          <p className="muted">
            India ORB and the F&amp;O recorder need today&apos;s Kite session. It is data only (no orders can be sent)
            and expires every morning at ~06:00 IST, so log in once each trading day before 09:15.
          </p>
        </div>
        {st && (
          <span className={`chip plain ${st.connected ? "c-good" : "c-bad"}`}>
            {st.connected ? "CONNECTED" : st.configured ? "NOT CONNECTED" : "KEYS NOT SET"}
          </span>
        )}
      </div>

      {st?.connected ? (
        <div className="kite-status">
          <span>
            Logged in{st.user ? ` as ${st.user}` : ""}
            {st.since ? ` since ${timeIST(st.since, true)}` : ""}
            {st.expires ? ` · expires ${timeIST(st.expires, true)}` : ""}
          </span>
          <button className="btn small-btn danger" onClick={disconnect} disabled={busy}>Disconnect</button>
        </div>
      ) : st && !st.configured ? (
        <p className="neg">KITE_API_KEY / KITE_API_SECRET are not set on the server (/etc/trader/trader.env).</p>
      ) : (
        <div className="kite-paste">
          <ol>
            <li>
              <a href="/api/py/kite/login" target="_blank" rel="noopener noreferrer">Open the Zerodha login</a> and
              sign in (a new tab).
            </li>
            <li>It ends on a page that does not open (127.0.0.1). Copy that page&apos;s whole address.</li>
            <li>Paste it here and press Connect (it works once, within a few minutes).</li>
          </ol>
          <div className="kite-paste-row">
            <input
              type="text"
              inputMode="url"
              autoComplete="off"
              spellCheck={false}
              placeholder="http://127.0.0.1/?action=login&type=login&status=success&request_token=…"
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && text.trim() && !busy && connect()}
              aria-label="Address of the page after the Zerodha login"
            />
            <button className="btn primary" onClick={connect} disabled={busy || !text.trim()}>
              {busy ? "Connecting…" : "Connect"}
            </button>
          </div>
        </div>
      )}
      {msg && (
        <div className={`notice ${msg.ok ? "good" : "bad"}`} role="status" style={{ marginTop: 10 }}>
          {msg.text}
        </div>
      )}
    </section>
  );
}
