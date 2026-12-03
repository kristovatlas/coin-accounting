// The tax year's reports (PLAN §8, M7): Form 8949, income, the year summary, the lots held at year end
// and the audit trail. Each route builds its report from its own ledger run, so the view compares the
// five input hashes and warns when an edit landed between them. Every report shows, before its
// figures, each stale choice's warning and the method used instead (ADR 0044, T-508), the late
// warnings and a stopped replay, ADR 0040's position (a blocked report's too), and its envelope: the
// app version, rule set, settings, input hash and its format, and the unsupported list (T-503, T-507).
// A blocked report shows what blocks it instead of figures. React renders every value as text (T-104);
// USD amounts are the API's exact-cent text, shown as given, and sats go through `btc`'s integer
// arithmetic.
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
// Exports (ADR 0045, architecture §6): each built report can be saved to the data directory's exports
// folder, on the volume, or downloaded; a download first warns that the browser saves it outside the
// volume, usually in plain Downloads (T-108, R-5), and goes ahead only when the user confirms.

import {
  type AuditTrail,
  type Blocking,
  btc,
  type Built,
  downloadExport,
  type ExportFormat,
  type ExportWhich,
  type Envelope,
  type Form8949,
  getAuditTrail,
  saveExport,
  getHoldingsReport,
  getIncomeReport,
  getReport8949,
  getSummaryReport,
  type HoldingsReport,
  type IncomeSummary,
  isBlocked,
  type Late,
  type Movement,
  type OpeningDiffers,
  type Part,
  type Pick,
  type Report,
  type Term,
  type YearSummary,
} from "../api/client";

// The years with a rule set (tax/rules FIRST_YEAR to LAST_YEAR); the API refuses any other.
const YEARS = Array.from({ length: 2026 - 2013 + 1 }, (_, i) => String(2026 - i));

type Loaded = {
  year: string;
  f8949: Report<Form8949>;
  income: Report<IncomeSummary>;
  summary: Report<YearSummary>;
  holdings: Report<HoldingsReport>;
  trail: Report<AuditTrail>;
};

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

const METHODS: Record<string, string> = {
  fifo: "FIFO",
  specific_identification: "your choice of lots (specific identification)",
  coins: "the coins spent",
};
const method = (m: string | null) => (m === null ? "" : (METHODS[m] ?? m));
const picks = (p: Pick[]) => p.map((x) => `${x.lot} (${btc(x.sats)} BTC)`).join(", ");
const term = (long: boolean) => (long ? "long-term" : "short-term");
/** A part's own figures: its acquisition date, sats and basis, and its proceeds and term when sent. */
const figures = (x: Part) =>
  `${btc(x.sats)} BTC acquired ${x.acquired}, basis ${x.basis}` +
  (x.proceeds !== undefined ? `, proceeds ${x.proceeds}` : "") +
  (x.long_term !== undefined ? `, ${term(x.long_term)}` : "");
const parts = (p: Part[]) => p.map((x) => `${x.lot}: ${figures(x)}`).join("; ");
// A late warning's alternative: by its figures only, since a replay's lot ids can collide with real
// ones (ADR 0040, "Lot ids").
const alternatives = (p: Part[]) => p.map(figures).join("; ");

// A traced spend that can't run in chain order names the other event and the remedy (ADR 0046 §1).
function untraced(event: number, reason: string, other?: number, otherTxid?: string, outputs?: string[]): string {
  // links that over-fill an output with earlier events' links, the first of them `other` (#534): the
  // wrong link may be any of them
  if (reason === "bad_link" && other !== undefined)
    return `Event ${event} can't be traced: its links, with those of earlier events (the first of them event ${other}), claim more of an output than the output holds. One of these events' links is wrong: under Coin tracing, check every event linked to that output against the transaction, and correct the wrong link by removing it and adding the right one.`;
  if (reason === "chain_order" && other !== undefined)
    return `Event ${event} can't run in chain order: its transaction would run after event ${other}, which is recorded at or after its block time (or your override of it), or brings a coin it spends. Correct one of their timestamps, or unlink or correct event ${other}.`;
  if (reason === "chain_date" && other !== undefined)
    return `Event ${event}'s transaction would run after event ${other}'s, which is in a block dated later, so it would take another tax date than its own block's. To keep them in date order, give one of the two transactions a block-time override under Coin tracing, within two hours of its own block's time.`;
  if (reason === "chain_order") // the engine's own check, which names no other event
    return `Event ${event} can't run in chain order: an event of an account its transaction touches is recorded at or after its block time. Correct one of their timestamps, or unlink or correct the other event.`;
  if (reason === "chain_date" && other === undefined) return DATE_PUSHED(`Event ${event}'s transaction`, otherTxid);
  if (reason === "no_transaction")
    return `Event ${event}'s transaction isn't in the chain cache yet, isn't complete there yet, or its place in its block isn't known yet. Sync the chain again. If it stays blocked, check the transaction ID entered for event ${event}, or, if it has links, the transaction they name: to correct an ID, remove the event and add it again; to correct a link, remove the event's links under Coin tracing and add the right one.`;
  if (reason === "override_stale") return OVERRIDE_STALE(`Event ${event}'s transaction`);
  if (reason === "arrival_order" && other !== undefined)
    return `Event ${event} is recorded after its coin's block time, so it must run just before the coin, but that would change its order with event ${other}, of one of its accounts. Correct one of their timestamps (or a block-time override), or unlink or correct event ${other}.`;
  if (reason === "arrival_order" && otherTxid !== undefined)
    return `Event ${event} is recorded after its coin's block time, so it must run just before the coin, but that would change its order with transaction ${otherTxid}, which touches one of its accounts. Correct its timestamp (or a block-time override), or unlink it.`;
  if (reason === "arrival_date")
    return `Event ${event} is recorded after its coin's block time, on a later date, so it can't run before the coin as a linked arrival must. Correct its timestamp to the date of the coin's block (or the block-time override), or unlink it.`;
  if (reason === "opening_identical_outputs")
    return `Event ${event}, the 2025 opening allocation, would give identical outputs of one transaction (the same value and script) different lots${outputs?.length ? ` (${outputs.join(", ")})` : ""}, so which got which would depend only on their order in it (ADR 0041). Change the allocation's lots so those outputs can get the same ones (one lot covering them all, say). If one of them keeps a linked lot another doesn't, no allocation can: correct the links of the coins that transaction spent.`;
  if (reason === "no_txid")
    return `Event ${event} spends from a coin-traced wallet but names no transaction. Remove the event and add it again with its transaction ID (events can't be edited yet).`;
  return `Event ${event} can't be traced: ${reason}` + (other !== undefined ? ` (with event ${other})` : "");
}

