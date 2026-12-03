// The user's events (PLAN §2, §7, M6): every buy, sale, gift and movement, entered by hand, with its
// choice of lots, and each account's 2025 opening allocation (ADR 0008 §6) with its lots. Amounts are typed as BTC and USD text and never pass through floats; moments are
// entered in UTC. React renders every value as text (T-104); refusals show the app's fixed messages.
import { Fragment, useCallback, useEffect, useRef, useState } from "react";

import {
  type Accounts,
  addEntity,
  addEvent,
  addTaxAccount,
  btc,
  type Choice,
  type EventInput,
  type EventKind,
  getAccounts,
  type OpeningLotInput,
  getEvents,
  identifyLots,
  removeEvent,
  satsOf,
  type StoredEvent,
} from "../api/client";

const KINDS: { kind: EventKind; label: string }[] = [
  { kind: "buy", label: "Buy (exchange)" },
  { kind: "p2p_buy", label: "Buy (peer to peer)" },
  { kind: "income", label: "Income" },
  { kind: "gift_in", label: "Gift received" },
  { kind: "inherit", label: "Inheritance" },
  { kind: "sell", label: "Sell" },
  { kind: "spend", label: "Spend" },
  { kind: "gift_out", label: "Gift given" },
  { kind: "deposit", label: "Deposit to an exchange" },
  { kind: "withdrawal", label: "Withdrawal from an exchange" },
  { kind: "self_transfer", label: "Transfer between wallets" },
  { kind: "opening_allocation_2025", label: "2025 opening allocation" },
];
const OPENING: EventKind = "opening_allocation_2025";
const MOVEMENTS: EventKind[] = ["deposit", "withdrawal", "self_transfer"];
// a gift given's proceeds are 0.00; an opening allocation's basis is its lots'
const NO_USD: EventKind[] = [...MOVEMENTS, "gift_out", OPENING];
const USD = /^-?\d{1,15}(\.\d{1,2})?$/; // the API's USD text: exact cents
const TXID = /^[0-9a-f]{64}$/;
const FEE: EventKind[] = [...MOVEMENTS, "buy"]; // a BTC fee on a sale, spend or gift isn't supported yet
// From 2027 a broker must have the choice (ADR 0008). The tax date is in the user's zone, which this
// view doesn't read yet (#316), so the reminder starts at 2027 in the earliest zone, UTC+14, erring
// towards a reminder.
const BROKER_REMINDER_FROM = "2026-12-31T10:00";
const CHOOSES: EventKind[] = [...MOVEMENTS, "sell", "spend", "gift_out"];

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

const label = (kind: EventKind) => KINDS.find((k) => k.kind === kind)?.label ?? kind;

/** A lot of the opening allocation as typed: BTC and USD text, ISO dates. */
type LotRow = { btc: string; basis: string; acquired: string; inherited: boolean; received: string; loss: string };
const NEW_LOT: LotRow = { btc: "", basis: "", acquired: "", inherited: false, received: "", loss: "" };
const BASIS = /^\d{1,15}(\.\d{1,2})?$/; // a basis is never negative

/** USD text (exact cents, not negative) as whole cents, by integer arithmetic only. */
function centsOf(text: string): bigint {
  const [whole, part = ""] = text.split(".");
  return BigInt(whole) * 100n + BigInt(part.padEnd(2, "0"));
}

const usdText = (cents: bigint) => `${cents / 100n}.${(cents % 100n).toString().padStart(2, "0")}`;

const GENESIS = "2009-01-03"; // no bitcoin was acquired before the genesis block
const MAX_LOTS = 1000; // the API's
const MAX_BODY = 64 * 1024; // the API's JSON body limit (api/security.py)
const MAX_SATS = 2_100_000_000_000_000n;

/** The day before an ISO date, as an ISO date (UTC calendar arithmetic, no clock). */
function dayBefore(day: string): string {
  const d = new Date(`${day}T00:00:00Z`);
  d.setUTCDate(d.getUTCDate() - 1);
  return d.toISOString().slice(0, 10);
}

