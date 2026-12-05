// Prices (PLAN §6, ADR 0039): how a refresh reaches the price sources (the first-run choice, direct or a
// local SOCKS5 proxy such as Tor, T-302), the Refresh button, and the latest refresh. Prices are fetched
// only when the user clicks Refresh, and the requests are the same for every user (T-301). A refresh runs
// as a job on the app's job worker; this view polls its status while it runs. Online, chain updates wait
// behind it on that worker, so the view says so while it runs (services/price_jobs.py). The settings and
// the status load separately, so one failing never hides the other; a damaged or unreadable choice shows
// the form to choose again (T-408). The attribution is always
// shown (ADR 0039: the app credits Coin Metrics wherever it shows these prices). React renders every value
// as text (T-104); the CSP allows no external links, so the sources are named in plain text.
import { useCallback, useEffect, useRef, useState } from "react";

import {
  getPriceStatus,
  getSettings,
  type PriceProxy,
  type PriceStatus,
  refreshPrices,
  setPriceProxy,
} from "../api/client";

const POLL_MS = 1000;
// After this many status reads fail in a row, stop waiting to see an accepted refresh's job: Refresh is
// enabled again (the server refuses with a 409 if one is really queued or running).
const MAX_MISSES = 3;
const DIGITS = /^[0-9]{1,5}$/;

export const ATTRIBUTION =
  "USD prices: Coin Metrics reference rate (CC BY-NC 4.0, non-commercial use). Cross-check and EUR/GBP: Bitstamp. FX: European Central Bank.";

const FLAG_NAMES: Record<string, string> = {
  mismatches: "days Coin Metrics and Bitstamp disagree",
  reference_gaps: "gaps in the reference rate",
  reference_outliers: "jumps in the reference rate",
  gaps: "gaps in a currency's series",
  outliers: "jumps in a currency's series",
};

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

function describe(proxy: PriceProxy): string {
  return proxy.mode === "direct"
    ? "Directly: the price sources see your IP address."
    : `Through the SOCKS5 proxy at ${proxy.host.includes(":") ? `[${proxy.host}]` : proxy.host}:${proxy.port}: the price sources see the proxy's exit (for Tor, a Tor exit), not this machine.`;
}

/** The first-run choice, and the form to change it later. */
function ProxyChoice({
  current,
  busy,
  onSave,
  onCancel,
}: {
  current: PriceProxy | null;
  busy: boolean;
  onSave: (proxy: PriceProxy) => void;
  onCancel: (() => void) | null;
}) {
  const [mode, setMode] = useState<"direct" | "socks5">(current?.mode ?? "socks5");
  const [host, setHost] = useState(current?.mode === "socks5" ? current.host : "127.0.0.1");
  const [port, setPort] = useState(current?.mode === "socks5" ? String(current.port) : "9050");
  const [problem, setProblem] = useState<string | null>(null);

  function save() {
    if (mode === "direct") return onSave({ mode: "direct" });
    const n = Number(port);
    if (!DIGITS.test(port) || n < 1 || n > 65535) return setProblem("Enter the proxy's port, from 1 to 65535.");
    if (host.trim() === "") return setProblem("Enter the proxy's address on this machine, such as 127.0.0.1.");
    setProblem(null);
    onSave({ mode: "socks5", host: host.trim(), port: n });
  }

  return (
    <fieldset id="price-proxy-choice" disabled={busy}>
      <legend>How should the app reach the price sources?</legend>
      <p>
        The price sources see the app's requests: directly, from your IP address; through a SOCKS5 proxy, from the
        proxy's exit (for Tor, a Tor exit). The requests are the same for everyone and never depend on your records.
      </p>
      <label>
        <input
          type="radio"
          name="price-proxy-mode"
          id="price-proxy-socks5"
          checked={mode === "socks5"}
          onChange={() => setMode("socks5")}
        />
        Through a SOCKS5 proxy on this machine, such as Tor
      </label>
      {mode === "socks5" && (
        <span>
          <input autoComplete="off" spellCheck={false} id="price-proxy-host" aria-label="Proxy address" value={host} onChange={(e) => setHost(e.target.value)} />
          <input autoComplete="off" spellCheck={false} id="price-proxy-port" inputMode="numeric" aria-label="Proxy port" value={port} onChange={(e) => setPort(e.target.value)} />
        </span>
      )}
      <label>
        <input
          type="radio"
          name="price-proxy-mode"
          id="price-proxy-direct"
          checked={mode === "direct"}
          onChange={() => setMode("direct")}
        />
        Directly
      </label>
      <button id="price-proxy-save" type="button" onClick={save}>
        Save
      </button>
      {onCancel && (
        <button id="price-proxy-cancel" type="button" onClick={onCancel}>
          Cancel
        </button>
      )}
      {problem && <p id="price-proxy-problem">{problem}</p>}
    </fieldset>
  );
}

