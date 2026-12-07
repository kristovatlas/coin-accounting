// The transaction graph (PLAN §4, M3): open a transaction, expand backward to the transaction that
// created an input and forward to the one that spent an output, and tag from the side panel: whose
// an address is (owner, wallet, label, wallet apps) and whether a transaction is a mix. Every txid
// and script goes in a POST body (T-105). React renders all text, and Cytoscape draws labels as text
// with a stylesheet of constants (T-104, ADR 0037). Each element is also listed as a button beside the
// canvas, so the graph can be used without a pointer.
import cytoscape from "cytoscape";
import { useCallback, useEffect, useRef, useState } from "react";

import {
  acceptCospend,
  type Accounts,
  btc,
  type CoSpend,
  type CoSpendCandidate,
  type CoSpendSuggestion,
  type Change,
  getAccounts,
  type GraphOwner,
  getGraphTx,
  getRejections,
  getSpender,
  getTagHistory,
  type Rejection,
  rejectCospend,
  setMixing,
  type Spender,
  tagAddress,
  withdrawRejection,
} from "../api/client";
import {
  addTx,
  emptyGraph,
  type Graph as GraphModel,
  label,
  layout,
  type Node,
  type OutputNode,
  ownerClass,
  setMixingFlag,
  setOwner,
  txId,
  type TxNode,
} from "../graph/model";
import { STYLESHEET } from "../graph/style";

const ME = 1; // the user entity, seeded by the schema
const NO_OWNER = 0; // the tag form's "choose an owner": entity ids start at 1
const HASH = /^[0-9a-f]{64}$/;

// Cytoscape adds an inline <style> (one rule: its container is `position: relative`) unless an element
// with this id exists. The CSP refuses inline styles, and ADR 0037 never loosens it, so app.css carries
// that rule and this marker stops the injection.
const CYTOSCAPE_STYLESHEET_ID = "__________cytoscape_stylesheet";

