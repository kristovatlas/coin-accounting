// Coin tracing (ADR 0041, ADR 0046 §6, #293): each self-custody wallet's tracking start, an event's
// links to the wallet outputs its coins arrived in, and the user's block-time overrides. Every change
// goes through the app's routes, which check and change-log it; the reports re-run on their next load.
// React renders every value as text (T-104); a txid travels only in a request body (T-105).
import { useCallback, useEffect, useRef, useState } from "react";

import {
  type Accounts,
  addLink,
  type BlockTime,
  btc,
  clearTrackingStart,
  type EventLink,
  getAccounts,
  getBlockTimes,
  getLinks,
  getTrackingStarts,
  removeLink,
  satsOf,
  setBlockTime,
  setTrackingStart,
  type TrackingStart,
  withdrawBlockTime,
} from "../api/client";

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

/** A `datetime-local` value, read as UTC, as the ISO moment the routes take. */
function utc(local: string): string {
  return `${local.length === 16 ? `${local}:00` : local}Z`;
}

const TXID = /^[0-9a-f]{64}$/;
// Whole decimal numbers only: `Number` would read " " as 0 and "1e2" as 100, another output or event.
const DIGITS = /^[0-9]{1,9}$/;

/** The open links panel: one event's links. */
type Panel = { event: number; links: EventLink[] };

// why an override doesn't apply now (#479): said as it is, and a report is said blocked only where the
// ledger blocks one (a traced wallet's transaction it places from the cache: `override_stale`)
const STALE: Record<NonNullable<BlockTime["not_applying"]>, string> = {
  moved:
    "Not applied: the transaction is now in another block than the one it was set against. A report that uses it is blocked until you withdraw it or set a new one.",
  out_of_range:
    "Not applied: the time is more than two hours from its block's. A report that uses it is blocked until you withdraw it or set a new one.",
  not_cached: "Not applied: the transaction isn't in the chain cache. Sync first, then check it again.",
  cache_damaged:
    "Not applied: the transaction's cached copy is damaged (T-408). Remove the user DB's chain cache and sync again; you can still withdraw it.",
};

