// The sell planner (PLAN §5, M4; ADR 0010): the user's unspent outputs grouped by doxx set, the
// identity-knowing entities that can link them, each link with its certainty and where it comes from.
// Known links only: a coin with no known link is labelled so, never "private" or "clean", under a
// persistent note (T-505). Whatever the plan can't see is said prominently, so a missing link is never
// silent (T-511). Each coin's basis and holding period, for a sale today (the date in the time zone tax
// dates are taken in, which the server picks and the view names), come from the holdings report's coins
// (ADR 0041): only coin-traced wallets' coins carry lots, so a coin without any says so; a blocked or
// refused report shows no figures at all, never made-up ones; and figures resting on choices the reports
// warn about (stale or late choices, automatic mode, a stopped replay) say so (T-508).
// The user's overrides (ADR 0010: manual overrides persist): a link can be removed from a coin ("they
// can't link this", asked first for a certain link), which also takes it off the coins it would have
// passed on to, or added or confirmed ("they can link this"), certain, which then propagates; each is
// listed with an undo, and the links a removal kept off are listed, and named on each coin they were
// kept off, whose group heading says so: none is lost without a word (T-511).
// React renders every value as text (T-104); the plan is fetched from the same origin only.
import { useCallback, useEffect, useRef, useState } from "react";

import {
  btc,
  type Entity,
  getAccounts,
  type DoxxGroup,
  type DoxxLink,
  type DoxxReason,
  getHoldingsToday,
  getSellPlan,
  type HeldCoin,
  type HoldingsReport,
  isBlocked,
  type Plan,
  type PlannedCoin,
  type Report,
  type Point,
  setDoxxOverride,
  withdrawDoxxOverride,
} from "../api/client";

/** What a coin's row may change: the user's override for one owner, then the plan is reloaded. */
type Edit = (coin: Point, entity: number, present: boolean) => void;

/** The links the user's removals kept off each coin, by outpoint (T-511). */
type Removed = Map<string, DoxxLink[]>;

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

const REASONS: Record<DoxxReason, string> = {
  paid_to: "spent in a payment to them",
  change_of: "the output of a transaction they can link (a payment to them, or coins they can link)",
  received_from: "received from them, as you recorded",
  address_reuse: "at an address that holds a coin they can link",
  cluster_backward: "spent together with a coin they can link",
  manual: "set by you",
};

const WHY: Record<string, string> = {
  not_identity: "this entity doesn't know your identity, so it can't link coins",
  not_owned: "the coin isn't one of yours",
};

/** Each coin's lots on the date the server took as today, by outpoint, and whether the report warns
 * about the choices they rest on; or why there are none to show. */
type Held =
  | { on: string; coins: Map<string, HeldCoin[]>; warned: boolean }
  | { blocked: true }
  | { error: string }
  | { changed: "data" | "read" }; // the two reads differ, or the first one failed (#585)

const term = (long: boolean) => (long ? "long-term" : "short-term");

/** A coin's basis and holding period if sold on `held.on`, one line per lot on it. */
function Basis({ coin, held }: { coin: Point; held: Held | null }) {
  if (held === null) return <span className="planner-basis-loading">Loading…</span>;
  if (!("coins" in held)) return <span className="planner-basis-hidden">Not shown (see the notice above)</span>;
  const parts = held.coins.get(point(coin)) ?? [];
  // the plan doesn't say which wallet holds a coin: only coin-traced wallets' coins carry lots. The
  // holdings read before and after the plan carry one input hash (#551), but the hash doesn't cover all
  // the chain data the plan reads (#460), so a traced coin too may be missing from these holdings
  if (parts.length === 0)
    return (
      <span className="planner-basis-none">No lots found on this coin (only coin-traced wallets&apos; coins have them)</span>
    );
  return (
    <ul className="planner-basis">
      {parts.map((c) => (
        <li key={c.lot}>
          ${c.basis} basis, {term(c.long_term)} ({c.loss_basis === null ? "acquired" : "held from, the donor's"}{" "}
          {c.acquired}, lot {c.lot}
          {parts.length > 1 ? `, ${btc(c.sats)} BTC` : ""})
          {c.loss_basis !== null &&
            c.loss_long_term !== null &&
            `; a gift: $${c.loss_basis} loss basis, ${term(c.loss_long_term)}`}
        </li>
      ))}
    </ul>
  );
}