function markCytoscapeStylesheet(): void {
  if (document.getElementById(CYTOSCAPE_STYLESHEET_ID) !== null) return;
  const marker = document.createElement("meta");
  marker.id = CYTOSCAPE_STYLESHEET_ID;
  marker.name = "cytoscape-style";
  marker.content = "in app.css";
  document.head.appendChild(marker);
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

function classes(node: Node): string {
  if (node.kind === "tx") return node.mixing ? "tx mixing" : "tx";
  return `output ${ownerClass(node)}`;
}

function spenderText(spender: Spender): string {
  const text = SPENDER_TEXT[spender.state];
  return spender.state === "unspent" && spender.as_of !== null ? `${text} as of block ${spender.as_of.height}` : text;
}

const SPENDER_TEXT: Record<Spender["state"], string> = {
  unspendable: "Unspendable: it can never be spent.",
  unspent: "Unspent",
  spent_unconfirmed: "Spent by an unconfirmed transaction",
  spent: "Spent",
};

// T-504: the history says what made each change, so a user's edit and an import's can be told apart.
const ORIGIN_TEXT: Record<NonNullable<Change["origin"]>, string> = {
  user: "by you",
  import: "by an address import",
  descriptor: "by a descriptor import",
  discovery: "by discovery",
  heuristic: "by the app's mixing detection",
  suggestion: "by a suggestion you accepted",
};

function History({ changes }: { changes: Change[] }) {
  if (changes.length === 0) return <p>No changes recorded.</p>;
  return (
    <ol id="graph-history">
      {changes.map((c, i) => (
        <li key={i}>
          {c.at}: {c.before === null ? "set" : "changed"} {JSON.stringify(c.after)} (
          {c.origin === null ? "origin not recorded" : ORIGIN_TEXT[c.origin]})
        </li>
      ))}
    </ol>
  );
}

const WITHHELD: Record<string, string> = {
  mixing_flag: "You marked this as a mixing transaction, so its other inputs aren't suggested.",
  unconfirmed: "This transaction isn't confirmed yet (it may be replaced), so its inputs aren't suggested.",
  queued_for_review:
    "A reorg removed this transaction once, and what was built on it waits for review, so its inputs" +
    " aren't suggested.",
  looks_like_coinjoin:
    "This looks like a CoinJoin (several outputs of one value), so its other inputs aren't suggested. Only" +
    " if you know it isn't a mix: saving it as not a mixing transaction is recorded, and lets its other" +
    " inputs be suggested as an owner's.",
  too_many: "This transaction has too many inputs and remembered rejections to list here, so none are suggested.",
};

type Choice = { entity: number; account: number | null };
const choiceKey = (c: Choice) => `${c.entity}:${c.account ?? ""}`;

// Each owner a suggestion may belong to: for the user, one choice per account it was co-spent with.
function choices(candidates: CoSpendCandidate[]): Choice[] {
  return candidates.flatMap((c) =>
    c.tax_account_ids.length > 0
      ? c.tax_account_ids.map((account) => ({ entity: c.entity_id, account }))
      : [{ entity: c.entity_id, account: null }],
  );
}

// Co-spend suggestions (PLAN §3, T-504): addresses spent here together with recorded ones, perhaps the
// same owner's. Read fresh from the server each time (and after the mixing flag changes): only what it
// suggests now can be accepted. Nothing is applied until the user accepts one, and with more than one
// possible owner none is preselected, so accepting is always a choice.
function CoSpendPanel(props: {
  node: TxNode;
  session: string;
  accounts: Accounts | null;
  version: number;
  busy: boolean; // the mixing flag is being saved
  onTagged: (script: string, owner: GraphOwner, address: string | null) => void;
  // the answer the graph's own read of this transaction just got, handed over once (#411)
  takeOpened: (txid: string, blockhash: string | null) => CoSpend | null | undefined;
}) {
  const { node, session, accounts, version, busy, onTagged, takeOpened } = props;
  const [cospend, setCospend] = useState<CoSpend | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const [labels, setLabels] = useState<Record<string, string>>({});
  const [result, setResult] = useState<string | null>(null);
  const [pending, setPending] = useState(false); // one accept at a time
  const [reloads, setReloads] = useState(0);
  const loads = useRef(0); // only the latest load's answer is shown

  useEffect(() => {
    const mine = ++loads.current;
    setError(null);
    // Owner picks were made against the last answer: none carries over to the next, so with more than
    // one choice the user always picks again (after a write, a flag save or a reload; #413, #411).
    setChosen({});
    // The transaction was just read to open it: its answer is shown as it is, not read again. Only the
    // first load can take it; a saved flag or a write reads again (`version`, `reloads`). (Under React's
    // development StrictMode the effect runs twice, and the second run reads again: production doesn't.)
    const opened = version === 0 && reloads === 0 ? takeOpened(node.txid, node.blockhash) : undefined;
    if (opened !== undefined) {
      setCospend(opened ?? { withheld: null, candidates: [], suggestions: [] });
      return;
    }
    setCospend(null); // nothing from the last answer stays acceptable while the next one loads
    getGraphTx(session, node.txid, node.blockhash).then(
      (tx) => {
        if (mine === loads.current) setCospend(tx.cospend ?? { withheld: null, candidates: [], suggestions: [] });
      },
      (e: unknown) => {
        if (mine === loads.current) {
          setCospend(null);
          setError(message(e));
        }
      },
    );
  }, [session, node.txid, node.blockhash, version, reloads, takeOpened]);

  const accountName = (id: number) => accounts?.tax_accounts.find((a) => a.id === id)?.name ?? `account ${id}`;
  const entityName = (id: number) =>
    id === ME ? "You" : (accounts?.entities.find((e) => e.id === id)?.name ?? `owner ${id}`);
  const choiceName = (c: Choice) =>
    c.account === null ? entityName(c.entity) : `${entityName(c.entity)}, in ${accountName(c.account)}`;
  // A suggestion's choices leave out the owners the user rejected for it (ADR 0047).
  const optionsOf = (sug: CoSpendSuggestion): Choice[] =>
    choices(cospend?.candidates ?? []).filter((c) => !sug.rejected.some((r) => r.entity_id === c.entity));
  // The one choice, or the user's pick: never a default among several.
  const picked = (sug: CoSpendSuggestion): Choice | undefined => {
    const options = optionsOf(sug);
    return options.length === 1 ? options[0] : options.find((c) => choiceKey(c) === chosen[sug.script]);
  };

  // Each write reloads the suggestions, hidden meanwhile, so nothing stale can be sent twice.
  async function write(task: () => Promise<string>) {
    if (pending || busy) return;
    setResult(null);
    setPending(true);
    try {
      setResult(await task());
    } catch (e) {
      setResult(message(e));
    }
    setCospend(null);
    setPending(false);
    setReloads((n) => n + 1);
  }

  const reject = (sug: CoSpendSuggestion) => {
    const choice = picked(sug);
    if (choice === undefined) return;
    void write(async () => {
      await rejectCospend(session, { txid: node.txid, blockhash: node.blockhash, script: sug.script, entity_id: choice.entity });
      return `Remembered that ${sug.address ?? "the address"} isn't ${entityName(choice.entity) === "You" ? "yours" : `${entityName(choice.entity)}'s`}. It won't be suggested as theirs again, here or in any other transaction.`;
    });
  };
  const undo = (sug: CoSpendSuggestion, id: number) =>
    void write(async () => {
      await withdrawRejection(session, id);
      return `Undid the rejection for ${sug.address ?? "the address"}.`;
    });

  async function accept(sug: CoSpendSuggestion) {
    const choice = picked(sug);
    if (choice === undefined || pending || busy) return;
    setResult(null);
    setPending(true);
    const label = labels[sug.script] ?? "";
    try {
      const saved = await acceptCospend(session, {
        txid: node.txid,
        blockhash: node.blockhash,
        script: sug.script,
        entity_id: choice.entity,
        tax_account_id: choice.account,
        label,
      });
      onTagged(sug.script, { entity_id: choice.entity, tax_account_id: choice.account, label, client_ids: [] }, sug.address);
      const whose =
        choice.account === null ? `${entityName(choice.entity)}'s` : `yours, in ${accountName(choice.account)}`;
      const scan = saved.new ? " The app is scanning this address's history." : "";
      setResult(`Recorded ${sug.address ?? "the address"} as ${whose}.${scan}`);
    } catch (e) {
      setResult(message(e));
    }
    setCospend(null); // hidden until it's read again, so the accepted one can't be sent twice
    setPending(false);
    setReloads((n) => n + 1);
  }

  const withheld = cospend?.withheld ?? null;
  return (
    <section id="graph-cospend" className="graph-cospend">
      <h4>Co-spend suggestions</h4>
      <p id="graph-cospend-note" className="graph-cospend-note">
        Addresses spent here together with recorded ones. Wallets usually spend only their own coins together,
        so each may belong to the same owner, but it may be someone else's (a PayJoin, a CoinJoin, a shared
        payment). A suggestion, not a fact: nothing changes unless you accept one.
      </p>
      {error !== null && <p id="graph-cospend-error">{error}</p>}
      {cospend === null && error === null && <p>Loading…</p>}
      {withheld !== null && (
        <p id="graph-cospend-withheld">{Object.hasOwn(WITHHELD, withheld) ? WITHHELD[withheld] : withheld}</p>
      )}
      {cospend !== null && withheld === null && cospend.candidates.length > 1 && (
        <p id="graph-cospend-shared" className="graph-cospend-shared">
          Recorded inputs of more than one owner are spent here, so this is likely a shared spend (a PayJoin or a
          collaborative payment), where the guess that co-spent coins share an owner is often wrong.
        </p>
      )}
      {cospend !== null && withheld === null && cospend.suggestions.length === 0 && (
        <p id="graph-cospend-none">
          No suggestions: no input address the app doesn't hold yet is spent here alongside a recorded one.
        </p>
      )}
      {cospend !== null && cospend.suggestions.length > 0 && (
        <ul id="graph-cospend-list">
          {cospend.suggestions.map((sug) => (
            <li key={sug.script} className="graph-cospend-item">
              <span className="address">{sug.address ?? sug.script}</span>{" "}
              {sug.rejected.map((r) => (
                <span key={r.rejection_id} className="graph-cospend-rejected">
                  Not {entityName(r.entity_id) === "You" ? "yours" : `${entityName(r.entity_id)}'s`} (you rejected
                  it){" "}
                  <button
                    type="button"
                    className="graph-cospend-undo"
                    disabled={pending || busy}
                    onClick={() => undo(sug, r.rejection_id)}
                  >
                    Undo
                  </button>{" "}
                </span>
              ))}
              {!sug.all_rejected && (
                <>
                  {optionsOf(sug).length === 1 ? (
                    <span className="graph-cospend-owner">Perhaps {choiceName(optionsOf(sug)[0] as Choice)}</span>
                  ) : (
                    <label>
                      Perhaps{" "}
                      <select
                        className="graph-cospend-owner"
                        aria-label={`Owner of ${sug.address ?? sug.script}`}
                        value={chosen[sug.script] ?? ""}
                        onChange={(e) => setChosen((c) => ({ ...c, [sug.script]: e.target.value }))}
                      >
                        <option value="">Choose an owner…</option>
                        {optionsOf(sug).map((c) => (
                          <option key={choiceKey(c)} value={choiceKey(c)}>
                            {choiceName(c)}
                          </option>
                        ))}
                      </select>
                    </label>
                  )}{" "}
                  <label>
                    Label{" "}
                    <input
                      className="graph-cospend-label"
                      aria-label={`Label for ${sug.address ?? sug.script}`}
                      maxLength={200}
                      autoComplete="off"
                      spellCheck={false}
                      value={labels[sug.script] ?? ""}
                      onChange={(e) => setLabels((l) => ({ ...l, [sug.script]: e.target.value }))}
                    />
                  </label>{" "}
                  <button
                    type="button"
                    className="graph-cospend-accept"
                    disabled={pending || busy || picked(sug) === undefined}
                    onClick={() => void accept(sug)}
                  >
                    Accept
                  </button>{" "}
                  <button
                    type="button"
                    className="graph-cospend-reject"
                    disabled={pending || busy || picked(sug) === undefined}
                    onClick={() => reject(sug)}
                  >
                    Reject
                  </button>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
      {result !== null && <p id="graph-cospend-result">{result}</p>}
    </section>
  );
}

// Every remembered rejection (ADR 0047), with its undo: it needs no transaction open, so a rejection whose
// transaction a reorg removed stays reachable. A page at a time, by id (T-205).
function Rejections({ session, accounts }: { session: string; accounts: Accounts | null }) {
  const [page, setPage] = useState<Rejection[] | null>(null);
  const [after, setAfter] = useState(0);
  const [next, setNext] = useState<number | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [reloads, setReloads] = useState(0);
  const [pending, setPending] = useState(false);
  const loads = useRef(0);

  useEffect(() => {
    const mine = ++loads.current;
    getRejections(session, after).then(
      (r) => {
        if (mine === loads.current) {
          setPage(r.rejections);
          setNext(r.next);
        }
      },
      (e: unknown) => {
        if (mine === loads.current) setNote(message(e));
      },
    );
  }, [session, after, reloads]);

  const entityName = (id: number) =>
    id === ME ? "you" : (accounts?.entities.find((e) => e.id === id)?.name ?? `owner ${id}`);

  async function undo(r: Rejection) {
    if (pending) return;
    setPending(true);
    try {
      await withdrawRejection(session, r.id);
      setNote(`Undid the rejection for ${r.script}.`);
    } catch (e) {
      setNote(message(e));
    }
    setPending(false);
    setReloads((n) => n + 1);
  }

  return (
    <section id="graph-rejections">
      <h3>Rejected suggestions</h3>
      {page !== null && page.length === 0 && after === 0 && <p id="graph-rejections-none">None remembered.</p>}
      {page !== null && page.length > 0 && (
        <ul id="graph-rejections-list">
          {page.map((r) => (
            <li key={r.id} className="graph-rejection" data-rejection={r.id}>
              <span className="address">{r.script}</span> isn't {entityName(r.entity_id)}
              {entityName(r.entity_id) === "you" ? "rs" : "'s"} (rejected {r.rejected_at}, from transaction{" "}
              <span className="txid">{r.source_txid}</span>){" "}
              <button type="button" className="graph-rejection-undo" disabled={pending} onClick={() => void undo(r)}>
                Undo
              </button>
            </li>
          ))}
        </ul>
      )}
      {after > 0 && (
        <button id="graph-rejections-first" type="button" onClick={() => setAfter(0)}>
          First page
        </button>
      )}{" "}
      {next !== null && (
        <button id="graph-rejections-next" type="button" onClick={() => setAfter(next)}>
          Next page
        </button>
      )}
      {note !== null && <p id="graph-rejections-note">{note}</p>}
    </section>
  );
}

function TxPanel(props: {
  node: TxNode;
  session: string;
  accounts: Accounts | null;
  onMixing: (txid: string, mixing: boolean) => void;
  onTagged: (script: string, owner: GraphOwner, address: string | null) => void;
  takeOpened: (txid: string, blockhash: string | null) => CoSpend | null | undefined;
}) {
  const { node, session, accounts, onMixing, onTagged, takeOpened } = props;
  const [version, setVersion] = useState(0); // a saved mixing flag changes what is suggested
  const [saving, setSaving] = useState(false);
  const [mixing, setMixingChoice] = useState(node.mixing ?? false); // the user's, never the suggestion's
  const [result, setResult] = useState<string | null>(null);
  const [changes, setChanges] = useState<Change[] | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);

  async function save() {
    if (saving) return; // one save at a time, so `busy` holds until the last one is done
    setResult(null);
    setSaving(true); // no co-spend suggestion is accepted while the flag it depends on is being saved
    try {
      await setMixing(session, node.txid, mixing);
      onMixing(node.txid, mixing);
      setResult(mixing ? "Marked as a mixing transaction." : "Marked as not a mixing transaction.");
    } catch (error) {
      setResult(message(error));
    }
    setSaving(false);
    setVersion((v) => v + 1); // read the suggestions again, whatever the save's outcome
  }

  async function showHistory() {
    setHistoryError(null);
    try {
      setChanges((await getTagHistory(session, "tx_flag", node.txid)).changes);
    } catch (error) {
      setHistoryError(message(error));
    }
  }

  return (
    <>
      <h3>Transaction</h3>
      <p className="txid" id="graph-panel-txid">
        {node.txid}
      </p>
      <p>{node.blockhash === null ? "Unconfirmed" : "Confirmed"}</p>
      <label>
        <input
          id="graph-mixing"
          type="checkbox"
          checked={mixing}
          onChange={(e) => setMixingChoice(e.target.checked)}
        />{" "}
        A mixing transaction (CoinJoin, PayJoin)
      </label>{" "}
      {node.mixing === null && node.detected && (
        <p id="graph-mixing-detected">
          This looks like a CoinJoin (several outputs of one value, and coins of others spent alongside yours), and
          nobody has marked it. The sell planner counts it as mixing only once you mark it: until then, links
          through it keep their certainty. Tick and save if you know it is a mix.
        </p>
      )}
      <button id="graph-mixing-save" type="button" disabled={saving} onClick={save}>
        Save
      </button>
      {result && <p id="graph-mixing-result">{result}</p>}
      <button id="graph-show-history" type="button" onClick={showHistory}>
        Change history
      </button>
      {historyError && <p id="graph-history-error">{historyError}</p>}
      {changes && <History changes={changes} />}
      <CoSpendPanel
        node={node}
        session={session}
        accounts={accounts}
        version={version}
        busy={saving}
        onTagged={onTagged}
        takeOpened={takeOpened}
      />
    </>
  );
}

function OutputPanel(props: {
  node: OutputNode;
  session: string;
  accounts: Accounts | null;
  loaded: boolean; // whether the transaction that created it is in the graph
  onOpen: (txid: string, blockhash: string | null) => Promise<void>;
  onTagged: (node: OutputNode, owner: NonNullable<GraphOwner>) => void;
}) {
  const { node, session, accounts, loaded, onOpen, onTagged } = props;
  const [spender, setSpender] = useState<Spender | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [owner, setOwnerChoice] = useState<number>(node.owner?.entity_id ?? NO_OWNER);
  const [account, setAccount] = useState<number | null>(node.owner?.tax_account_id ?? null);
  const [labelText, setLabelText] = useState(node.owner?.label ?? "");
  const [clients, setClients] = useState<number[]>(node.owner?.client_ids ?? []);
  const [result, setResult] = useState<string | null>(null);
  const [changes, setChanges] = useState<Change[] | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);

  const wallets = (accounts?.tax_accounts ?? []).filter((a) => a.kind === "self_custody");
  const ownerName = (id: number) =>
    id === ME ? "You" : accounts?.entities.find((e) => e.id === id)?.name ?? `owner ${id}`;

  async function findSpender() {
    setError(null);
    try {
      const found = await getSpender(session, node.txid, node.blockhash, node.n);
      setSpender(found);
    } catch (e) {
      setError(message(e));
    }
  }

  async function save() {
    if (node.script === null) return;
    // Save is disabled without an owner; this keeps a save from ever sending entity 0.
    if (owner === NO_OWNER) {
      setResult("Choose whose address this is first.");
      return;
    }
    setResult(null);
    const accountId = owner === ME ? (account ?? wallets[0]?.id ?? null) : null;
    try {
      const saved = await tagAddress(session, {
        script: node.script,
        address: node.address,
        entity_id: owner,
        tax_account_id: accountId,
        label: labelText,
        client_ids: clients,
      });
      onTagged(node, { entity_id: owner, tax_account_id: accountId, label: labelText, client_ids: clients });
      setResult(saved.new ? "Tagged. The app is scanning this address's history." : "Tag saved.");
    } catch (e) {
      setResult(message(e));
    }
  }

  async function showHistory() {
    if (node.script === null) return;
    setHistoryError(null);
    try {
      setChanges((await getTagHistory(session, "address_tag", node.script)).changes);
    } catch (e) {
      setHistoryError(message(e));
    }
  }

  const spendingTxid = spender?.spending_txid ?? "";

  return (
    <>
      <h3>Output</h3>
      <p className="txid" id="graph-panel-outpoint">
        {node.txid}:{node.n}
      </p>
      <p>
        {node.sats === null ? "Amount unknown" : `${btc(node.sats)} BTC`}
        {node.address && <> to {node.address}</>}
      </p>
      <p id="graph-panel-owner">
        {node.unspendable ? "Unspendable" : node.owner ? `Owner: ${ownerName(node.owner.entity_id)}` : "Not tagged"}
        {node.owner?.label ? ` (${node.owner.label})` : ""}
      </p>
      {!loaded && (
        <button id="graph-funding" type="button" onClick={() => onOpen(node.txid, node.blockhash)}>
          Show the transaction that created it
        </button>
      )}
      {!node.unspendable && (
        <button id="graph-spender" type="button" onClick={findSpender}>
          Find what spent it
        </button>
      )}
      {spender && <p id="graph-spender-state">{spenderText(spender)}</p>}
      {spender !== null && spender.spending_txid !== null && (
        <button
          id="graph-open-spender"
          type="button"
          onClick={() => onOpen(spendingTxid, spender.blockhash)}
        >
          Show the transaction that spent it
        </button>
      )}
      {error && <p id="graph-panel-error">{error}</p>}

      {!node.unspendable && node.script !== null && (
        <fieldset id="tag-form">
          <legend>Whose address is this?</legend>
          <label>
            Owner{" "}
            <select id="tag-owner" value={owner} onChange={(e) => setOwnerChoice(Number(e.target.value))}>
              {owner === NO_OWNER && <option value={NO_OWNER}>Choose an owner</option>}
              <option value={ME}>You</option>
              {(accounts?.entities ?? [])
                .filter((e) => e.id !== ME)
                .map((e) => (
                  <option key={e.id} value={e.id}>
                    {e.name}
                  </option>
                ))}
            </select>
          </label>{" "}
          {owner === ME && (
            <label>
              Wallet{" "}
              <select
                id="tag-account"
                value={account ?? wallets[0]?.id ?? ""}
                onChange={(e) => setAccount(Number(e.target.value))}
              >
                {wallets.map((w) => (
                  <option key={w.id} value={w.id}>
                    {w.name}
                  </option>
                ))}
              </select>
            </label>
          )}{" "}
          <label>
            Label{" "}
            <input
              id="tag-label"
              value={labelText}
              maxLength={200}
              autoComplete="off"
              spellCheck={false}
              onChange={(e) => setLabelText(e.target.value)}
            />
          </label>
          {(accounts?.clients ?? []).map((c) => (
            <label key={c.id}>
              <input
                type="checkbox"
                className="tag-client"
                checked={clients.includes(c.id)}
                onChange={(e) =>
                  setClients(e.target.checked ? [...clients, c.id] : clients.filter((x) => x !== c.id))
                }
              />{" "}
              {c.name}
            </label>
          ))}{" "}
          <button id="tag-save" type="button" disabled={owner === NO_OWNER} onClick={save}>
            Save tag
          </button>
          {result && <p id="tag-result">{result}</p>}
          <button id="tag-history" type="button" onClick={showHistory}>
            Change history
          </button>
          {historyError && <p id="graph-history-error">{historyError}</p>}
          {changes && <History changes={changes} />}
        </fieldset>
      )}
    </>
  );
}

export function Graph({ session }: { session: string }) {
  const container = useRef<HTMLDivElement | null>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  // Set when the elements changed while the canvas had no size (its tab hidden): fit once it has one.
  const fitPending = useRef(false);
  const [graph, setGraph] = useState<GraphModel>(emptyGraph);
  const [selected, setSelected] = useState<string | null>(null);
  // The co-spend answer of the transaction just opened, for its panel to take once instead of reading it
  // again (#411). A selection the user makes drops it, so only the opening's own selection can take it.
  // Held per transaction, so overlapping openings can't drop each other's answers.
  const opened = useRef(new Map<string, CoSpend | null>());
  const [opens, setOpens] = useState(0); // each opening remounts its panel, which takes the answer once
  const select = (id: string | null) => {
    opened.current.clear();
    setSelected(id);
  };
  const [txidText, setTxidText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [accounts, setAccounts] = useState<Accounts | null>(null);

  // Owners, wallets and wallet apps can be added in the import view at any time: reload them whenever
  // a panel opens, so the tag form and the co-spend suggestions name what exists now.
  useEffect(() => {
    let cancelled = false;
    getAccounts(session).then(
      (a) => !cancelled && setAccounts(a),
      (e) => !cancelled && setError(message(e)),
    );
    return () => {
      cancelled = true;
    };
  }, [session, selected]);

  // One Cytoscape instance for the view's life; its elements follow `graph` below.
  useEffect(() => {
    if (!container.current) return;
    markCytoscapeStylesheet();
    const cy = cytoscape({
      container: container.current,
      style: STYLESHEET as unknown as cytoscape.StylesheetJson,
      layout: { name: "preset" },
      boxSelectionEnabled: false,
      autoungrabify: true,
      wheelSensitivity: 0.3,
    });
    cy.on("tap", "node", (event) => select(event.target.id() as string));
    cy.on("tap", (event) => {
      if (event.target === cy) select(null);
    });
    cyRef.current = cy;
    // Cytoscape's own resize handler is debounced (100 ms), so its cached size can still be the hidden
    // panel's 0x0 here: resize first (a documented core call), then fit if a change waited for a size.
    const observer = new ResizeObserver(() => {
      cy.resize();
      if (fitPending.current && cy.width() > 0 && cy.height() > 0) {
        fitPending.current = false;
        cy.fit(undefined, 30);
      }
    });
    observer.observe(container.current);
    return () => {
      observer.disconnect();
      cy.destroy();
      cyRef.current = null;
    };
  }, []);

  const shown = useRef("");
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const ids = [...graph.nodes.keys(), ...graph.edges.keys()].join("\n");
    if (ids === shown.current) {
      // The same elements: only an owner or a flag changed. Keep the layout, zoom and pan.
      cy.batch(() => {
        for (const n of graph.nodes.values()) {
          const el = cy.$id(n.id);
          el.data("label", label(n));
          el.classes(classes(n));
        }
      });
      return;
    }
    shown.current = ids;
    const positions = layout(graph);
    cy.batch(() => {
      cy.elements().remove();
      // Element data is the id, the edges' ends and the text label only: nothing a style could load.
      cy.add([
        ...[...graph.nodes.values()].map((n) => ({
          group: "nodes" as const,
          data: { id: n.id, label: label(n) },
          classes: classes(n),
          position: positions.get(n.id) ?? { x: 0, y: 0 },
        })),
        ...[...graph.edges.values()].map((e) => ({
          group: "edges" as const,
          data: { id: e.id, source: e.source, target: e.target },
        })),
      ]);
    });
    if (cy.width() > 0 && cy.height() > 0) cy.fit(undefined, 30);
    else fitPending.current = true;
  }, [graph]);

  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.elements().unselect();
    if (selected) cy.$id(selected).select();
  }, [graph, selected]);

  const takeOpened = useCallback((txid: string, blockhash: string | null) => {
    const key = `${txid}:${blockhash ?? ""}`;
    const held = opened.current.get(key);
    opened.current.delete(key); // only this transaction's: another opening's answer stays held
    return held;
  }, []);

  const open = useCallback(
    async (txid: string, blockhash: string | null) => {
      setError(null);
      try {
        const tx = await getGraphTx(session, txid, blockhash);
        opened.current.set(`${tx.txid}:${tx.blockhash ?? ""}`, tx.cospend);
        setOpens((n) => n + 1);
        setGraph((g) => addTx(g, tx));
        setSelected(txId(tx.txid));
      } catch (e) {
        setError(message(e));
      }
    },
    [session],
  );

  async function openTyped() {
    const txid = txidText.trim().toLowerCase();
    if (!HASH.test(txid)) {
      setError("A transaction id is 64 hex digits.");
      return;
    }
    await open(txid, null);
  }

  const node = selected ? graph.nodes.get(selected) : undefined;

  return (
    <section id="graph-view">
      <h2>Transaction graph</h2>
      <p>
        Open a transaction, then follow its coins: back to the transaction that created an input, forward
        to the one that spent an output.
      </p>
      <p id="graph-known-links">
        The graph shows known links only: what the chain and your tags say. Others can link coins in ways
        the app doesn't model (amounts, timing, address types, wallet fingerprints, network data), so a
        link missing here can still exist.
      </p>
      <label>
        Transaction id{" "}
        <input
          id="graph-txid"
          value={txidText}
          autoComplete="off"
          spellCheck={false}
          onChange={(e) => setTxidText(e.target.value)}
        />
      </label>{" "}
      <button id="graph-open" type="button" onClick={openTyped}>
        Open
      </button>
      {graph.nodes.size > 0 && (
        <button id="graph-clear" type="button" onClick={() => (setGraph(emptyGraph()), select(null))}>
          Clear
        </button>
      )}
      {error && <p id="graph-error">{error}</p>}
      <div className="graph-layout">
        <div id="graph" className="graph-canvas" ref={container} />
        <aside id="graph-panel" className="graph-panel">
          {node === undefined && <p>Select a transaction or an output.</p>}
          {node?.kind === "tx" && (
            <TxPanel
              key={`${node.id}:${opens}`}
              node={node}
              session={session}
              accounts={accounts}
              onMixing={(txid, mixing) => setGraph((g) => setMixingFlag(g, txid, mixing))}
              onTagged={(script, owner, address) => setGraph((g) => setOwner(g, script, owner, address))}
              takeOpened={takeOpened}
            />
          )}
          {node?.kind === "output" && (
            <OutputPanel
              key={node.id}
              node={node}
              session={session}
              accounts={accounts}
              loaded={graph.nodes.has(txId(node.txid))}
              onOpen={open}
              onTagged={(n, owner) => n.script !== null && setGraph((g) => setOwner(g, n.script as string, owner, n.address))}
            />
          )}
        </aside>
      </div>
      <Rejections session={session} accounts={accounts} />
      <ul id="graph-nodes" className="graph-nodes">
        {[...graph.nodes.values()].map((n) => (
          <li key={n.id}>
            <button
              type="button"
              className={n.id === selected ? "graph-node selected" : "graph-node"}
              data-node={n.id}
              onClick={() => select(n.id)}
            >
              {n.kind === "tx" ? `Transaction ${n.txid}` : `Output ${n.txid}:${n.n}`}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
