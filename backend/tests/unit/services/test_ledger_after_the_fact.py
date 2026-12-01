"""After-the-fact coin tracing records (ADR 0041 §5, as ADR 0050 amends it; THREAT_MODEL T-508): the audit
trail and the report mark a link removed or entered again after its coin was spent, and a later tracking
start set or changed after a coin it classifies arrived; never a record's first entry. The figures use
the current records; these only mark them."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.services.ledger import AfterTheFact, Chain, Receipt, after_the_fact
from coinacct.storage import tracing as tr

WALLET = 7
MINE = "0014" + "11" * 20  # the wallet's script
STRANGER = "0014" + "22" * 20
KEYHASH = "witness_v0_keyhash"
COIN = "aa" * 32  # pays the wallet from outside
SPEND = "bb" * 32  # spends the wallet's coin
ARRIVED = datetime(2024, 6, 1, 12, tzinfo=UTC)
SPENT = datetime(2024, 8, 1, 12, tzinfo=UTC)


def tx(txid: str, when: datetime | None, spends: tuple[Outpoint, TxOut], pays: TxOut) -> Tx:
    confirmed = when is not None
    return Tx(
        txid,
        "cc" * 32 if confirmed else None,
        6 if confirmed else 0,
        None if when is None else int(when.timestamp()),
        (TxIn(spends[0], 0, spends[1]),),
        (pays,),
    )


def chain(*txs: Tx, receipts: tuple[Receipt, ...] = ()) -> Chain:
    return Chain(
        frozenset({WALLET}),
        {t.txid: (t,) for t in txs},
        {MINE: WALLET},
        receipts=receipts,
        zone=ZoneInfo("UTC"),
        places={t.txid: (120, 1) for t in txs},  # each in block 120, as the receipts' rows say
    )


def coin(when: datetime | None = ARRIVED, txid: str = COIN) -> Tx:
    """A transaction from outside paying the wallet 2,000 sats on output 0."""
    return tx(
        txid, when, (Outpoint("dd" * 32, 0), TxOut(9_000, STRANGER, KEYHASH)), TxOut(2_000, MINE, KEYHASH)
    )


def spend(when: datetime | None = SPENT) -> Tx:
    """A transaction spending the wallet's coin `COIN:0`."""
    return tx(SPEND, when, (Outpoint(COIN, 0), TxOut(2_000, MINE, KEYHASH)), TxOut(1_900, STRANGER, KEYHASH))


def receipt(txid: str = COIN) -> Receipt:
    return Receipt(WALLET, txid, 0, 2_000, "cc" * 32, 120, MINE)


def link_row(at: datetime, log: int = 1, *, removed: bool = False) -> tr.Logged:
    state = json.dumps({"txid": COIN, "vout": 0, "sats": 2_000}, sort_keys=True)
    return tr.Logged(
        log,
        at.isoformat(),
        "lot_link",
        f"3:{COIN}:0",
        state if removed else None,
        "null" if removed else state,
        "user",
    )


def start_row(at: datetime, before: datetime | None, after: datetime | None, log: int = 1) -> tr.Logged:
    def state(s: datetime | None) -> str | None:
        return None if s is None else json.dumps({"start": s.isoformat(), "entered_at": at.isoformat()})

    return tr.Logged(
        log, at.isoformat(), "tracking_start", str(WALLET), state(before), state(after) or "null", "user"
    )


EARLIER = ARRIVED - timedelta(days=30)  # before any coin arrived: when the records were first entered


def relinked(row: tr.Logged) -> list[tr.Logged]:
    """`row` as a change to its link, which was entered and removed once before any coin arrived: a
    link's first row is never marked (ADR 0050)."""
    return [link_row(EARLIER, 1), link_row(EARLIER, 2, removed=True), row]


def after_first(row: tr.Logged) -> list[tr.Logged]:
    """`row` as a change to its account's start, first set (to `row`'s old start) before any coin
    arrived: an account's first start is never marked (ADR 0050)."""
    _, before, _ = tr.logged_starts(row)
    assert before is not None
    return [replace(start_row(EARLIER, None, before, 0), subject=row.subject), row]


def test_a_link_added_after_its_coin_was_spent_is_marked_adr0041() -> None:
    at = SPENT + timedelta(days=1)
    marks = after_the_fact(relinked(link_row(at, 4)), chain(coin(), spend()))
    assert marks == (AfterTheFact(4, at.isoformat(), "link", f"{COIN}:0", SPEND, SPENT),)


