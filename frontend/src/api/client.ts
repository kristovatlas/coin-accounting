// The SPA's only way to the backend (architecture §4). Same origin only: the CSP's connect-src is
// 'self'. The session token lives in sessionStorage, scoped to this origin and tab; no cookies.

const SESSION_KEY = "session";
// The launch file sends the browser here with the one-time token in the fragment (T-110).
const BOOTSTRAP = /^#bootstrap=([A-Za-z0-9_-]{1,200})$/;

export type NodeStatus = { online: boolean; chain: string | null; reasons: string[] };

export class SessionError extends Error {}

/** Removes a launch token from the address bar and history, and returns it. Called once, before
 * the first render (T-110). Any `#bootstrap` fragment is removed, even a malformed one. */
export function takeBootstrapToken(): string | null {
  const hash = window.location.hash;
  if (!hash.startsWith("#bootstrap")) return null;
  window.history.replaceState(null, "", window.location.pathname);
  return BOOTSTRAP.exec(hash)?.[1] ?? null;
}

/** Claims the session with the launch token, if there is one, then returns the session token. */
export async function claimSession(bootstrap: string | null): Promise<string> {
  if (bootstrap) {
    const response = await fetch("/api/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ bootstrap }),
    });
    const data: { session?: string; error?: string } = await response.json().catch(() => ({}));
    if (!response.ok || !data.session) {
      throw new SessionError(data.error ?? "The session could not be started. Restart the app.");
    }
    window.sessionStorage.setItem(SESSION_KEY, data.session);
  }
  const session = window.sessionStorage.getItem(SESSION_KEY);
  if (!session) {
    throw new SessionError("No session. Restart the app.");
  }
  return session;
}

function auth(session: string): Record<string, string> {
  return { Authorization: `Bearer ${session}` };
}

export async function getStatus(session: string): Promise<NodeStatus> {
  const response = await fetch("/api/status", { headers: auth(session) });
  if (!response.ok) {
    throw new SessionError("The session was not accepted. Restart the app.");
  }
  return (await response.json()) as NodeStatus;
}

/** Asks the app to stop. Resolves only once the app has accepted (202); a refusal throws, so the
 * page never says the app stopped while it is still running. */
export async function quit(session: string): Promise<void> {
  const response = await fetch("/api/quit", {
    method: "POST",
    headers: { ...auth(session), "Content-Type": "application/json" },
    body: "{}",
  });
  if (!response.ok) {
    throw new SessionError(`The app refused to quit (${response.status}). Close it from the terminal.`);
  }
}

// --- Accounts and imports (PLAN §3; the routes in backend/coinacct/api/app.py) ----------------------

export type Entity = { id: number; name: string; kind: string; knows_identity: boolean };
export type TaxAccount = {
  id: number;
  name: string;
  kind: "self_custody" | "custodial";
  entity_id: number | null;
  standing_method: "fifo" | "specific" | null;
  automatic: boolean;
  issues_1099da: boolean;
};
export type WalletClient = { id: number; name: string; kind: string };
export type Accounts = { online: boolean; entities: Entity[]; tax_accounts: TaxAccount[]; clients: WalletClient[] };

export type Known = { script: string; address: string | null; entity_id: number; tax_account_id: number | null };
export type AddressPreview = {
  new: { script: string; address: string }[];
  known: Known[];
  repeated: number;
  invalid_lines: number[];
};
export type DescriptorPreview = {
  descriptor: string;
  ranged: boolean;
  gap_limit: number;
  derived: { index: number; script: string; address: string }[];
  already_imported: boolean;
  known: Known[];
};
export type Owner = {
  entity_id: number;
  tax_account_id: number | null;
  label?: string;
  start_height?: number;
  client_ids?: number[];
};