export function Tracing({ session }: { session: string }) {
  const [accounts, setAccounts] = useState<Accounts | null>(null);
  const [starts, setStarts] = useState<TrackingStart[]>([]);
  const [overrides, setOverrides] = useState<BlockTime[]>([]);
  const [panel, setPanel] = useState<Panel | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [startAt, setStartAt] = useState<Record<number, string>>({});
  const [overrideTxid, setOverrideTxid] = useState("");
  const [overrideAt, setOverrideAt] = useState("");
  const [eventId, setEventId] = useState("");
  const [linkTxid, setLinkTxid] = useState("");
  const [linkVout, setLinkVout] = useState("");
  const [linkBtc, setLinkBtc] = useState("");
  // A response is used only while its load is the latest, so a slow answer never lands over a newer one.
  const latest = useRef(0);

  const load = useCallback(async () => {
    const mine = ++latest.current;
    try {
      const [a, s, o] = await Promise.all([getAccounts(session), getTrackingStarts(session), getBlockTimes(session)]);
      if (mine !== latest.current) return;
      setAccounts(a);
      setStarts(s.tracking_starts);
      setOverrides(o.block_times);
      setError(null);
    } catch (e) {
      if (mine === latest.current) setError(message(e));
    }
  }, [session]);

  useEffect(() => {
    void load();
  }, [load]);

  async function run(action: () => Promise<unknown>, after: () => Promise<void> = load): Promise<boolean> {
    setBusy(true);
    setError(null);
    try {
      await action();
      await after();
      return true;
    } catch (e) {
      setError(message(e));
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function openLinks(event: number) {
    const reply = await getLinks(session, event);
    setPanel({ event: reply.id, links: reply.links });
  }

  /** Open another event's links: the old panel and the add inputs go first (`closePanel`), so a failed
   * open never leaves the previous event's panel under the new number. */
  function closePanel() {
    setPanel(null);
    setLinkTxid("");
    setLinkVout("");
    setLinkBtc("");
  }

  async function openEvent(event: number) {
    closePanel();
    await openLinks(event);
  }

  async function onShowLinks() {
    closePanel(); // before validating: a refused number never leaves another event's panel open
    const id = Number(eventId);
    if (!DIGITS.test(eventId) || id < 1) {
      setError("Enter the event's number, as the Events list shows it.");
      return;
    }
    await run(() => openEvent(id), async () => {});
  }

  async function onAddLink() {
    if (!panel) return;
    const vout = Number(linkVout);
    const sats = satsOf(linkBtc);
    if (!TXID.test(linkTxid)) return setError("A transaction id is 64 lowercase hex characters.");
    if (!DIGITS.test(linkVout)) return setError("Enter the output's number (0 or more).");
    if (sats === null || sats < 1) return setError("Enter the amount the link covers, in BTC.");
    const event = panel.event;
    if (await run(() => addLink(session, event, linkTxid, vout, sats), () => openLinks(event))) {
      setLinkTxid("");
      setLinkVout("");
      setLinkBtc("");
    }
  }

  async function onSetOverride() {
    if (!TXID.test(overrideTxid)) return setError("A transaction id is 64 lowercase hex characters.");
    if (overrideAt === "") return setError("Enter the time to use for the transaction, in UTC.");
    if (await run(() => setBlockTime(session, overrideTxid, utc(overrideAt)))) {
      setOverrideTxid("");
      setOverrideAt("");
    }
  }

  if (!accounts)
    return (
      <section id="tracing">
        <h2>Coin tracing</h2>
        {error ? <p id="tracing-error">{error}</p> : <p>Loading…</p>}
        {error && (
          <button id="tracing-refresh" type="button" onClick={() => void load()}>
            Refresh
          </button>
        )}
      </section>
    );

  const wallets = accounts.tax_accounts.filter((t) => t.kind === "self_custody");
  const startOf = (id: number) => starts.find((s) => s.account === id);

  return (
    <section id="tracing">
      <h2>Coin tracing</h2>
      <button id="tracing-refresh" type="button" disabled={busy} onClick={() => void load()}>
        Refresh
      </button>
      {error && <p id="tracing-error">{error}</p>}

      <h3>Tracking starts</h3>
      <p>
        Each wallet's coins are traced from its tracking start. Coins it received before then draw from the wallet's
        unlinked lots (its recorded acquisitions and withdrawals); coins received after it must be linked to a recorded
        acquisition (a purchase, income, a gift or an inheritance) or withdrawal.
      </p>
      {wallets.length === 0 ? (
        <p>No self-custody wallet yet.</p>
      ) : (
        <table id="tracking-starts">
          <thead>
            <tr>
              <th>Wallet</th>
              <th>Tracking start (UTC)</th>
              <th>Set</th>
            </tr>
          </thead>
          <tbody>
            {wallets.map((w) => {
              const s = startOf(w.id);
              return (
                <tr key={w.id}>
                  <td>
                    {w.name} (account {w.id})
                  </td>
                  <td>{s ? s.start : "none"}</td>
                  <td>
                    <input
                      autoComplete="off" spellCheck={false}
                      type="datetime-local"
                      step={1}
                      aria-label={`Tracking start for ${w.name} (UTC)`}
                      value={startAt[w.id] ?? ""}
                      onChange={(e) => setStartAt({ ...startAt, [w.id]: e.target.value })}
                    />
                    <button
                      type="button"
                      className="set-start"
                      disabled={busy || !startAt[w.id]}
                      onClick={async () => {
                        if (await run(() => setTrackingStart(session, w.id, utc(startAt[w.id] ?? "")))) {
                          setStartAt(({ [w.id]: _, ...rest }) => rest);
                        }
                      }}
                    >
                      Set
                    </button>
                    {s && (
                      <button type="button" className="clear-start" disabled={busy} onClick={() => void run(() => clearTrackingStart(session, w.id))}>
                        Clear
                      </button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}

      <h3>Links</h3>
      <p>
        A link says which wallet output a recorded acquisition or withdrawal arrived in, so its lots travel with that coin.
      </p>
      <fieldset id="links-open" disabled={busy}>
        <legend>An event's links</legend>
        <input autoComplete="off" id="links-event" spellCheck={false} inputMode="numeric" aria-label="Event number" value={eventId} onChange={(e) => setEventId(e.target.value)} />
        <button id="links-show" type="button" onClick={() => void onShowLinks()}>
          Show links
        </button>
      </fieldset>
      {panel && (
        <div id="links-panel">
          <p>Event {panel.event}</p>
          {panel.links.length === 0 ? (
            <p>No links.</p>
          ) : (
            <table id="links">
              <thead>
                <tr>
                  <th>Output</th>
                  <th>BTC</th>
                  <th>By</th>
                  <th>Linked (UTC)</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {panel.links.map((l) => (
                  <tr key={`${l.txid}:${l.vout}`}>
                    <td className="txid">
                      {l.txid}:{l.vout}
                    </td>
                    <td>{btc(l.sats)}</td>
                    <td>{l.source}</td>
                    <td>{l.linked_at}</td>
                    <td>
                      <button
                        type="button"
                        className="remove-link"
                        disabled={busy}
                        onClick={() => void run(() => removeLink(session, panel.event, l.txid, l.vout), () => openLinks(panel.event))}
                      >
                        Remove
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <fieldset id="link-add" disabled={busy}>
            <legend>Add a link</legend>
            <input autoComplete="off" id="link-txid" spellCheck={false} aria-label="Transaction id" value={linkTxid} onChange={(e) => setLinkTxid(e.target.value.trim().toLowerCase())} />
            <input autoComplete="off" id="link-vout" spellCheck={false} inputMode="numeric" aria-label="Output number" value={linkVout} onChange={(e) => setLinkVout(e.target.value)} />
            <input autoComplete="off" id="link-btc" spellCheck={false} inputMode="decimal" aria-label="BTC" value={linkBtc} onChange={(e) => setLinkBtc(e.target.value)} />
            <button id="link-add-button" type="button" onClick={() => void onAddLink()}>
              Link
            </button>
          </fieldset>
        </div>
      )}

      <h3>Block-time overrides</h3>
      <p>
        A block's time can be up to two hours off. Where it puts a transaction on the wrong side of another event, you can
        give the transaction another time within two hours of its block's. It sets the transaction's tax date and its
        place among your events; lateness checks still use the block's own time.
      </p>
      {overrides.length === 0 ? (
        <p>No overrides.</p>
      ) : (
        <table id="block-times">
          <thead>
            <tr>
              <th>Transaction</th>
              <th>Time set (UTC)</th>
              <th>Block time now (UTC)</th>
              <th>Set</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {overrides.map((o) => (
              <tr key={o.id}>
                <td className="txid">{o.txid}</td>
                <td>
                  {o.at}
                  {o.not_applying !== null && (
                    <span className="override-stale"> {Object.prototype.hasOwnProperty.call(STALE, o.not_applying) ? STALE[o.not_applying as keyof typeof STALE] : "Not applied: reload."}</span>
                  )}
                </td>
                <td className="override-block-time">{o.block_time ?? "—"}</td>
                <td>{o.made_at}</td>
                <td>
                  <button type="button" className="withdraw-override" disabled={busy} onClick={() => void run(() => withdrawBlockTime(session, o.id))}>
                    Withdraw
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <fieldset id="override-add" disabled={busy}>
        <legend>Override a block time</legend>
        <input autoComplete="off" id="override-txid" spellCheck={false} aria-label="Transaction id" value={overrideTxid} onChange={(e) => setOverrideTxid(e.target.value.trim().toLowerCase())} />
        <input autoComplete="off" spellCheck={false} id="override-at" type="datetime-local" step={1} aria-label="Time to use (UTC)" value={overrideAt} onChange={(e) => setOverrideAt(e.target.value)} />
        <button id="override-set" type="button" onClick={() => void onSetOverride()}>
          Override
        </button>
      </fieldset>
    </section>
  );
}