def test_a_link_removed_after_its_coin_was_spent_is_marked_adr0041() -> None:
    at = SPENT + timedelta(days=1)
    marks = after_the_fact([link_row(EARLIER, 1), link_row(at, 5, removed=True)], chain(coin(), spend()))
    assert [(m.log, m.kind, m.txid) for m in marks] == [(5, "link", SPEND)]


def test_a_link_made_before_its_coin_was_spent_isnt_marked_adr0041() -> None:
    assert after_the_fact(relinked(link_row(SPENT - timedelta(seconds=1))), chain(coin(), spend())) == ()
    # at the spend's very block time: not after it
    assert after_the_fact(relinked(link_row(SPENT)), chain(coin(), spend())) == ()


def test_a_link_to_an_unspent_coin_isnt_marked_adr0041() -> None:
    assert after_the_fact(relinked(link_row(SPENT + timedelta(days=1))), chain(coin())) == ()


def test_a_spend_not_confirmed_or_cached_whole_doesnt_mark_adr0041() -> None:
    """The run blocks on such a transaction already; the mark waits for its confirmed copy."""
    at = SPENT + timedelta(days=1)
    assert after_the_fact(relinked(link_row(at)), chain(coin(), spend(None))) == ()
    partial = spend()
    unknown = Tx(
        partial.txid, partial.blockhash, 6, partial.block_time, (TxIn(Outpoint(COIN, 0), 0),), partial.outputs
    )
    assert after_the_fact(relinked(link_row(at)), chain(coin(), unknown)) == ()


def test_a_tracking_start_moved_past_a_coin_that_had_arrived_is_marked_adr0041() -> None:
    """Moving the start from 2020 to July 2024 reclassifies June's coin from an unrecorded receipt to a
    pool draw: entered in 2025, after the coin arrived, it is marked."""
    at = datetime(2025, 1, 1, tzinfo=UTC)
    row = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC), 9)
    marks = after_the_fact(after_first(row), chain(coin(), receipts=(receipt(),)))
    assert marks == (AfterTheFact(9, at.isoformat(), "tracking_start", str(WALLET), COIN, ARRIVED),)
    # moved back again, it reclassifies the same coin
    back = start_row(at, datetime(2024, 7, 1, tzinfo=UTC), datetime(2020, 1, 1, tzinfo=UTC), 10)
    assert [m.log for m in after_the_fact(after_first(back), chain(coin(), receipts=(receipt(),)))] == [10]


def test_a_coin_arriving_at_a_start_counts_as_after_it_adr0041() -> None:
    """A coin at the start's very moment is after it, as the engine judges it (`_raw(r) >= start`): a
    start moved from 2020 to exactly the coin's block time leaves it an unrecorded receipt, unmarked; a
    second later, it becomes a pool draw, marked."""
    at = datetime(2025, 1, 1, tzinfo=UTC)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    c = chain(coin(), receipts=(receipt(),))
    assert after_the_fact(after_first(start_row(at, old, ARRIVED)), c) == ()
    later = start_row(at, old, ARRIVED + timedelta(seconds=1))
    assert [m.txid for m in after_the_fact(after_first(later), c)] == [COIN]


def test_a_tracking_start_change_that_reclassifies_no_coin_isnt_marked_adr0041() -> None:
    at = datetime(2025, 1, 1, tzinfo=UTC)
    # both starts before the coin: it was a receipt to record either way
    row = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 5, 1, tzinfo=UTC))
    assert after_the_fact(after_first(row), chain(coin(), receipts=(receipt(),))) == ()
    # both after it: a pool draw either way
    row = start_row(at, datetime(2024, 7, 1, tzinfo=UTC), datetime(2024, 9, 1, tzinfo=UTC))
    assert after_the_fact(after_first(row), chain(coin(), receipts=(receipt(),))) == ()


def test_a_first_tracking_start_set_after_a_coin_arrived_isnt_marked_nor_its_removal_adr0050() -> None:
    """ADR 0050: an account's first start is a first entry, never marked, however late (onboarding
    records history after the fact). Its removal classifies no coin (the wallet blocks, §3)."""
    at = datetime(2025, 1, 1, tzinfo=UTC)
    first = start_row(at, None, datetime(2020, 1, 1, tzinfo=UTC), 1)
    cleared = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), None, 2)
    assert after_the_fact([first, cleared], chain(coin(), receipts=(receipt(),))) == ()
    # the same coins, with the start then changed past the coin: the change is marked
    moved = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC), 2)
    assert [m.log for m in after_the_fact([first, moved], chain(coin(), receipts=(receipt(),)))] == [2]