/** A refusal from the API: its message is the server's fixed text, which never repeats the input. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

async function call<T>(session: string, method: "GET" | "POST", path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, {
    method,
    headers: body === undefined ? auth(session) : { ...auth(session), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401) throw new SessionError("The session was not accepted. Restart the app.");
  if (response.status === 413) throw new ApiError(413, "That upload is too large. Import the list in parts.");
  const data: unknown = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = (data as { error?: unknown }).error;
    throw new ApiError(response.status, typeof error === "string" ? error : `The app refused (${response.status}).`);
  }
  return data as T;
}

export const getAccounts = (session: string) => call<Accounts>(session, "GET", "/api/accounts");

export const addTaxAccount = (
  session: string,
  name: string,
  kind: TaxAccount["kind"],
  entityId?: number,
  automatic = true, // ADR 0021 §1: the standing method selects its lots; false: the user chooses them
  issues1099da = false, // PLAN §2, ADR 0011: a custodial account whose exchange issues Form 1099-DA
) =>
  call<{ id: number }>(session, "POST", "/api/tax-accounts", {
    name,
    kind,
    entity_id: entityId ?? null,
    automatic,
    issues_1099da: issues1099da,
  });

export const addClient = (session: string, name: string, kind: string) =>
  call<{ id: number }>(session, "POST", "/api/clients", { name, kind });

export const addEntity = (session: string, name: string, kind: string) =>
  call<{ id: number }>(session, "POST", "/api/entities", { name, kind });

export const previewAddresses = (session: string, text: string) =>
  call<AddressPreview>(session, "POST", "/api/imports/addresses/preview", { text });

export const importAddresses = (session: string, text: string, owner: Owner) =>
  call<{ added: string[]; conflicts: string[] }>(session, "POST", "/api/imports/addresses", { text, ...owner });

export const previewDescriptor = (session: string, text: string, gapLimit: number) =>
  call<DescriptorPreview>(session, "POST", "/api/imports/descriptor/preview", { text, gap_limit: gapLimit });

export const importDescriptor = (session: string, text: string, gapLimit: number, owner: Owner) =>
  call<{ id: number }>(session, "POST", "/api/imports/descriptor", { text, gap_limit: gapLimit, ...owner });

// --- History (the routes of services/history; PLAN §3) ---------------------------------------------

export type Tip = { blockhash: string; height: number };
export type AddressSummary = {
  script: string;
  address: string | null;
  entity_id: number;
  tax_account_id: number | null;
  label: string;
  balance: number;
  utxos: number;
  received: number;
  transactions: number;
  last_height: number | null;
  scanned_to: number | null;
};
export type Addresses = { as_of: Tip | null; catching_up: boolean; addresses: AddressSummary[] };
export type HistoryEvent = {
  kind: "receive" | "spend";
  txid: string;
  n: number;
  sats: number;
  height: number;
  blockhash: string;
  prevout: { txid: string; vout: number } | null;
};
export type Utxo = {
  txid: string;
  vout: number;
  sats: number;
  script: string;
  address: string | null;
  height: number;
  complete: boolean;
};

export const getAddresses = (session: string) => call<Addresses>(session, "GET", "/api/addresses");

/** One address's events. A POST, so its script never appears in a URL (T-105). */
export const getAddressEvents = (session: string, script: string) =>
  call<{ events: HistoryEvent[] }>(session, "POST", "/api/addresses/events", { script });

export const getUtxos = (session: string) => call<{ utxos: Utxo[] }>(session, "GET", "/api/utxos");

/** Sats as BTC with eight decimals, by integer arithmetic only (no floats near amounts). */
export function btc(sats: number): string {
  const negative = sats < 0;
  const digits = String(Math.abs(Math.trunc(sats))).padStart(9, "0");
  return `${negative ? "-" : ""}${digits.slice(0, -8)}.${digits.slice(-8)}`;
}

// --- The graph and its tags (services/graph, services/tags; PLAN §4) ----------------------------------
// Every txid and script goes in a POST body, never in a URL (T-105).