const point = (p: Point) => `${p.txid}:${p.vout}`;

/** A list of ids that may be long: its count in the summary, the ids when opened. */
function Listed({ id, items, children }: { id: string; items: (string | number)[]; children: string }) {
  return (
    <li id={id} className="planner-notice">
      {children}
      <details>
        <summary>{items.length === 1 ? "1 item" : `${items.length} items`}</summary>
        <ul>
          {items.map((t) => (
            <li key={String(t)} className="txid">
              {t}
            </li>
          ))}
        </ul>
      </details>
    </li>
  );
}

function Link({
  link,
  name,
  onRemove,
}: {
  link: DoxxLink;
  name: (id: number) => string;
  onRemove: (() => void) | null;
}) {
  const certain = link.confidence === "certain";
  return (
    <li className={certain ? "planner-link planner-certain" : "planner-link planner-inferred"}>
      <span className="planner-confidence">{certain ? "Certain" : "Inferred"}</span> {name(link.entity)}:{" "}
      {REASONS[link.reason] ?? link.reason}
      {link.heuristic && <span className="planner-heuristic"> (common-input heuristic: a suggestion, not a fact)</span>}
      {!certain && !link.heuristic && (
        <span className="planner-heuristic"> (passed on through a transaction you flagged as mixing)</span>
      )}
      {link.txid !== null && (
        <>
          {" "}
          — transaction <span className="txid">{link.txid}</span>
        </>
      )}
      {link.source !== null && (
        <>
          {" "}
          — from coin <span className="txid">{point(link.source)}</span>
        </>
      )}
      {onRemove !== null && (
        <>
          {" "}
          <button type="button" className="planner-remove-link" onClick={onRemove}>
            They can't link this
          </button>
        </>
      )}
    </li>
  );
}

/** A group's heading (T-504, T-505): an entity is "known" for a coin only where that coin's link to it is
 * certain. A group can mix certain and inferred coins (it is formed by entity set alone), so a mixed entity
 * says how many of its coins are certain; one linked only by inferred links (a heuristic, or through a
 * mixing transaction) "may" know. An empty set is "no known link", qualified whenever the plan says links
 * may be missing: incomplete coverage, or transactions or withdrawals it couldn't follow (T-511). Any
 * group holding a coin the user removed a link from says so (T-511). */
function heading(g: DoxxGroup, plan: Plan, name: (id: number) => string, removed: Removed): string {
  if (g.entities.length === 0) {
    const followed =
      plan.uncached.length === 0 &&
      plan.partial.length === 0 &&
      plan.unmatched_events.length === 0 &&
      plan.withdrawals_without_txid.length === 0;
    // a coin whose links the user removed isn't "no known link" on the rules' word (T-511)
    const base = g.utxos.some((u) => removed.has(point(u)))
      ? "No known link after your removals (see each coin)"
      : "No known link";
    return plan.complete && followed && g.utxos.every((u) => u.complete)
      ? base
      : `${base} (this plan may be missing links: see the notices above)`;
  }
  const total = g.utxos.length;
  const known: string[] = [];
  const maybe: string[] = [];
  for (const e of g.entities) {
    const sure = g.utxos.filter((u) => u.links.some((l) => l.entity === e && l.confidence === "certain")).length;
    if (sure === total) known.push(name(e));
    else if (sure > 0) known.push(`${name(e)} (certain for ${sure} of ${total} coins; inferred for the rest)`);
    else maybe.push(name(e));
  }
  const parts: string[] = [];
  if (known.length > 0) parts.push(`Known to: ${known.join(", ")}`);
  if (maybe.length > 0) parts.push(`May be known to (inferred only): ${maybe.join(", ")}`);
  // a set that lost an owner to the user's removal reads as the whole set otherwise (T-511)
  if (g.utxos.some((u) => removed.has(point(u)))) parts.push("after your removals (see each coin)");
  return parts.join("; ");
}