/** The rows as the API's lots, or the first problem with them. */
function openingLots(rows: LotRow[], made: string): OpeningLotInput[] | string {
  if (rows.length === 0) return "Add at least one lot.";
  const out: OpeningLotInput[] = [];
  for (const [i, r] of rows.entries()) {
    const n = i + 1;
    const sats = satsOf(r.btc);
    if (sats === null) return `Lot ${n}: enter its BTC, such as 0.015.`;
    if (!BASIS.test(r.basis.trim())) return `Lot ${n}: enter its USD basis, such as 1250.50, without $ or commas.`;
    if (r.acquired === "" || r.acquired < GENESIS || r.acquired >= "2025-01-01")
      return `Lot ${n}: enter when it was acquired, from ${GENESIS} (the first block) and before 2025.`;
    if (r.received !== "" && (r.received < r.acquired || r.received >= "2025-01-01"))
      return `Lot ${n}: a gift is received on or after the donor acquired it, and before 2025.`;
    if (r.loss.trim() !== "") {
      if (r.received === "") return `Lot ${n}: a loss basis is a gift's: enter when it was received.`;
      if (!BASIS.test(r.loss.trim()) || centsOf(r.loss.trim()) >= centsOf(r.basis.trim()))
        return `Lot ${n}: a loss basis is the value at the gift, below the donor's basis.`;
    }
    // storage's rule: the allocation (as a UTC date) is at most a day before the lot reached the user
    if (dayBefore(r.received === "" ? r.acquired : r.received) > made.slice(0, 10))
      return `Lot ${n}: the allocation is dated before you had this lot. Check its dates, or when you made the allocation.`;
    out.push({
      sats,
      basis: r.basis.trim(),
      acquired: r.acquired,
      always_long: r.inherited,
      received: r.received === "" ? null : r.received,
      loss_basis: r.loss.trim() === "" ? null : r.loss.trim(),
    });
  }
  return out;
}

/** A choice of lots typed one per line as `lot BTC`; null if a line isn't one. */
function choicesOf(text: string): Choice[] | null {
  const lines = text.split("\n").map((l) => l.trim()).filter((l) => l !== "");
  const out: Choice[] = [];
  for (const line of lines) {
    const [lot, amount, extra] = line.split(/\s+/);
    const sats = amount === undefined ? null : satsOf(amount);
    if (lot === undefined || sats === null || extra !== undefined) return null;
    out.push({ lot, sats });
  }
  return out;
}