// A chain event pushed onto another date by a transaction no stored event names (a received coin's, or an
// unrecorded wallet transaction's), in a block dated later (ADR 0046 §1).
const DATE_PUSHED = (what: string, by?: string) =>
  `${what} would run after ${by !== undefined ? `transaction ${by}` : "a transaction no event records"}, in a block dated later, so it would take another tax date than its own block's. To keep them in date order, give one of the two transactions a block-time override under Coin tracing, within two hours of its own block's time.`;

// A block time override that no longer holds: a reorg moved its transaction to another block, or the
// block's time moved more than two hours from it (ADR 0046 §6). It is neither applied nor dropped.
const OVERRIDE_STALE = (tx: string): string =>
  `${tx} has a block-time override set for a block it is no longer in, or more than two hours from its block's time. Withdraw the override, or set it again for the transaction's current block.`;

// A cached transaction contradicting the sync's rows (T-408): the chain cache shares the data store with
// the user DB, so the text never suggests deleting anything by hand.
const CACHE_DAMAGED = (tx: string): string =>
  `${tx} is cached in a form that contradicts what the chain sync recorded, which syncing again can't mend. There is no in-app fix for a damaged chain cache yet (issue #467); don't delete your data to clear it.`;

// A transaction from outside paying a traced wallet that the run can't pass yet (ADR 0041 §4).
function receivedTx(account: number, txid: string, reason: string, other?: number, otherTxid?: string): string {
  const tx = `Transaction ${txid}, paying wallet account ${account},`;
  if (reason === "no_transaction") return `${tx} isn't in the chain cache yet. Sync the chain again.`;
  if (reason === "override_stale") return OVERRIDE_STALE(tx);
  if (reason === "cache_mismatch")
    return CACHE_DAMAGED(tx);
  if (reason === "unscanned_output")
    return `${tx} also pays the wallet an output the chain scan hasn't recorded: an address added since, or one whose start height is after this block. Sync again, or set that address's start height before this block.`;
  if (reason === "unconfirmed")
    return `${tx} has fewer confirmations than your threshold. Wait for more blocks, then sync again.`;
  if (reason === "other_method")
    return `${tx} pays a wallet whose standing method isn't oldest-first or whole-wallet FIFO, which coin tracing doesn't support yet. Change the wallet's standing method to oldest-first (FIFO).`;
  if (reason === "identical_outputs")
    return `${tx} pays it two outputs of the same value and script, so which one takes which lots can't be told apart. Record one purchase covering these coins and link it to each of them.`;
  if (reason === "chain_order" && other !== undefined)
    return `${tx} can't run in chain order: event ${other}, of an account it pays, is recorded at or after its block time. Correct that event's timestamp.`;
  if (reason === "chain_date" && other !== undefined)
    return `${tx} would run after event ${other}'s transaction, in a block dated later, so it would take another tax date than its own block's. To keep them in date order, give one of the two transactions a block-time override under Coin tracing, within two hours of its own block's time.`;
  if (reason === "chain_date") return DATE_PUSHED(tx, otherTxid);
  return `${tx} can't be traced: ${reason}.`;
}