export function Prices({ session }: { session: string }) {
  const [proxy, setProxy] = useState<PriceProxy | null | undefined>(undefined); // undefined: loading
  const [proxyProblem, setProxyProblem] = useState<string | null>(null); // a damaged stored choice (T-408)
  const [settingsError, setSettingsError] = useState<string | null>(null);
  const [status, setStatus] = useState<PriceStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [awaiting, setAwaiting] = useState<number | null>(null); // a refresh accepted, its job not yet seen
  const [misses, setMisses] = useState(0); // status reads failed in a row
  const [tick, setTick] = useState(0);
  const [changing, setChanging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const settingsSeq = useRef(0);
  const statusSeq = useRef(0);

  // Only the latest read of each applies, so an older reply never overwrites a newer one.
  const readStatus = useCallback(async () => {
    const mine = ++statusSeq.current;
    try {
      const p = await getPriceStatus(session);
      if (mine !== statusSeq.current) return;
      setStatus(p);
      setStatusError(null);
      setMisses(0);
    } catch (e) {
      if (mine === statusSeq.current) {
        setStatusError(message(e));
        setMisses((m) => m + 1);
      }
    }
  }, [session]);

  const readSettings = useCallback(async () => {
    const mine = ++settingsSeq.current;
    try {
      const s = await getSettings(session);
      if (mine !== settingsSeq.current) return;
      setProxy(s.price_proxy);
      setProxyProblem(s.price_proxy_error);
      setSettingsError(null);
    } catch (e) {
      if (mine === settingsSeq.current) setSettingsError(message(e));
    }
  }, [session]);

  useEffect(() => {
    void Promise.allSettled([readSettings(), readStatus()]);
  }, [readSettings, readStatus]);

  const job = status?.refresh_job ?? null;

  // Stop waiting on an accepted refresh once a status read shows its job, or a later one (job ids only
  // grow, so another client's newer refresh counts), or once reads keep failing. From then on, whether a
  // refresh runs comes from the job's state alone.
  useEffect(() => {
    if (awaiting === null) return;
    if ((job !== null && job.id >= awaiting) || misses >= MAX_MISSES) setAwaiting(null);
  }, [awaiting, job, misses]);

  const running = (job !== null && (job.state === "queued" || job.state === "running")) || awaiting !== null;

  // While a refresh is queued or running, poll its status; each poll, failed or not, arms the next.
  useEffect(() => {
    if (!running) return;
    let live = true;
    const timer = window.setTimeout(() => {
      void readStatus().finally(() => {
        if (live) setTick((t) => t + 1);
      });
    }, POLL_MS);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [running, tick, readStatus]);

  async function onSave(choice: PriceProxy) {
    setBusy(true);
    setError(null);
    try {
      const reply = await setPriceProxy(session, choice);
      settingsSeq.current++; // a read still in flight is older than this choice
      setProxy(reply.price_proxy);
      setProxyProblem(null);
      setSettingsError(null);
      setChanging(false);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }

  async function onRefresh() {
    setBusy(true);
    setError(null);
    try {
      const reply = await refreshPrices(session);
      setMisses(0);
      setAwaiting(reply.job);
    } catch (e) {
      setError(message(e)); // a 409 may mean one started elsewhere: the status read below shows it
    } finally {
      await readStatus();
      setBusy(false);
    }
  }

  const last = status?.last_refresh ?? null;

  return (
    <section id="prices">
      <h2>Prices</h2>
      <p id="price-attribution">{ATTRIBUTION}</p>
      {error && <p id="prices-error">{error}</p>}
      {settingsError && <p id="prices-settings-error">{settingsError}</p>}
      {proxyProblem && <p id="price-proxy-problem-stored">{proxyProblem}</p>}
      {proxy === undefined && !settingsError ? (
        <p>Loading…</p>
      ) : proxy === undefined || proxy === null || changing ? (
        <ProxyChoice
          key={proxy ? "change" : "first"}
          current={proxy ?? null}
          busy={busy}
          onSave={(p) => void onSave(p)}
          onCancel={proxy ? () => setChanging(false) : null}
        />
      ) : (
        <p id="price-proxy">
          {describe(proxy)}{" "}
          <button id="price-proxy-change" type="button" disabled={busy} onClick={() => setChanging(true)}>
            Change
          </button>
        </p>
      )}
      {job?.state === "running" && proxy && ( // a queued refresh reads the choice when it starts (T-302)
        <p id="price-proxy-running-note">
          The running refresh keeps the route it started with; the next one uses the new choice.
        </p>
      )}

      <button
        id="prices-refresh"
        type="button"
        disabled={busy || running || proxy === null || proxy === undefined}
        onClick={() => void onRefresh()}
      >
        Refresh prices
      </button>
      {proxy === null && <p>Choose how to reach the price sources first.</p>}

      {job && (
        <p id="price-refresh-job" data-state={job.state}>
          {job.state === "queued" && "Refresh queued…"}
          {job.state === "running" && "Refreshing prices…"}
          {job.state === "done" && "The refresh finished."}
          {job.state === "cancelled" && "The refresh was cancelled; nothing was stored."}
          {job.state === "failed" && (job.error ?? "The refresh failed; nothing was stored.")}
        </p>
      )}
      {running && (
        <p id="price-refresh-wait">
          Chain updates wait while prices refresh; reports of traced wallets may block until it finishes.
        </p>
      )}

      <h3>Latest refresh</h3>
      {statusError && <p id="prices-status-error">{statusError}</p>}
      {status === null ? null : last === null ? (
        <p id="prices-none">No prices yet. Refresh to download them.</p>
      ) : (
        <dl id="prices-last">
          <dt>When (UTC)</dt>
          <dd id="prices-last-at">{last.at}</dd>
          <dt>Reference rate's last day</dt>
          <dd id="prices-usd-through">{last.usd_through ?? "none"}</dd>
          <dt>Up to date</dt>
          <dd id="prices-stale">
            {last.usd_stale ? "No: the reference rate's last day is more than a week old. Review before relying on it." : "Yes"}
          </dd>
          <dt>To review</dt>
          <dd>
            <ul id="prices-flags">
              {Object.entries(last.flags).map(([kind, count]) => (
                <li key={kind}>
                  {FLAG_NAMES[kind] ?? kind}: {count}
                </li>
              ))}
            </ul>
          </dd>
        </dl>
      )}
    </section>
  );
}
