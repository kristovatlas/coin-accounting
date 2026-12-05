// Prices (PLAN §6, ADR 0039): how a refresh reaches the price sources (the first-run choice, direct or a
// local SOCKS5 proxy such as Tor, T-302), the Refresh button, and the latest refresh. Prices are fetched
// only when the user clicks Refresh, and the requests are the same for every user (T-301). A refresh runs
// as a job on the app's job worker; this view polls that job (`GET /api/jobs/<id>`, architecture §3) while
// it is queued or running, then reads the status once for the new summary, so a status read the DB refuses
// (T-408) never hides how the job ended or keeps the view polling. A refresh names the choice this view
// shows, and the app runs it only on that route (T-302): if another window changed it, the app refuses
// (a 409), and the view reloads the choice. Online, chain updates wait
// behind it on that worker, so the view says so while it runs (services/price_jobs.py). The settings and
// the status load separately, so one failing never hides the other; a damaged or unreadable choice shows
// the form to choose again (T-408). The attribution is always
// shown (ADR 0039: the app credits Coin Metrics wherever it shows these prices). React renders every value
// as text (T-104); the CSP allows no external links, so the sources are named in plain text.
import { useCallback, useEffect, useRef, useState } from "react";

import {
  getJob,
  getPriceStatus,
  getSettings,
  type PriceProxy,
  type PriceStatus,
  type RefreshJob,
  refreshPrices,
  setPriceProxy,
} from "../api/client";

const POLL_MS = 1000;
// After this many reads of the job fail in a row, stop polling it: Refresh is enabled again (the server
// refuses with a 409 if one is really queued or running).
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

function ongoing(job: RefreshJob | null): boolean {
  return job !== null && (job.state === "queued" || job.state === "running");
}

/** The job a status read names replaces the one shown only if it is newer (ids only grow): the job's own
 * route is what says how the shown one is doing. */
function adopt(current: RefreshJob | null, named: RefreshJob | null): RefreshJob | null {
  if (named === null) return current;
  if (current === null || named.id > current.id) return named;
  // The shown job's end, read here once its own route couldn't be (an end never goes back to running)
  return named.id === current.id && ongoing(current) && !ongoing(named) ? named : current;
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

function describe(proxy: PriceProxy): string {
  return proxy.mode === "direct"
    ? "Directly: the price sources see your IP address."
    : `Through the SOCKS5 proxy at ${proxy.host.includes(":") ? `[${proxy.host}]` : proxy.host}:${proxy.port}: the price sources see the proxy's exit: a Tor exit if it is Tor, but this machine's IP address if the proxy connects out directly. The app trusts whatever listens on that port on this machine.`;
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
        proxy's exit (for Tor, a Tor exit; a proxy that connects out directly still shows your IP address). The
        requests are the same for everyone and never depend on your records.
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
  const [job, setJob] = useState<RefreshJob | null>(null); // the refresh shown: polled while it runs
  const [misses, setMisses] = useState(0); // reads of the job failed in a row
  const [jobError, setJobError] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  const [changing, setChanging] = useState(false);
  const [changedDuringRun, setChangedDuringRun] = useState(false); // a new choice saved while one ran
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
      setJob((current) => adopt(current, p.refresh_job)); // on first load, or another client's newer refresh
      if (p.refresh_job !== null && ongoing(p.refresh_job)) setMisses(0); // still going: read its progress again
    } catch (e) {
      if (mine === statusSeq.current) setStatusError(message(e));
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

  const running = ongoing(job) && misses < MAX_MISSES;
  const jobId = job?.id ?? null;

  useEffect(() => {
    if (!running) setChangedDuringRun(false);
  }, [running]);

  // While the refresh is queued or running, poll its job; each poll, failed or not, arms the next. Once it
  // has ended, read the status once for the new summary, and stop.
  useEffect(() => {
    if (!running || jobId === null) return;
    let live = true;
    const timer = window.setTimeout(() => {
      void getJob(session, jobId)
        .then((reply) => {
          if (!live) return;
          setJob((current) => (current !== null && current.id === reply.id ? reply : current));
          setMisses(0);
          setJobError(null);
          if (!ongoing(reply)) void readStatus();
        })
        .catch((e: unknown) => {
          if (!live) return;
          setMisses((m) => m + 1);
          setJobError(message(e));
        })
        .finally(() => {
          if (live) setTick((t) => t + 1);
        });
    }, POLL_MS);
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [running, jobId, tick, session, readStatus]);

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
      if (running) setChangedDuringRun(true); // a queued one now fails before downloading: see the note
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }

  async function onRefresh(shown: PriceProxy) {
    setBusy(true);
    setError(null);
    try {
      const reply = await refreshPrices(session, shown); // only on the route shown (T-302)
      setMisses(0);
      setJobError(null);
      setChangedDuringRun(false);
      setJob({ id: reply.job, state: "queued", error: null, batch: null });
    } catch (e) {
      // A 409 may mean one started elsewhere (the status read shows it), or the choice changed in another
      // window (the settings read shows the new one).
      setError(message(e));
      await Promise.allSettled([readStatus(), readSettings()]);
    } finally {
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
      {running && proxy && (changing || changedDuringRun) && (
        // only once the user changes the choice mid-run (T-302)
        <p id="price-proxy-running-note">
          {job?.state === "running"
            ? "The running refresh keeps the route it started with; the next one uses the new choice."
            : "A queued refresh runs only on the choice it was asked with: changed before it starts, it stops without downloading anything, and you can refresh again."}
        </p>
      )}

      <button
        id="prices-refresh"
        type="button"
        disabled={busy || running || changing || proxy === null || proxy === undefined}
        onClick={() => {
          if (proxy) void onRefresh(proxy);
        }}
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
      {ongoing(job) && !running && (
        <p id="price-refresh-job-error">
          The refresh's progress can't be read{jobError ? `: ${jobError}` : "."} Refresh is available again; the app
          refuses it if one is still running.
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
          <dt>USD prices current as of today</dt>
          <dd id="prices-stale" data-stale={last.usd_stale_today ? "yes" : "no"}>
            {last.usd_stale_today
              ? "No: the reference rate's last day is more than a week before today (UTC). Refresh, and review before relying on it."
              : "Yes"}{" "}
            <span id="prices-usd-through">(reference rate through {last.usd_through ?? "none"})</span>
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