def test_a_tracking_start_set_again_after_a_removal_is_judged_against_the_start_removed_adr0050() -> None:
    """Set again, the start changes the record the removal left behind: the coins between the removed
    start and the new one are reclassified, so it is marked; set again to the same start, none are."""
    at = datetime(2025, 1, 1, tzinfo=UTC)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    first = start_row(at, None, old, 1)
    cleared = start_row(at, old, None, 2)
    c = chain(coin(), receipts=(receipt(),))
    again = start_row(at, None, datetime(2024, 7, 1, tzinfo=UTC), 3)
    assert after_the_fact([first, cleared, again], c) == (
        AfterTheFact(3, at.isoformat(), "tracking_start", str(WALLET), COIN, ARRIVED),
    )
    assert after_the_fact([first, cleared, start_row(at, None, old, 3)], c) == ()


def test_a_links_first_row_isnt_marked_however_late_adr0050() -> None:
    """ADR 0050: a link entered after its coin was spent, for the first time, is a first entry. Entered
    again after a removal it is a change, and marked; so is a removal, whatever came before."""
    at = SPENT + timedelta(days=1)
    c = chain(coin(), spend())
    assert after_the_fact([link_row(at, 1)], c) == ()
    removed = link_row(at + timedelta(days=1), 2, removed=True)
    again = link_row(at + timedelta(days=2), 3)
    assert [m.log for m in after_the_fact([link_row(at, 1), removed, again], c)] == [2, 3]
    # another event's link to the same coin is its own record: its first row isn't marked either
    other = replace(link_row(at, 4), subject=f"4:{COIN}:0")
    assert after_the_fact([link_row(at, 1), other], c) == ()
    # a removal with no row before it is still a change
    assert [m.log for m in after_the_fact([removed], c)] == [2]


def test_a_first_tracking_start_set_before_any_coin_arrived_isnt_marked_adr0041() -> None:
    row = start_row(ARRIVED - timedelta(seconds=1), None, datetime(2020, 1, 1, tzinfo=UTC))
    assert after_the_fact([row], chain(coin(), receipts=(receipt(),))) == ()


def test_the_first_coin_a_tracking_start_reclassifies_is_named_adr0041() -> None:
    later = coin(ARRIVED + timedelta(days=3), "ee" * 32)
    at = datetime(2025, 1, 1, tzinfo=UTC)
    row = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC))
    marks = after_the_fact(after_first(row), chain(later, coin(), receipts=(receipt("ee" * 32), receipt())))
    assert [(m.txid, m.coin_at) for m in marks] == [(COIN, ARRIVED)]


def test_a_coin_from_the_users_own_coins_isnt_reclassified_by_a_tracking_start_adr0041() -> None:
    """Change, or a self-transfer, traces from the coins it spends (§2): no start reclassifies it."""
    own = tx(
        COIN, ARRIVED, (Outpoint("dd" * 32, 0), TxOut(9_000, MINE, KEYHASH)), TxOut(2_000, MINE, KEYHASH)
    )
    at = datetime(2025, 1, 1, tzinfo=UTC)
    row = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC))
    assert after_the_fact(after_first(row), chain(own, receipts=(receipt(),))) == ()


def test_a_coin_arriving_after_the_change_isnt_marked_adr0041() -> None:
    at = ARRIVED - timedelta(seconds=1)
    row = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC))
    assert after_the_fact(after_first(row), chain(coin(), receipts=(receipt(),))) == ()
    # nor one arriving at the change's very moment: a record is after the fact only once the coin is in
    row = start_row(ARRIVED, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC))
    assert after_the_fact(after_first(row), chain(coin(), receipts=(receipt(),))) == ()


def test_another_wallets_tracking_start_doesnt_mark_this_ones_coins_adr0041() -> None:
    at = datetime(2025, 1, 1, tzinfo=UTC)
    row = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC))
    other = tr.Logged(row.id, row.at, row.kind, str(WALLET + 1), row.before, row.after, row.origin)
    assert after_the_fact(after_first(other), chain(coin(), receipts=(receipt(),))) == ()


def test_the_whole_wallet_fifo_setting_isnt_marked_here_adr0041() -> None:
    """Its late change is flagged late with the choices (§5), not as an after-the-fact record."""
    row = tr.Logged(
        1, datetime(2025, 1, 1, tzinfo=UTC).isoformat(), "wallet_fifo", str(WALLET), None, "{}", "user"
    )
    assert after_the_fact([row], chain(coin(), spend(), receipts=(receipt(),))) == ()


