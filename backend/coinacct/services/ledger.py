"""The user's ledger through the lot engine (PLAN §7, M6): the stored events as the engine's input, and the
run (THREAT_MODEL T-501, T-507, T-508).

- **Ids.** An engine event's id is the stored event's id as text, and its account the tax account's id as
  text, so a lot an acquisition makes is named by that id, and a part of it moved on by `<id>@…`, as the
  stored choices of lots name them (`storage.events`).
- **Tax dates.** An event's tax date is the date of its moment in the user's time zone (PLAN §7), the
  `time_zone` setting (`storage.settings`), read in the same snapshot as the events; a traced spend's is
  its block time's (chain order, below). The run keeps the zone's name (`Run.time_zone`) for the report
  envelope. Events go to the engine in the order of their moments, chain events first at an equal
  moment, which keeps their tax dates in order too.
- **Fees.** A buy's fee was withheld from the sats bought (ADR 0043): its lot holds the sats credited, the
  sats less the fee, at the full cash paid. A movement's fee is the engine's `fee_sats`.
- **Choices.** An event's stored choice of lots becomes its picks, with when it was made; an event
  without one uses its account's standing method. So does every event of an account in automatic mode
  over a FIFO standing order or none (ADR 0021 §1, the default): the app selects its lots by the
  standing method, a stored choice is not used, and nothing there is late. A choice that went stale,
  naming a lot the run doesn't make, more sats than that lot holds, or lots of an account the run
  leaves without any (an edit elsewhere moved other lots, or, until #313, the choice named another
  account's lot), takes the standing method too: the engine refuses it, and the run drops that choice
  and runs again. A withdrawal's stored basis for unrecorded sats is the event's own data, not a
  choice, so an account that has lots after an edit still refuses it, naming the event. So does a
  transfer's choice that leaves too few other sats for its fee: its lots are still held, and the
  standing method for the whole transfer would move other lots (ADR 0043). A choice naming a lot the
  run does make stands. The run lists both apart: automatic mode's unused choices, and the stale
  ones, which a report shows with a warning, since the user's identification wasn't used. The run
  keeps every stored choice (`Run.chosen`), so the audit trail can show a stale one's dropped picks.
- **Txids.** The engine's events carry none; the run keeps each stored event's txid by its id
  (`Run.txids`), for the audit trail (T-503).
- **Methods.** An account's standing order of FIFO is passed on; a standing order of specific
  identification, or none, leaves FIFO, the engine's only standing method and the statutory fallback.
- **Reorgs.** The run lists the stored events whose txid a reorg removed and the review queue still
  holds (`storage.chain_cache.pending_review`, read in the same snapshot; T-207, T-506): they block
  reports (`services.reports`) until the user checks them.
- **Holdings as of a date** (`run_upto`): the engine's run of the same input up to that tax date, with
  the same methods and coin-traced wallets, so the choices the whole run dropped as stale stay dropped.
- **Coin-traced wallets** (ADR 0041; `traced_wallets`). The engine can't tell a self-custody account
  from an exchange's, so every self-custody account goes to it in `wallets`, with its tracking start
  (none: the engine blocks it, `no_tracking_start`, §3). Its lots follow its coins, from the chain
  cache, read in the same snapshot:
  - **a spend** (any event leaving it: a sale, spend or gift, a deposit or a self-transfer) goes as
    the `WalletTx` of the transaction its txid names: every input in vin order, with its value and
    the account that owns its script, and every output. An output of the user's is its owner's (a
    self-transfer's when it is the destination's, else change or unclassified); any other pays the
    event (a deposit's, to its exchange account), so an output no event covers, or sats that don't
    match, block in the engine (§2, §3). A zero-value output (an OP_RETURN, say) pays no event and
    carries no lots. Its stored choice of lots isn't used: the coins identify them (`Run.traced`),
    whatever the account's mode (#315's note on #293), unless the engine blocks the spend, which is
    then figured by its account's FIFO order, provisionally. A spend that can't be traced leaves its
    account out of this run's coin-traced wallets, so the account is figured by FIFO, provisionally,
    and the spend blocks: one with no txid, or whose transaction isn't in the chain cache whole
    (`no_transaction`; every chain sync caches the confirmed transactions events and links name, a
    bounded number per sync, `services.named_txs`, and the graph view those it opens); two or more
    leaving events naming one transaction (`shared_transaction`, §3's more than one leaving event,
    or several accounts); a deposit or
    self-transfer whose fee isn't its transaction's (`fee_mismatch`, ADR 0043); and one none of whose
    transaction's outputs would pay it (`unpaid_output`: a self-transfer's destination script isn't
    recorded, say, or the transaction pays only the wallet's own scripts). A wallet whose recorded
    standing method is `specific` isn't traced at all: coin tracing supports only oldest-first (§3,
    "Other methods"), so each of its spends blocks (`other_method`) and it uses its own method.
  - **a link** (an arrival's lots on a wallet output, `storage.tracing`) is passed as a `Coin` with
    the output's value, in the canonical order (largest first, then by script, §2.3), only if the
    output is cached, its script is the arrival wallet's, its value isn't zero, its transaction isn't
    a traced spend's (whose outputs that spend's lots fill, §2.6), the event names no other txid, the
    lot entered no more than two hours after the output's block time (§1), and, when the transaction
    spends any of the user's own coins, the links cover the output whole (T-508). Otherwise the event's
    links are left out and it blocks (`bad_link`; `no_transaction` while a sync can still settle it,
    `_link_check`, #527): its lots stay in the wallet's pool, so spending
    the coin blocks too (`uncovered`). So does every arrival linked to one of two outputs of a
    transaction with the same value and script (`identical_outputs`, §3), whichever events link them:
    the canonical order can't tell them apart, and the lots they'd get may differ. A single
    acquisition linked to both doesn't: its lots are one lot, so they get the same.
  - **unconfirmed:** a transaction a spend or link names with fewer confirmations than the user's
    threshold (`unconfirmed`, ADR 0041 §5, T-207): the `confirmations` setting (`storage.settings`,
    1 to 100, `DEFAULT_CONFIRMATIONS` until set), read in the same snapshot as the events.
  - **outpoints** are the chain's: a coin two traced spends name stops the run (T-207).
  - **chain order** (ADR 0046 §1, §5): a spend whose transaction's position in its block isn't known
    yet waits for the next sync (`no_transaction`). The rest run in chain order, each at its ordering
    moment, the later of its block time and the moment before it; its tax date and recorded time are
    its block time's. One whose moment would pass an off-chain stored event of an account its
    transaction touches (`chain_order`), or fall on another date than its block time (`chain_date`),
    blocks naming that event, and its account is left out (`_ordered`).

  - **coins received from outside** (§4, `_receipts`): every output the chain sync saw paying a traced
    wallet's script (`Receipt`) whose transaction spends none of the user's coins goes to the engine as
    `Received`, in chain order with the spends (its moment, place and rank, ADR 0046 §1), so it draws from
    the wallet's pool if it arrived before the tracking start (judged by its block time, §2) and blocks
    otherwise (`unrecorded_receipt`); a pool short of it leaves a placeholder lot that blocks. Left out: a
    wallet without a start (it blocks already), an output its links cover whole (its arrival brings its
    lots, moved to just before its transaction where it is recorded after it, ADR 0046 §3, `_moves`), and a
    zero-value output. An output its links cover only in part goes to the engine whole: the engine takes the
    linked sats from the arrivals' lots, and the rest draws or blocks as an unlinked coin's (#293); one the
    scan hasn't recorded blocks (`unscanned_output`). Not passed: such a coin from a transaction spending
    the user's own coins (from a wallet left out of the run, whose spend blocks already); spending its part
    blocks as `uncovered`. A transaction the cache can't vouch for yet (not cached in the sync's block, not
    positioned, or not paying what the sync recorded), one below the confirmation threshold (ADR 0041 §5), a
    wallet with a method tracing doesn't support (§3), two identical outputs to the wallet, or a crossing
    (of its own wallet's events only) or date change blocks (`UncheckedCoin`), and the wallet is left out. A
    provably unspendable output is burned, never a coin. A wallet with a script the chain sync hasn't
    scanned through the reference tip blocks too, so a coin in a range not scanned yet is never silently
    missing (`_unscanned`, `scan_incomplete`; ADR 0048, #465).

  - **wallet transactions no stored event names** (§2, `_unnamed`): a consolidation, or an unrecorded
    spend, goes to the engine as a wallet transaction with no leaving event.

The engine refuses input it can't use (`EngineError`); the run then stops with a fixed message naming
the event when the refusal names one (`refused`), which the API shows as a 422.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Callable, Collection, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from itertools import islice
from typing import Final, Literal
from zoneinfo import ZoneInfo

from coinacct.chain.mempool import MempoolView
from coinacct.chain.spenders import BIP30_OVERWRITTEN
from coinacct.domain.chain import Outpoint, Tx, TxOut
from coinacct.domain.money import usd
from coinacct.services.imports import ImportRefused, db_errors, scanned_scripts
from coinacct.storage import accounts, block_times, chain_cache, events, settings, tracing
from coinacct.storage.db import Connection, DbBusy, DbError
from coinacct.storage.events import ACQUISITIONS, DISPOSALS, OPENING, OPENING_DAY, Choice, Stored
from coinacct.storage.tracing import Linked, TrackingStart
from coinacct.tax import engine
from coinacct.tax import tracing as engine_tracing
from coinacct.tax.engine import (
    Acquisition,
    Allocation,
    ChainPlace,
    Coin,
    Disposal,
    Event,
    GiftGiven,
    Method,
    MissingLots,
    Moved,
    OpeningBasisAdded,
    OpeningMismatch,
    Pick,
    Received,
    Result,
    Spent,
    Transfer,
    UnknownBasis,
    Untraced,
    Wallet,
    WalletTx,
)

# the engine's result types are re-exported for the API, which imports only services (architecture §2)
__all__ = [
    "RECEIVED",
    "REFUSED",
    "UNNAMED",
    "Allocation",
    "GiftGiven",
    "Ledger",
    "MissingLots",
    "Moved",
    "OpeningBasisAdded",
    "OpeningMismatch",
    "Run",
    "Unchecked",
    "UncheckedCoin",
    "UncheckedWallet",
    "UnknownBasis",
    "Untraced",
    "automatic_accounts",
    "engine_events",
    "ignored_choices",
    "named",
    "refused",
    "run_upto",
    "standing_methods",
    "traced_wallets",
]

DEFAULT_CONFIRMATIONS: Final = settings.DEFAULT_CONFIRMATIONS  # T-207's default, until the user sets one
ALLOWANCE: Final = timedelta(hours=2)  # a lot may enter this long after its output's block time (ADR 0041 §1)
_TX: Final = "tx"  # a wallet transaction's engine id is its leaving event's, after this prefix
RECEIVED: Final = "rx"  # a received coin's engine id is its outpoint, after this prefix (`Received`)
# a wallet transaction no stored event names (a consolidation, or an unrecorded spend): its engine id is
# its txid, after this prefix (`_unnamed`)
UNNAMED: Final = "cx"

type Chosen = Mapping[int, tuple[tuple[Choice, ...], datetime]]


def ignored_choices(stored: Sequence[Stored], chosen: Chosen, automatic: frozenset[int]) -> frozenset[int]:
    """The events whose stored choice the run doesn't use from the start: those of accounts in
    automatic mode (ADR 0021 §1)."""
    account = {s.id: s.event.account for s in stored}
    return frozenset(i for i in chosen if account.get(i) in automatic)


# the engine's refusal of a stored choice naming a lot the run doesn't make, more sats than a lot holds
# (`tax.engine` `_checked_picks`), or lots in an account the run leaves without any
# (`_unrecorded_if_needed`): the choice went stale after an edit elsewhere, or, until a choice is
# checked when it is made (#313), named another account's lot. A transfer's choice that leaves too few
# other sats for its fee (`_with_fee`) is not stale: its lots are still held, and taking the standing
# method for all of it would move other lots than the user identified (ADR 0043), so that refusal
# stops the run, naming the event (#317)
_STALE: Final = re.compile(
    r"(?:event '(?P<event>[1-9][0-9]{0,18})': "
    r"(?:lot '[0-9A-Za-z_.:@#-]{1,400}' (?:isn't held in account '[1-9][0-9]{0,18}'"
    r"|holds fewer sats than chosen))"
    r"|transfer '(?P<transfer>[1-9][0-9]{0,18})': an account without lots has none to choose)",
    re.ASCII,
)
# the fixed refusal when the stored events can't be used and no event can be named (T-403)
REFUSED: Final = "the lot engine can't use the stored events: check them, or restore from a backup"
# the event an engine refusal names, as `str(id)` of a stored event (`engine_events`)
# (a wallet transaction's, `tx` and its leaving event's id)
_REFUSED: Final = re.compile(
    r"(?:event|acquisition|disposal|transfer|gift|wallet tx) '(?:tx)?([1-9][0-9]{0,18})'", re.ASCII
)


def _stale_choice(error: engine.EngineError, chosen: Chosen, ignored: set[int]) -> int | None:
    """The event whose stored choice `error` refuses as stale, if it is one the run can ignore."""
    match = _STALE.fullmatch(str(error))
    event_id = None if match is None else int(match.group("event") or match.group("transfer"))
    return event_id if event_id in chosen and event_id not in ignored else None


def refused(error: engine.EngineError) -> ImportRefused:
    """The engine's refusal as a fixed message naming only the event's id: the engine's own text can
    repeat stored lot ids and kinds (T-403)."""
    match = _REFUSED.match(str(error))
    if match is None:
        return ImportRefused(REFUSED)
    return ImportRefused(
        f"the lot engine can't use event {int(match.group(1))} as stored: check it, its accounts and its lots"
    )


# Every USD amount here (`usd`, `fmv`, `missing_basis`) is storage's, in exact cents at exponent -2 with
# no negative zero (`storage.events._row`, `_event`), and is passed on unchanged: the report envelope's
# input hash takes no other spelling and refuses the report otherwise (`services.reports._canonical`;
# `test_ledger.py` `test_every_usd_amount_from_storage_is_in_exact_cents_395`). Coin tracing's inputs
# (`traced_wallets`) carry sats and chain data only; a wallet transaction's leaving event is a stored
# event's. An opening allocation's lots' amounts reach it in that form too (`_arrival` passes each
# through `domain.money.usd`, which quantizes to the cent, refuses anything finer and maps -0.00 to
# 0.00), or every report over such an input would be refused.


type Check = Literal[
    "bad_link",
    "identical_outputs",
    "unconfirmed",
    "no_txid",
    "no_transaction",
    "shared_transaction",
    "fee_mismatch",
    "unpaid_output",
    "other_method",
    "chain_order",
    "chain_date",
    "override_stale",
    "arrival_date",
    "arrival_order",
]


@dataclass(frozen=True, slots=True)
class Unchecked:
    """Blocking: what the ledger's own checks of the chain data found (ADR 0041 §1, §3, §5; T-207),
    naming the stored event. `bad_link`: its links were left out (`traced_wallets`), since the chain
    contradicts them or no sync can settle them; while the next sync still can (their transaction isn't
    cached, whole or placed yet), it is `no_transaction` instead, as for a spend (#527, `_link_check`).
    `identical_outputs`: its links were left out, since an output they name shares value and script
    with another linked output of its transaction, and more than one event, or one that isn't an
    acquisition, links them (§3).
    `unconfirmed`: the transaction it names has fewer confirmations than the user's threshold (`Chain`,
    T-207). The rest are a spend from a self-custody account that can't be traced, so the account isn't
    coin-traced in this run and its figures are FIFO's, provisionally: `no_transaction`, its transaction
    isn't in the chain cache whole (the chain sync caches it once it is confirmed and the node has it,
    `services.named_txs`), though on a linked arrival it only drops the links, as `bad_link` does;
    `shared_transaction`, another leaving event names its transaction (§3);
    `fee_mismatch`, a deposit's or self-transfer's fee isn't its transaction's (ADR 0043);
    `unpaid_output`, no output of its transaction would pay it (`_pays`), so the engine would refuse it
    (§2); `other_method`, its wallet's recorded standing method isn't oldest-first (`specific`), which
    coin tracing doesn't support yet (§3, "Other methods"), so the wallet isn't traced and uses its own
    method, provisionally: each of its spends blocks, and so does each linked arrival into it and each
    self-transfer into it from a traced wallet, so the wallet blocks whether or not it has spent yet.
    `chain_order` and `chain_date` (ADR 0046 §1, `_ordered`): its ordering moment would reach the
    stored event `other`, of an account its transaction touches, or `other` is an arrival linked to a
    coin it spends that would run after that moment (`_arrives_late`), or the moment would fall on
    another date than its block time (pushed there by the chain event `other`, or by the received
    transaction `other_txid`, which is no stored event), so its account isn't traced in this run.
    `arrival_order` and `arrival_date` (ADR 0046 §3, `_moves`): a linked arrival recorded at or after its
    coin's block time can't be moved to just before its coin's transaction, since the move would reorder
    it against the stored event `other` of one of its accounts, recorded from the coin's block time to
    the arrival's own, or its tax date is later than its coin's; its wallet isn't traced in this run.
    `override_stale`: the user's override of its transaction's block time (ADR 0046 §6) was set against
    another block than the one the transaction is cached in now (a reorg moved it), or is no longer
    within two hours of its block's time, so it can't be applied, nor silently dropped: the user sets it
    again or withdraws it."""

    event: int
    reason: Check
    # the other stored event a chain-order block names, or, for a `bad_link` that over-fills an output
    # with earlier events' links, the first of those events (#534): the wrong link may be another of them
    other: int | None = None
    other_txid: str | None = (
        None  # or the transaction no event names (received, or unnamed) that pushed a `chain_date` block
    )


CoinCheck = Literal[
    "no_transaction",
    "cache_mismatch",
    "unscanned_output",
    "unconfirmed",
    "other_method",
    "identical_outputs",
    "chain_order",
    "chain_date",
    "override_stale",
]


@dataclass(frozen=True, slots=True)
class UncheckedCoin:
    """Blocking: a transaction from outside the user's wallets that pays traced wallet `account` coins
    the run can't pass to the engine (ADR 0041 §4, ADR 0046 §1), so the account isn't traced in this
    run. `no_transaction`: the chain cache has no usable copy of it in the block the chain sync saw it
    in, or its position there isn't known yet (the next sync caches it, `services.named_txs`).
    `cache_mismatch`: the cached copy contradicts the sync's rows (another block or height, an output
    twice, other sats or script); a cached copy never changes, so no sync mends it (T-408).
    `unscanned_output`: it pays the wallet an output the scan hasn't recorded (its script not scanned
    yet, or from a later start height), a coin the run would miss. `unconfirmed`: it has fewer
    confirmations than the user's threshold (ADR 0041 §5, T-207). `other_method`: the wallet's standing
    method isn't one tracing supports (ADR 0041 §3). `identical_outputs`: two of its outputs
    share value and script, so the canonical order can't tell which draws which lots (§2.3).
    `chain_order`, `chain_date` and `override_stale`: as `Unchecked`'s, for its ordering moment, naming
    the stored event `other`. With `spends`, it is instead a transaction spending the wallet's coins
    that no stored event records (`_unnamed`), with the same reasons."""

    account: int
    txid: str
    reason: CoinCheck
    other: int | None = None
    other_txid: str | None = None  # as `Unchecked.other_txid`
    # the transaction spends the wallet's coins, and no stored event records it (`_unnamed`, ADR 0041
    # §2), rather than paying it coins from outside
    spends: bool = False


@dataclass(frozen=True, slots=True)
class UncheckedWallet:
    """Blocking: traced wallet `account`'s unconfirmed transactions aren't known (ADR 0041 §5, T-207,
    T-205): no mempool pass holds yet, or the last one didn't cover one of its scripts (a busy script
    over the limit, a pass the node refused or garbled, or a script added since), so a spend or receipt
    below the threshold could be missed. A later sync's pass clears it, once every script is covered and
    under the limit; a busy script's stays until its transactions confirm. `scan_incomplete` (#465,
    T-210): the chain sync hasn't scanned one of its scripts through the reference tip (the first sync,
    a new address, a grown descriptor window, or a catch-up under way), so a coin it received could be
    missing from its holdings and pool draws; the sync clears it once it finishes. The account isn't
    traced in this run."""

    account: int
    reason: Literal["mempool_unchecked", "scan_incomplete"] = "mempool_unchecked"


Blocked = Unchecked | UncheckedCoin | UncheckedWallet


@dataclass(frozen=True, slots=True)
class Receipt:
    """An output paying one of a self-custody account's scripts, as the chain sync recorded it
    (`chain_cache.activity_for`): `sats` on output `vout` of `txid`, in block `blockhash`."""

    account: int
    txid: str
    vout: int
    sats: int
    blockhash: str
    height: int | None = None  # the block's height, as the sync recorded it
    script_hex: str | None = None  # the script it pays, as the sync recorded it


@dataclass(frozen=True, slots=True)
class Spending:
    """A coin of one of a self-custody account's scripts spent by input `vin` of `txid`, as the chain
    sync recorded it (`chain_cache.activity_for`), in block `blockhash`."""

    account: int
    txid: str
    vin: int
    blockhash: str
    height: int | None = None  # the block's height, as the sync recorded it
    prevout: Outpoint | None = None  # the coin it spends, as the sync recorded it
    sats: int | None = None  # and that coin's sats
    script_hex: str | None = None  # and its script


@dataclass(frozen=True, slots=True)
class Traced:
    """The coin-traced wallets' part of the engine's input (`traced_wallets`)."""

    wallets: dict[str, Wallet]  # every self-custody account the run traces, with its tracking start
    coins: dict[int, tuple[Coin, ...]]  # each arrival's checked links, in the canonical order
    spends: dict[int, Tx]  # each traced wallet's leaving event: the transaction it names
    owners: Mapping[str, int]  # each of the user's scripts: the self-custody account that owns it
    unchecked: tuple[Blocked, ...]
    # each traced spend's place in the chain, and its ordering moment (ADR 0046 §1, `_ordered`)
    places: Mapping[int, ChainPlace] = field(default_factory=dict)
    moments: Mapping[int, datetime] = field(default_factory=dict)
    received: tuple[Received, ...] = ()  # the coins received from outside (ADR 0041 §4, `_receipts`)
    linked_txids: frozenset[str] = frozenset()  # every link's txid, checked or not
    receipt_txids: frozenset[str] = frozenset()  # every transaction the sync saw pay a traced wallet
    # the wallet transactions no stored event names, with no leaving event (ADR 0041 §2, `_unnamed`)
    unnamed: tuple[WalletTx, ...] = ()
    # every block time override that holds, applied or stale, by id: the change-logged records (ADR 0046 §6)
    overrides: tuple[block_times.BlockTime, ...] = ()
    # each linked arrival moved to just before its coin's transaction (ADR 0046 §3, `_moves`): that
    # transaction's place, at which the arrival runs
    moved: Mapping[int, ChainPlace] = field(default_factory=dict)
    chain: Chain | None = None  # what it was checked against: for the after-the-fact marks (`after_the_fact`)
    # the outputs the current links cover whole (`_covered`): no tracking start classifies them
    covered: frozenset[str] = frozenset()


def _one(txs: Mapping[str, Sequence[Tx]], txid: str | None) -> Tx | None:
    """The one cached copy of `txid` with every input's spent output (`Tx.whole`), or None. The chain
    sync's caching step asks again for a txid whose only copy isn't whole (`services.named_txs`)."""
    copies = () if txid is None else txs.get(txid, ())
    if len(copies) != 1 or not copies[0].whole:
        return None
    return copies[0]


def _usable(chain: Chain, txid: str) -> Tx | None:
    """The one cached copy of a transaction, once its position in its block is known, or None. Until the
    next sync fetches the position, a copy can't be ordered against the wallet's other transactions, so
    whatever relies on it blocks (ADR 0046 §5, #524). It must be whole, or a coinbase: a miner's reward
    has no spent outputs to fetch, so its copy is never whole (#372), and its position is checked to be
    its block's first (`chain_cache.place`), since there are no inputs to vouch for it."""
    copies = chain.txs.get(txid, ())
    if len(copies) != 1 or txid not in chain.places or not (copies[0].whole or copies[0].coinbase):
        return None
    return copies[0]


def _link_check(
    chain: Chain, held: Sequence[Linked], e: events.Event, wallet: int
) -> Check | Literal["over_value"]:
    """Why an arrival's links were left out (#527): `bad_link` when the cache contradicts them already, or
    no sync can settle them; `no_transaction` while the next sync still can, as for a spend.
    - `bad_link`: one of BIP30's duplicate txids (T-208); the event names another txid; a txid cached in
      more than one block (only BIP30's duplicates are, so the cache is damaged); a copy, whole or not,
      whose outputs or block time contradict the links (`_coins`), or whose output a link claims more
      sats of than it holds; a placed whole copy or coinbase
      (a traced spend's, `_place`, since its outputs hold that spend's lots).
    - `no_transaction`: the transaction isn't cached yet, or its copy isn't whole (nor a coinbase) yet,
      or it is but its position isn't fetched yet (`services.named_txs`). A sync that the user DB or the
      node refuses leaves it so (#456, #457), as it does a spend. A link to an output of another
      wallet's spend that isn't placed yet turns `bad_link` once it is (§2.6), but only once that spend
      is traced: if its wallet stays out of tracing, the link may stand, so it waits.
    This judges one event's links. `traced_wallets` then judges a waiting link against every other link to the
    same copy, so what is known already contradicts it across events too (#534): a link that, with the links
    before it in the engine's order, claims more of an output than it holds is `bad_link`, naming the first
    earlier event whose links count (the wrong link may be another), while the earlier links still wait, as
    the engine takes them once the copy is placed; and links to identical outputs are `identical_outputs`
    unless one acquisition links them all (`_identical`). The over-fill check (`_overfilled`) runs only on a
    wallet's arrivals on a transaction no withdrawal into that wallet links, and leaves out the links on
    identical outputs and those over an output's value, which hold none of it in the engine; such a link
    (`over_value` here, `bad_link` in `_arrivals`) is judged with the waiting ones, so that one of identical
    outputs is `identical_outputs`, as once placed (#539). Not when a wallet may spend in its transaction (a
    stored leaving event of a self-custody wallet names it, or the sync saw it spend a wallet's coin;
    `_arrivals`): its outputs' links are `bad_link` once it is placed if that spend is traced, so the link
    stays `bad_link`, its twin waiting. That errs to the old verdict: if the spend isn't traced then, both are
    `identical_outputs`; and a spend the sync hasn't seen yet (a wallet's scan short of the block) can turn
    them `bad_link` once it is. Only the reason shown changes; every one blocks. A link to a coin already
    spent is the engine's, once the copy is placed, since only then is it known which came first. These
    verdicts are the cached copy's: a reorg that moves the transaction before it is placed may change them,
    and it puts the txid in the review queue, which blocks reports while it is there (`Run.reorged` for a
    stored event's txid, `Run.reorged_txids` for another's; clearing it is #359; #540)."""
    txid = held[0].link.txid if held else None
    if txid is None or txid in BIP30_OVERWRITTEN or e.txid not in (None, txid):
        return "bad_link"
    copies = chain.txs.get(txid, ())
    if not copies:
        return "no_transaction"  # the next sync caches it
    if len(copies) != 1 or _coins(e, wallet, held, copies[0], chain.owners) is None:
        return "bad_link"
    if any(h.link.sats > copies[0].outputs[h.link.vout].sats for h in held):  # vouts checked by `_coins`
        return "over_value"  # `bad_link`: over its output's value, which the engine blocks (ADR 0041 §1)
    if not (copies[0].whole or copies[0].coinbase):
        return "no_transaction"  # the next sync completes it
    return "bad_link" if txid in chain.places else "no_transaction"  # else the next sync places it


def _linked(chain: Chain, txid: str) -> Tx | None:
    """A link's transaction (`_usable`), or None. A link names a txid, not a block, so it can't tell
    BIP30's duplicate coinbases apart: a link to either txid blocks, whichever copy is cached (T-208)."""
    tx = _usable(chain, txid)
    return None if tx is None or (tx.coinbase and txid in BIP30_OVERWRITTEN) else tx


@dataclass(frozen=True, slots=True)
class Chain:
    """What the run reads besides the events, in their snapshot: the self-custody accounts, each named
    txid's cached copies, the self-custody account that owns each of the user's scripts, the
    self-custody accounts whose recorded standing method isn't oldest-first (ADR 0041 §3), and the
    confirmation threshold, the `confirmations` setting (T-207)."""

    self_custody: frozenset[int]
    txs: Mapping[str, Sequence[Tx]]
    owners: Mapping[str, int]
    other_method: frozenset[int] = frozenset()
    confirmations: int = DEFAULT_CONFIRMATIONS
    # each named txid's one cached copy's block height and position, where known (ADR 0046 §5)
    places: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    receipts: Sequence[Receipt] = ()  # every output the chain sync saw paying a self-custody script
    spendings: Sequence[Spending] = ()  # every coin of a self-custody script the chain sync saw spent
    mempool: MempoolView | None = None  # the last mempool pass a sync finished; None: none known yet
    # the self-custody scripts the chain sync hasn't scanned through the reference tip (#465, T-210):
    # every owned script outside `imports.scanned_scripts`, from the run's own snapshot
    unscanned: frozenset[str] = frozenset()
    # the user's block time overrides that hold, by txid (ADR 0046 §6)
    overrides: Mapping[str, block_times.BlockTime] = field(default_factory=dict)
    # the user's time zone, for a chain event's tax date and the date check (ADR 0046 §1): required, so
    # the check never runs in another zone than `engine_events`' tax dates
    zone: tzinfo = field(kw_only=True)


def traced_wallets(
    stored: Sequence[Stored],
    links: Mapping[int, Sequence[Linked]],
    starts: Mapping[int, TrackingStart],
    chain: Chain,
) -> Traced:
    """The wallets, links and spends the engine traces, checked against the chain cache (ADR 0041 §1,
    §3, §5, §6). A spend that can't be traced leaves its account out, blocking (`_spends`). Refused: a
    coin two cached spends name (T-207)."""
    unchecked: list[Blocked] = []
    # why each account is left out (`_Blocks.settling`): `_spends` leaves out a wallet whose method coin
    # tracing can't follow (§3), never only until a sync
    causes: dict[int, set[str]] = {a: {"other_method"} for a in chain.other_method & chain.self_custody}
    spends, left_out = _spends(stored, chain, unchecked, causes)
    several = frozenset(t for t, copies in chain.txs.items() if len(copies) > 1)
    coinbases = frozenset(t for t, copies in chain.txs.items() if any(c.coinbase for c in copies))
    blocks = _Blocks(unchecked, left_out, causes, several, coinbases | frozenset(BIP30_OVERWRITTEN))
    by_id = {s.id: s.event for s in stored}
    _unscanned(chain, frozenset(starts), blocks)
    _unconfirmed(chain, frozenset(starts), blocks)
    # first: a transaction spending the wallet's coins blocks as such (`spends`), not as a receipt
    unnamed = _unnamed(chain, stored, frozenset(starts), blocks)
    receipts = _receipts(chain, links, frozenset(starts), blocks)
    moved = _moves(stored, links, spends, unnamed, chain, blocks)
    _all_consistent(spends, {**receipts, **unnamed}, {i: links[i][0].link.txid for i in moved}, chain)
    while True:  # each pass blocks a move, or ends
        index = _index(stored, links, moved)
        order = _ordered(index, spends, {**receipts, **unnamed}, chain, blocks)
        found = _reordered(moved, order, {**receipts, **unnamed}, index, chain)
        if found is None:
            break
        blocks.add(*found)
        del moved[found[0].event]
    spends, places, moments = order.spends, order.places, order.moments
    # an unnamed transaction's outputs hold its lots too (§2.6); `whole`, the outputs links cover whole
    spent_txs = {tx.txid for tx in spends.values()} | {
        u.tx.txid for k, u in unnamed.items() if k in order.received
    }
    whole = _covered(chain, links)
    over_value: set[int] = set()
    shadow: set[int] = set()  # arrivals into a wallet left out until a sync: judged, never traced (#538)
    arrivals, waiting = _arrivals(
        links,
        by_id,
        chain,
        left_out=left_out,
        settling=blocks.settling(),
        shadow=shadow,
        spent_txs=spent_txs,
        whole=whole,
        # a transaction a wallet may spend in, though not placed yet: a stored leaving event's, or one the
        # sync saw spend a wallet's coin; once placed, links to its outputs are `bad_link` if that spend
        # is traced then, which isn't known yet, so an over-value link there keeps its `bad_link`
        spending={
            e.txid
            for e in by_id.values()
            if e.account in chain.self_custody and e.kind not in ACQUISITIONS and e.txid is not None
        }
        | {r.txid for r in chain.spendings},
        unchecked=unchecked,
        over_value=over_value,
    )
    known = {**{i: (tx, held) for i, (tx, held, _) in arrivals.items()}, **waiting}
    same = _identical(known, by_id)
    # a left-out wallet blocks already: only what contradicts its links is added, not that they wait
    unchecked.extend(
        u
        for u in _waiting(waiting, known, same, by_id, over_value)
        if not (u.event in shadow and u.reason == "no_transaction")
    )
    coins: dict[int, tuple[Coin, ...]] = {}
    for event_id, (tx, _, checked) in arrivals.items():
        if event_id in same:
            unchecked.append(Unchecked(event_id, "identical_outputs"))
            continue
        coins[event_id] = checked
        if tx.confirmations < chain.confirmations:
            unchecked.append(Unchecked(event_id, "unconfirmed"))
    wallets = {
        str(a): Wallet(None if a not in starts else starts[a].start)
        for a in sorted(chain.self_custody - left_out)
    }
    blocked = tuple(sorted(unchecked, key=_blocked_key))
    received = tuple(
        Received(
            f"{RECEIVED}{r.tx.txid}:{vout}",
            str(r.account),
            place.start.astimezone(chain.zone).date(),
            moment,
            f"{r.tx.txid}:{vout}",
            sats,
            place,
            rank,
        )
        for key, r in sorted(receipts.items())
        if key in order.received
        for place, moment in (order.received[key],)
        for vout, sats, rank in r.coins
    )
    linked = frozenset(h.link.txid for held in links.values() for h in held)
    paying = frozenset(r.txid for r in chain.receipts)
    unnamed_txs = tuple(
        _unnamed_tx(key, u, *order.received[key], chain)
        for key, u in sorted(unnamed.items())
        if key in order.received
    )
    overrides = tuple(sorted(chain.overrides.values(), key=lambda o: o.id))
    return Traced(
        wallets,
        coins,
        spends,
        chain.owners,
        blocked,
        places,
        moments,
        received,
        linked,
        paying,
        unnamed_txs,
        overrides,
        {i: p for i, p in moved.items() if i in coins},  # an arrival whose links were left out isn't moved
        chain,
        frozenset(whole),
    )


def _unnamed_tx(key: str, u: _Unnamed, place: ChainPlace, moment: datetime, chain: Chain) -> WalletTx:
    """An unnamed wallet transaction (`_unnamed`) as the engine takes it: every input, in vin order, and
    every output, each of the user's its owner's, with no leaving event (ADR 0041 §2). Its tax date is
    its block time's, and it runs at its ordering moment (ADR 0046 §1)."""
    inputs = tuple(
        Spent(_outpoint(i.prevout), i.spent.sats, _owner(chain.owners, i.spent))
        for i in u.tx.inputs
        if i.prevout is not None and i.spent is not None  # always: `_one` checked them
    )
    outputs = []
    for vout, o in enumerate(u.tx.outputs):
        owner = chain.owners.get(o.script_hex)
        mine = owner is not None and not o.unspendable  # burned sats are no coin, even on the user's script
        outputs.append(
            engine_tracing.Output(
                vout,
                o.sats,
                bytes.fromhex(o.script_hex),
                account=str(owner) if mine else None,
                kind="self_custody" if mine else None,
            )
        )
    on = place.start.astimezone(chain.zone).date()
    return WalletTx(key, str(u.account), on, moment, u.tx.txid, inputs, tuple(outputs), None, (), place)


def _blocked_key(u: Blocked) -> tuple[int, int, str, str]:
    if isinstance(u, Unchecked):
        return 0, u.event, "", u.reason
    if isinstance(u, UncheckedWallet):
        return 2, u.account, "", u.reason
    return 1, u.account, u.txid, u.reason


@dataclass(frozen=True)
class _Blocks:
    """What the checks so far block, and the accounts they leave out of tracing in this run, with why
    (`causes`: each account's reasons, so a wallet left out only until a sync can be told apart, #538)."""

    unchecked: list[Blocked]
    left_out: set[int]
    causes: dict[int, set[str]] = field(default_factory=dict)
    # txids the cache holds several copies of (BIP30's duplicates, or damage): no sync settles them
    several: frozenset[str] = frozenset()
    # coinbases' txids (cached, or BIP30's duplicates): never whole, so no sync settles a spend in one
    coinbases: frozenset[str] = frozenset()

    def add(self, found: Blocked, account: int) -> None:
        self.unchecked.append(found)
        self.left_out.add(account)
        stuck = isinstance(found, UncheckedCoin) and (
            found.txid in self.several or (found.spends and found.txid in self.coinbases)
        )
        self.causes.setdefault(account, set()).add("unsettled" if stuck else found.reason)

    def settling(self) -> set[int]:
        """The wallets every reason found for leaving out is a transaction the next sync can cache, complete
        or place (`no_transaction`; not one the cache holds several copies of, BIP30's or damage, nor a spend
        in a coinbase, cached or one of BIP30's duplicate txids, which is never whole: `unsettled`): their
        arrivals' links are judged all the same, for what already contradicts them (#538, #545). The causes
        are recorded where an account is left out, never inferred from other blocks: a self-transfer into a
        wallet tracing can't follow blocks but leaves its source traced. Only the reasons found: most checks
        after `_spends` (receipts, unnamed transactions, moves, chain order) skip a wallet already left out,
        so one may hide a reason the user must act on, which leaves the wallet out once the sync settles the
        first; its links are then no longer judged, and the verdicts shown before go. It fails closed either
        way: the wallet blocks, and each verdict shown is one the cached copy bears out."""
        # every account left out has a recorded cause; one without isn't settling, to fail closed
        return {a for a in self.left_out if self.causes.get(a, {"other"}) <= {"no_transaction"}}


@dataclass(frozen=True)
class _Receipt:
    """The coins one transaction from outside pays one traced wallet (`_receipts`): `(vout, sats, rank)`,
    `rank` its output's place in the transaction's canonical order (ADR 0041 §2.3)."""

    account: int
    tx: Tx
    coins: tuple[tuple[int, int, int], ...]


def _covered(chain: Chain, links: Mapping[int, Sequence[Linked]]) -> set[str]:
    """The linked outputs their links cover whole (links over a coin's value block as bad links): their
    arrivals account for them. One its links cover only in part is left out, to be checked and passed as
    a receipt (§4, #293), judged by its cached copy's value, else by the sync's row: a partly linked
    output the scan hasn't recorded blocks its transaction as `unscanned_output` (`_unrecorded_parts`)."""
    cover: dict[str, int] = {}
    for held in links.values():
        for h in held:
            cover[h.link.outpoint] = cover.get(h.link.outpoint, 0) + h.link.sats
    value = {f"{r.txid}:{r.vout}": r.sats for r in chain.receipts}
    for outpoint in cover:
        txid, _, vout = outpoint.partition(":")
        copies = chain.txs.get(txid, ())
        if len(copies) == 1 and vout.isdigit() and int(vout) < len(copies[0].outputs):
            value[outpoint] = copies[0].outputs[int(vout)].sats
    return {o for o, n in cover.items() if o not in value or n >= value[o]}


def _block_unrecorded_parts(
    chain: Chain,
    links: Mapping[int, Sequence[Linked]],
    linked: Set[str],
    started: frozenset[int],
    blocks: _Blocks,
) -> None:
    """Block each `(txid, account)` with an output its links cover only in part that the sync has no row
    for, whatever else it recorded of the transaction: its cached copy pays it to a self-custody account,
    so its uncovered part would hold no lot (§4, #293). The scan hasn't reached it (a script added after
    it passed that block): it blocks as `unscanned_output`, and the wallet is left out. Left out, as for
    receipts: a wallet already left out or without a start (unless its method is one tracing doesn't
    support), and a transaction that spends the user's own coins."""
    recorded = {f"{r.txid}:{r.vout}" for r in chain.receipts}
    out: set[tuple[str, int]] = set()
    for outpoint in {h.link.outpoint for held in links.values() for h in held} - linked - recorded:
        txid, _, vout = outpoint.partition(":")
        copies = chain.txs.get(txid, ())
        if len(copies) != 1 or not vout.isdigit() or int(vout) >= len(copies[0].outputs):
            continue
        tx = copies[0]
        if any(i.spent is not None and i.spent.script_hex in chain.owners for i in tx.inputs):
            continue
        owner = chain.owners.get(tx.outputs[int(vout)].script_hex)
        if owner is not None and owner in chain.self_custody:
            out.add((txid, owner))
    for txid, account in sorted(out):
        if account not in blocks.left_out and (account in started or account in chain.other_method):
            blocks.add(UncheckedCoin(account, txid, "unscanned_output"), account)


def _receipts(
    chain: Chain,
    links: Mapping[int, Sequence[Linked]],
    started: frozenset[int],
    blocks: _Blocks,
) -> dict[str, _Receipt]:
    """The coins received from outside the user's wallets into each traced wallet with a tracking start,
    by `txid/account` (ADR 0041 §4). Left out: a wallet already left out, or without a start (it blocks
    already); one that spends any of the user's coins (from the user's own wallets, not outside: a traced
    spend's outputs hold its lots, §2.6, and a coin an untraced one made blocks when spent, `uncovered`);
    an output its links cover whole (its arrival brings its lots, ADR 0046 §3's move running it first:
    `_moves`); and a zero-value output. An output its links cover only in part is passed whole: the
    engine takes the linked part from its arrival's lots, and the rest draws from the pool or blocks as
    an unrecorded receipt, as an unlinked coin's does (§4, #293). One the cache can't vouch
    for, or below the confirmation threshold, blocks, and its wallet is left out (`UncheckedCoin`)."""
    linked = _covered(chain, links)
    _block_unrecorded_parts(chain, links, linked, started, blocks)
    groups: dict[tuple[str, int], list[Receipt]] = {}
    for r in chain.receipts:
        groups.setdefault((r.txid, r.account), []).append(r)
    out: dict[str, _Receipt] = {}
    for (txid, account), every in sorted(groups.items()):
        # a zero-value output is no coin (§3), and one its links cover whole is theirs (§4): nothing to check
        rs = [r for r in every if r.sats > 0 and f"{txid}:{r.vout}" not in linked]
        if not rs:
            continue
        method = account in chain.other_method  # a wallet tracing can't follow: its coins from outside block
        if not method and (account in blocks.left_out or account not in started):
            continue
        tx = _vouched(txid, rs, account, chain, linked)
        if isinstance(tx, str):
            blocks.add(UncheckedCoin(account, txid, tx), account)
            continue
        # spends one of the user's wallet coins (every owned script is a self-custody account's, as the
        # user DB requires): its leaving event's checks cover it
        if any(i.spent is not None and i.spent.script_hex in chain.owners for i in tx.inputs):
            continue
        ranks = _ranks(tx)
        coins = sorted(  # a provably unspendable output is burned, never a coin (§3)
            (r.vout, r.sats, ranks[r.vout]) for r in rs if not tx.outputs[r.vout].unspendable
        )
        if not coins:  # no coin, or every one linked: nothing to trace, so nothing blocks on it
            continue
        if method:  # whether or not it has a tracking start; a linked coin's arrival blocks already
            blocks.add(UncheckedCoin(account, txid, "other_method"), account)
            continue
        if tx.confirmations < chain.confirmations:  # it touches a wallet coin: it blocks (ADR 0041 §5)
            blocks.add(UncheckedCoin(account, txid, "unconfirmed"), account)
            continue
        ranked = tuple((v, n, rank) for v, n, rank in coins if rank is not None)
        if len(ranked) != len(coins):  # an output that shares its value and script with another
            blocks.add(UncheckedCoin(account, txid, "identical_outputs"), account)
        elif ranked:
            out[f"{txid}/{account}"] = _Receipt(account, tx, ranked)
    return out


@dataclass(frozen=True)
class _Unnamed:
    """A transaction spending a traced wallet's coins that no stored event names (`_unnamed`)."""

    account: int
    tx: Tx


def _unnamed(
    chain: Chain, stored: Sequence[Stored], started: frozenset[int], blocks: _Blocks
) -> dict[str, _Unnamed]:
    """The transactions the chain sync saw spending a traced wallet's coins that no stored event names
    (a consolidation, or an unrecorded spend), by `UNNAMED + txid` (ADR 0041 §2): each goes to the
    engine as a wallet transaction with no leaving event, which traces a consolidation and blocks an
    output no event covers (§3, `unclassified_output`), coins of several accounts, or another's input.
    Its wallet is the account whose coin its first recorded input spends. Left out: a wallet already
    left out, or without a tracking start (it blocks already), unless its method is one tracing doesn't
    support: then it blocks (`other_method`, §3), with or without a start, as its receipts do. One not
    cached whole or positioned yet (`no_transaction`), whose cached copy contradicts the sync's rows
    (`cache_mismatch`: another block or height, or the recorded input spending no coin of the wallet's;
    no sync mends it, T-408), or below the confirmation threshold (§5) blocks, and its wallet is left
    out (`UncheckedCoin`)."""
    # only a self-custody account's leaving event covers a spend (as `_spends` decides): one that an
    # acquisition, or another account's event, names still spends the wallet's coins unrecorded
    named = {
        s.event.txid
        for s in stored
        if s.event.txid is not None
        and s.event.account in chain.self_custody
        and s.event.kind not in ACQUISITIONS
    }
    groups: dict[str, list[Spending]] = {}
    for sp in chain.spendings:
        if sp.txid not in named:
            groups.setdefault(sp.txid, []).append(sp)
    out: dict[str, _Unnamed] = {}
    for txid, rows in sorted(groups.items()):
        account = min(rows, key=lambda r: r.vin).account
        method = account in chain.other_method
        if not method and (account in blocks.left_out or account not in started):
            continue
        tx = _one(chain.txs, txid)
        if tx is None or txid not in chain.places:  # not cached, or not positioned, yet: the next sync's
            blocks.add(UncheckedCoin(account, txid, "no_transaction", spends=True), account)
            continue
        height = chain.places[txid][0]
        if any(
            r.blockhash != tx.blockhash
            or r.height not in {None, height}
            or not _spends_own(tx, r, chain.owners)
            for r in rows
        ):
            blocks.add(UncheckedCoin(account, txid, "cache_mismatch", spends=True), account)
            continue
        if method:  # a wallet tracing can't follow spent coins without a recorded event (§3)
            blocks.add(UncheckedCoin(account, txid, "other_method", spends=True), account)
            continue
        if tx.confirmations < chain.confirmations:  # it touches a wallet coin: it blocks (ADR 0041 §5)
            blocks.add(UncheckedCoin(account, txid, "unconfirmed", spends=True), account)
            continue
        out[f"{UNNAMED}{txid}"] = _Unnamed(account, tx)
    return out


def _unscanned(chain: Chain, started: frozenset[int], blocks: _Blocks) -> None:
    """A traced wallet with a script the chain sync hasn't scanned through the reference tip blocks
    (`UncheckedWallet`, `scan_incomplete`; #465, T-210), online or offline: a coin it received in the
    range not scanned yet would be missing. Traced as in `_unconfirmed`."""
    traced = (started | chain.other_method) & chain.self_custody
    for account in sorted({a for s, a in chain.owners.items() if a in traced and s in chain.unscanned}):
        blocks.add(UncheckedWallet(account, "scan_incomplete"), account)


def _unconfirmed(chain: Chain, started: frozenset[int], blocks: _Blocks) -> None:
    """Every transaction the last mempool pass saw paying or spending a traced wallet's script blocks
    that wallet (ADR 0041 §5: below the threshold, as every mempool transaction is; T-207), and so does
    a traced wallet with a script the pass didn't cover (`UncheckedWallet`): one it refused, one added
    since, or every script while no pass holds (`mempool.UNKNOWN`: online since start-up with no pass
    finished, the last sync failed, or the snapshot's tip isn't the pass's). Traced: a self-custody
    account with a tracking start, or whose method tracing doesn't support (it blocks anyway). Offline
    (no chain jobs, so no view at all) blocks nothing: the cache alone is all the run can know then."""
    view = chain.mempool
    if view is None:
        return
    traced = (started | chain.other_method) & chain.self_custody
    covered = view.covered
    uncovered = {a for s, a in chain.owners.items() if a in traced and (covered is None or s not in covered)}
    for account in sorted(uncovered):
        blocks.add(UncheckedWallet(account), account)
    found: dict[tuple[int, str], bool] = {}
    for p in view.pending:
        owner = chain.owners.get(p.script_hex)
        if owner is not None and owner in traced:
            key = (owner, p.txid)
            found[key] = found.get(key, False) or p.kind == "spend"
    for (account, txid), spends in sorted(found.items()):
        blocks.add(UncheckedCoin(account, txid, "unconfirmed", spends=spends), account)


def _spends_own(tx: Tx, r: Spending, owners: Mapping[str, int]) -> bool:
    """Whether the cached copy's input `r.vin` spends the coin the sync recorded, of its account."""
    if not 0 <= r.vin < len(tx.inputs):
        return False
    i = tx.inputs[r.vin]
    return (
        i.spent is not None
        and owners.get(i.spent.script_hex) == r.account
        and (i.prevout, i.spent.sats, i.spent.script_hex) == (r.prevout, r.sats, r.script_hex)
    )


def _vouched(
    txid: str, rs: Sequence[Receipt], account: int, chain: Chain, linked: Set[str]
) -> Tx | Literal["no_transaction", "cache_mismatch", "unscanned_output"]:
    """The received transaction's one cached copy, if it bears out the sync's rows; else why not: it
    isn't cached whole, or positioned, yet (`no_transaction`, the next sync's), or the copy contradicts
    the rows (`cache_mismatch`: another block or height, an output twice, other sats or script); or it
    pays the wallet an output no row records (`unscanned_output`: a script added after the scan passed
    that block, or one not scanned yet; the next sync, or an earlier start height, records it). A cached copy
    never changes, so no sync mends that: the remedy is removing the cache (T-207, T-408)."""
    tx = _usable(chain, txid)  # a coinbase is taken as it is; the rows name its block (BIP30)
    if tx is None or txid not in chain.places:
        return "no_transaction"
    height = chain.places[txid][0]
    if (
        any(r.blockhash != tx.blockhash or r.height not in {None, height} for r in rs)
        or len({r.vout for r in rs}) != len(rs)
        or any(not _recorded_output(tx, r, account, chain.owners) for r in rs)
    ):
        return "cache_mismatch"
    paid = {
        n
        for n, o in enumerate(tx.outputs)
        if o.sats > 0
        and not o.unspendable  # burned: never a coin (§3), so no row needs to record it
        and chain.owners.get(o.script_hex) == account
        and f"{txid}:{n}" not in linked
    }
    # it spends one of the user's coins: no receipt from outside, and the spend's outputs come from
    # the transaction itself, so an output the scan hasn't recorded misses no coin
    if any(i.spent is not None and i.spent.script_hex in chain.owners for i in tx.inputs):
        return tx
    if {
        r.vout for r in rs if not tx.outputs[r.vout].unspendable
    } != paid:  # an output paying the wallet the scan hasn't recorded: a coin it'd miss
        return "unscanned_output"
    return tx


def _recorded_output(tx: Tx, r: Receipt, account: int, owners: Mapping[str, int]) -> bool:
    """Whether the cached copy pays the account the output the sync recorded."""
    if not 0 <= r.vout < len(tx.outputs):
        return False
    o = tx.outputs[r.vout]
    script = r.script_hex in {None, o.script_hex}
    return script and o.sats == r.sats and owners.get(o.script_hex) == account


def _ranks(tx: Tx) -> dict[int, int | None]:
    """Each output's place in the canonical order (largest first, then by script, ADR 0041 §2.3), or
    None for one that shares value and script with another: output position never decides."""
    order = sorted(
        range(len(tx.outputs)), key=lambda n: (-tx.outputs[n].sats, bytes.fromhex(tx.outputs[n].script_hex))
    )
    same: dict[tuple[int, str], int] = {}
    for o in tx.outputs:
        same[(o.sats, o.script_hex)] = same.get((o.sats, o.script_hex), 0) + 1
    return {
        n: None if same[(tx.outputs[n].sats, tx.outputs[n].script_hex)] > 1 else rank
        for rank, n in enumerate(order)
    }


def _spends(
    stored: Sequence[Stored], chain: Chain, unchecked: list[Blocked], causes: dict[int, set[str]]
) -> tuple[dict[int, Tx], set[int]]:
    """Each spend from a self-custody account that can be traced, if every spend from that account can,
    and the accounts left out. A spend can't be traced if it names no txid (`no_txid`), its
    transaction isn't cached whole (`no_transaction`), another leaving event names it
    (`shared_transaction`, ADR 0041 §3), it is a deposit's or self-transfer's whose fee isn't the
    transaction's (`fee_mismatch`, ADR 0043), or no output of the transaction would pay it
    (`unpaid_output`, §2: the engine refuses a leaving event on no output); and none of a wallet's
    spends is traced if its recorded method isn't oldest-first (`other_method`, §3): such a wallet is
    left out from the start, and a self-transfer into it from a traced wallet blocks too. Each is
    listed in `unchecked`, as is the unconfirmed. Refused: a coin two traced spends name (T-207)."""
    found: dict[int, Tx] = {}
    # a wallet whose method isn't oldest-first is never traced, whether or not it has spent yet (§3)
    left_out: set[int] = set(chain.other_method & chain.self_custody)
    _into_other_method(stored, chain, unchecked)
    by_id = {s.id: s.event for s in stored}
    for s in sorted(stored, key=lambda s: s.id):
        e = s.event
        # an opening allocation leaves nothing: the engine places it on the wallet's coins (ADR 0041 §5)
        if e.account not in chain.self_custody or e.kind in ACQUISITIONS or e.kind == OPENING:
            continue
        if e.account in chain.other_method:
            left_out.add(e.account)
            causes.setdefault(e.account, set()).add("other_method")
            unchecked.append(Unchecked(s.id, "other_method"))
            continue
        tx = _one(chain.txs, e.txid)
        if tx is None or tx.txid not in chain.places:  # no place in the chain yet: the next sync's
            left_out.add(e.account)
            # with no txid, no sync can find it: the user enters it
            reason: Check = "no_txid" if e.txid is None else "no_transaction"
            copies = () if e.txid is None else chain.txs.get(e.txid, ())
            # a sync settles it unless the cache holds several copies (BIP30's duplicates, or damage) or a
            # coinbase, which is never whole: no spend's transaction; nor one of BIP30's duplicate txids,
            # each a coinbase's, even before a copy is cached
            settles = e.txid not in BIP30_OVERWRITTEN and (
                len(copies) == 0 or (len(copies) == 1 and not copies[0].coinbase)
            )
            causes.setdefault(e.account, set()).add(reason if settles else "unsettled")
            unchecked.append(Unchecked(s.id, reason))
        else:
            found[s.id] = tx
    named = _leaving_events(stored, found)
    for i, tx in found.items():
        if len(named[tx.txid]) > 1:  # more than one leaving event, perhaps of several accounts (§3)
            left_out.add(by_id[i].account)
            causes.setdefault(by_id[i].account, set()).add("shared_transaction")
            unchecked.append(Unchecked(i, "shared_transaction"))
        elif by_id[i].kind not in DISPOSALS and by_id[i].fee_sats != _fee(tx):
            left_out.add(by_id[i].account)
            causes.setdefault(by_id[i].account, set()).add("fee_mismatch")
            unchecked.append(Unchecked(i, "fee_mismatch"))
        elif not any(_pays(by_id[i], o, chain.owners) for o in tx.outputs):
            left_out.add(by_id[i].account)
            causes.setdefault(by_id[i].account, set()).add("unpaid_output")
            unchecked.append(Unchecked(i, "unpaid_output"))
    spends = {i: tx for i, tx in found.items() if by_id[i].account not in left_out}
    spent: set[str] = set()
    for i, tx in spends.items():
        outpoints = [_outpoint(vin.prevout) for vin in tx.inputs]
        if spent.intersection(outpoints) or len(set(outpoints)) != len(outpoints):
            raise ImportRefused(_CACHE_DAMAGED.format("spends one coin twice"))
        spent.update(outpoints)
        if tx.confirmations < chain.confirmations:
            unchecked.append(Unchecked(i, "unconfirmed"))
    return spends, left_out


@dataclass(frozen=True)
class _Index:
    """The stored events by id; each account's off-chain-checkable events by time, as `(at, id)`; and
    the events linked to each coin, by its outpoint, as `(at, id)`."""

    by_id: Mapping[int, events.Event]
    by_account: Mapping[int, Sequence[tuple[datetime, int]]]
    arrivals: Mapping[str, Sequence[tuple[datetime, int]]]
    # the arrivals `_moves` moved, each with its coin's transaction's place, just before which it runs
    moved: Mapping[int, ChainPlace] = field(default_factory=dict)


def _index(
    stored: Sequence[Stored], links: Mapping[int, Sequence[Linked]], moved: Mapping[int, ChainPlace]
) -> _Index:
    """A moved arrival (`_moves`) counts at its coin's transaction's start, where it runs."""
    by_id = {s.id: s.event for s in stored}
    when = {s.id: moved[s.id].start if s.id in moved else s.event.at for s in stored}
    by_account: dict[int, list[tuple[datetime, int]]] = {}
    for s in stored:
        if s.event.kind == OPENING:  # it runs on 2025-01-01, not at its attested moment: no crossing
            continue
        for account in {s.event.account} if s.event.to is None else {s.event.account, s.event.to}:
            by_account.setdefault(account, []).append((when[s.id], s.id))
    for rows in by_account.values():
        rows.sort()
    arrivals: dict[str, list[tuple[datetime, int]]] = {}
    for event_id, held in links.items():
        if event_id in by_id:
            for h in held:
                arrivals.setdefault(h.link.outpoint, []).append((when[event_id], event_id))
    return _Index(by_id, by_account, arrivals, moved)


@dataclass(frozen=True)
class _Order:
    """The traced spends, each with its place and ordering moment, and each received or unnamed transaction's
    place and moment, by its `_receipts` key."""

    spends: dict[int, Tx]
    places: dict[int, ChainPlace]
    moments: dict[int, datetime]
    received: dict[str, tuple[ChainPlace, datetime]]


def _ordered(
    index: _Index,
    spends: Mapping[int, Tx],
    receipts: Mapping[str, _Receipt | _Unnamed],
    chain: Chain,
    blocks: _Blocks,
) -> _Order:
    """The traced spends, and received and unnamed transactions, in chain order, each with its place and
    its ordering moment (ADR 0046 §1, 1b-block): the later of its block time and the previous one's
    moment. The first in chain order that can't run at its moment blocks (`_unordered`), naming the
    other event, and its account is left out; the rest are ordered again without it, as its spends now
    run at their recorded times, so one it pushed is judged afresh. Each pass leaves out an account, so
    it ends."""
    while True:
        live = {i: tx for i, tx in spends.items() if index.by_id[i].account not in blocks.left_out}
        taken = {k: r for k, r in receipts.items() if r.account not in blocks.left_out}
        places: dict[int | str, ChainPlace] = {i: _place(tx, chain) for i, tx in live.items()}
        places |= {k: _place(r.tx, chain) for k, r in taken.items()}
        txs: dict[int | str, Tx] = dict(live.items())
        _consistent(txs | {k: r.tx for k, r in taken.items()}, places)
        moments: dict[int | str, datetime] = {}
        found: tuple[Blocked, int] | None = None
        # the last moment, and the chain event whose own block time set it (a `chain_date` block names it)
        last: tuple[datetime, int | str] | None = None
        for k in sorted(places, key=lambda k: (places[k].height, places[k].position, str(k))):
            start = places[k].start  # the override, or else the block time (ADR 0046 §6)
            at, setter = (start, k) if last is None or last[0] <= start else last
            found = _unordered(k, (start, at), None if last is None else last[1], (live, taken), index, chain)
            if found is not None:  # the first only: the ones after it took their moments from it
                break
            moments[k] = at
            last = (at, setter)
        if found is None:
            return _Order(
                live,
                {i: p for i, p in places.items() if isinstance(i, int)},
                {i: m for i, m in moments.items() if isinstance(i, int)},
                {k: (places[k], moments[k]) for k in taken},
            )
        blocks.add(*found)


# The chain cache's damage remedy, as `chain_cache` names it (T-408): syncing again can't mend rows
# already cached, since a cached transaction never changes.
_CACHE_DAMAGED: Final = "the chain cache {} (T-408): remove the user DB's cache"


def _all_consistent(
    spends: Mapping[int, Tx],
    receipts: Mapping[str, _Receipt | _Unnamed],
    moved: Mapping[int, str],
    chain: Chain,
) -> None:
    """Every place the run may order by, the moves' coins' too (`_moves`, which `_ordered`'s own check
    doesn't see), must agree with the others (`_consistent`, T-207)."""
    joint: dict[int | str, Tx] = dict(spends.items())
    joint |= {k: r.tx for k, r in receipts.items()}
    joint |= {i: tx for i, txid in moved.items() if (tx := _linked(chain, txid)) is not None}
    _consistent(joint, {k: _place(tx, chain) for k, tx in joint.items()})


def _consistent(txs: Mapping[int | str, Tx], places: Mapping[int | str, ChainPlace]) -> None:
    """Refuse cached places that can't all be true (ENGINEERING §5.3, T-207): one block at two heights
    or with two block times, two blocks at one height, or two transactions at one position in a block.
    Each row decodes alone, so only the rows together show the damage."""
    blocks: dict[str, tuple[int, datetime]] = {}
    heights: dict[int, str] = {}
    slots: dict[tuple[str, int], str] = {}
    for k, tx in txs.items():
        place, block = places[k], tx.blockhash or ""
        if (
            blocks.setdefault(block, (place.height, place.block_time)) != (place.height, place.block_time)
            or heights.setdefault(place.height, block) != block
            or slots.setdefault((block, place.position), tx.txid) != tx.txid
        ):
            raise ImportRefused(_CACHE_DAMAGED.format("disagrees with itself about a block"))


def _named(setter: int | str | None) -> tuple[int | None, str | None]:
    """The chain event that set a moment, as a block names it: a spend's event id, or a received
    transaction's txid (its key is `txid/account`)."""
    if isinstance(setter, str):  # a received transaction's `txid/account`, or `UNNAMED + txid`
        return None, setter.removeprefix(UNNAMED).split("/")[0]
    return setter, None


def _unordered(  # noqa: PLR0913, PLR0917 - one chain event's checks, apart from `_ordered`'s loop
    k: int | str,
    window: tuple[datetime, datetime],
    previous: int | str | None,
    chained: tuple[Mapping[int, Tx], Mapping[str, _Receipt | _Unnamed]],
    index: _Index,
    chain: Chain,
) -> tuple[Blocked, int] | None:
    """Why chain event `k` (a spend's event id, or a received or unnamed transaction's key) can't run at its
    ordering moment, the window's end, naming the other event, with the account it leaves out; or
    None: the moment falls on another date in the user's time zone than its block time (`chain_date`,
    naming the chain event whose own block time set the moment, if it is a spend); it reaches (equals or
    passes) an off-chain stored event of an account its transaction touches (`_crossed`); or, for a
    spend, an event linked to a coin it spends would run after it, so the coin would be spent before it
    arrived (`_arrives_late`: even moved, ADR 0046 §3, where the spend's block is dated before the
    coin's). The last two are
    `chain_order`."""
    live, taken = chained
    start, at = window
    date_moved = at.astimezone(chain.zone).date() != start.astimezone(chain.zone).date()
    stale = _stale_override(taken[k].tx if isinstance(k, str) else live[k], chain)
    if isinstance(k, str):
        r = taken[k]
        if isinstance(r, _Receipt):
            touched = {r.account}  # a received coin touches its own wallet only (ADR 0046 §1)
        else:  # an unnamed wallet transaction: its inputs' and outputs' owners
            touched = {r.account} | {
                chain.owners[o.script_hex]
                for o in (*r.tx.outputs, *(i.spent for i in r.tx.inputs if i.spent is not None))
                if o.script_hex in chain.owners
            }
        spends = isinstance(r, _Unnamed)
        if stale:
            return UncheckedCoin(r.account, r.tx.txid, "override_stale", spends=spends), r.account
        if date_moved:
            found = UncheckedCoin(r.account, r.tx.txid, "chain_date", *_named(previous), spends=spends)
            return found, r.account
        crossed = _crossed(window, touched, index.by_account, set(live) | _before(index, _place(r.tx, chain)))
        if crossed is None and isinstance(r, _Unnamed):
            crossed = _arrives_late(r.tx, at, index, live)
        return (
            None
            if crossed is None
            else (UncheckedCoin(r.account, r.tx.txid, "chain_order", crossed, spends=spends), r.account)
        )
    account = index.by_id[k].account
    if stale:
        return Unchecked(k, "override_stale"), account
    if date_moved:
        return Unchecked(k, "chain_date", *_named(previous)), account
    passed = set(live) | _before(index, _place(live[k], chain))
    crossed = _crossed(window, _touched(index.by_id[k], live[k], chain.owners), index.by_account, passed)
    if crossed is None:
        crossed = _arrives_late(live[k], at, index, live)
    return None if crossed is None else (Unchecked(k, "chain_order", crossed), account)


_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


def _moves(  # noqa: PLR0913, PLR0917, PLR0912 - the move's inputs and its checks, apart from `_ordered`
    stored: Sequence[Stored],
    links: Mapping[int, Sequence[Linked]],
    spends: Mapping[int, Tx],
    unnamed: Mapping[str, _Unnamed],
    chain: Chain,
    blocks: _Blocks,
) -> dict[int, ChainPlace]:
    """The linked arrivals that run just before their coin's transaction (ADR 0046 §3), each with that
    transaction's place: an allowed link (`_coins`) whose arrival is recorded at or after the
    transaction's raw block time, within the two-hour allowance (ADR 0041 §1, §2; a later one is a bad
    link); it runs at the transaction's start (the block time, or the user's override, §6). A move blocks,
    and leaves the arrival's wallet out, where the user's override of its coin's block time no longer
    holds (`override_stale`), the arrival's tax date in the user's zone is later than its coin's start's
    (`arrival_date`), or it would reorder the arrival against another off-chain event of its accounts
    recorded between the coin's start and the arrival's own time, both included, or against another move
    from its source account (`_passes`; both `arrival_order`, naming the other event). Chain events are
    checked once their moments are known (`_reordered`). An arrival whose transaction isn't cached once
    and positioned, or whose link isn't allowed, isn't moved: it blocks as a link anyway, or as
    `no_transaction`."""
    by_id = {s.id: s.event for s in stored}
    by_account: dict[int, list[tuple[datetime, int]]] = {}
    for s in stored:
        if s.id not in spends and s.event.kind != OPENING:  # it runs on 2025-01-01, not when attested
            for account in {s.event.account} if s.event.to is None else {s.event.account, s.event.to}:
                by_account.setdefault(account, []).append((s.event.at, s.id))
    for rows in by_account.values():
        rows.sort()
    # a link to a traced spend's or an unnamed transaction's output is a bad link (ADR 0041 §2.6)
    unmovable = {tx.txid for tx in spends.values()} | {u.tx.txid for u in unnamed.values()}
    candidates: dict[int, tuple[ChainPlace, int, set[int], Tx]] = {}  # place, wallet, accounts, its tx
    for event_id, held in sorted(links.items()):
        e = by_id.get(event_id)
        wallet = None if e is None else e.account if e.kind in ACQUISITIONS else e.to
        if e is None or wallet is None or wallet in blocks.left_out or not held:
            continue
        tx = _linked(chain, held[0].link.txid)
        if tx is None or tx.block_time is None or tx.txid not in chain.places or tx.txid in unmovable:
            continue
        if _coins(e, wallet, held, tx, chain.owners) is None:  # a bad link blocks as such, never moves
            continue
        place = _place(tx, chain)
        if not place.block_time <= e.at <= place.block_time + ALLOWANCE:  # the raw block time (§2, §6)
            continue
        if _stale_override(tx, chain):  # its coin's start would silently drop the user's override
            blocks.add(Unchecked(event_id, "override_stale"), wallet)
            continue
        if e.at.astimezone(chain.zone).date() != place.start.astimezone(chain.zone).date():
            blocks.add(Unchecked(event_id, "arrival_date"), wallet)
            continue
        candidates[event_id] = (place, wallet, {e.account} if e.to is None else {e.account, e.to}, tx)
    # arrivals moved to one transaction keep their recorded order there, so they never reorder each
    # other; one that blocks stays where it is, so the rest are checked again without it
    while True:
        for event_id, (place, wallet, its, _) in candidates.items():
            at = by_id[event_id].at  # a later override can put its coin's start after it
            # the other candidates are judged at their moved places, below
            crossed = _crossed(
                (min(place.start, at), max(place.start, at)), its, by_account, candidates.keys()
            )
            if crossed is None:
                crossed = _passes(event_id, candidates, by_id)
            if crossed is not None:
                blocks.add(Unchecked(event_id, "arrival_order", crossed), wallet)
                del candidates[event_id]
                break
        else:
            return {i: c[0] for i, c in candidates.items()}


def _passes(
    event_id: int,
    candidates: Mapping[int, tuple[ChainPlace, int, set[int], Tx]],
    by_id: Mapping[int, events.Event],
) -> int | None:
    """The first other candidate move from `event_id`'s source account (a withdrawal's exchange account)
    whose order with it the two moves would reverse: by recorded time (then id) before, by moved place
    after (its coin's start, chain place, then recorded time and id, as `engine_events` orders them). In
    the wallet the chain's own order puts each coin where it is, as in `_reordered`. None if there is
    none."""
    place = candidates[event_id][0]
    e = by_id[event_id]
    its = _source(e)
    mine = (place.start, place.height, place.position, e.at, event_id)
    for j, (other, _, _, _) in sorted(candidates.items()):
        o = by_id[j]
        if j == event_id or not its & _source(o):
            continue
        if ((e.at, event_id) < (o.at, j)) != (mine < (other.start, other.height, other.position, o.at, j)):
            return j
    return None


def _source(e: events.Event) -> set[int]:
    """A linked arrival's source account: a transfer's own account (an exchange's, for a withdrawal);
    none for an acquisition, which brings coins into its own account."""
    return set() if e.to is None else {e.account}


def _wallet(e: events.Event) -> int | None:
    """The wallet a linked arrival brings coins into: an acquisition's account, or a transfer's
    destination."""
    return e.account if e.kind in ACQUISITIONS else e.to


def _chain_touched(
    k: int | str,
    chained: tuple[Mapping[int, Tx], Mapping[str, _Receipt | _Unnamed]],
    index: _Index,
    chain: Chain,
) -> set[int]:
    """The accounts chain event `k` touches (ADR 0046 §1): a spend's (`_touched`), a received coin's
    wallet, or an unnamed transaction's inputs' and outputs' owners."""
    live, taken = chained
    if isinstance(k, int):
        return _touched(index.by_id[k], live[k], chain.owners)
    r = taken[k]
    if isinstance(r, _Receipt):
        return {r.account}
    return {r.account} | {
        chain.owners[o.script_hex]
        for o in (*r.tx.outputs, *(i.spent for i in r.tx.inputs if i.spent is not None))
        if o.script_hex in chain.owners
    }


def _reordered(
    moved: Mapping[int, ChainPlace],
    order: _Order,
    receipts: Mapping[str, _Receipt | _Unnamed],
    index: _Index,
    chain: Chain,
) -> tuple[Unchecked, int] | None:
    """The first move (`_moves`) that would reorder its arrival against a chain event of its accounts (ADR
    0046 §3, `arrival_order`, naming the chain event), with the wallet it leaves out: one that ran before
    the arrival at its recorded time (at an equal moment the chain event runs first) and runs after it
    moved, or the other way round (chain events sort by moment, then chain order, so an equal moment
    reorders nothing). A chain event before its coin's transaction in chain order counts if it touches
    either of the arrival's accounts. One after it counts only if it touches the arrival's source (a
    withdrawal's exchange account): in the wallet, the chain's own order puts the coin first, which is
    what the move is for (a spend of the coin it brings). A chain event of the coin's own transaction runs
    after it. None if there is none."""
    taken = {k: r for k, r in receipts.items() if k in order.received}
    events: dict[int | str, tuple[ChainPlace, datetime]] = {
        i: (order.places[i], order.moments[i]) for i in order.spends
    }
    events |= dict(order.received.items())
    for i, m in sorted(moved.items()):
        e = index.by_id[i]
        wallet = _wallet(e)
        if wallet is None:  # pragma: no cover - `_moves` moves only an arrival into a wallet
            continue
        source = _source(e)
        for k, (place, moment) in sorted(
            events.items(), key=lambda kv: (kv[1][0].height, kv[1][0].position, str(kv[0]))
        ):
            slot, coin = (place.height, place.position), (m.height, m.position)
            if slot == coin:  # its coin's own: after it
                continue
            its = source if slot > coin else source | {wallet}
            if not its & _chain_touched(k, (order.spends, taken), index, chain):
                continue
            before = moment <= e.at  # recorded: the chain event first on a tie
            after_move = (moment, place.height, place.position) < (m.start, m.height, m.position)
            if before != after_move:
                return Unchecked(i, "arrival_order", *_named(k)), wallet
    return None


def _place(tx: Tx, chain: Chain) -> ChainPlace:
    """A cached spend's place in the chain: its block's height, its position there, its block time, and
    the user's override of that time where it holds for this copy (ADR 0046 §6)."""
    height, position = chain.places[tx.txid]
    if tx.block_time is None:  # a confirmed copy always has one: the row is damaged
        raise ImportRefused(_CACHE_DAMAGED.format("holds a transaction with no block time"))
    block_time = datetime.fromtimestamp(tx.block_time, UTC)
    o = chain.overrides.get(tx.txid)
    holds = o is not None and o.blockhash == tx.blockhash and block_times.in_range(o.at, block_time)
    return ChainPlace(height, position, block_time, o.at if o is not None and holds else None)


def _stale_override(tx: Tx, chain: Chain) -> bool:
    """Whether the user's override of `tx`'s block time no longer holds for its cached copy: set against
    another block (a reorg moved it), or out of range of the block's time (ADR 0046 §6). It then blocks
    rather than silently go."""
    o = chain.overrides.get(tx.txid)
    return o is not None and _place(tx, chain).override is None


def _crossed(
    window: tuple[datetime, datetime],
    touched: set[int],
    by_account: Mapping[int, Sequence[tuple[datetime, int]]],
    live: Collection[int],
) -> int | None:
    """The first off-chain stored event (any event that isn't a traced spend, nor otherwise in `live`)
    of a `touched` account recorded in `window`, from the chain event's start (its block time, or the
    user's override of it) to its ordering moment, both included (ADR 0046
    §1: an ordering moment that reaches, equals or passes, such an event blocks). `by_account` holds each
    account's events by time. None if there is none. The engine's own check (`_crossed` there) is a
    defence in depth that can't see acquisitions, which carry no moment: this one does."""
    start, at = window
    found: list[tuple[datetime, int]] = []
    for account in touched:
        rows = by_account.get(account, ())
        for when, j in islice(rows, bisect_left(rows, start, key=lambda r: r[0]), None):  # no copy
            if when > at:
                break
            if j not in live:
                found.append((when, j))
                break
    return min(found)[1] if found else None


def _before(index: _Index, place: ChainPlace) -> set[int]:
    """The moved arrivals (`_moves`) whose coin's transaction comes before `place` in chain order, or is
    the transaction at `place`: each runs just before its coin's transaction, so before the chain event
    at `place`, as it should, whatever its time; never a crossing."""
    return {j for j, p in index.moved.items() if (p.height, p.position) <= (place.height, place.position)}


def _arrives_late(tx: Tx, at: datetime, index: _Index, live: Mapping[int, Tx]) -> int | None:
    """The first off-chain event linked to a coin `tx` spends that would run after the spend's ordering
    moment `at`, so after the spend of the coin it brings: one recorded at or after it, or a moved one
    (`_moves`) whose coin's transaction starts after it (a moved one at the same moment runs first, just
    before its coin's transaction, which comes before the spend in chain order). None if there is none."""
    late = [
        (when, j)
        for i in tx.inputs
        if i.prevout is not None
        for when, j in index.arrivals.get(_outpoint(i.prevout), ())
        if j not in live and (when > at if j in index.moved else when >= at)
    ]
    return min(late)[1] if late else None


def _touched(e: events.Event, tx: Tx, owners: Mapping[str, int]) -> set[int]:
    """The accounts a spend's transaction moves sats of or into: its own and its destination, and the
    owners of the coins it spends and pays."""
    accounts = {e.account} if e.to is None else {e.account, e.to}
    accounts |= {
        owners[i.spent.script_hex] for i in tx.inputs if i.spent is not None and i.spent.script_hex in owners
    }
    accounts |= {owners[o.script_hex] for o in tx.outputs if o.script_hex in owners}
    return accounts


def _into_other_method(stored: Sequence[Stored], chain: Chain, unchecked: list[Blocked]) -> None:
    """Each self-transfer from a traced wallet into a wallet whose method isn't oldest-first blocks
    (`other_method`, ADR 0041 §3): its lots go to a wallet coin tracing doesn't follow."""
    for s in sorted(stored, key=lambda s: s.id):
        e = s.event
        if e.kind == "self_transfer" and e.to in chain.other_method and e.account not in chain.other_method:
            unchecked.append(Unchecked(s.id, "other_method"))


def _fee(tx: Tx) -> int:
    """The transaction's fee: its inputs' value less its outputs'."""
    return sum(vin.spent.sats for vin in tx.inputs if vin.spent is not None) - sum(o.sats for o in tx.outputs)


def _identical(
    arrivals: Mapping[int, tuple[Tx, Sequence[Linked]]], by_id: Mapping[int, events.Event]
) -> set[int]:
    """The arrivals linked to one of two or more outputs of a transaction that share value and script
    (ADR 0041 §3), across events: the canonical order can't tell those outputs apart (§2.3), so the lots
    they get may differ. Not when one acquisition links them all: its lots are one lot. The caller
    checked each vout is its transaction's."""
    linked: dict[tuple[str, int, str], dict[int, set[int]]] = {}  # (txid, value, script): vout's events
    for event_id, (tx, held) in arrivals.items():
        for h in held:
            o = tx.outputs[h.link.vout]
            linked.setdefault((tx.txid, o.sats, o.script_hex), {}).setdefault(h.link.vout, set()).add(
                event_id
            )
    out: set[int] = set()
    for by_vout in linked.values():
        if len(by_vout) < 2:  # one output, however many events link it, is no ambiguity
            continue
        named = set().union(*by_vout.values())
        if len(named) > 1 or by_id[min(named)].kind not in ACQUISITIONS:
            out |= named
    return out


def _part_of_own_coin(tx: Tx, held: Sequence[Linked], whole: Set[str], owners: Mapping[str, int]) -> bool:
    """Whether an arrival links part of a coin made by a transaction spending the user's own coins
    (T-508, #293): it isn't a receipt from outside (§4), so nothing would account for the rest. A traced
    spend's outputs are refused already (§2.6); this covers any other own spend, such as one from a
    wallet with no tracking start. Each such case blocks already through that wallet (its missing
    start, or its being left out); this makes the link itself block, naming it, so the block holds
    whatever happens to the spending wallet."""
    spends_own = any(i.spent is not None and i.spent.script_hex in owners for i in tx.inputs)
    return spends_own and any(h.link.outpoint not in whole for h in held)


def _arrivals(  # noqa: PLR0913 - the links, their events, the chain, and what the run left out
    links: Mapping[int, Sequence[Linked]],
    by_id: Mapping[int, events.Event],
    chain: Chain,
    *,
    left_out: set[int],
    settling: Set[int],
    shadow: set[int],
    spent_txs: set[str],
    whole: Set[str],
    spending: Set[str],
    unchecked: list[Blocked],
    over_value: set[int],
) -> tuple[dict[int, tuple[Tx, Sequence[Linked], tuple[Coin, ...]]], dict[int, tuple[Tx, Sequence[Linked]]]]:
    """Each traced arrival's links, checked one event at a time: the usable ones as coins, and those a sync
    may still settle (`waiting`, with their one cached copy), which the caller judges across events (#534),
    with those of them over an output's value in `over_value` (#539), unless their transaction may be a
    wallet's spend (`spending`). Every other left-out link blocks here (`_link_check`), as does a link to part
    of a coin made by a spend of the user's own coins (`_part_of_own_coin`; `whole`, the outputs links cover
    whole; T-508, #293). An arrival into a wallet left out only until a sync (`settling`) is checked too, and
    put in `shadow`: its wallet blocks already, so only what contradicts its links is reported (`bad_link`,
    and, with the other links, `identical_outputs` and an over-fill), never that they wait, and its coins are
    known only for judging the other links (#538). Not a link to a transaction a wallet may spend in
    (`spending`): the left-out wallet's own spend isn't in `spent_txs`, and once it is traced its outputs'
    links are `bad_link` (§2.6), so such a link waits (#545). A wallet left out for any other reason blocks
    until the user acts, so its arrivals aren't judged. A shadow arrival on a usable copy never reaches the
    engine, which would check its links' sats, so it goes with the waiting links, judged over the value and
    across events there (#545)."""
    arrivals: dict[int, tuple[Tx, Sequence[Linked], tuple[Coin, ...]]] = {}
    waiting: dict[int, tuple[Tx, Sequence[Linked]]] = {}
    for event_id, held in sorted(links.items()):
        e = by_id[event_id]
        wallet = e.account if e.kind in ACQUISITIONS else e.to
        if wallet is not None and wallet in chain.other_method:  # an untraced method: its arrivals block too
            unchecked.append(Unchecked(event_id, "other_method"))
            continue
        if wallet is None or (wallet in left_out and wallet not in settling):  # it blocks already
            continue
        if wallet in left_out:
            # a left-out spend's outputs: its lots, maybe (§2.6); a traced one's are judged below
            if held and held[0].link.txid in spending and held[0].link.txid not in spent_txs:
                continue
            shadow.add(event_id)
        tx = _linked(chain, held[0].link.txid) if held else None
        # a traced spend's outputs hold that spend's lots (ADR 0041 §2.6): a link there would be dropped
        checked = None if tx is None or tx.txid in spent_txs else _coins(e, wallet, held, tx, chain.owners)
        if tx is None or checked is None:
            # a link the next sync can still settle says so, as a spend does, so a correct link isn't
            # taken for a wrong one (#527)
            reason = _link_check(chain, held, e, wallet)
            copies = chain.txs.get(held[0].link.txid, ()) if held else ()
            if reason == "no_transaction" and len(copies) == 1:  # its one copy's outputs are known
                waiting[event_id] = (copies[0], held)
            elif reason == "over_value" and tx is None and copies[0].txid not in spending:
                # over its output's value before the sync: `bad_link` for sure, but one of identical
                # outputs is `identical_outputs` once placed (`_identical` runs before the engine's
                # check), so it is judged with the waiting links (#539). Not on a wallet's spend's
                # outputs: once placed, those are `bad_link` whatever they are (§2.6)
                waiting[event_id] = (copies[0], held)
                over_value.add(event_id)
            elif event_id not in shadow or reason in {"bad_link", "over_value"}:
                unchecked.append(Unchecked(event_id, "bad_link" if reason == "over_value" else reason))
            continue
        if _part_of_own_coin(tx, held, whole, chain.owners):  # part of an own spend's coin (T-508, #293)
            unchecked.append(Unchecked(event_id, "bad_link"))
            continue
        if event_id in shadow:  # never the engine's: judged across events with the waiting links (#545)
            waiting[event_id] = (tx, held)
            if any(h.link.sats > tx.outputs[h.link.vout].sats for h in held):
                over_value.add(event_id)
            continue
        arrivals[event_id] = (tx, held, checked)
    return arrivals, waiting


def _waiting(
    waiting: Mapping[int, tuple[Tx, Sequence[Linked]]],
    known: Mapping[int, tuple[Tx, Sequence[Linked]]],
    same: set[int],
    by_id: Mapping[int, events.Event],
    over_value: set[int],
) -> list[Unchecked]:
    """The links waiting for a sync, judged against every other link to the same copy (#534): what is
    known already contradicts them across events, or they still wait (`no_transaction`).
    `identical_outputs`: `_identical`, over `known`; such an arrival never reaches the engine, so it
    holds none of an output for the over-fill check. `bad_link`: with the links before it, it over-fills
    an output (`_overfilled`), naming the first earlier event whose links count toward it. A usable copy
    and a waiting one never share an output, so only waiting links meet here: the usable ones' over-fill
    is the engine's. A shadow arrival's usable copy is judged here too (#545): its wallet's outputs are its
    own, never a traced arrival's."""
    # an arrival in `same` never reaches the engine, and one over an output's value is blocked by it, so
    # neither holds any of an output for the links after it
    over = _overfilled({i: w for i, w in waiting.items() if i not in same and i not in over_value}, by_id)
    return [
        Unchecked(i, "identical_outputs")
        if i in same
        else Unchecked(i, "bad_link")
        if i in over_value
        else Unchecked(i, "bad_link", over[i])
        if i in over
        else Unchecked(i, "no_transaction")
        for i in sorted(waiting)
    ]


def _overfilled(
    arrivals: Mapping[int, tuple[Tx, Sequence[Linked]]], by_id: Mapping[int, events.Event]
) -> dict[int, int | None]:
    """The arrivals whose links, with the links before them, claim more sats of an output than it holds
    (ADR 0041 §1), each with the first earlier event whose links count toward that output: it runs the
    engine's link check ahead of the sync, so the engine blocks just those once the copy is placed (if the
    wallet is still traced then), and the first, correct link isn't taken for a wrong one (#534, #527).
    The order is the engine's for arrivals into a wallet, by recorded time and then id, and, as the engine
    does, an arrival that over-fills any output takes none of its links' sats, so the links after it are
    judged without it. The check runs only on a transaction whose every link here into the same wallet is
    an acquisition's (each link names an output of its own wallet's, so arrivals into another wallet share
    none): an acquisition's links hold exactly their sats, or none when it over-fills, so the run is
    exact. A withdrawal's (the only other event with links) hold only the lots its account has (all its
    sats as an unrecorded lot, from an account whose buys were never entered; part or none, short of lots,
    when the rest blocks as missing lots), so what it holds isn't known before the run, and it can make
    the engine drop an acquisition, on any output they share, freeing room on the others: a wallet's
    arrivals on a transaction one links into that wallet are left to the sync (#545). The caller left out
    the arrivals on identical outputs, which never reach the engine, and those over an output's value,
    which hold none of it there (#539: so such a withdrawal's links, judged with the waiting ones, don't
    make the others unknown), and checked each vout is its transaction's. A reorg that moves the
    transaction before it is placed can change the verdict; its txid then blocks reports while it is in
    the review queue (#540)."""
    # by wallet: a link names an output of its own wallet's (`_coins`), so a move can drop only an
    # acquisition into the same wallet
    unsure = {(tx.txid, by_id[i].to) for i, (tx, _) in arrivals.items() if by_id[i].kind not in ACQUISITIONS}
    held: dict[tuple[str, int], int] = {}
    first: dict[tuple[str, int], int] = {}
    out: dict[int, int | None] = {}
    for event_id in sorted(arrivals, key=lambda i: (by_id[i].at, i)):
        tx, links = arrivals[event_id]
        e = by_id[event_id]
        if (tx.txid, e.account if e.kind in ACQUISITIONS else e.to) in unsure:
            continue
        keys = [(tx.txid, h.link.vout) for h in links]
        over = [
            k
            for k, h in zip(keys, links, strict=True)
            if held.get(k, 0) + h.link.sats > tx.outputs[k[1]].sats
        ]
        if over:
            out[event_id] = first.get(over[0])  # none: the event's own links over-fill it
            continue
        for k, h in zip(keys, links, strict=True):
            held[k] = held.get(k, 0) + h.link.sats
            first.setdefault(k, event_id)  # the first event whose links count toward it
    return out


def _coins(
    e: events.Event, wallet: int, held: Sequence[Linked], tx: Tx, owners: Mapping[str, int]
) -> tuple[Coin, ...] | None:
    """An arrival's links as the engine's coins, in the canonical order (ADR 0041 §2.3), or None if one
    names an output that isn't its wallet's, has no value or is provably unspendable, the event names
    another transaction, or the lot entered more than two hours after the output's block time (§1)."""
    if e.txid not in (None, tx.txid) or tx.block_time is None:
        return None
    if e.at > datetime.fromtimestamp(tx.block_time, UTC) + ALLOWANCE:
        return None
    out: list[tuple[TxOut, Coin]] = []
    for h in held:
        if h.link.vout >= len(tx.outputs) or owners.get(tx.outputs[h.link.vout].script_hex) != wallet:
            return None
        o = tx.outputs[h.link.vout]
        if o.sats == 0 or o.unspendable:  # no lots: none (ADR 0041 §2), or burned ones (§3)
            return None
        out.append((o, Coin(h.link.outpoint, h.link.sats, o.sats)))
    out.sort(key=lambda p: (-p[0].sats, bytes.fromhex(p[0].script_hex), p[1].outpoint))
    return tuple(c for _, c in out)


def _wallet_tx(
    s: Stored, leaving: Disposal | Transfer, tx: Tx, traced: Traced, place: ChainPlace | None
) -> WalletTx:
    """A traced wallet's spend as its transaction (ADR 0041 §2, §6): every input, in vin order, with its
    owner among the user's accounts, and every output. An output of the user's is its owner's, and pays
    a self-transfer when it is the destination's; any other output pays the event (a deposit's, to its
    exchange account); one no event covers blocks in the engine. A zero-value output (an OP_RETURN, say)
    pays no event, and is nobody's unless it is the user's. A provably unspendable output with value is
    nobody's even on the user's script: its sats are burned, so it blocks as an unclassified output."""
    e = s.event
    inputs = tuple(
        Spent(_outpoint(i.prevout), i.spent.sats, _owner(traced.owners, i.spent))
        for i in tx.inputs
        if i.prevout is not None and i.spent is not None  # always: `_one` checked them
    )
    outputs = []
    for vout, o in enumerate(tx.outputs):
        owner = traced.owners.get(o.script_hex)
        kind: engine_tracing.AccountKind | None = None
        pays = leaving.id if _pays(e, o, traced.owners) else None
        if owner is not None and not o.unspendable:  # burned sats are no coin, even on the user's script
            account, kind = str(owner), "self_custody"
        elif pays is not None and e.kind == "deposit":
            account, kind = str(e.to), "custodial"
        else:  # a disposal's, or nobody's: a zero-value output, or a self-transfer's to someone else
            account = None
        outputs.append(engine_tracing.Output(vout, o.sats, bytes.fromhex(o.script_hex), account, pays, kind))
    return WalletTx(
        f"{_TX}{s.id}",
        leaving.account,
        leaving.on,
        leaving.at,
        tx.txid,
        inputs,
        tuple(outputs),
        leaving,
        (),
        place,
    )


def _leaving_events(stored: Sequence[Stored], found: Mapping[int, Tx]) -> dict[str, list[int]]:
    """The leaving events naming each found spend's transaction: the spends themselves, and any other
    leaving event with that txid, an exchange's sale or withdrawal say (ADR 0041 §3)."""
    named: dict[str, list[int]] = {}
    for i, tx in found.items():
        named.setdefault(tx.txid, []).append(i)
    for s in stored:
        txid = s.event.txid
        if s.id not in found and s.event.kind not in ACQUISITIONS and txid is not None and txid in named:
            named[txid].append(s.id)
    return named


def _pays(e: events.Event, o: TxOut, owners: Mapping[str, int]) -> bool:
    """Whether output `o` pays leaving event `e` (`_wallet_tx`): a self-transfer's is the destination's,
    a disposal's or deposit's nobody's the user records. A zero-value output pays none
    (`tracing.check_outputs`), and nor does a provably unspendable one (an OP_RETURN with value, say):
    its sats are burned, so they are no sale's, spend's or deposit's, and it blocks as an unclassified
    output (ADR 0041 §3)."""
    if o.sats == 0 or o.unspendable:
        return False
    owner = owners.get(o.script_hex)
    if owner is not None:
        return e.kind == "self_transfer" and owner == e.to
    return e.kind in DISPOSALS or e.kind == "deposit"


def _outpoint(prevout: Outpoint | None) -> str:
    return "" if prevout is None else f"{prevout.txid}:{prevout.vout}"  # never None: `_one` checked it


def _owner(owners: Mapping[str, int], spent: TxOut) -> str | None:
    owner = owners.get(spent.script_hex)
    return None if owner is None else str(owner)


def engine_events(
    stored: Sequence[Stored],
    chosen: Chosen,
    zone: ZoneInfo,
    ignored: frozenset[int] = frozenset(),
    traced: Traced | None = None,
) -> list[Event]:
    """The engine's input for `stored` (in the order of their moments), with their choices of lots. An
    event in `ignored` (`ignored_choices`) takes its account's standing method, whatever choice is stored.
    With `traced`, an arrival carries its checked links, and a traced wallet's spend goes as its
    `WalletTx`, choosing no lots."""
    out: list[Event] = []
    coins = {} if traced is None else traced.coins
    spends = {} if traced is None else traced.spends
    places: Mapping[int, ChainPlace] = {} if traced is None else traced.places
    moments: Mapping[int, datetime] = {} if traced is None else traced.moments
    moved: Mapping[int, ChainPlace] = {} if traced is None else traced.moved

    def order(s: Stored | Received | WalletTx) -> tuple[datetime, tuple[int, ...], int]:
        """A traced spend, a received coin and an unnamed wallet transaction run at its ordering moment,
        in chain order (ADR 0046 §1), the coins one transaction pays in their canonical rank; an event at
        the same moment of an account it touches has blocked it already (`_ordered`)."""
        if isinstance(s, Received | WalletTx):
            p = s.place  # `traced_wallets` places every one
            rank = s.rank if isinstance(s, Received) else 0
            return s.at, (0,) if p is None else (0, p.height, p.position, rank), 0
        place = places.get(s.id)
        if place is None and s.id in moved:  # just before its coin's transaction (ADR 0046 §3), in the
            m = moved[s.id]  # order recorded among the arrivals moved there
            recorded = (s.event.at - _EPOCH) // timedelta(microseconds=1)
            return m.start, (0, m.height, m.position, -1, recorded), s.id
        if s.event.kind == OPENING:  # on 2025-01-01, before every other 2025 event (ADR 0008 §6)
            return datetime.combine(OPENING_DAY, time(), zone), (-1,), s.id
        if place is None:
            return s.event.at, (1,), s.id
        return moments[s.id], (0, place.height, place.position), s.id

    received: tuple[Received, ...] = () if traced is None else traced.received
    unnamed: tuple[WalletTx, ...] = () if traced is None else traced.unnamed
    chained: list[Stored | Received | WalletTx] = [*stored, *received, *unnamed]
    for s in sorted(chained, key=order):
        if isinstance(s, Received | WalletTx):
            out.append(s)
            continue
        e = s.event
        place = places.get(s.id)
        # a traced spend's tax date is its block time's (or its override's, ADR 0046 §6), and its moment
        # the ordering moment (§1)
        moment = e.at if place is None else moments[s.id]
        on = (e.at if place is None else place.start).astimezone(zone).date()
        # the recorded time a choice is judged against: the block time, whatever the override, so an
        # override never makes a late choice look on time, nor an on-time one late (ADR 0046 §2, §6)
        raw_at = None if place is None else place.block_time
        # a moved arrival runs at its coin's start, recorded at the earlier of the exchange's time and the
        # block time, whatever an override says (§3, §6: an override never makes an on-time choice late;
        # the engine allows it, #485)
        if s.id in moved:
            moment = moved[s.id].start
            raw_at = min(e.at, moved[s.id].block_time)
        ident, account = str(s.id), str(e.account)
        choice = None if s.id in ignored or s.id in spends else chosen.get(s.id)
        picks = None if choice is None else tuple(Pick(c.lot, c.sats) for c in choice[0])
        identified_at = None if choice is None else choice[1]
        if e.kind in ACQUISITIONS or e.kind == OPENING:
            out.append(_arrival(ident, account, on, e, coins.get(s.id, ())))
            continue
        leaving: Disposal | Transfer
        if e.kind in DISPOSALS:
            if e.usd is None:  # pragma: no cover - the storage layer requires the proceeds
                raise engine.EngineError(f"event {ident!r}: a disposal names its proceeds")
            leaving = Disposal(
                ident,
                account,
                on,
                moment,
                e.kind,  # type: ignore[arg-type]  # one of the engine's disposal kinds
                e.sats,
                e.usd,
                picks,
                identified_at,
                raw_at,
            )
        else:
            leaving = Transfer(
                ident,
                account,
                str(e.to),
                on,
                moment,
                e.kind,  # type: ignore[arg-type]  # one of the engine's transfer kinds
                e.sats,
                e.fee_sats,
                picks,
                identified_at,
                e.missing_basis,
                e.missing_acquired,
                coins.get(s.id, ()),
                raw_at,
            )
        tx = spends.get(s.id)
        out.append(leaving if tx is None or traced is None else _wallet_tx(s, leaving, tx, traced, place))
    return out


def _arrival(
    ident: str, account: str, on: date, e: events.Event, coins: tuple[engine.Coin, ...]
) -> Acquisition | engine.OpeningAllocation:
    """An acquisition, or the 2025 opening allocation (dated 2025-01-01, recorded when the user attests
    they made it: ADR 0008 §6), as the engine takes it."""
    if e.kind == OPENING:
        lots = tuple(  # each amount in exact cents, as the input hash takes it (the note above `Check`)
            engine.OpeningLot(
                p.sats,
                usd(p.basis),
                p.acquired,
                p.always_long,
                None if p.loss_basis is None else usd(p.loss_basis),
                p.received,
            )
            for p in e.lots
        )
        return engine.OpeningAllocation(ident, account, OPENING_DAY, lots, e.at, e.method or "")
    return Acquisition(
        ident,
        account,
        on,
        e.kind,  # type: ignore[arg-type]  # one of the engine's acquisition kinds
        e.sats - e.fee_sats,
        e.usd,
        e.fmv,
        e.donor_acquired,
        e.donor_always_long,
        coins,
    )


def automatic_accounts(tax_accounts: Sequence[accounts.TaxAccount]) -> frozenset[int]:
    """The accounts whose lots the standing method selects automatically (ADR 0021 §1): automatic mode
    with a standing order of FIFO, or none (the FIFO fallback). Automatic mode over a standing order
    of specific identification selects nothing by itself, so the stored choices stand there."""
    return frozenset(a.id for a in tax_accounts if a.automatic and a.standing_method in ("fifo", None))


def standing_methods(tax_accounts: Sequence[accounts.TaxAccount]) -> dict[str, Method]:
    """The engine's standing method of each account that has a FIFO order on file."""
    return {str(a.id): "fifo" for a in tax_accounts if a.standing_method == "fifo"}


type Blocking = (
    MissingLots
    | UnknownBasis
    | Untraced
    | OpeningMismatch
    | OpeningBasisAdded
    | Unchecked
    | UncheckedCoin
    | UncheckedWallet
)


@dataclass(frozen=True, slots=True)
class AfterTheFact:
    """A coin tracing record changed after the chain had settled what it changes (ADR 0041 §5, ADR 0050,
    T-508). `link`: change-log row `log` removed a link, or entered it again, at `at`, after transaction
    `txid` spent the linked output (`subject`, `txid:vout`), at block time `coin_at`. `tracking_start`: row
    `log` set or changed account `subject`'s tracking start after a coin it classifies arrived: `txid`, the
    first such, at block time `coin_at`. The figures use the current records (§5); this marks them."""

    log: int
    at: str
    kind: Literal["link", "tracking_start"]
    subject: str
    txid: str
    coin_at: datetime


def after_the_fact(
    log: Sequence[tracing.Logged], chain: Chain | None, covered: Set[str] = frozenset()
) -> tuple[AfterTheFact, ...]:
    """Every change-log row of `log` that changed a record after the chain had settled what it changes, in log
    order (ADR 0041 §5 as ADR 0050 amends it). A record's first entry is never marked, however late: a link's
    first row (its `event:txid:vout` subject never logged before) and an account's first tracking start. A
    link's later rows (a removal, or the link entered again) are marked after its coin's spend; a later
    tracking start is judged against the last start the account had. Times are raw block times (ADR 0046 §2),
    from each transaction's one cached copy (`_one`), confirmed: a coin not cached yet or unconfirmed isn't
    known spent or arrived, and the run blocks on it already. A tracking start set or changed classifies the
    coins from outside as pool draws or unrecorded receipts (§4), the ones `_receipts` would take: an output
    with value, not provably unspendable, that the current links (`covered`, `_covered`) don't cover whole, in
    a transaction spending none of the user's coins (a coinbase included), for a wallet whose method tracing
    supports (an `other_method` wallet's coins block whatever its start). A change classifies those arriving
    between the old and new start, and one set again after a removal is judged against the start removed. Its
    removal classifies none: without a start the wallet blocks (§3). Judged by the current links, as the
    figures are: a coin linked whole now rests on no start, whenever the link was made.

    Every report carries every mark, whatever its tax year: a record that changes a coin's lot changes
    the basis of whatever later disposes of it, in any year. The audit trail carries them as the other
    reports do, in its envelope (§5's mark on the audit trail). A damaged row is refused (T-408)."""
    spent, arrived = _coin_times(chain, covered)
    marks = []
    linked: set[str] = set()  # links whose first row has been read: later rows change them (ADR 0050)
    last_start: dict[int, datetime] = {}  # each account's last start set, kept through a removal
    for row in log:
        recorded = tracing.logged_at(row)
        if row.kind == "lot_link":
            outpoint = tracing.logged_outpoint(row)
            first = row.subject not in linked and row.before is None  # a removal never is
            linked.add(row.subject)
            hit = spent.get(outpoint)
            if not first and hit is not None and hit[0] < recorded:
                marks.append(AfterTheFact(row.id, row.at, "link", outpoint, hit[1], hit[0]))
        elif row.kind == "tracking_start":
            account, before, after = tracing.logged_starts(row)
            # the last start set; else the row's own: one that names a start before it changed one
            earlier = last_start.get(account, before)
            if after is None:  # a removal: kept as the start removed, so setting one again is a change
                if earlier is not None:
                    last_start[account] = earlier
                continue
            last_start[account] = after
            if earlier is None:  # the account's first start: a first entry (ADR 0050)
                continue
            lo, hi = sorted((earlier, after))
            coins = sorted(c for c in arrived.get(account, ()) if c[0] < recorded and lo <= c[0] < hi)
            if coins:
                marks.append(
                    AfterTheFact(row.id, row.at, "tracking_start", row.subject, coins[0][1], coins[0][0])
                )
    return tuple(marks)


def _coin_times(
    chain: Chain | None, covered: Set[str]
) -> tuple[dict[str, tuple[datetime, str]], dict[int, list[tuple[datetime, str]]]]:
    """`after_the_fact`'s chain times: each output's first confirmed spend, and each account's confirmed
    receipts from outside that a tracking start classifies, as (raw block time, txid)."""
    spent: dict[str, tuple[datetime, str]] = {}  # each output: its confirmed spend's time and txid
    arrived: dict[int, list[tuple[datetime, str]]] = {}  # each account: its receipts from outside
    if chain is not None:
        for txid in sorted(chain.txs):
            tx = _one(chain.txs, txid)
            # below the threshold it blocks as `unconfirmed` (T-207): not known spent yet
            if tx is None or tx.block_time is None or tx.confirmations < chain.confirmations:
                continue
            at = datetime.fromtimestamp(tx.block_time, UTC)
            for i in tx.inputs:
                if i.prevout is None:
                    continue
                key = _outpoint(i.prevout)  # a coin two transactions spend stops the run (T-207): the first
                if key not in spent or (at, txid) < spent[key]:
                    spent[key] = (at, txid)
        groups: dict[tuple[str, int], list[Receipt]] = {}
        for r in chain.receipts:
            groups.setdefault((r.txid, r.account), []).append(r)
        for (txid, account), every in sorted(groups.items()):
            when = _classified(txid, account, every, chain, covered)
            if when is not None:
                arrived.setdefault(account, []).append((when, txid))
    return spent, arrived


def _classified(
    txid: str, account: int, every: Sequence[Receipt], chain: Chain, covered: Set[str]
) -> datetime | None:
    """The raw block time of `txid`'s coins from outside into `account` that a tracking start classifies,
    judged as `_receipts` judges them, or None if it classifies none. Not: an output of no value (§3)
    or linked whole (§4); a wallet whose method tracing doesn't support (it blocks whatever its start,
    §3); a transaction the cache can't vouch for (`_vouched`: not cached whole or in a block, or
    contradicting the sync's rows), below the confirmation threshold, spending the user's own coins (its
    coins trace from them, §2), or with outputs it can't tell apart; a burned output (§3). Each of those
    blocks the run, or isn't the start's to classify."""
    rs = [r for r in every if r.sats > 0 and f"{txid}:{r.vout}" not in covered]
    if not rs or account in chain.other_method:
        return None
    tx = _vouched(txid, rs, account, chain, covered)
    if isinstance(tx, str) or tx.block_time is None or tx.confirmations < chain.confirmations:
        return None
    if any(i.spent is not None and i.spent.script_hex in chain.owners for i in tx.inputs):
        return None
    ranks = _ranks(tx)
    coins = [ranks[r.vout] for r in rs if not tx.outputs[r.vout].unspendable]
    if not coins or any(rank is None for rank in coins):
        return None
    return datetime.fromtimestamp(tx.block_time, UTC)


@dataclass(frozen=True, slots=True)
class Run:
    inputs: list[Event]
    result: Result
    automatic: tuple[int, ...]  # events whose stored choice wasn't used: automatic mode (ADR 0021 §1)
    stale: tuple[int, ...]  # events whose stored choice went stale and took the standing method: warn
    # wallet spends whose stored choice wasn't used, since the ledger passed their transactions to the engine:
    # the coins identify lots. The engine can still block one (`Run.blocking`, an `Untraced` naming it):
    # that spend is then figured by its account's FIFO order, provisionally, and the report is blocked. The
    # ledger's own `unconfirmed` check (T-207) can block one too, as can `other_method` on a self-transfer
    # into a wallet coin tracing doesn't follow (`_into_other_method`): its lots are still its coins', unless
    # the engine blocks it as well (then FIFO's, as above), and the report is blocked. Every other spend
    # check leaves its account out, so the spend isn't listed (#372, #536)
    traced: tuple[int, ...] = ()
    unchecked: tuple[Blocked, ...] = ()  # what the ledger's own chain checks block (`traced_wallets`)
    tax_accounts: tuple[accounts.TaxAccount, ...] = ()  # from the same snapshot: kinds and methods
    reorged: tuple[int, ...] = ()  # events whose txid a reorg removed, still in the review queue
    wallets: Mapping[str, Wallet] | None = None  # the coin-traced wallets the run passed the engine
    chosen: Chosen = field(default_factory=dict)  # every stored choice, a stale one's too: the trail's
    txids: Mapping[int, str] = field(default_factory=dict)  # each stored event's txid, where it has one
    time_zone: str = settings.DEFAULT_TIME_ZONE  # the zone the tax dates were taken in, same snapshot
    confirmations: int = DEFAULT_CONFIRMATIONS  # the threshold the chain checks used, same snapshot
    # txids a reorg removed, still in the review queue, that no stored event names but the run depends
    # on: a coin a wallet received or spent (m0019), or a link's; what was built on them can't be told
    # any more, so they block (T-506, ADR 0041 §5). Others queued (a graph-only one) don't.
    reorged_txids: tuple[str, ...] = ()
    # every block time override that holds, applied or stale, as stored (ADR 0046 §6; T-503: in the hash)
    overrides: tuple[block_times.BlockTime, ...] = ()
    # coin tracing's change log, as stored: tracking starts, links and the whole-wallet FIFO setting, with
    # their edits, removals and times (ADR 0041 §5; T-503: in the hash)
    tracing_log: tuple[tracing.Logged, ...] = ()
    # coin tracing records entered after the chain had settled what they change (ADR 0041 §5)
    after_the_fact: tuple[AfterTheFact, ...] = ()

    @property
    def ignored(self) -> tuple[int, ...]:
        """Every event whose stored choice of lots wasn't used."""
        return tuple(sorted(self.automatic + self.stale + self.traced))

    @property
    def blocking(self) -> tuple[Blocking, ...]:
        """What blocks a report: the engine's, a wallet transaction's named by its leaving event, then
        the ledger's own checks."""
        return named(self.result).blocking + self.unchecked

    @property
    def replay_stopped(self) -> str | None:
        """The event the late choices' replay stopped at (ADR 0040), as `blocking` names it: a wallet
        transaction's by its leaving event."""
        return named(self.result).replay_stopped


def named(result: Result) -> Result:
    """`result` with what it names by a wallet transaction's engine id (its blocks and the event the
    replay stopped at) named by that transaction's leaving event, as the stored events are."""
    stopped = result.replay_stopped
    return replace(
        result,
        blocking=tuple(
            replace(b, event=b.event.removeprefix(_TX)) if isinstance(b, Untraced) else b
            for b in result.blocking
        ),
        replay_stopped=None if stopped is None else stopped.removeprefix(_TX),
    )


class Ledger:
    """The engine's run of everything stored, for the API's ledger and report routes."""

    def __init__(
        self,
        open_reader: Callable[[], Connection],
        mempool: Callable[[], MempoolView | None] = lambda: None,
    ) -> None:
        """`mempool` gives the chain jobs' last mempool pass (`services.jobs.LastMempool`), or None."""
        self._open_reader = open_reader
        self._mempool = mempool

    def run(self) -> Run:
        """The engine's input, from one snapshot of the user DB, its run, and the events whose stored
        choice wasn't used. A damaged stored row or setting is refused with its remedy (T-408)."""
        # before the snapshot: a pass older than it only over-blocks, while a newer one could have
        # dropped a transaction the snapshot doesn't hold yet (T-207)
        mempool = self._mempool()
        with db_errors():
            reader = self._open_reader()
            try:
                reader.execute("BEGIN")
                try:
                    stored = events.events(reader)
                    chosen = events.identifications(reader, stored)  # checked against the same events
                except events.EventError as e:  # its fixed message names the remedy (T-408)
                    raise ImportRefused(str(e)) from None
                tax_accounts = accounts.tax_accounts(reader)
                queued = chain_cache.pending_review(reader)
                wallet_queued = chain_cache.wallet_review(reader)
                methods = standing_methods(tax_accounts)
                automatic = automatic_accounts(tax_accounts)
                try:
                    zone = settings.time_zone(reader)
                    confirmations = settings.confirmations(reader)
                except settings.SettingsError as e:  # its fixed message names the remedy (T-408)
                    raise ImportRefused(str(e)) from None
                traced = _read_wallets(reader, stored, tax_accounts, confirmations, zone, mempool)
                try:
                    logged = tracing.history(reader)
                    marked = after_the_fact(logged, traced.chain, traced.covered)
                except tracing.TracingError as e:  # its fixed message names the remedy (T-408)
                    raise ImportRefused(str(e)) from None
                reader.execute("COMMIT")
            finally:
                reader.close()
        # a traced wallet's lots come from its coins, not its mode: none of its choices is automatic's
        unused = ignored_choices(stored, chosen, automatic - {int(w) for w in traced.wallets})
        follow = tuple(sorted(i for i in chosen if i in traced.spends))
        ignored, stale = set(unused), set[int]()
        while True:  # at most once per stored choice; each run is a whole engine run, accepted
            try:
                inputs = engine_events(stored, chosen, zone, frozenset(ignored), traced)
                result = engine.run(inputs, methods, traced.wallets)
            except engine.EngineError as e:
                event_id = _stale_choice(e, chosen, ignored)
                if event_id is None:
                    raise refused(e) from None
                ignored.add(event_id)  # the stale choice takes the standing method, and is listed
                stale.add(event_id)
                continue
            reorged = tuple(sorted(s.id for s in stored if s.event.txid in queued))
            txids = {s.id: s.event.txid for s in stored if s.event.txid is not None}
            # a queued txid the run depends on: a coin a wallet received or spent, or a link's
            # (a receipt's, too: a txid queued before m0019 is unmarked, and one mined again is
            # recorded again)
            depends = (wallet_queued | traced.linked_txids | traced.receipt_txids) & queued
            unnamed = tuple(sorted(depends - set(txids.values())))
            return Run(
                inputs,
                result,
                tuple(sorted(unused)),
                tuple(sorted(stale)),
                follow,
                traced.unchecked,
                tuple(tax_accounts),
                reorged,
                traced.wallets,
                chosen,
                txids,
                zone.key,
                confirmations,
                unnamed,
                traced.overrides,
                logged,
                marked,
            )


def run_upto(run: Run, as_of: date) -> Result:
    """The engine's run of `run`'s input up to `as_of` (by tax date: the input is in that order), with
    the same methods and coin-traced wallets. The engine applies events in order, so a prefix of an
    input it accepted is accepted too; a refusal anyway is the fixed message `refused` gives."""
    try:
        return engine.run(
            [e for e in run.inputs if e.on <= as_of], standing_methods(run.tax_accounts), run.wallets
        )
    except engine.EngineError as e:
        raise refused(e) from None


def _read_wallets(  # noqa: PLR0913, PLR0917 - the snapshot, what it holds, the settings and the mempool
    reader: Connection,
    stored: Sequence[Stored],
    tax_accounts: Sequence[accounts.TaxAccount],
    confirmations: int,
    zone: tzinfo,
    mempool: MempoolView | None = None,
) -> Traced:
    """The tracking starts, links and chain data `traced_wallets` checks, in the reader's snapshot, with
    the confirmation threshold read there too (T-207). A damaged record or cached row is refused with
    its remedy (T-408)."""
    self_custody = frozenset(a.id for a in tax_accounts if a.kind == "self_custody")
    tip = chain_cache.reference_tip(reader)
    if mempool is not None and (tip is None or mempool.tip != tip.blockhash):
        # a pass at another tip than the snapshot's covers nothing it holds; what it saw still blocks
        mempool = MempoolView(mempool.pending, None, mempool.tip)
    other_method = frozenset(
        a.id for a in tax_accounts if a.id in self_custody and a.standing_method == "specific"
    )
    try:
        starts = tracing.tracking_starts(reader)
        overrides = {o.txid: o for o in block_times.holding(reader)}
        links = tracing.all_links(reader, stored)
        scanned = scanned_scripts(reader)
        owners = {
            a.script_hex: a.tax_account_id for a in accounts.addresses(reader) if a.tax_account_id is not None
        }
        named = {s.event.txid for s in stored if s.event.account in self_custody and s.event.txid is not None}
        named |= {h.link.txid for held in links.values() for h in held}
        activity = [
            (owner, script, a)
            for script, owner in sorted(owners.items())
            if owner in self_custody
            for a in chain_cache.activity_for(reader, script)
        ]
        receipts = [
            Receipt(o, a.txid, a.n, a.sats, a.blockhash, a.height, script)
            for o, script, a in activity
            if a.kind == "receive"
        ]
        spendings = [
            Spending(o, a.txid, a.n, a.blockhash, a.height, a.prevout, a.sats, script)
            for o, script, a in activity
            if a.kind == "spend"
        ]
        named |= {r.txid for r in receipts} | {s.txid for s in spendings}
        txs = {txid: tuple(chain_cache.cached_txs(reader, txid)) for txid in sorted(named)}
        places = {
            txid: found
            for txid, copies in txs.items()
            if len(copies) == 1
            and copies[0].blockhash is not None
            and (found := chain_cache.place(reader, txid, copies[0].blockhash, coinbase=copies[0].coinbase))
            is not None
        }
    except tracing.TracingError as e:  # fixed messages, the remedy for damage (T-408)
        raise ImportRefused(str(e)) from None
    except DbBusy:
        raise
    except DbError as e:  # the chain cache's fixed messages name the remedy (T-207, T-408)
        raise ImportRefused(str(e)) from None
    return traced_wallets(
        stored,
        links,
        starts,
        Chain(
            self_custody,
            txs,
            owners,
            other_method,
            confirmations,
            places,
            receipts,
            spendings,
            mempool,
            frozenset(owners) - scanned,
            overrides,
            zone=zone,
        ),
    )