/** Whose an input or output is, from the user DB; null if nobody has tagged its script. */
export type GraphOwner = {
  entity_id: number;
  tax_account_id: number | null;
  label: string;
  client_ids: number[]; // the wallet apps it lives in: a tag edit sends them back, or they'd be dropped
} | null;
export type GraphInput = {
  prevout: { txid: string; vout: number } | null; // null for a coinbase input
  sats: number | null;
  script: string | null;
  address: string | null;
  owner: GraphOwner;
};
export type GraphOutput = {
  n: number;
  sats: number;
  script: string;
  address: string | null;
  unspendable: boolean;
  owner: GraphOwner;
};
export type GraphTx = {
  txid: string;
  blockhash: string | null; // null while unconfirmed
  confirmations: number;
  block_time: number | null;
  mixing: boolean | null; // the user's flag; null if nobody has set one
  mixing_detected: boolean; // unflagged and confirmed, and it looks like a CoinJoin: a suggestion to flag it
  cospend: CoSpend | null;
  inputs: GraphInput[];
  outputs: GraphOutput[];
};
// Co-spend suggestions (doxx/cospend.py, PLAN §3, T-504): an unrecorded address spent alongside a recorded
// one, perhaps that owner's. Only suggestions: none is applied until the user accepts it.
export type CoSpendCandidate = { entity_id: number; tax_account_ids: number[] }; // accounts: the user's only
// A rejected owner is left out of a suggestion's choices, with the id that undoes it (ADR 0047);
// `all_rejected`: every candidate is, so the suggestion is shown only for its undo.
export type CoSpendRejected = { entity_id: number; rejection_id: number };
export type CoSpendSuggestion = {
  script: string;
  address: string | null;
  rejected: CoSpendRejected[];
  all_rejected: boolean;
};
export type CoSpend = {
  // why none are suggested; too_many: past the reply's limit (T-205)
  withheld: "mixing_flag" | "unconfirmed" | "queued_for_review" | "looks_like_coinjoin" | "too_many" | null;
  candidates: CoSpendCandidate[]; // the recorded inputs' owners: whose each suggestion may be
  suggestions: CoSpendSuggestion[];
};
export type Spender = {
  state: "unspendable" | "unspent" | "spent_unconfirmed" | "spent";
  spending_txid: string | null;
  blockhash: string | null;
  as_of: Tip | null;
};
// What made a change (migration m0010); null for a change logged before it was recorded.
export type Origin = "user" | "import" | "descriptor" | "discovery" | "heuristic" | "suggestion";
export type Change = {
  at: string;
  kind: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown>;
  origin: Origin | null;
};

export const getGraphTx = (session: string, txid: string, blockhash: string | null) =>
  call<GraphTx>(session, "POST", "/api/graph/tx", { txid, blockhash });

export const getSpender = (session: string, txid: string, blockhash: string | null, n: number) =>
  call<Spender>(session, "POST", "/api/graph/spender", { txid, blockhash, n });

export type AddressTagBody = {
  script: string;
  address: string | null;
  entity_id: number;
  tax_account_id: number | null;
  label: string;
  client_ids: number[];
};

export const tagAddress = (session: string, tag: AddressTagBody) =>
  call<{ new: boolean }>(session, "POST", "/api/tags/address", tag);

// The server reads the transaction again and accepts only a suggestion it makes now (T-504).
export const acceptCospend = (
  session: string,
  body: {
    txid: string;
    blockhash: string | null;
    script: string;
    entity_id: number;
    tax_account_id: number | null; // the user's own address only
    label: string;
  },
) => call<{ new: boolean }>(session, "POST", "/api/tags/cospend", body);

// A rejection: "this address is not that owner's", wherever it is co-spent (ADR 0047). The server reads the
// transaction again and stores it only for an owner it suggests now.
export const rejectCospend = (
  session: string,
  body: { txid: string; blockhash: string | null; script: string; entity_id: number },
) => call<{ id: number }>(session, "POST", "/api/tags/cospend/reject", body);

export const withdrawRejection = (session: string, id: number) =>
  call<{ id: number }>(session, "POST", "/api/tags/rejections/withdraw", { id });

export type Rejection = {
  id: number;
  kind: "cospend";
  script: string;
  entity_id: number;
  source_txid: string;
  rejected_at: string;
};
// Every holding rejection, a page at a time by id; `next` is the `after` of the next page (T-205).
export const getRejections = (session: string, after = 0) =>
  call<{ rejections: Rejection[]; next: number | null }>(session, "POST", "/api/tags/rejections", { after });

export const setMixing = (session: string, txid: string, mixing: boolean) =>
  call<{ mixing: boolean }>(session, "POST", "/api/tags/mixing", { txid, mixing });

export const getTagHistory = (session: string, kind: "address_tag" | "tx_flag", subject: string) =>
  call<{ changes: Change[] }>(session, "POST", "/api/tags/history", { kind, subject });

// --- Events and choices of lots (services/events; PLAN §2, §7, M6) ---------------------------------------

export type EventKind =
  | "buy"
  | "p2p_buy"
  | "income"
  | "inherit"
  | "gift_in"
  | "sell"
  | "spend"
  | "gift_out"
  | "deposit"
  | "withdrawal"
  | "self_transfer"
  | "opening_allocation_2025";