def test_no_chain_marks_nothing_adr0041() -> None:
    assert after_the_fact(relinked(link_row(SPENT + timedelta(days=1))), None) == ()


@pytest.mark.parametrize(
    "row",
    [
        tr.Logged(1, "not a time", "lot_link", f"3:{COIN}:0", None, "{}", "user"),
        tr.Logged(1, "2025-01-01T00:00:00", "lot_link", f"3:{COIN}:0", None, "{}", "user"),  # no zone
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "lot_link", f"x:{COIN}:0", None, "{}", "user"),
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "lot_link", "3:nothex:0", None, "{}", "user"),
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "lot_link", f"3:{COIN}:٣", None, "{}", "user"),
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "tracking_start", "seven", None, "null", "user"),
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "tracking_start", "7", "{bad json", "null", "user"),
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "tracking_start", "7", None, '{"start": 5}', "user"),
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "tracking_start", "7", None, '{"entered_at": "x"}', "user"),
        tr.Logged(1, "2025-01-01T00:00:00+00:00", "tracking_start", "7", None, '["start"]', "user"),
        tr.Logged(
            1, "2025-01-01T00:00:00+00:00", "tracking_start", "7", None, '{"start": "2024-01-01"}', "user"
        ),
    ],
)
def test_a_damaged_change_log_row_is_refused_t408(row: tr.Logged) -> None:
    with pytest.raises(tr.TracingError, match="restore the user DB from a backup"):
        after_the_fact([row], chain(coin(), spend(), receipts=(receipt(),)))


def moved_start() -> list[tr.Logged]:
    """Entered in 2025, moving the start from 2020 to July 2024, past June's coin."""
    return after_first(
        start_row(
            datetime(2025, 1, 1, tzinfo=UTC),
            datetime(2020, 1, 1, tzinfo=UTC),
            datetime(2024, 7, 1, tzinfo=UTC),
        )
    )


def test_a_coin_its_links_cover_whole_isnt_classified_by_a_tracking_start_adr0041() -> None:
    """A linked coin is its link's: it never enters the pool (§4), so no start classifies it."""
    assert after_the_fact(moved_start(), chain(coin(), receipts=(receipt(),)), {f"{COIN}:0"}) == ()
    # a link to another output leaves this one to the start
    assert len(after_the_fact(moved_start(), chain(coin(), receipts=(receipt(),)), {f"{COIN}:1"})) == 1


def test_a_burned_or_empty_output_isnt_classified_by_a_tracking_start_adr0041() -> None:
    """A provably unspendable output, or one of no value, is no coin (§3)."""
    burned = tx(
        COIN,
        ARRIVED,
        (Outpoint("dd" * 32, 0), TxOut(9_000, STRANGER, KEYHASH)),
        TxOut(2_000, "6a00", "nulldata"),
    )
    assert burned.outputs[0].unspendable
    assert after_the_fact(moved_start(), chain(burned, receipts=(receipt(),))) == ()
    empty = Receipt(WALLET, COIN, 0, 0, "cc" * 32, 120, MINE)
    assert after_the_fact(moved_start(), chain(coin(), receipts=(empty,))) == ()


def test_an_other_method_wallets_coin_isnt_classified_by_a_tracking_start_adr0041() -> None:
    """Its coins from outside block whatever its start (§3)."""
    base = chain(coin(), receipts=(receipt(),))
    other = replace(
        base,
        other_method=frozenset({WALLET}),
    )
    assert after_the_fact(moved_start(), other) == ()


def test_a_mined_coin_is_classified_by_a_tracking_start_adr0041() -> None:
    """A coinbase paying the wallet is a coin from outside, as `_receipts` takes it."""
    mined = Tx(COIN, "cc" * 32, 6, int(ARRIVED.timestamp()), (TxIn(None, 0),), (TxOut(2_000, MINE, KEYHASH),))
    assert mined.coinbase
    marks = after_the_fact(moved_start(), chain(mined, receipts=(receipt(),)))
    assert [(m.txid, m.coin_at) for m in marks] == [(COIN, ARRIVED)]