function Coin({
  coin,
  name,
  identities,
  edit,
  removed,
  held,
}: {
  coin: PlannedCoin;
  name: (id: number) => string;
  identities: Entity[];
  edit: Edit | null;
  removed: DoxxLink[];
  held: Held | null;
}) {
  // an owner linked only by inferred links can still be added: that confirms it, certain (T-504)
  const linked = new Set(coin.links.filter((l) => l.confidence === "certain").map((l) => l.entity));
  const addable = identities.filter((e) => !linked.has(e.id));
  const [adding, setAdding] = useState("");
  return (
    <tr>
      <td className="txid planner-outpoint">{point(coin)}</td>
      <td className="address">{coin.address ?? coin.script}</td>
      <td className="sats">{btc(coin.sats)}</td>
      <td>block {coin.height}</td>
      <td>
        <Basis coin={coin} held={held} />
      </td>
      <td>
        {!coin.complete && (
          <p className="planner-coin-incomplete">
            Its address isn't fully scanned: it may since be spent, and links may be missing.
          </p>
        )}
        {coin.links.length === 0 ? (
          <span className="planner-no-link">{removed.length > 0 ? "No known link after your removals" : "No known link"}</span>
        ) : (
          <ul className="planner-links">
            {coin.links.map((l) => (
              <Link
                key={`${l.entity}:${l.reason}:${l.txid}:${l.source ? point(l.source) : ""}`}
                link={l}
                name={name}
                // a manual link is the user's own: undone from the overrides list, not removed here
                onRemove={
                  edit === null || l.reason === "manual"
                    ? null
                    : () => {
                        // a certain link is a fact the app knows: removing it is asked first (T-511)
                        if (
                          l.confidence !== "certain" ||
                          window.confirm(
                            `${name(l.entity)} is certain to be able to link this coin (${REASONS[l.reason] ?? l.reason}). ` +
                              "Remove the link here and from the coins it passes on to?",
                          )
                        )
                          edit(coin, l.entity, false);
                      }
                }
              />
            ))}
          </ul>
        )}
        {removed.length > 0 && (
          <ul className="planner-removed">
            {removed.map((l) => (
              <li key={`${l.entity}:${l.reason}:${l.txid}:${l.source ? point(l.source) : ""}`}>
                Removed by you: {name(l.entity)} ({l.confidence}, {REASONS[l.reason] ?? l.reason})
              </li>
            ))}
          </ul>
        )}
        {edit !== null && addable.length > 0 && (
          <p className="planner-add-link">
            <select aria-label="Who can link this coin" value={adding} onChange={(e) => setAdding(e.target.value)}>
              <option value="">Someone else can link this (or confirm an inferred link)…</option>
              {addable.map((e) => (
                <option key={e.id} value={String(e.id)}>
                  {e.name}
                </option>
              ))}
            </select>{" "}
            <button
              type="button"
              disabled={adding === ""}
              onClick={() => {
                edit(coin, Number(adding), true);
                setAdding("");
              }}
            >
              Add the link
            </button>
          </p>
        )}
      </td>
    </tr>
  );
}