// A transaction spending a traced wallet's coins that no stored event records, which the run can't pass
// yet (ADR 0041 §2).
function unnamedTx(account: number, txid: string, reason: string, other?: number, otherTxid?: string): string {
  // an unconfirmed one comes from the mempool, whether or not an event records it
  const tx =
    reason === "unconfirmed"
      ? `Transaction ${txid}, spending coins of wallet account ${account},`
      : `Transaction ${txid}, spending coins of wallet account ${account} with no event recording it,`;
  if (reason === "no_transaction") return `${tx} isn't in the chain cache yet. Sync the chain again.`;
  if (reason === "override_stale") return OVERRIDE_STALE(tx);
  if (reason === "cache_mismatch")
    return CACHE_DAMAGED(tx);
  if (reason === "unconfirmed")
    return `${tx} has fewer confirmations than your threshold. Wait for more blocks, then sync again.`;
  if (reason === "other_method")
    return `${tx} spends from a wallet whose standing method isn't oldest-first or whole-wallet FIFO, which coin tracing doesn't support yet. Change the wallet's standing method.`;
  if (reason === "chain_order" && other !== undefined)
    return `${tx} can't run in chain order: event ${other}, of an account it touches, is recorded at or after its block time. Correct that event's timestamp.`;
  if (reason === "chain_date" && other !== undefined)
    return `${tx} would run after event ${other}'s transaction, in a block dated later, so it would take another tax date than its own block's. To keep them in date order, give one of the two transactions a block-time override under Coin tracing, within two hours of its own block's time.`;
  if (reason === "chain_date") return DATE_PUSHED(tx, otherTxid);
  return `${tx} can't be traced: ${reason}.`;
}

// One the engine blocked: a consolidation traces, but anything else no event covers blocks (ADR 0041 §3).
function unrecorded(txid: string, reason: string): string {
  const tx = `Transaction ${txid} spends coins of a coin-traced wallet, and no event records it`;
  if (reason === "unclassified_output")
    return `${tx}: an output pays someone else, or another of your accounts. Record the sale, spend, gift, deposit or self-transfer it made, with this transaction ID.`;
  const shape = UNSUPPORTED[reason];
  if (shape !== undefined)
    return `${tx}, and ${shape}, which coin tracing doesn't support yet (ADR 0041 §3). Recording an event won't unblock it.`;
  return `${tx}, so it can't be traced: ${reason}.`;
}

// Transaction shapes coin tracing doesn't support yet (ADR 0041 §3): no event the user records fixes them.
const UNSUPPORTED: Record<string, string> = {
  shared: "it spends inputs that aren't yours (a coinjoin or other shared transaction)",
  several_accounts: "it spends coins of several of your accounts",
  identical_outputs: "it pays two outputs of the same value and script, whose lots can't be told apart",
  fee_only: "every sat it spends goes to the fee",
};

// A received coin the engine blocked (ADR 0041 §4): the ledger's checks normally catch a crossing first.
function receivedCoin(outpoint: string, reason: string): string {
  if (reason === "unrecorded_receipt")
    return `Coin ${outpoint} was received from outside after its wallet's tracking start, and no recorded purchase or transfer is linked to it. Record where it came from and link it, or move the tracking start, under Coin tracing.`;
  if (reason === "chain_order")
    return `Coin ${outpoint} can't run in chain order: an event of its wallet is recorded at or after its block time. Correct that event's timestamp.`;
  return `Coin ${outpoint} can't be traced: ${reason}.`;
}

// Allocations can't be edited, and a removal is refused while a choice of lots names their lots (ADR 0008 §6).
const REDO = (event: string) =>
  `Allocations can't be edited yet: clear any choice of lots naming ${event === "each" ? "their" : `event ${event}'s`} lots (such as ${event === "each" ? "<id>" : event}@1), remove it under Events, enter it again, then choose its lots again by the new id.`;

// A placeholder lot: a received coin's, the wallet's pool fell short of it (ADR 0041 §4), or an opening
// allocation's, for the sats it left out.
function placeholder(lot: string): string | null {
  const m = /^rx(.+)@@placeholder$/.exec(lot);
  if (m)
    return `Coin ${m[1]}, received before its wallet's tracking start, holds more than the wallet's unlinked lots cover. Link a purchase to it, or enter one.`;
  // a 2025 opening allocation of fewer sats than its account held: the rest is left with no basis (ADR 0008 §6)
  const o = /^(\d+)@@placeholder(@.*)?$/.exec(lot); // also once moved to another account
  return o
    ? `Event ${o[1]}, the 2025 opening allocation, allocates fewer sats than it replaced (in a coin-traced wallet, the sats its coins drew from the pool, its linked coins keeping their lots; otherwise, all the account held at the start of 2025), so the rest has no basis. ${REDO(o[1])}`
    : null;
}