/** A lot of the 2025 opening allocation (ADR 0008 §6): its sats, basis and date; an inheritance's
 * `always_long`; a gift's `received` date, and its `loss_basis` where the FMV at the gift was below the
 * donor's basis. Listed with its engine id, `<event>@<n>`, which a choice of lots names. */
export type OpeningLotInput = {
  sats: number;
  basis: string;
  acquired: string;
  always_long?: boolean;
  received?: string | null;
  loss_basis?: string | null;
};
export type OpeningLot = Required<OpeningLotInput> & { lot: string };

/** An event as the API takes it: USD amounts as exact-cent text, moments as ISO 8601 text with a zone. */
export type EventInput = {
  kind: EventKind;
  account: number;
  at: string;
  sats: number;
  usd?: string | null;
  to?: number | null;
  fee_sats?: number;
  valuation_source?: string | null;
  txid?: string | null;
  fmv?: string | null;
  donor_acquired?: string | null;
  donor_always_long?: boolean;
  missing_basis?: string | null;
  missing_acquired?: string | null;
  note?: string | null;
  method?: string | null; // the opening allocation's: the method the user states they used
  lots?: OpeningLotInput[]; // and its lots
};

export type Choice = { lot: string; sats: number };
export type StoredEvent = Required<Omit<EventInput, "lots">> & {
  id: number;
  lots: OpeningLot[];
  choices: Choice[];
  identified_at: string | null;
};

export const getEvents = (session: string) => call<{ events: StoredEvent[] }>(session, "GET", "/api/events");

export const addEvent = (session: string, event: EventInput) =>
  call<{ id: number }>(session, "POST", "/api/events", event);

export const updateEvent = (session: string, id: number, event: EventInput) =>
  call<unknown>(session, "POST", "/api/events/update", { id, event });

export const removeEvent = (session: string, id: number) => call<unknown>(session, "POST", "/api/events/remove", { id });

/** Set (or, with no choices, clear) an event's choice of lots; the app records when (ADR 0008 §3). */
export const identifyLots = (session: string, id: number, choices: Choice[]) =>
  call<unknown>(session, "POST", "/api/events/identify", { id, choices });

/** BTC text (up to eight decimals) as sats, by integer arithmetic only; null if it isn't an amount. */
export function satsOf(text: string): number | null {
  const m = /^(\d{1,8})(?:\.(\d{1,8}))?$/.exec(text.trim());
  if (m === null) return null;
  const sats = Number(m[1]) * 100_000_000 + Number((m[2] ?? "").padEnd(8, "0"));
  return sats > 0 && sats <= 2_100_000_000_000_000 ? sats : null;
}

// --- The sell planner (services/doxx; PLAN §5, M4; ADR 0010; T-504, T-505, T-511) ---------------------

export type Point = { txid: string; vout: number };
export type DoxxReason = "paid_to" | "change_of" | "received_from" | "address_reuse" | "cluster_backward" | "manual";
export type DoxxLink = {
  entity: number;
  confidence: "certain" | "inferred";
  reason: DoxxReason;
  txid: string | null;
  source: Point | null;
  heuristic: boolean; // rests on the common-input cluster (T-504)
};
export type PlannedCoin = Point & {
  sats: number;
  script: string;
  address: string | null;
  height: number;
  complete: boolean;
  links: DoxxLink[];
};
/** A doxx set: the identity-knowing entities that can link its coins; empty means no known link (T-505). */
export type DoxxGroup = { entities: number[]; sats: number; utxos: PlannedCoin[] };
export type Plan = {
  as_of: Tip | null;
  catching_up: boolean;
  complete: boolean;
  entities: { id: number; name: string }[];
  groups: DoxxGroup[];
  suggestions: (Point & { entity: number; from_txid: string })[];
  unresolved: (Point & { entity: number; why: string; kind: "received" | "override" })[];
  uncached: string[];
  partial: string[];
  detected_mixes: string[]; // unflagged cached transactions that look like a CoinJoin: not counted as mixing
  incomplete: string[]; // script hex
  unmatched_events: number[];
  withdrawals_without_txid: number[];
  overrides: DoxxOverride[]; // the user's, holding (ADR 0010: manual overrides persist)
  suppressed: (Point & { link: DoxxLink })[]; // the coin, and a link the user's removals kept off it (T-511)
};
export type DoxxOverride = Point & { id: number; entity: number; present: boolean; made_at: string };