def test_a_link_is_marked_against_its_coins_first_spend_adr0041() -> None:
    """Two cached spends of one output stop the run (T-207); the mark names the earlier, whatever its txid."""
    late = spend()
    early = tx(
        "01" * 32,
        SPENT - timedelta(days=1),
        (Outpoint(COIN, 0), TxOut(2_000, MINE, KEYHASH)),
        TxOut(1_900, STRANGER, KEYHASH),
    )
    marks = after_the_fact(relinked(link_row(SPENT + timedelta(days=1))), chain(coin(), late, early))
    assert [(m.txid, m.coin_at) for m in marks] == [("01" * 32, SPENT - timedelta(days=1))]


@pytest.mark.parametrize("subject", ["0", "9" * 19, "9" * 5_000])
def test_a_tracking_start_rows_account_beyond_a_rowid_is_refused_t408(subject: str) -> None:
    """Never a raw `ValueError` from `int` (Python's 4,300-digit limit): the fixed remedy."""
    row = tr.Logged(1, "2025-01-01T00:00:00+00:00", "tracking_start", subject, None, "null", "user")
    with pytest.raises(tr.TracingError, match="restore the user DB from a backup"):
        after_the_fact([row], chain(coin(), receipts=(receipt(),)))


def test_a_tracking_start_row_nested_too_deep_is_refused_t408() -> None:
    row = tr.Logged(
        1, "2025-01-01T00:00:00+00:00", "tracking_start", "7", None, "[" * 200_000 + "]" * 200_000, "user"
    )
    with pytest.raises(tr.TracingError, match="restore the user DB from a backup"):
        after_the_fact([row], chain(coin(), receipts=(receipt(),)))


def test_a_coin_below_the_confirmation_threshold_isnt_classified_by_a_tracking_start_adr0041() -> None:
    """It blocks as `unconfirmed` (T-207), classified by no start until it reaches the threshold."""
    base = chain(coin(), receipts=(receipt(),))
    assert coin().confirmations == 6
    for threshold, marked in ((6, 1), (7, 0)):
        c = replace(base, confirmations=threshold)
        assert len(after_the_fact(moved_start(), c)) == marked


@pytest.mark.parametrize(
    ("kind", "subject"),
    [("lot_link", f"3:{COIN}:00"), ("lot_link", f"03:{COIN}:0"), ("tracking_start", "07")],
)
def test_a_change_log_number_with_a_leading_zero_is_refused_t408(kind: str, subject: str) -> None:
    """The app never writes one; `01` would silently match no output, so it is damage."""
    row = tr.Logged(1, "2025-01-01T00:00:00+00:00", kind, subject, None, "null", "user")
    with pytest.raises(tr.TracingError, match="restore the user DB from a backup"):
        after_the_fact([row], chain(coin(), spend(), receipts=(receipt(),)))


def test_the_audit_trail_doesnt_call_the_marks_it_lists_unrecorded_adr0041() -> None:
    """The trail lists the after-the-fact records (`after_the_fact`); its not-recorded list names only
    what it still can't show, which of its entries each record affects."""
    from coinacct.tax.reports import NOT_RECORDED  # noqa: PLC0415 - this test only

    mine = [n for n in NOT_RECORDED if "ADR 0041 §5" in n]
    assert len(mine) == 1
    assert "`after_the_fact`" in mine[0]
    assert "which of the trail's entries" in mine[0]


def test_a_spend_below_the_confirmation_threshold_doesnt_mark_a_link_adr0041() -> None:
    """It blocks as `unconfirmed` (T-207): not known spent until it reaches the threshold."""
    at = SPENT + timedelta(days=1)
    base = chain(coin(), spend())
    for threshold, marked in ((6, 1), (7, 0)):
        c = replace(base, confirmations=threshold)
        assert len(after_the_fact(relinked(link_row(at)), c)) == marked


def _skipped_receipts() -> list[tuple[str, Chain]]:
    whole = coin()
    partial = Tx(
        whole.txid, whole.blockhash, 6, whole.block_time, (TxIn(Outpoint("dd" * 32, 0), 0),), whole.outputs
    )
    unplaced = Tx(whole.txid, None, 0, None, whole.inputs, whole.outputs)
    twice = Chain(
        frozenset({WALLET}),
        {COIN: (whole, whole)},
        {MINE: WALLET},
        receipts=(receipt(),),
        zone=ZoneInfo("UTC"),
    )
    beyond = Receipt(WALLET, COIN, 5, 2_000, "cc" * 32, 120, MINE)
    return [
        ("not cached", chain(receipts=(receipt(),))),
        ("two copies", twice),
        ("not whole", chain(partial, receipts=(receipt(),))),
        ("no block time", chain(unplaced, receipts=(receipt(),))),
        ("no such output", chain(whole, receipts=(beyond,))),
        # the sync's row names another block, or other sats, than the cached copy: `cache_mismatch`
        ("another block", chain(whole, receipts=(Receipt(WALLET, COIN, 0, 2_000, "ee" * 32, 120, MINE),))),
        ("other sats", chain(whole, receipts=(Receipt(WALLET, COIN, 0, 1_999, "cc" * 32, 120, MINE),))),
    ]