function Notices({ plan, name }: { plan: Plan; name: (id: number) => string }) {
  const addresses = new Map(plan.groups.flatMap((g) => g.utxos).map((u) => [u.script, u.address] as const));
  return (
    <ul id="planner-notices">
      {(!plan.complete || plan.incomplete.length > 0) && (
        <li id="planner-incomplete" className="planner-notice">
          {plan.incomplete.length > 0
            ? "This plan doesn't cover every address yet: links may be missing."
            : "This plan isn't complete yet (see the sync status): links may be missing."}
          {plan.incomplete.length > 0 && (
            <details>
              <summary>
                {plan.incomplete.length === 1
                  ? "1 address isn't scanned through the last sync"
                  : `${plan.incomplete.length} addresses aren't scanned through the last sync`}
              </summary>
              <ul>
                {plan.incomplete.map((s) => (
                  <li key={s} className="txid">
                    {addresses.get(s) ?? s}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </li>
      )}
      {plan.catching_up && (
        <li id="planner-catching-up" className="planner-notice">
          A sync is running: newer blocks aren't counted yet.
        </li>
      )}
      {plan.uncached.length > 0 && (
        <Listed id="planner-uncached" items={plan.uncached}>
          Some transactions aren't held whole in the cache (open them in the graph to fetch them): links through
          them may be missing.
        </Listed>
      )}
      {plan.partial.length > 0 && (
        <Listed id="planner-partial" items={plan.partial}>
          Some cached transactions lack a coin one of their inputs spent: links through them may be missing.
        </Listed>
      )}
      {plan.detected_mixes.length > 0 && (
        <Listed id="planner-detected-mixes" items={plan.detected_mixes}>
          Some transactions nobody has marked look like CoinJoins (several outputs of one value, and others'
          coins spent alongside yours). This plan doesn't count them as mixing until you mark one in the graph,
          so links through them keep their certainty.
        </Listed>
      )}
      {plan.unmatched_events.length > 0 && (
        <Listed id="planner-unmatched" items={plan.unmatched_events}>
          Some recorded withdrawals (by event number) pay none of their wallet's coins, so they link nothing: check
          their transaction ids.
        </Listed>
      )}
      {plan.withdrawals_without_txid.length > 0 && (
        <Listed id="planner-no-txid" items={plan.withdrawals_without_txid}>
          Some recorded withdrawals (by event number) name no transaction, so their coins aren't linked to the
          exchange: add the transaction id.
        </Listed>
      )}
      {plan.unresolved.length > 0 && (
        <li id="planner-unresolved" className="planner-notice">
          Some recorded receipts or overrides couldn't be applied:
          <ul>
            {plan.unresolved.map((u) => (
              <li key={`${u.kind}:${point(u)}:${u.entity}:${u.why}`}>
                {u.kind === "override" ? "Your override for " : "A receipt of "}
                <span className="txid">{point(u)}</span> {u.kind === "override" ? "and" : "from"} {name(u.entity)}:{" "}
                {WHY[u.why] ?? u.why}
              </li>
            ))}
          </ul>
        </li>
      )}
      {plan.suppressed.length > 0 && (
        <li id="planner-suppressed" className="planner-notice">
          Links you removed, and the ones they would have passed on, aren&apos;t counted above:
          <ul>
            {plan.suppressed.map((s) => (
              <li key={`${point(s)}:${s.link.entity}:${s.link.reason}:${s.link.txid}:${s.link.source ? point(s.link.source) : ""}`}>
                <span className="txid">{point(s)}</span>: {name(s.link.entity)} ({s.link.confidence},{" "}
                {REASONS[s.link.reason] ?? s.link.reason})
              </li>
            ))}
          </ul>
        </li>
      )}
    </ul>
  );
}

export function SellPlanner({ session }: { session: string }) {
  const [plan, setPlan] = useState<Plan | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [held, setHeld] = useState<Held | null>(null);
  const loads = useRef(0); // only the latest load's answer is shown, so a slow one never lands on a newer one

  const load = useCallback(async () => {
    const mine = ++loads.current;
    setBusy(true);
    setError(null);
    setHeld(null);
    // The bases come from the holdings report on the server's today, a run apart from the plan (#551):
    // the holdings are read before and after the plan, and shown only where both carry one input hash
    // and one date, so nothing the hash covers differs between the two reads (T-503; it doesn't cover all chain data,
    // #460, and a change undone in between isn't seen). Each request starts once the one before has
    // answered. The previous plan stays, without figures, until the new one arrives; its bases follow
    // once the second read agrees. A refusal or a blocked run shows no figures, and leaves the plan shown.
    const holdings = () =>
      getHoldingsToday(session).then(
        (r) => ({ ok: r }),
        (e: unknown) => ({ error: message(e) }),
      );
    const before = await holdings();
    if (mine !== loads.current) return; // a newer load asks for its own plan (#585)
    let p: Plan;
    try {
      p = await getSellPlan(session);
    } catch (e) {
      // The API's fixed refusal text; the older plan is dropped, so it is never shown as current.
      if (mine === loads.current) {
        setPlan(null);
        setError(message(e));
        setBusy(false);
      }
      return;
    }
    if (mine !== loads.current) return;
    // shown now, with its bases still loading (held is null): never an older load's figures against it
    setPlan(p);
    const after = await holdings(); // always read: a first read's failure may have passed, so refresh
    if (mine !== loads.current) return;
    let next: Held;
    try {
      // a hash is 64 hex digits, and a reply with figures carries the day they're for (a blocked one has
      // none): a reply of another shape is an error, never agreement (#585)
      const dated = (r: Report<HoldingsReport>): unknown => ("as_of" in r ? r.as_of : null);
      // a calendar day as text, YYYY-MM-DD, that is one (never another kind of value coerced to text), from
      // year 1 on as the server's dates are
      const day = (v: unknown) =>
        typeof v === "string" &&
        /^\d{4}-\d{2}-\d{2}$/.test(v) &&
        !v.startsWith("0000") &&
        !Number.isNaN(Date.parse(`${v}T00:00:00Z`)) &&
        new Date(`${v}T00:00:00Z`).toISOString().slice(0, 10) === v;
      const shape = (r: Report<HoldingsReport>): string | null => {
        const valid = typeof r === "object" && r !== null; // a body of another kind: the fixed text too
        if (!valid || typeof r.input_hash !== "string" || !/^[0-9a-f]{64}$/.test(r.input_hash))
          return "the holdings report carries no valid input hash";
        // a date present is checked, null too; only a blocked reply may have none at all
        if ("as_of" in r ? !day(r.as_of) : !isBlocked(r)) return "the holdings report carries no valid date";
        return null;
      };
      // the second reply's shape first: a failed first read never hides a malformed second one
      const wrong = "error" in after ? null : shape(after.ok);
      let wrongBefore: string | null = null;
      if ("error" in after) next = { error: after.error };
      else if (wrong !== null) next = { error: wrong };
      // the first read failed, the second didn't: blocked has nothing to match to the plan; else refresh
      else if ("error" in before) next = isBlocked(after.ok) ? { blocked: true } : { changed: "read" };
      else if ((wrongBefore = shape(before.ok)) !== null) next = { error: wrongBefore };
      // the date isn't in the hash: reads either side of midnight don't agree either
      else if (before.ok.input_hash !== after.ok.input_hash || dated(before.ok) !== dated(after.ok))
        next = { changed: "data" };
      else if (isBlocked(after.ok)) next = { blocked: true };
      else {
        const r = after.ok;
        const coins = new Map<string, HeldCoin[]>();
        for (const c of r.coins) coins.set(c.outpoint, [...(coins.get(c.outpoint) ?? []), c]);
        // what every report warns about before its figures (T-508, ADR 0040): said here too
        const warned =
          r.stale.length > 0 || r.automatic.length > 0 || r.late.length > 0 || r.replay_stopped !== null;
        next = { on: r.as_of, coins, warned };
      }
    } catch (e) {
      // a reply not of the expected shape shows no figures, and never leaves the view busy
      next = { error: message(e) };
    }
    setHeld(next);
    setBusy(false);
  }, [session]);

  useEffect(() => {
    void load();
  }, [load]);

  // the identity-knowing owners a link can be added for; without them, links can only be removed
  const [identities, setIdentities] = useState<Entity[]>([]);
  useEffect(() => {
    let live = true;
    getAccounts(session)
      .then((a) => {
        if (live) setIdentities(a.entities.filter((e) => e.knows_identity));
      })
      .catch(() => {
        if (live) setIdentities([]);
      });
    return () => {
      live = false;
    };
  }, [session]);

  const [editing, setEditing] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);
  const write = async (change: () => Promise<unknown>) => {
    setEditing(true);
    setEditError(null);
    try {
      await change();
    } catch (e) {
      setEditError(message(e)); // the API's fixed refusal text
    } finally {
      await load(); // whatever happened, show what is stored now
      setEditing(false); // only once the plan on screen is the stored one
    }
  };
  const edit: Edit | null = editing
    ? null
    : (coin, entity, present) =>
        void write(() => setDoxxOverride(session, { txid: coin.txid, vout: coin.vout }, entity, present));

  const names = new Map<number, string>([...identities, ...(plan?.entities ?? [])].map((e) => [e.id, e.name]));
  const name = (id: number) => names.get(id) ?? `entity ${id}`;
  const removed: Removed = new Map();
  for (const s of plan?.suppressed ?? []) removed.set(point(s), [...(removed.get(point(s)) ?? []), s.link]);

  return (
    <section id="sell-planner">
      <h2>Sell planner</h2>
      <p id="planner-note" className="planner-note">
        Known links only: who can tie each coin to you from your records and the cached chain data. Chain-analysis
        firms use more (amounts, timing, change detection, data from outside the chain), so a coin with no known link
        may still be linked to you.
      </p>
      <p id="planner-as-of">
        {plan === null
          ? ""
          : plan.as_of === null
            ? "No sync has finished yet."
            : `As of block ${plan.as_of.height}.`}
      </p>
      <button id="planner-refresh" type="button" disabled={busy} onClick={() => void load()}>
        Refresh
      </button>
      {error !== null && <p id="planner-error">{error}</p>}
      {editError !== null && <p id="planner-edit-error">{editError}</p>}
      {plan === null && error === null && <p>Loading…</p>}
      {plan !== null && (
        <>
          <Notices plan={plan} name={name} />
          {held !== null && "blocked" in held && (
            <p id="planner-basis-blocked" className="planner-notice">
              Basis and holding period aren&apos;t shown: the reports are blocked. The Reports view says why.
            </p>
          )}
          {held !== null && "changed" in held && (
            <p id="planner-basis-changed" className="planner-notice">
              {held.changed === "read"
                ? "Basis and holding period aren't shown: the holdings couldn't be read before the plan loaded, so they can't be matched to it. Refresh to see them."
                : "Basis and holding period aren't shown: your data changed while the plan loaded (a sync, most likely, or the date). Refresh to see them."}
            </p>
          )}
          {held !== null && "error" in held && (
            <p id="planner-basis-error" className="planner-notice">
              Basis and holding period couldn&apos;t be loaded: {held.error}
            </p>
          )}
          {held !== null && "coins" in held && (
            <p id="planner-basis-note">
              Basis and term are for a sale on {held.on}, from each coin&apos;s lots (coin-traced wallets only).
            </p>
          )}
          {held !== null && "coins" in held && held.warned && (
            <p id="planner-basis-warned" className="planner-notice">
              These figures rest on lot choices the reports warn about (stale or late choices, automatic mode, or a
              stopped replay). The Reports view lists them.
            </p>
          )}
          {plan.groups.length === 0 && (
            <p id="planner-empty">
              {plan.complete
                ? "No unspent outputs as of the last sync."
                : "No unspent outputs found so far: this plan doesn't cover everything yet, so there may be some."}
            </p>
          )}
          {plan.groups.map((g) => (
            <section key={g.entities.join(",") || "none"} className="planner-group">
              <h3 className="planner-set">{heading(g, plan, name, removed)}</h3>
              <p className="planner-group-total">
                {btc(g.sats)} BTC in {g.utxos.length === 1 ? "1 output" : `${g.utxos.length} outputs`}
              </p>
              <table className="planner-utxos">
                <thead>
                  <tr>
                    <th>Output</th>
                    <th>Address</th>
                    <th>BTC</th>
                    <th>Confirmed</th>
                    <th>Basis and term</th>
                    <th>Links</th>
                  </tr>
                </thead>
                <tbody>
                  {g.utxos.map((u) => (
                    <Coin
                      key={point(u)}
                      coin={u}
                      name={name}
                      identities={identities}
                      edit={edit}
                      removed={removed.get(point(u)) ?? []}
                      held={held}
                    />
                  ))}
                </tbody>
              </table>
            </section>
          ))}
          {plan.overrides.length > 0 && (
            <section id="planner-overrides">
              <h3>Your overrides</h3>
              <p>These answers are yours and stay until you undo them; the rules don&apos;t change them.</p>
              <ul>
                {plan.overrides.map((o) => (
                  <li key={o.id}>
                    <span className="txid">{point(o)}</span>:{" "}
                    {o.present ? `${name(o.entity)} can link it` : `${name(o.entity)} can't link it`} (set {o.made_at}){" "}
                    <button
                      type="button"
                      className="planner-undo-override"
                      disabled={editing}
                      onClick={() => void write(() => withdrawDoxxOverride(session, o.id))}
                    >
                      Undo
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {plan.suggestions.length > 0 && (
            <section id="planner-suggestions">
              <h3>Suggestions</h3>
              <p>
                These coins were paid by a transaction spending a coin of someone who knows your identity, but no
                event records the receipt, so they aren't linked above. Record the event if it's right.
              </p>
              <ul>
                {plan.suggestions.map((s) => (
                  <li key={`${point(s)}:${s.entity}`}>
                    <span className="txid">{point(s)}</span> may be from {name(s.entity)} (transaction{" "}
                    <span className="txid">{s.from_txid}</span>)
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </section>
  );
}