export const getSellPlan = (session: string) => call<Plan>(session, "GET", "/api/sell-planner");

/** The user's answer whether an identity-knowing owner can link a coin; it replaces a holding answer. */
export const setDoxxOverride = (session: string, coin: Point, entity_id: number, present: boolean) =>
  call<{ id: number }>(session, "POST", "/api/tags/doxx-override", { ...coin, entity_id, present });

export const withdrawDoxxOverride = (session: string, id: number) =>
  call<{ id: number }>(session, "POST", "/api/tags/doxx-override/withdraw", { id });

// --- Reports (services/reports; PLAN §8, M7, ADR 0040, ADR 0044, T-503, T-507, T-508) -------------------
// USD amounts are the API's exact-cent text and are shown as given, never parsed into numbers.

export type StaleWarning = { event: number; method: string; standing_order: boolean; warning: string };
export type AccountSetting = {
  id: number;
  kind: string;
  standing_method: string | null;
  automatic: boolean;
  issues_1099da: boolean;
};
/** A coin tracing record changed after the chain had settled what it changes (ADR 0041 §5, as ADR 0050
 * amends it): a link removed or entered again after its output was spent, or a later tracking start set
 * or changed after a coin it classifies arrived. A record's first entry is never one. */
export type AfterTheFact = {
  log: number;
  at: string;
  kind: "link" | "tracking_start";
  subject: string; // the output (txid:vout), or the account's id
  txid: string; // the spend, or the first coin it classifies
  coin_at: string; // that transaction's block time
};

/** What every report carries, blocked or not (PLAN §8, T-503, T-507), with the stale warnings (T-508). */
export type Envelope = {
  stale: StaleWarning[];
  automatic: number[];
  after_the_fact: AfterTheFact[];
  app_version: string;
  ruleset: string;
  settings: { time_zone: string; confirmations: number; accounts: AccountSetting[] };
  input_hash: string;
  input_hash_format: number;
  unsupported: string[];
  /** The unsupported situations the data suggests may apply (T-507): fixed text from the app. */
  suggested: string[];
  /** The stated tax positions (PLAN §8), ADR 0040's among them: on a blocked report too (PLAN M7). */
  positions: string[];
};
export type Blocking =
  | { kind: "missing_lots"; event: number; sats: number; proceeds: string }
  | { kind: "unknown_basis"; lot: string }
  // a wallet with no tracking start, whose unconfirmed transactions the last mempool pass couldn't check,
  // or with a script the chain sync hasn't scanned through the reference tip (ADR 0048), names its
  // account; every other untraced block, its event (ADR 0041)
  | { kind: "untraced"; account: number; reason: "no_tracking_start" | "mempool_unchecked" | "scan_incomplete" }
  // a chain-order or date block also names the other event (ADR 0046 §1)
  // an opening allocation's `opening_identical_outputs` also names the outputs, by outpoint
  | { kind: "untraced"; event: number; reason: string; other?: number; other_txid?: string; outputs?: string[] }
  // a transaction from outside paying a traced wallet coins the run can't pass (ADR 0041 §4)
  // with `spends`, instead a transaction spending its coins that no stored event records (ADR 0041 §2)
  | {
      kind: "untraced";
      account: number;
      txid: string;
      reason: string;
      other?: number;
      other_txid?: string;
      spends?: boolean;
    }
  // a transaction spending a traced wallet's coins that no stored event records, which the engine blocked
  | { kind: "untraced"; transaction: string; reason: string }
  // a received coin no link covers, after its wallet's tracking start (ADR 0041 §3)
  | { kind: "untraced"; outpoint: string; reason: string }
  | { kind: "reorged"; event: number }
  // a 2025 opening allocation of more sats than its account held, or allocating more basis in all than the
  // lots it replaced (ADR 0008 §6)
  | { kind: "opening_mismatch"; event: number; held: number; allocated: number; linked: number }
  | {
      kind: "opening_basis_added";
      allocated: string;
      replaced: string;
      allocated_loss_side: string;
      replaced_loss_side: string;
    }
  // a removed transaction no stored event names: a received coin's, or a link's (T-506)
  | { kind: "reorged"; txid: string };