export function Events({ session }: { session: string }) {
  const [accounts, setAccounts] = useState<Accounts | null>(null);
  const [events, setEvents] = useState<StoredEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [kind, setKind] = useState<EventKind>("buy");
  const [account, setAccount] = useState("");
  const [to, setTo] = useState("");
  const [at, setAt] = useState("");
  const [amount, setAmount] = useState("");
  const [usd, setUsd] = useState("");
  const [fee, setFee] = useState("");
  const [note, setNote] = useState("");
  const [txid, setTxid] = useState("");
  const [valuationSource, setValuationSource] = useState("");
  const [fmv, setFmv] = useState("");
  const [donorDate, setDonorDate] = useState("");
  const [alwaysLong, setAlwaysLong] = useState(false);
  const [missingBasis, setMissingBasis] = useState("");
  const [missingDate, setMissingDate] = useState("");
  const [method, setMethod] = useState("");
  const [lotRows, setLotRows] = useState<LotRow[]>([{ ...NEW_LOT }]);
  const [choosing, setChoosing] = useState<number | null>(null);
  // a new exchange account (#319): its exchange, whether it issues Form 1099-DA, and who picks its lots
  const [exchange, setExchange] = useState("");
  const [exchangeAccount, setExchangeAccount] = useState("");
  const [issues1099da, setIssues1099da] = useState(false);
  const [byHand, setByHand] = useState(false);
  const [lots, setLots] = useState("");

  // each load takes a number; only the latest one's answer is used, so a slow earlier load never
  // overwrites what a later one (after an add or remove) showed
  const loads = useRef(0);
  const load = useCallback(async () => {
    const mine = ++loads.current;
    try {
      const [acc, ev] = await Promise.all([getAccounts(session), getEvents(session)]);
      if (mine !== loads.current) return;
      setAccounts(acc);
      setEvents(ev.events);
      setError(null);
    } catch (e) {
      if (mine === loads.current) setError(message(e));
    }
  }, [session]);

  useEffect(() => {
    void load();
  }, [load]);

  async function run(action: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await action();
      await load();
      return true;
    } catch (e) {
      setError(message(e));
      return false;
    } finally {
      setBusy(false);
    }
  }

  // An exchange account (#319): the exchange as an entity, reused when one of that name exists, and a
  // custodial account at it. Without it a fresh install can't enter a deposit, withdrawal or exchange sale.
  // Names are unique among entities and among accounts, so a clash is named here before anything is sent.
  async function onAddExchange() {
    const name = exchange.trim();
    const accountName = exchangeAccount.trim() === "" ? name : exchangeAccount.trim();
    if (name === "") return setError("Enter the exchange's name.");
    if (accounts?.tax_accounts.some((t) => t.name === accountName))
      return setError(`An account named "${accountName}" exists already. Give this one another account name.`);
    const known = accounts?.entities.find((e) => e.name === name);
    if (known && known.kind !== "exchange")
      return setError(`"${name}" is already the name of something that isn't an exchange. Use another name.`);
    const done = await run(async () => {
      try {
        const entity = known ? known.id : (await addEntity(session, name, "exchange")).id;
        await addTaxAccount(session, accountName, "custodial", entity, !byHand, issues1099da);
      } catch (e) {
        await load(); // an exchange made before the account was refused is then reused on the next try
        throw e;
      }
    });
    if (done) {
      setExchange("");
      setExchangeAccount("");
      setIssues1099da(false);
      setByHand(false);
    }
  }

  /** The 2025 opening allocation: its account, when the user made it, the method they state and its lots;
   * its sats and basis are its lots' (ADR 0008 §6). */
  async function onAddOpening() {
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(at) || at.slice(0, 10) < GENESIS)
      return setError("Enter when you made the allocation, in UTC.");
    if ([...note.trim()].length > 2000) return setError("Keep the note to 2000 characters or fewer.");
    if (method.trim() === "") return setError("Say how you allocated the basis: the method you used.");
    if ([...method.trim()].length > 500) return setError("Keep the method to 500 characters or fewer.");
    if (lotRows.length > MAX_LOTS) return setError(`Enter at most ${MAX_LOTS} lots in one allocation.`);
    const parsed = openingLots(lotRows, at);
    if (typeof parsed === "string") return setError(parsed);
    const total = parsed.reduce((sum, l) => sum + BigInt(l.sats), 0n);
    if (total > MAX_SATS) return setError("The lots add up to more than 21 million BTC. Check their amounts.");
    const basis = parsed.reduce((sum, l) => sum + centsOf(l.basis), 0n);
    if (basis >= 10n ** 17n) return setError("The lots' basis adds up to more than the app can store. Check their amounts.");
    const event: EventInput = {
      kind: OPENING,
      account: Number(account),
      at: `${at.length === 16 ? `${at}:00` : at}Z`,
      sats: Number(total), // at most 21 million BTC: an exact integer
      usd: usdText(basis),
      method: method.trim(),
      lots: parsed,
      note: note.trim() === "" ? null : note.trim(),
    };
    if (new TextEncoder().encode(JSON.stringify(event)).length > MAX_BODY)
      return setError("This allocation has too many lots to send at once. Fold lots of the same date and basis together.");
    if (await run(() => addEvent(session, event))) {
      setMethod("");
      setLotRows([{ ...NEW_LOT }]);
      setNote("");
    }
  }

  const setLot = (i: number, change: Partial<LotRow>) =>
    setLotRows((rows) => rows.map((r, j) => (j === i ? { ...r, ...change } : r)));

  async function onAdd() {
    if (kind === OPENING) return onAddOpening();
    const sats = satsOf(amount);
    const feeSats = !FEE.includes(kind) || fee.trim() === "" || /^0+(\.0{1,8})?$/.test(fee.trim()) ? 0 : satsOf(fee);
    if (sats === null || feeSats === null) return setError("Enter BTC amounts such as 0.015.");
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(at)) return setError("Enter when it happened, in UTC.");
    if (kind === "withdrawal" && (missingBasis.trim() !== "" || missingDate !== "")) {
      if (!USD.test(missingBasis.trim()) || missingDate === "")
        return setError("For sats the account has no lots for, enter both their USD basis and when they were acquired.");
    }
    if (MOVEMENTS.includes(kind) && to === "") return setError("Choose the account it went to.");
    if (!NO_USD.includes(kind) && usd.trim() !== "" && !USD.test(usd.trim()))
      return setError("Enter USD amounts such as 1250.50, without $ or commas.");
    if (!NO_USD.includes(kind) && kind !== "gift_in" && usd.trim() === "") return setError("Enter the USD amount.");
    if (kind === "gift_in" && (!USD.test(fmv.trim()) || donorDate === ""))
      return setError("Enter the gift's USD value and when the donor acquired it.");
    // the on-chain transaction the event was, if any: every event leaving a coin-traced wallet (a sale, spend,
    // gift given, deposit or self-transfer) must name it, so its lots follow the coins (ADR 0041)
    const tx = txid.trim().toLowerCase();
    if (tx !== "" && !TXID.test(tx)) return setError("A transaction id is 64 hex characters.");
    // sent only with a kind that has a USD amount; a hidden one left from another kind is ignored
    const source = NO_USD.includes(kind) ? "" : valuationSource.trim();
    // the API counts characters, not UTF-16 units
    if ([...source].length > 200) return setError("Keep the valuation source to 200 characters or fewer.");
    const event: EventInput = {
      kind,
      account: Number(account),
      at: `${at.length === 16 ? `${at}:00` : at}Z`, // seconds kept when given
      sats,
      usd: kind === "gift_out" ? "0.00" : NO_USD.includes(kind) || usd.trim() === "" ? null : usd.trim(),
      to: MOVEMENTS.includes(kind) ? Number(to) : null,
      fee_sats: feeSats,
      note: note.trim() === "" ? null : note.trim(),
      txid: tx === "" ? null : tx,
      valuation_source: source === "" ? null : source,
      // a gift received's USD amount is the donor's basis; empty means unknown, which blocks reports
      ...(kind === "gift_in" ? { fmv: fmv.trim(), donor_acquired: donorDate, donor_always_long: alwaysLong } : {}),
      // a withdrawal of sats its account has no lots for names their basis and date (PLAN §7)
      ...(kind === "withdrawal" && missingBasis.trim() !== ""
        ? { missing_basis: missingBasis.trim(), missing_acquired: missingDate }
        : {}),
    };
    if (await run(() => addEvent(session, event))) {
      setAmount("");
      setUsd("");
      setFee("");
      setNote("");
      setTxid("");
      setValuationSource("");
      setFmv("");
      setDonorDate("");
      setAlwaysLong(false);
      setMissingBasis("");
      setMissingDate("");
    }
  }

  /** Open the choice panel on `e`, filled with its current choice, so saving unchanged changes nothing. */
  function openChoice(e: StoredEvent) {
    setChoosing(e.id);
    setLots(e.choices.map((c) => `${c.lot} ${btc(c.sats)}`).join("\n"));
  }

  const current = events.find((e) => e.id === choosing);
  // the same lots, however typed: saving them again would re-date the choice (ADR 0008 §3)
  const key = (cs: Choice[]) => cs.map((c) => `${c.lot}:${c.sats}`).sort().join(",");
  const typed = choicesOf(lots);
  const unchanged = current !== undefined && typed !== null && key(typed) === key(current.choices);

  async function onChoose(id: number) {
    const choices = choicesOf(lots);
    if (choices === null) return setError("Enter one lot per line, as its id and BTC amount.");
    if (await run(() => identifyLots(session, id, choices))) setChoosing(null);
  }

  if (!accounts)
    return (
      <section id="events">
        {error ? <p id="events-error">{error}</p> : <p>Loading…</p>}
        {error && (
          <button id="events-refresh" type="button" onClick={() => void load()}>
            Refresh
          </button>
        )}
      </section>
    );
  const name = (id: number | null) => accounts.tax_accounts.find((t) => t.id === id)?.name ?? "";
  // an account whose standing method selects its lots (ADR 0021 §1) shows no lot picker
  const selectsItself = (id: number) => {
    const a = accounts.tax_accounts.find((t) => t.id === id);
    return a !== undefined && a.automatic !== false && (a.standing_method ?? "fifo") === "fifo";
  };
  const custodial = (id: number) => accounts.tax_accounts.find((t) => t.id === id)?.kind === "custodial";
  const options = accounts.tax_accounts.map((t) => (
    <option key={t.id} value={t.id}>
      {t.name}
    </option>
  ));

  return (
    <section id="events">
      <h2>Events</h2>
      <button id="events-refresh" type="button" disabled={busy} onClick={() => void load()}>
        Refresh
      </button>
      {error && <p id="events-error">{error}</p>}
      <fieldset id="new-exchange" disabled={busy}>
        <legend>Add an exchange account</legend>
        <input
          autoComplete="off"
          id="exchange-name"
          aria-label="Exchange"
          placeholder="Exchange name"
          maxLength={200}
          value={exchange}
          onChange={(e) => setExchange(e.target.value)}
        />
        <input
          autoComplete="off"
          id="exchange-account-name"
          aria-label="Account name"
          placeholder="Account name (default: the exchange's)"
          maxLength={200}
          value={exchangeAccount}
          onChange={(e) => setExchangeAccount(e.target.value)}
        />
        <label>
          <input id="exchange-1099da" type="checkbox" checked={issues1099da} onChange={(e) => setIssues1099da(e.target.checked)} />{" "}
          It sends me Form 1099-DA: from 2025, coins spent straight from this account then count as reported to the IRS
          (Form 8949 box H/K, not I/L). Its sales are taken as exchange sales either way: reported (H/K) from 2025, not
          reported (C/F) before. This can't be changed later.
        </label>
        <label>
          <input id="exchange-by-hand" type="checkbox" checked={byHand} onChange={(e) => setByHand(e.target.checked)} /> I choose
          which lots each sale, spend, gift or transfer out uses (otherwise first in, first out)
        </label>
        <button id="exchange-add" type="button" onClick={() => void onAddExchange()}>
          Add
        </button>
      </fieldset>
      <fieldset id="new-event" disabled={busy}>
        <legend>Add an event</legend>
        <select autoComplete="off" id="event-kind" value={kind} onChange={(e) => setKind(e.target.value as EventKind)}>
          {KINDS.map((k) => (
            <option key={k.kind} value={k.kind}>
              {k.label}
            </option>
          ))}
        </select>
        <select autoComplete="off" id="event-account" aria-label="Account" value={account} onChange={(e) => setAccount(e.target.value)}>
          <option value="">Account…</option>
          {options}
        </select>
        {MOVEMENTS.includes(kind) && (
          <select autoComplete="off" id="event-to" aria-label="To account" value={to} onChange={(e) => setTo(e.target.value)}>
            <option value="">To account…</option>
            {options}
          </select>
        )}
        <input
          autoComplete="off"
          id="event-at"
          type="datetime-local"
          step={1}
          aria-label={kind === OPENING ? "When you made the allocation (UTC)" : "When (UTC)"}
          value={at}
          onChange={(e) => setAt(e.target.value)}
        />
        {kind !== OPENING && (
          <input autoComplete="off" id="event-btc" aria-label="BTC" placeholder="BTC" value={amount} onChange={(e) => setAmount(e.target.value)} />
        )}
        {kind === OPENING && (
          <div id="opening">
            <p id="opening-about">
              From 2025 each account's coins carry their own basis. Basis you hadn't tied to a particular account or
              wallet before 2025 may be allocated once, to the coins each account held at the start of 2025 (Rev.
              Proc. 2024-28). Enter the lots you allocated to this account, each with its BTC, basis and the date it was
              acquired. They replace the account's lots on 2025-01-01. Enter when you made the allocation: it counts
              only if made before your first 2025 sale, disposition or transfer of bitcoin, or before the 2025 return's
              due date if that came first; the reports warn if it was later. Allocating more BTC than the account held
              blocks the reports; less leaves the rest with an unknown basis, which blocks them too. You don't need
              this if you already tracked your coins per wallet.
            </p>
            {account !== "" && !custodial(Number(account)) && (
              <p id="opening-traced" className="report-warning">
                This is a coin-traced wallet. The allocation replaces only basis your links didn&apos;t place: the
                wallet&apos;s unplaced pool and the sats its coins drew from it. Coins that trace back to your links keep
                their lots (ADR 0041 §5, ADR 0052). Allocating more BTC than it can replace blocks the reports; a
                shortfall is left with an unknown basis, which blocks them too. So does an allocation that would give
                identical outputs of one transaction different lots.
              </p>
            )}
            <input
              autoComplete="off"
              id="opening-method"
              aria-label="The method you used to allocate the basis"
              placeholder="The method you used (for example: by wallet, oldest basis first)"
              value={method}
              onChange={(e) => setMethod(e.target.value)}
            />
            <table id="opening-lots">
              <thead>
                <tr>
                  <th>Lot</th>
                  <th>BTC</th>
                  <th>Basis (USD)</th>
                  <th>Acquired</th>
                  <th>Inherited</th>
                  <th>Gift received</th>
                  <th>Loss basis (USD)</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {lotRows.map((r, i) => (
                  // rows have no id of their own until saved; their place is their identity here
                  <tr key={i} className="opening-lot">
                    <td>{i + 1}</td>
                    <td>
                      <input autoComplete="off" className="opening-btc" aria-label={`Lot ${i + 1} BTC`} value={r.btc} onChange={(e) => setLot(i, { btc: e.target.value })} />
                    </td>
                    <td>
                      <input autoComplete="off" className="opening-basis" aria-label={`Lot ${i + 1} basis (USD)`} value={r.basis} onChange={(e) => setLot(i, { basis: e.target.value })} />
                    </td>
                    <td>
                      <input autoComplete="off" className="opening-acquired" type="date" aria-label={`Lot ${i + 1} acquired`} value={r.acquired} onChange={(e) => setLot(i, { acquired: e.target.value })} />
                    </td>
                    <td>
                      <input autoComplete="off" className="opening-inherited" type="checkbox" aria-label={`Lot ${i + 1} inherited (always long-term)`} checked={r.inherited} onChange={(e) => setLot(i, { inherited: e.target.checked })} />
                    </td>
                    <td>
                      <input autoComplete="off" className="opening-received" type="date" aria-label={`Lot ${i + 1} gift received (if a gift)`} value={r.received} onChange={(e) => setLot(i, { received: e.target.value })} />
                    </td>
                    <td>
                      <input autoComplete="off" className="opening-loss" aria-label={`Lot ${i + 1} loss basis: the value at the gift, if below the donor's basis`} value={r.loss} onChange={(e) => setLot(i, { loss: e.target.value })} />
                    </td>
                    <td>
                      <button type="button" className="opening-remove-lot" disabled={lotRows.length === 1} onClick={() => setLotRows((rows) => rows.filter((_, j) => j !== i))}>
                        Remove lot
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <button id="opening-add-lot" type="button" disabled={lotRows.length >= MAX_LOTS} onClick={() => setLotRows((rows) => [...rows, { ...NEW_LOT }])}>
              Add a lot
            </button>
          </div>
        )}
        {!NO_USD.includes(kind) && (
          <input
            autoComplete="off"
            id="event-usd"
            aria-label={kind === "gift_in" ? "Donor's basis (USD), empty if unknown" : "USD"}
            placeholder={kind === "gift_in" ? "Donor's basis (USD), empty if unknown" : "USD"}
            value={usd}
            onChange={(e) => setUsd(e.target.value)}
          />
        )}
        {kind === "gift_in" && (
          <>
            <input autoComplete="off" id="event-fmv" aria-label="USD value at the gift" placeholder="USD value at the gift" value={fmv} onChange={(e) => setFmv(e.target.value)} />
            <input autoComplete="off" id="event-donor-date" type="date" aria-label="When the donor acquired it" value={donorDate} onChange={(e) => setDonorDate(e.target.value)} />
            <label>
              <input autoComplete="off" id="event-always-long" type="checkbox" checked={alwaysLong} onChange={(e) => setAlwaysLong(e.target.checked)} />
              The donor's lot was always long-term
            </label>
          </>
        )}
        {kind === "withdrawal" && (
          <>
            <input
              autoComplete="off"
              id="event-missing-basis"
              aria-label="USD basis of sats the account has no lots for (optional)"
              placeholder="Basis of sats without lots (USD, optional)"
              value={missingBasis}
              onChange={(e) => setMissingBasis(e.target.value)}
            />
            <input
              autoComplete="off"
              id="event-missing-date"
              type="date"
              aria-label="When those sats were acquired"
              value={missingDate}
              onChange={(e) => setMissingDate(e.target.value)}
            />
          </>
        )}
        {FEE.includes(kind) && (
          <input autoComplete="off" id="event-fee" aria-label="Fee (BTC)" placeholder="Fee (BTC)" value={fee} onChange={(e) => setFee(e.target.value)} />
        )}
        {!NO_USD.includes(kind) && (
          <input
            autoComplete="off"
            id="event-valuation-source"
            spellCheck={false}
            aria-label={kind === "gift_in" ? "Source of the USD value at the gift (optional)" : "Where the USD value comes from (optional)"}
            placeholder={kind === "gift_in" ? "Source of the value at the gift (optional)" : "USD value's source (optional)"}
            value={valuationSource}
            onChange={(e) => setValuationSource(e.target.value)}
          />
        )}
        {kind !== OPENING && (
        <input
          autoComplete="off"
          id="event-txid"
          spellCheck={false}
          aria-label="Transaction id, if on-chain (optional)"
          placeholder="Transaction id (optional)"
          value={txid}
          onChange={(e) => setTxid(e.target.value)}
        />
        )}
        <input autoComplete="off" id="event-note" aria-label="Note" placeholder="Note" value={note} onChange={(e) => setNote(e.target.value)} />
        <button id="event-add" type="button" disabled={busy || account === ""} onClick={() => void onAdd()}>
          Add
        </button>
      </fieldset>

      <table id="events-list">
        <thead>
          <tr>
            <th>#</th>
            <th>When (UTC)</th>
            <th>Kind</th>
            <th>Account</th>
            <th>BTC</th>
            <th>USD</th>
            <th>Lots chosen</th>
            <th>Transaction</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {events.map((e) => (
            <Fragment key={e.id}>
              <tr>
                <td className="id">{e.id}</td>
                <td>{e.at}</td>
                <td className="kind">{label(e.kind)}</td>
                <td>
                  {name(e.account)}
                  {e.to !== null ? ` → ${name(e.to)}` : ""}
                </td>
                <td className="btc">{btc(e.sats)}</td>
                <td className="usd">{e.usd ?? ""}</td>
                <td className="choices">
                  {e.choices.map((c) => `${c.lot} ${btc(c.sats)}`).join(", ")}
                  {e.identified_at !== null ? ` (chosen ${e.identified_at})` : ""}
                </td>
                <td className="txid">{e.txid ?? ""}</td>
                <td>
                  {CHOOSES.includes(e.kind) && !selectsItself(e.account) && e.missing_basis === null && (
                    <button type="button" className="choose" disabled={busy} onClick={() => openChoice(e)}>
                      Choose lots
                    </button>
                  )}
                  <button type="button" className="remove" disabled={busy} onClick={() => void run(() => removeEvent(session, e.id))}>
                    Remove
                  </button>
                </td>
              </tr>
              {e.kind === OPENING && (
                <tr className="opening-row">
                  <td />
                  <td colSpan={8}>
                    <p className="opening-method">Method stated: {e.method ?? ""}</p>
                    <ul className="opening-listed">
                      {e.lots.map((l) => (
                        <li key={l.lot}>
                          <code>{l.lot}</code>: {btc(l.sats)} BTC, basis {l.basis}, acquired {l.acquired}
                          {l.always_long ? ", inherited (always long-term)" : ""}
                          {l.received !== null ? `, a gift received ${l.received}` : ""}
                          {l.loss_basis !== null ? `, loss basis ${l.loss_basis}` : ""}
                        </li>
                      ))}
                    </ul>
                  </td>
                </tr>
              )}
            </Fragment>
          ))}
        </tbody>
      </table>

      {current !== undefined && (
        <section id="choose-lots">
          <h3>Choose lots for event {current.id}</h3>
          <p>
            One lot per line: its id and the BTC taken from it. A lot's id is the id of the event that acquired it;
            once coins moved into this account, it is that id, then <code>@</code> and the move's id, for each move
            (for example <code>1@5</code>). A lot of a 2025 opening allocation is the allocation's id, then <code>@</code>
            and its number (for example <code>3@2</code>), as listed under it. Leave it empty to use the account's standing method. The app records when you save a change: one made after the event may count
            as late.
          </p>
          {custodial(current.account) && current.at >= BROKER_REMINDER_FROM && (
            <p id="choose-lots-broker">
              From 2027 your broker must have this identification by the time of the sale or withdrawal: tell
              them then, not only this app (ADR 0008).
            </p>
          )}
          <textarea autoComplete="off" id="choose-lots-text" value={lots} onChange={(e) => setLots(e.target.value)} />
          <button
            id="choose-lots-save"
            type="button"
            disabled={busy || unchanged}
            onClick={() => void onChoose(current.id)}
          >
            Save choice
          </button>
          <button id="choose-lots-cancel" type="button" onClick={() => setChoosing(null)}>
            Cancel
          </button>
        </section>
      )}
    </section>
  );
}