@pytest.mark.parametrize(("case", "c"), _skipped_receipts(), ids=[k for k, _ in _skipped_receipts()])
def test_a_receipt_the_cache_cant_vouch_for_isnt_classified_by_a_tracking_start_adr0041(
    case: str, c: Chain
) -> None:
    """As `_vouched` takes a receipt: one cached copy, whole or a coinbase, in a block, with the output;
    else the run blocks on it already, and no mark is made (never a crash)."""
    assert after_the_fact(moved_start(), c) == (), case


@pytest.mark.parametrize(
    "at",
    [
        "2025-01-01T00:00:00+01:00",
        "2025-01-01T00:00:00.000+00:00",
        "2025-01-01 00:00:00+00:00",
        "2008-01-01T00:00:00+00:00",
    ],
)
def test_a_change_log_time_not_written_as_the_app_writes_one_is_refused_t408(at: str) -> None:
    """Another offset or form, or a time before the genesis block, is damage, as `_stored_moment` judges."""
    with pytest.raises(tr.TracingError, match="restore the user DB from a backup"):
        after_the_fact(
            [tr.Logged(1, at, "lot_link", f"3:{COIN}:0", None, "null", "user")], chain(coin(), spend())
        )
    state = json.dumps({"start": at, "entered_at": "2025-01-01T00:00:00+00:00"})
    row = tr.Logged(1, "2025-01-01T00:00:00+00:00", "tracking_start", str(WALLET), None, state, "user")
    with pytest.raises(tr.TracingError, match="restore the user DB from a backup"):
        after_the_fact([row], chain(coin(), receipts=(receipt(),)))


def test_a_later_start_is_judged_against_the_last_start_not_the_first_adr0050() -> None:
    """2020, then July 2024 (past June's coin: marked), then September 2024: June's coin isn't between
    July and September, so the third row reclassifies nothing. Judged against 2020 it would be marked."""
    at = datetime(2025, 1, 1, tzinfo=UTC)
    first = start_row(at, None, datetime(2020, 1, 1, tzinfo=UTC), 1)
    july = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC), 2)
    september = start_row(at, datetime(2024, 7, 1, tzinfo=UTC), datetime(2024, 9, 1, tzinfo=UTC), 3)
    c = chain(coin(), receipts=(receipt(),))
    assert [m.log for m in after_the_fact([first, july, september], c)] == [2]
    # removed after the change and set again to 2020: judged against July (the start removed), it
    # reclassifies June's coin back; judged against the first start, 2020, it wouldn't
    cleared = start_row(at, datetime(2024, 7, 1, tzinfo=UTC), None, 3)
    again = start_row(at, None, datetime(2020, 1, 1, tzinfo=UTC), 4)
    assert [m.log for m in after_the_fact([first, july, cleared, again], c)] == [2, 4]


def test_a_first_logged_start_that_names_an_old_one_is_judged_as_a_change_adr0050() -> None:
    """A row that changed a start names it (`before`): with no row before it in the log (removed outside
    the app, T-408's trust limit), it is still judged against the start it names, never taken as a first."""
    at = datetime(2025, 1, 1, tzinfo=UTC)
    row = start_row(at, datetime(2020, 1, 1, tzinfo=UTC), datetime(2024, 7, 1, tzinfo=UTC), 5)
    assert [m.log for m in after_the_fact([row], chain(coin(), receipts=(receipt(),)))] == [5]


def test_a_start_set_after_a_first_logged_removal_is_judged_against_the_start_removed_adr0050() -> None:
    """A removal names the start it removed (`before`): with no row before it in the log (T-408's trust
    limit), a start set after it is still a change, judged against the start removed, never a first."""
    at = datetime(2025, 1, 1, tzinfo=UTC)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    cleared = start_row(at, old, None, 1)
    c = chain(coin(), receipts=(receipt(),))
    assert [
        m.log for m in after_the_fact([cleared, start_row(at, None, datetime(2024, 7, 1, tzinfo=UTC), 2)], c)
    ] == [2]
    assert after_the_fact([cleared, start_row(at, None, old, 2)], c) == ()