/** A lot part as the ledger shows it: an allocation, a gift given or a moved part. */
export type Part = {
  lot: string;
  sats: number;
  basis: string;
  acquired: string;
  event: number;
  proceeds?: string;
  long_term?: boolean;
  into?: string;
  to?: number;
  carried_fee?: number;
  carried_from?: string[];
};
export type Late = { event: number; identified_at: string; replayed: boolean; standing: Part[] };
/** A built report's shared fields (ADR 0040: the late warnings and a stopped replay); a blocked run has
 * no figures, so it has neither. */
// the replay stopped at a stored event, or at a coin received from outside (ADR 0041 §4)
export type Built = {
  late: Late[];
  replay_stopped: number | { outpoint: string } | { transaction: string } | null;
};
export type Blocked = { blocked: Blocking[] };
export type Term = { rows: number; proceeds: string; basis: string; gain: string };
export type Form8949 = {
  tax_year: number;
  rows: {
    box: string;
    description: string;
    acquired: string;
    inherited: boolean;
    sold: string;
    proceeds: string;
    basis: string;
    gain: string;
    long_term: boolean;
    event: number;
    lot: string;
    late: boolean;
    late_replayed: boolean;
  }[];
  totals: ({ box: string } & Term)[];
};
export type IncomeSummary = {
  tax_year: number;
  rows: { event: number; received: string; sats: number; fmv: string }[];
  total: string;
};
export type YearSummary = { tax_year: number; short: Term; long: Term };
export type HoldingsReport = {
  as_of: string;
  rows: {
    lot: string;
    account: number;
    acquired: string;
    sats: number;
    basis: string;
    loss_basis: string | null;
    loss_from: string | null;
    long_term: boolean;
    loss_long_term: boolean | null;
  }[];
  /** Each lot's part on each coin a coin-traced wallet holds, with its share of the lot's bases (ADR 0041). */
  coins: HeldCoin[];
};
export type HeldCoin = {
  outpoint: string; // txid:vout
  lot: string;
  sats: number;
  basis: string;
  loss_basis: string | null;
  acquired: string;
  long_term: boolean;
  loss_long_term: boolean | null;
};
export type Pick = { lot: string; sats: number };
export type Movement = {
  kind: string;
  leaving_kind?: string; // a coin-traced wallet's transaction: its leaving event's kind (ADR 0041 §2)
  event?: number; // a stored event's id; a coin received from outside has its outpoint instead
  outpoint?: string;
  transaction?: string; // a wallet transaction no stored event records: its txid (ADR 0041 §2)
  // a chain event's block time, and the user's override of it that set its tax date (ADR 0046 §6)
  block_time: string | null;
  block_time_override: string | null;
  account: number;
  on: string;
  sats: number;
  at?: string;
  picks?: Pick[] | null;
  identified_at?: string | null;
  proceeds?: string;
  basis?: string | null;
  fmv?: string | null;
  to?: number;
  fee_sats?: number;
  allocations: Part[];
  gifts: Part[];
  moves: Part[];
  created: { lot: string; acquired: string; sats: number; basis: string; unknown_basis: boolean }[];
  draws: { lot: string; sats: number; outpoint: string }[]; // a received coin's pool draws (ADR 0041 §4)
  // a 2025 opening allocation's: the lots it replaced, the lots it made and when the user made it
  replaced?: {
    lot: string;
    acquired: string;
    sats: number;
    basis: string;
    loss_basis: string | null;
    loss_from: string | null;
    always_long: boolean;
    unknown_basis: boolean;
  }[];
  lots?: OpeningLot[];
  recorded_at?: string;
  // where a consolidation's or a wallet gift's fee basis went (ADR 0043): `basis` is what went to `onto`
  // (the lower of a gift lot's two where it joins another lot); `onto` null where it isn't recovered (a
  // gift's; an untraceable consolidation's with no lot left only behind a block, which builds no trail);
  // `kept` where it stays with the fee's own lot (`onto` is the lot, or the fragment this transaction
  // split off from it), as the engine records it, not read from the lots' names
  fees: { lot: string; sats: number; basis: string; loss_basis: string | null; onto: string | null; kept: boolean }[];
  method: string | null;
  late: Late | null;
  stale: boolean;
  dropped_picks: Pick[] | null;
  dropped_at: string | null;
  ignored_by_automatic: boolean;
  standing_order: boolean;
  txid: string | null;
};
// `pool`: a coin-traced wallet's lots on no coin at the year's end, probably a duplicate buy or an
// unrecorded sale (ADR 0041 §4)
export type PoolLot = { account: number; lot: string; sats: number };
/** A 2025 opening allocation recorded after its deadline: the first 2025 sale, disposition or transfer
 * (an event's id, `{outpoint}` or `{transaction}`), or the 2025 return's due date if `first` is null. */