function blocking(b: Blocking): string {
  switch (b.kind) {
    case "missing_lots":
      return `Event ${b.event}: ${btc(b.sats)} BTC (proceeds ${b.proceeds}) has no lots to come from. Enter the purchase or transfer it came from.`;
    case "untraced":
      if ("txid" in b)
        return b.spends === true
          ? unnamedTx(b.account, b.txid, b.reason, b.other, b.other_txid)
          : receivedTx(b.account, b.txid, b.reason, b.other, b.other_txid);
      if ("transaction" in b) return unrecorded(b.transaction, b.reason);
      if ("outpoint" in b) return receivedCoin(b.outpoint, b.reason);
      if ("account" in b && b.reason === "scan_incomplete")
        return `Wallet account ${b.account}'s addresses haven't all been scanned up to the latest block the app knows: the first sync, a newly added address, a wider descriptor window or a catch-up is still under way, so a coin it received might be missing. Let the sync finish, or sync again.`;
      if ("account" in b)
        return b.reason === "mempool_unchecked"
          ? `Wallet account ${b.account}'s unconfirmed transactions couldn't all be checked: the app's check of the node's mempool hasn't covered every one of its addresses yet (it runs after start-up, at each new block and every half minute), or an address has more unconfirmed activity than the check's limit, or the node stopped answering. This clears by itself once a check covers every address; a very busy address's clears once its transactions confirm.`
          : `Wallet account ${b.account} has no tracking start, so the coins it received can't be traced. Set its tracking start under Coin tracing.`;
      return untraced(b.event, b.reason, b.other, b.other_txid, b.outputs);
    case "unknown_basis":
      return placeholder(b.lot) ?? `Lot ${b.lot} has an unknown basis. Enter the basis.`;
    case "reorged":
      return "txid" in b
        ? `Transaction ${b.txid}, which paid or spent coins of your wallets or is linked to a purchase or transfer, was reorganized out of the chain. A review of what was built on it isn't available yet (issue #359).`
        : `Event ${b.event}'s transaction was reorganized out of the chain. Review it.`;
    case "opening_mismatch":
      if (b.linked > 0)
        return `Event ${b.event}, the 2025 opening allocation, allocates ${btc(b.allocated)} BTC, but its coin-traced wallet held only ${btc(b.held)} BTC at the start of 2025 that it can replace. The other ${btc(b.linked)} BTC trace back to your links (directly, or through the wallet's own transactions), and keep the lots those links gave them. Allocate only the rest, or correct the account's earlier events: ${REDO(String(b.event))}`;
      return `Event ${b.event}, the 2025 opening allocation, allocates ${btc(b.allocated)} BTC, but its account held ${btc(b.held)} BTC at the start of 2025. Correct the account's earlier events, or the allocation: ${REDO(String(b.event))}`;
    case "opening_basis_added":
      return `The 2025 opening allocations add basis: leaving out the acquisition dates whose replaced lots have an unknown basis, they allocate ${b.allocated} of basis against ${b.replaced} replaced, and ${b.allocated_loss_side} against ${b.replaced_loss_side} counting each gift's loss basis in place of its basis. At least one of these exceeds what was replaced; an allocation moves basis you hadn't used and adds none (Rev. Proc. 2024-28). Correct the allocations: ${REDO("each")}`;
    default: // a kind this view doesn't know yet still names itself, never an empty entry (T-507)
      return `Blocked: ${(b as { kind: string }).kind}.`;
  }
}

/** Whether a differing date involves a gift's loss basis, which then is shown on both sides. */
const lossSide = (d: OpeningDiffers) =>
  d.loss_from !== null || d.allocated_loss_basis !== "0.00" || d.replaced_loss_basis !== "0.00";

function lateText(l: Late): string {
  const basis = l.replayed
    ? "the standing method, in a replay that disregards every late choice (ADR 0040)"
    : "your own earlier lots, because the replay had stopped";
  const standing = l.standing.length === 0 ? "no lots" : alternatives(l.standing);
  return `Event ${l.event}: your choice of lots was made late (${l.identified_at}), and it differs from what the account's standing order or FIFO would take. It is kept; under ${basis}, the lots would be ${standing}.`;
}