export type LateOpening = {
  event: number;
  recorded_at: string;
  deadline: string;
  first: number | { outpoint: string } | { transaction: string } | null;
};
/** Sats and basis allocated for an acquisition date unlike those of the lots replaced (ADR 0008 §6). */
export type OpeningDiffers = {
  acquired: string;
  always_long: boolean;
  loss_from: string | null;
  allocated_sats: number;
  allocated_basis: string;
  allocated_loss_basis: string;
  replaced_sats: number;
  replaced_basis: string;
  replaced_loss_basis: string;
  unknown: boolean;
  fifo: string | null;
  gift: boolean;
};
export type AuditTrail = {
  tax_year: number;
  movements: Movement[];
  pool: PoolLot[];
  not_recorded: string[];
  opening_late: LateOpening[];
  opening_differs: OpeningDiffers[];
};
/** A report as a route returns it: the envelope, and either its figures or what blocks it. */
export type Report<T> = Envelope & (Blocked | (Built & T));

export const isBlocked = <T,>(r: Report<T>): r is Envelope & Blocked => "blocked" in r;

export const getReport8949 = (session: string, year: string) =>
  call<Report<Form8949>>(session, "GET", `/api/reports/8949?year=${encodeURIComponent(year)}`);
export const getIncomeReport = (session: string, year: string) =>
  call<Report<IncomeSummary>>(session, "GET", `/api/reports/income?year=${encodeURIComponent(year)}`);
export const getSummaryReport = (session: string, year: string) =>
  call<Report<YearSummary>>(session, "GET", `/api/reports/summary?year=${encodeURIComponent(year)}`);
/** The lots held on the tax year's last day, December 31. */
const getHoldingsOn = (session: string, asOf: string) =>
  call<Report<HoldingsReport>>(session, "GET", `/api/reports/holdings?as_of=${encodeURIComponent(asOf)}`);
export const getHoldingsReport = (session: string, year: string) => getHoldingsOn(session, `${year}-12-31`);
/** The holdings on today's date in the time zone tax dates are taken in; the report names the date. */
export const getHoldingsToday = (session: string) => getHoldingsOn(session, "today");
export const getAuditTrail = (session: string, year: string) =>
  call<Report<AuditTrail>>(session, "GET", `/api/reports/audit-trail?year=${encodeURIComponent(year)}`);

// --- Report exports (services/exports; PLAN §8, M7, ADR 0045, architecture §6, T-108, T-702) ------------

export type ExportWhich = "8949" | "income" | "summary" | "holdings" | "audit-trail";
export type ExportFormat = "csv" | "json";
/** A tax year's export; holdings are the lots held on its last day, December 31. */
export const exportBody = (which: ExportWhich, year: string, format: ExportFormat) =>
  which === "holdings" ? { as_of: `${year}-12-31`, format } : { year, format };
const EXPORT_BLOCKED = "This report is blocked, so it can't be exported. Resolve what it shows first.";
const EXPORT_NAME = /^attachment; filename="([a-z0-9][a-z0-9._-]{0,99}\.(?:csv|json))"$/;

/** Writes the export under the data directory's exports folder, on the volume; the file's name. */
export async function saveExport(session: string, which: ExportWhich, year: string, format: ExportFormat) {
  try {
    return await call<{ name: string }>(session, "POST", `/api/exports/${which}`, exportBody(which, year, format));
  } catch (e) {
    throw e instanceof ApiError && e.status === 409 ? new ApiError(409, EXPORT_BLOCKED) : e;
  }
}

/** The export as a file for the browser to save: a POST with the bearer header, never a GET link
 * (architecture §6, T-108). The name is the app's own, checked before it is used. */
export async function downloadExport(session: string, which: ExportWhich, year: string, format: ExportFormat) {
  const response = await fetch(`/api/exports/${which}/download`, {
    method: "POST",
    headers: { ...auth(session), "Content-Type": "application/json" },
    body: JSON.stringify(exportBody(which, year, format)),
  });
  if (response.status === 401) throw new SessionError("The session was not accepted. Restart the app.");
  if (response.status === 409) throw new ApiError(409, EXPORT_BLOCKED);
  if (!response.ok) {
    const data: unknown = await response.json().catch(() => ({}));
    const error = (data as { error?: unknown }).error;
    throw new ApiError(response.status, typeof error === "string" ? error : `The app refused (${response.status}).`);
  }
  const name = EXPORT_NAME.exec(response.headers.get("Content-Disposition") ?? "")?.[1] ?? `export.${format}`;
  return { name, blob: await response.blob() };
}

// --- Coin tracing (ADR 0041, ADR 0046 §6; the routes in backend/coinacct/api/app.py) --------------
// A txid travels only in a body or a response, never in a URL (T-105); an event id is opaque.

export type TrackingStart = { account: number; start: string; entered_at: string };
export const getTrackingStarts = (session: string) =>
  call<{ tracking_starts: TrackingStart[] }>(session, "GET", "/api/tracking-starts");
export const setTrackingStart = (session: string, account: number, start: string) =>
  call<{ account: number }>(session, "POST", "/api/tracking-starts", { account, start });
export const clearTrackingStart = (session: string, account: number) =>
  call<{ account: number }>(session, "POST", "/api/tracking-starts/clear", { account });

export type EventLink = { txid: string; vout: number; sats: number; source: string; linked_at: string };
export const getLinks = (session: string, eventId: number) =>
  call<{ id: number; links: EventLink[] }>(session, "GET", `/api/events/links?event_id=${eventId}`);
export const addLink = (session: string, eventId: number, txid: string, vout: number, sats: number) =>
  call<{ id: number }>(session, "POST", "/api/events/links", { id: eventId, txid, vout, sats });
export const removeLink = (session: string, eventId: number, txid: string, vout: number) =>
  call<{ id: number }>(session, "POST", "/api/events/links/remove", { id: eventId, txid, vout });

export type BlockTime = { id: number; txid: string; blockhash: string; at: string; made_at: string };
export const getBlockTimes = (session: string) =>
  call<{ block_times: BlockTime[] }>(session, "GET", "/api/block-times");
export const setBlockTime = (session: string, txid: string, at: string) =>
  call<{ id: number }>(session, "POST", "/api/block-times", { txid, at });
export const withdrawBlockTime = (session: string, id: number) =>
  call<{ id: number }>(session, "POST", "/api/block-times/withdraw", { id });

// --- Prices (PLAN §6, ADR 0039; the routes in backend/coinacct/api/app.py) ------------------------

/** How a price refresh reaches the price sources; null until the user has chosen (ADR 0039). */
export type PriceProxy = { mode: "direct" } | { mode: "socks5"; host: string; port: number };
/** `price_proxy_error`: a damaged stored choice's fixed message with its remedy (T-408); `price_proxy` is
 * then null, and choosing again fixes it. */
export type Settings = {
  time_zone: string;
  confirmations: number;
  price_proxy: PriceProxy | null;
  price_proxy_error: string | null;
};
export type RefreshJob = {
  id: number;
  state: "queued" | "running" | "done" | "failed" | "cancelled";
  error: string | null;
  batch: number | null;
};
export type PriceStatus = {
  last_refresh: {
    batch: number;
    at: string;
    usd_through: string | null;
    usd_stale: boolean; // as the refresh found it, when it ran
    usd_stale_today: boolean; // by the same rule, as of today's UTC date
    hashes: Record<string, string>;
    flags: Record<string, number>;
  } | null;
  reference_through: string | null;
  refresh_job: RefreshJob | null;
};

export const getSettings = (session: string) => call<Settings>(session, "GET", "/api/settings");
export const setPriceProxy = (session: string, proxy: PriceProxy) =>
  call<{ price_proxy: PriceProxy }>(session, "POST", "/api/settings/price-proxy", proxy);
export const getPriceStatus = (session: string) => call<PriceStatus>(session, "GET", "/api/prices/status");
/** `proxy` is the choice the view shows: the refresh runs only on that route, else a 409 (T-302). */
export const refreshPrices = (session: string, proxy: PriceProxy) =>
  call<{ job: number }>(session, "POST", "/api/prices/refresh", { proxy });
/** One of the last price refresh jobs this run (architecture §3: the SPA polls its job); a 404 for any other id. */
export type JobStatus = RefreshJob & { name: string };
export const getJob = (session: string, id: number) => call<JobStatus>(session, "GET", `/api/jobs/${id}`);