/** The warnings and the envelope every report shows, blocked or not, before anything else. */
function Notices({ r }: { r: Envelope & Partial<Built> }) {
  const adr0040 = r.positions.find((p) => p.startsWith("ADR 0040"));
  return (
    <>
      {r.stale.length > 0 && (
        <div className="report-warning report-stale">
          <h4>Choices of lots that weren't used</h4>
          <ul>
            {r.stale.map((s) => (
              <li key={s.event}>
                Event {s.event}: {s.warning}. Method used: {method(s.method)}
                {s.standing_order ? " (the account's standing order)" : " (the fallback: the account has no standing order, or one other than FIFO)"}.
              </li>
            ))}
          </ul>
        </div>
      )}
      {r.automatic.length > 0 && (
        <p className="report-warning report-automatic">
          Automatic mode set aside your stored choice of lots for event{r.automatic.length > 1 ? "s" : ""}{" "}
          {r.automatic.join(", ")}: the account's standing method chose them (ADR 0021).
        </p>
      )}
      {r.after_the_fact.length > 0 && (
        <div className="report-warning report-after-the-fact">
          <h4>Coin tracing records changed after the fact</h4>
          <ul>
            {r.after_the_fact.map((m) => (
              <li key={m.log}>
                {m.kind === "link"
                  ? `A link to output ${m.subject} was changed on ${m.at}, after transaction ${m.txid} spent it (${m.coin_at}).`
                  : `Account ${m.subject}'s tracking start was changed on ${m.at}, after a coin it classifies (as a pool draw or an unrecorded receipt) arrived in transaction ${m.txid} (${m.coin_at}).`}
              </li>
            ))}
          </ul>
          <p>The figures use the records as they are now (ADR 0041 §5, ADR 0050). A record's first entry is never listed here.</p>
        </div>
      )}
      {r.late !== undefined && r.late.length > 0 && (
        <div className="report-warning report-late">
          <h4>Late choices of lots</h4>
          <ul>
            {r.late.map((l) => (
              <li key={l.event}>{lateText(l)}</li>
            ))}
          </ul>
        </div>
      )}
      {adr0040 !== undefined && <p className="report-position-late">{adr0040}</p>}
      {r.replay_stopped !== undefined && r.replay_stopped !== null && (
        <p className="report-warning report-replay-stopped">
          The late-choice replay stopped at{" "}
          {typeof r.replay_stopped === "number"
            ? `event ${r.replay_stopped}`
            : "outpoint" in r.replay_stopped
              ? `received coin ${r.replay_stopped.outpoint}`
              : `transaction ${r.replay_stopped.transaction}`}: late
          choices after it are
          judged against your own lots, not the standing method's, so one may go unwarned (ADR 0040).
        </p>
      )}
      {r.suggested.length > 0 && (
        <div className="report-warning report-suggested">
          <h4>Situations these reports don't cover may apply</h4>
          <ul>
            {r.suggested.map((s) => (
              <li key={s}>{s}</li>
            ))}
          </ul>
        </div>
      )}
      <dl className="report-envelope">
        <dt>App version</dt>
        <dd className="envelope-app-version">{r.app_version}</dd>
        <dt>Rule set</dt>
        <dd className="envelope-ruleset">{r.ruleset}</dd>
        <dt>Time zone</dt>
        <dd className="envelope-time-zone">{r.settings.time_zone}</dd>
        <dt>Confirmations required</dt>
        <dd className="envelope-confirmations">{r.settings.confirmations}</dd>
        <dt>Accounts</dt>
        <dd className="envelope-accounts">
          {r.settings.accounts
            .map(
              (a) =>
                `#${a.id} ${a.kind}, standing order ${a.standing_method ?? "none"}, ${a.automatic ? "automatic" : "chosen by hand"}${a.issues_1099da ? ", issues 1099-DA" : ""}`,
            )
            .join("; ")}
        </dd>
        <dt>Input hash (format {r.input_hash_format})</dt>
        <dd className="envelope-input-hash txid">{r.input_hash}</dd>
        <dt>Not supported</dt>
        <dd>
          <ul className="envelope-unsupported">
            {r.unsupported.map((u) => (
              <li key={u}>{u}</li>
            ))}
          </ul>
        </dd>
      </dl>
      <details className="report-positions">
        <summary>Tax positions this report takes</summary>
        <ul>
          {r.positions.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      </details>
    </>
  );
}

/** A report's export buttons: save to the volume, or download after the destination warning. */
function ExportControls(props: { session: string; which: ExportWhich; year: string; formats: ExportFormat[] }) {
  const [format, setFormat] = useState<ExportFormat>(props.formats[0] ?? "csv");
  const [confirming, setConfirming] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [working, setWorking] = useState(false);
  const run = async (task: () => Promise<string>) => {
    setWorking(true);
    setNote(null);
    try {
      setNote(await task());
    } catch (e) {
      setNote(message(e));
    } finally {
      setWorking(false);
    }
  };
  const save = () =>
    run(async () => {
      const { name } = await saveExport(props.session, props.which, props.year, format);
      return `Saved as ${name} in the exports folder of the data directory.`;
    });
  const download = () =>
    run(async () => {
      setConfirming(false);
      const { name, blob } = await downloadExport(props.session, props.which, props.year, format);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = name;
      link.click();
      URL.revokeObjectURL(url);
      return `Downloaded as ${name}.`;
    });
  return (
    <div className="report-export">
      {props.formats.length > 1 && (
        <select
          autoComplete="off"
          className="export-format"
          value={format}
          onChange={(e) => setFormat(e.target.value as ExportFormat)}
        >
          {props.formats.map((f) => (
            <option key={f} value={f}>
              {f.toUpperCase()}
            </option>
          ))}
        </select>
      )}{" "}
      <button className="export-save" type="button" disabled={working} onClick={() => void save()}>
        Save to the data folder
      </button>{" "}
      <button className="export-download" type="button" disabled={working} onClick={() => setConfirming(true)}>
        Download…
      </button>
      {confirming && (
        <div className="report-warning export-confirm">
          <p>
            The browser saves a download where it saves every download, usually your Downloads folder. That is
            outside the encrypted data volume, so anyone who can read that disk can read this report. Saving to the
            data folder keeps it on the volume.
          </p>
          <button className="export-confirm-download" type="button" onClick={() => void download()}>
            Download anyway
          </button>{" "}
          <button className="export-cancel" type="button" onClick={() => setConfirming(false)}>
            Cancel
          </button>
        </div>
      )}
      {note !== null && <p className="export-note">{note}</p>}
    </div>
  );
}

/** One report: its warnings and envelope, then its figures, or what blocks it. */
function ReportSection<T>(props: {
  id: string;
  title: string;
  report: Report<T>;
  exports?: ReactNode;
  children: (r: Built & T) => ReactNode;
}) {
  const r = props.report;
  return (
    <section id={props.id} className="report">
      <h3>{props.title}</h3>
      {isBlocked(r) ? (
        <>
          <div className="report-warning report-blocked">
            <h4>This report is blocked</h4>
            <p>No figures are shown until these are resolved:</p>
            <ul>
              {r.blocked.map((b, i) => (
                <li key={i}>{blocking(b)}</li>
              ))}
            </ul>
          </div>
          <Notices r={r} />
        </>
      ) : (
        <>
          <Notices r={r} />
          {props.exports}
          {props.children(r as Built & T)}
        </>
      )}
    </section>
  );
}

const TermCells = ({ t }: { t: Term }) => (
  <>
    <td>{t.rows}</td>
    <td>{t.proceeds}</td>
    <td>{t.basis}</td>
    <td>{t.gain}</td>
  </>
);

function Form8949View({ r }: { r: Form8949 }) {
  const boxes = [...new Set([...r.rows.map((x) => x.box), ...r.totals.map((t) => t.box)])];
  if (boxes.length === 0) return <p>No sales or other disposals in {r.tax_year}.</p>;
  return (
    <>
      {boxes.map((box) => {
        const rows = r.rows.filter((x) => x.box === box);
        const total = r.totals.find((t) => t.box === box);
        const part = "ABCGHI".includes(box) ? "Part I (short-term)" : "Part II (long-term)";
        return (
          <table key={box} className="form8949-box" data-box={box}>
            <caption>
              {part}, box {box}
            </caption>
            <thead>
              <tr>
                <th>(a) Description</th>
                <th>(b) Acquired</th>
                <th>(c) Sold</th>
                <th>(d) Proceeds</th>
                <th>(e) Basis</th>
                <th>(h) Gain or loss</th>
                <th>Event / lot</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {rows.map((x) => (
                <tr key={`${x.event}:${x.lot}`}>
                  <td>{x.description}</td>
                  <td>{x.inherited ? "INHERITED" : x.acquired}</td>
                  <td>{x.sold}</td>
                  <td>{x.proceeds}</td>
                  <td>{x.basis}</td>
                  <td>{x.gain}</td>
                  <td>
                    {x.event} / {x.lot}
                  </td>
                  <td>{x.late ? (x.late_replayed ? "late choice" : "late choice (replay stopped)") : ""}</td>
                </tr>
              ))}
            </tbody>
            {total !== undefined && (
              <tfoot>
                <tr>
                  <th colSpan={3}>Totals ({total.rows} rows)</th>
                  <td>{total.proceeds}</td>
                  <td>{total.basis}</td>
                  <td>{total.gain}</td>
                  <td colSpan={2} />
                </tr>
              </tfoot>
            )}
          </table>
        );
      })}
    </>
  );
}

/** The audit trail's stale sentence, from whichever of its parts the API sent. */
function staleText(m: Movement): string {
  let text = `Stale: your choice of lots couldn't be applied, so ${method(m.method)} was used.`;
  const dropped = m.dropped_picks !== null && m.dropped_picks.length > 0 ? picks(m.dropped_picks) : null;
  if (dropped !== null) text += ` The dropped choice: ${dropped}${m.dropped_at !== null ? `, made ${m.dropped_at}` : ""}.`;
  else if (m.dropped_at !== null) text += ` The dropped choice was made ${m.dropped_at}.`;
  return text;
}

function MovementEntry({ m }: { m: Movement }) {
  const lines: [string, string][] = [];
  if (m.proceeds !== undefined) lines.push(["Proceeds", m.proceeds]);
  if (m.basis !== undefined && m.basis !== null) lines.push(["Basis", m.basis]);
  if (m.fmv !== undefined && m.fmv !== null) lines.push(["Value received", m.fmv]);
  if (m.to !== undefined) lines.push(["To account", `#${m.to}${m.fee_sats ? `, fee ${btc(m.fee_sats)} BTC` : ""}`]);
  if (m.method !== null)
    lines.push(["Lots chosen by", `${method(m.method)}${m.method === "fifo" ? (m.standing_order ? " (the account's standing order)" : " (the fallback)") : ""}`]);
  if (m.picks) lines.push(["Your choice", `${picks(m.picks)}${m.identified_at ? `, made ${m.identified_at}` : ""}`]);
  const fee = (p: Part) => (p.carried_fee ? `, carries a ${p.carried_fee}-sat fee from ${(p.carried_from ?? []).join(", ")}` : "");
  if (m.allocations.length > 0) lines.push(["Lots sold", m.allocations.map((a) => `${a.lot}: ${figures(a)}${fee(a)}`).join("; ")]);
  if (m.gifts.length > 0) lines.push(["Lots given", parts(m.gifts)]);
  if (m.moves.length > 0) lines.push(["Lots moved", m.moves.map((p) => `${p.lot} → ${p.into ?? ""}: ${figures(p)}${fee(p)}`).join("; ")]);
  if (m.draws.length > 0) lines.push(["Lots drawn from the pool", m.draws.map((d) => `${d.lot}: ${btc(d.sats)} BTC`).join("; ")]);
  if (m.recorded_at !== undefined) lines.push(["Allocation made", m.recorded_at]);
  if (m.replaced !== undefined && m.replaced.length > 0)
    lines.push(["Lots replaced", m.replaced.map((c) => `${c.lot}: ${btc(c.sats)} BTC acquired ${c.acquired}, ${c.unknown_basis ? "unknown basis" : `basis ${c.basis}`}${c.loss_basis !== null ? `, loss basis ${c.loss_basis} from ${c.loss_from ?? ""}` : ""}${c.always_long ? ", inherited" : ""}`).join("; ")]);
  if (m.lots !== undefined && m.lots.length > 0)
    lines.push(["Lots allocated", m.lots.map((l) => `${l.lot}: ${btc(l.sats)} BTC acquired ${l.acquired}, basis ${l.basis}${l.received !== null ? `, a gift received ${l.received}` : ""}${l.loss_basis !== null ? `, loss basis ${l.loss_basis}` : ""}${l.always_long ? ", inherited" : ""}`).join("; ")]);
  if (m.fees.length > 0)
    lines.push([
      "Fee basis",
      m.fees
        .map((f) => `${f.lot}, ${btc(f.sats)} BTC, basis ${f.basis}${f.loss_basis !== null ? ` (loss basis ${f.loss_basis})` : ""}: ${f.onto === null ? "not recovered" : f.kept ? (f.onto === f.lot ? "stays with the lot" : `stays with the lot, split off as ${f.onto}`) : `joined ${f.onto}`}`)
        .join("; "),
    ]);
  if (m.created.length > 0) lines.push(["Lots created", m.created.map((c) => `${c.lot}: ${btc(c.sats)} BTC acquired ${c.acquired}, ${c.unknown_basis ? "unknown basis" : `basis ${c.basis}`}`).join("; ")]);
  return (
    <li className="audit-entry" data-event={m.event ?? m.outpoint ?? m.transaction}>
      <p>
        <strong>
          {m.event !== undefined
            ? `Event ${m.event}`
            : m.outpoint !== undefined
              ? `Coin ${m.outpoint}`
              : `Transaction ${m.transaction ?? ""}, recorded by no event`}
          , {m.kind}
          {m.leaving_kind !== undefined && ` (${m.leaving_kind})`}
        </strong>{" "}
        on {m.on}, account #{m.account}, {btc(m.sats)} BTC
      </p>
      {m.stale && (
        <p className="report-warning audit-stale">{staleText(m)}</p>
      )}
      {m.late !== null && <p className="report-warning audit-late">{lateText(m.late)}</p>}
      {m.ignored_by_automatic && (
        <p className="audit-automatic">Automatic mode didn't use your stored choice of lots (ADR 0021).</p>
      )}
      <dl>
        {lines.map(([k, v]) => (
          <div key={k}>
            <dt>{k}</dt>
            <dd>{v}</dd>
          </div>
        ))}
        <div>
          <dt>Transaction</dt>
          <dd className="txid">{m.txid ?? "none recorded"}</dd>
        </div>
        {m.block_time !== null && (
          <div>
            <dt>Block time</dt>
            <dd>{m.block_time}</dd>
          </div>
        )}
        {m.block_time_override !== null && (
          <div className="audit-override">
            <dt>Your block-time override</dt>
            <dd>{m.block_time_override} (sets this event's tax date in place of the block time)</dd>
          </div>
        )}
      </dl>
    </li>
  );
}

export function Reports({ session }: { session: string }) {
  const [year, setYear] = useState("2025");
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // only the latest load's answer is shown, so a slow answer for another year never lands under this one
  const loads = useRef(0);

  const load = useCallback(
    async (y: string) => {
      const mine = ++loads.current;
      setBusy(true);
      setError(null);
      try {
        const [f8949, income, summary, holdings, trail] = await Promise.all([
          getReport8949(session, y),
          getIncomeReport(session, y),
          getSummaryReport(session, y),
          getHoldingsReport(session, y),
          getAuditTrail(session, y),
        ]);
        if (mine === loads.current) setLoaded({ year: y, f8949, income, summary, holdings, trail });
      } catch (e) {
        if (mine === loads.current) {
          setLoaded(null);
          setError(message(e));
        }
      } finally {
        if (mine === loads.current) setBusy(false);
      }
    },
    [session],
  );

  useEffect(() => {
    void load(year);
  }, [load, year]);

  return (
    <section id="reports">
      <h2>Reports</h2>
      <label>
        Tax year{" "}
        <select autoComplete="off" id="report-year" value={year} onChange={(e) => setYear(e.target.value)}>
          {YEARS.map((y) => (
            <option key={y}>{y}</option>
          ))}
        </select>
      </label>{" "}
      <button id="reports-refresh" type="button" disabled={busy} onClick={() => void load(year)}>
        Refresh
      </button>
      <p>Each report is an estimate from the events entered, for US federal tax only. Check it before filing.</p>
      {error && <p id="reports-error">{error}</p>}
      {busy && loaded === null && <p>Loading…</p>}
      {loaded !== null && (
        <>
          {new Set([loaded.f8949, loaded.income, loaded.summary, loaded.holdings, loaded.trail].map((r) => r.input_hash)).size > 1 && (
            <p id="reports-mixed" className="report-warning">
              These reports were built from different data (an edit landed while they loaded). Refresh before relying
              on them.
            </p>
          )}
          <ReportSection
            exports={<ExportControls session={session} which="8949" year={loaded.year} formats={["csv"]} />}
            id="report-8949" title={`Form 8949, ${loaded.year}`} report={loaded.f8949}>
            {(r) => <Form8949View r={r} />}
          </ReportSection>
          <ReportSection
            exports={<ExportControls session={session} which="income" year={loaded.year} formats={["csv"]} />}
            id="report-income" title={`Income, ${loaded.year}`} report={loaded.income}>
            {(r) => (
              <table>
                <thead>
                  <tr>
                    <th>Event</th>
                    <th>Received</th>
                    <th>BTC</th>
                    <th>Value (USD)</th>
                  </tr>
                </thead>
                <tbody>
                  {r.rows.map((x) => (
                    <tr key={x.event}>
                      <td>{x.event}</td>
                      <td>{x.received}</td>
                      <td>{btc(x.sats)}</td>
                      <td>{x.fmv}</td>
                    </tr>
                  ))}
                </tbody>
                <tfoot>
                  <tr>
                    <th colSpan={3}>Total</th>
                    <td className="income-total">{r.total}</td>
                  </tr>
                </tfoot>
              </table>
            )}
          </ReportSection>
          <ReportSection
            exports={<ExportControls session={session} which="summary" year={loaded.year} formats={["csv"]} />}
            id="report-summary" title={`Year summary, ${loaded.year}`} report={loaded.summary}>
            {(r) => (
              <table>
                <thead>
                  <tr>
                    <th>Term</th>
                    <th>Rows</th>
                    <th>Proceeds</th>
                    <th>Basis</th>
                    <th>Gain or loss</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <th>Short-term</th>
                    <TermCells t={r.short} />
                  </tr>
                  <tr>
                    <th>Long-term</th>
                    <TermCells t={r.long} />
                  </tr>
                </tbody>
              </table>
            )}
          </ReportSection>
          <ReportSection
            exports={<ExportControls session={session} which="holdings" year={loaded.year} formats={["csv"]} />}
            id="report-holdings" title={`Lots held at the end of ${loaded.year}`} report={loaded.holdings}>
            {(r) => (
              <table>
                <caption>As of {r.as_of}, without a price</caption>
                <thead>
                  <tr>
                    <th>Lot</th>
                    <th>Account</th>
                    <th>Acquired</th>
                    <th>BTC</th>
                    <th>Basis</th>
                    <th>Loss basis</th>
                    <th>Term</th>
                  </tr>
                </thead>
                <tbody>
                  {r.rows.map((h) => (
                    <tr key={h.lot}>
                      <td>{h.lot}</td>
                      <td>#{h.account}</td>
                      <td>{h.acquired}</td>
                      <td>{btc(h.sats)}</td>
                      <td>{h.basis}</td>
                      <td>
                        {h.loss_basis === null
                          ? ""
                          : `${h.loss_basis} (from ${h.loss_from ?? ""}${h.loss_long_term === null ? "" : `, ${term(h.loss_long_term)}`})`}
                      </td>
                      <td>
                        {term(h.long_term)}
                        {h.loss_basis === null ? "" : " (gain basis)"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </ReportSection>
          <ReportSection
            exports={<ExportControls session={session} which="audit-trail" year={loaded.year} formats={["csv", "json"]} />}
            id="report-audit-trail" title={`Audit trail, ${loaded.year}`} report={loaded.trail}>
            {(r) => (
              <>
                {r.pool.length > 0 && (
                  <div className="report-warning audit-pool">
                    <p>
                      Some lots are on no coin at the end of {r.tax_year}: probably a duplicate purchase or an
                      unrecorded sale (ADR 0041 §4). Check these accounts&apos; events.
                    </p>
                    <ul>
                      {r.pool.map((p) => (
                        <li key={`${p.account}:${p.lot}`}>
                          Account #{p.account}: lot {p.lot}, {btc(p.sats)} BTC
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {r.opening_late.map((w) => (
                  <p key={`late-${w.event}`} className="report-warning audit-opening-late">
                    Event {w.event}, the 2025 opening allocation, was made {w.recorded_at}, not before{" "}
                    {w.first === null
                      ? `the 2025 return's due date, April 15, 2026 (counted from when that day begins anywhere, ${w.deadline})`
                      : `your first 2025 sale, disposition or transfer (${typeof w.first === "number" ? `event ${w.first}` : "outpoint" in w.first ? `coin ${w.first.outpoint}` : `transaction ${w.first.transaction}`}, ${w.deadline})`}
                    . It is used all the same, but the IRS may not accept it (Rev. Proc. 2024-28 §5.02).
                  </p>
                ))}
                {r.opening_differs.length > 0 && (
                  <div className="report-warning audit-opening-differs">
                    <p>
                      The 2025 opening allocations move the basis you hadn&apos;t used, each unit keeping its acquisition
                      date, so for each date they should allocate the sats and basis they replaced. These differ; the
                      allocations are used all the same:
                    </p>
                    <ul>
                      {r.opening_differs.map((d, i) => (
                        <li key={`${d.acquired}:${i}`}>
                          Acquired {d.acquired}
                          {d.gift ? `, a gift received ${d.fifo ?? ""}` : ""}
                          {d.always_long ? ", inherited" : ""}: allocated {btc(d.allocated_sats)} BTC, basis{" "}
                          {d.allocated_basis}
                          {lossSide(d) ? `, loss basis ${d.allocated_loss_basis}` : ""}; replaced {btc(d.replaced_sats)}{" "}
                          BTC, {d.unknown ? "some of unknown basis" : `basis ${d.replaced_basis}`}
                          {lossSide(d) && !d.unknown ? `, loss basis ${d.replaced_loss_basis}` : ""}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
                {r.movements.length === 0 ? (
                  <p>No events in {r.tax_year}.</p>
                ) : (
                  <ol className="audit-trail">
                    {r.movements.map((m, i) => (
                      <MovementEntry key={`${m.event ?? m.outpoint ?? m.transaction}:${i}`} m={m} />
                    ))}
                  </ol>
                )}
                <p>The audit trail doesn't record these yet:</p>
                <ul className="audit-not-recorded">
                  {r.not_recorded.map((n) => (
                    <li key={n}>{n}</li>
                  ))}
                </ul>
              </>
            )}
          </ReportSection>
        </>
      )}
    </section>
  );
}
