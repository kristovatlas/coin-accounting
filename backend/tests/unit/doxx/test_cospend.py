"""Co-spend suggestions (`doxx.cospend`, ADR 0010, PLAN §3, T-504): the common-input heuristic, as
suggestions only, for the user's addresses and anyone's tagged ones; withheld for a transaction that
is or looks like a mix, or is unconfirmed. Synthetic data only."""

from __future__ import annotations

from collections import Counter

import pytest
from hypothesis import given
from hypothesis import strategies as st

from coinacct.doxx.cospend import (
    COINJOIN_EQUAL_OUTPUTS,
    COSPEND_LIMIT,
    Candidate,
    CoSpend,
    CoSpendInput,
    Rejected,
    Suggestion,
    looks_like_coinjoin,
    looks_like_mix,
    suggest_cospend,
)

ME, EXCHANGE = 1, 4
MINE = CoSpendInput("0014" + "aa" * 20, "bcrt1qmine", ME, 7)
MINE_TOO = CoSpendInput("0014" + "ab" * 20, None, ME, 9)
EXCHANGES = CoSpendInput("0014" + "dd" * 20, None, EXCHANGE, None)  # tagged as an exchange's
STRANGER = CoSpendInput("0014" + "cc" * 20, "bcrt1qstranger", None, None)
STRANGER_2 = CoSpendInput("0014" + "cd" * 20, None, None, None)
UNKNOWN_COIN = CoSpendInput(None, None, None, None)  # a coinbase, or a prevout not held
PLAIN = [50_000, 19_000]  # payment and change: not a mix


def test_an_unknown_input_spent_with_the_users_coin_is_suggested_as_the_users_t504() -> None:
    assert suggest_cospend([MINE, STRANGER], PLAIN, None, confirmed=True) == CoSpend(
        (Candidate(ME, (7,)),), (Suggestion(STRANGER.script_hex or "", "bcrt1qstranger"),), None
    )


def test_an_unknown_input_spent_with_a_tagged_address_is_suggested_as_its_owners_t504() -> None:
    # PLAN §3: "addresses co-spent with a tagged address are suggested as the same entity"
    found = suggest_cospend([EXCHANGES, STRANGER], PLAIN, None, confirmed=True)
    assert found == CoSpend(
        (Candidate(EXCHANGE, ()),), (Suggestion(STRANGER.script_hex or "", "bcrt1qstranger"),), None
    )


def test_inputs_of_several_owners_make_each_a_candidate() -> None:
    found = suggest_cospend([EXCHANGES, MINE_TOO, STRANGER, MINE], PLAIN, None, confirmed=True)
    assert [s.script_hex for s in found.suggestions] == [STRANGER.script_hex]
    assert found.candidates == (Candidate(ME, (7, 9)), Candidate(EXCHANGE, ()))


def test_nothing_is_suggested_or_withheld_when_nothing_recorded_is_spent() -> None:
    assert suggest_cospend([STRANGER, STRANGER_2], PLAIN, True, confirmed=False) == CoSpend((), (), None)
    assert suggest_cospend([], PLAIN, None, confirmed=True) == CoSpend((), (), None)


def test_an_address_already_recorded_isnt_suggested() -> None:
    # the owners still come back, so the UI can show a shared spend with nothing to suggest
    assert suggest_cospend([MINE, EXCHANGES, MINE_TOO], PLAIN, None, confirmed=True) == CoSpend(
        (Candidate(ME, (7, 9)), Candidate(EXCHANGE, ())), (), None
    )


def test_an_input_whose_coin_is_unknown_has_nothing_to_suggest() -> None:
    assert suggest_cospend([MINE, UNKNOWN_COIN], PLAIN, None, confirmed=True) == CoSpend(
        (Candidate(ME, (7,)),), (), None
    )


def test_an_input_spending_an_empty_script_isnt_suggested() -> None:
    # the parser allows an empty scriptPubKey; the user DB holds no such address
    assert suggest_cospend(
        [MINE, CoSpendInput("", None, None, None)], PLAIN, None, confirmed=True
    ) == CoSpend((Candidate(ME, (7,)),), (), None)


def test_each_address_is_suggested_once() -> None:
    found = suggest_cospend([MINE_TOO, STRANGER, MINE, STRANGER, STRANGER_2], PLAIN, None, confirmed=True)
    assert found.withheld is None
    assert [s.script_hex for s in found.suggestions] == [STRANGER.script_hex, STRANGER_2.script_hex]
    assert found.candidates == (Candidate(ME, (7, 9)),)


def test_a_transaction_the_user_flagged_as_mixing_suggests_nothing_t504() -> None:
    assert suggest_cospend([MINE, STRANGER], PLAIN, True, confirmed=True) == CoSpend(
        (Candidate(ME, (7,)),), (), "mixing_flag"
    )


def test_an_unconfirmed_transaction_suggests_nothing_t506() -> None:
    # it may be replaced or never confirm: nothing from it reaches the records
    withheld = CoSpend((Candidate(ME, (7,)),), (), "unconfirmed")
    assert suggest_cospend([MINE, STRANGER], PLAIN, None, confirmed=False) == withheld
    assert suggest_cospend([MINE, STRANGER], PLAIN, False, confirmed=False) == withheld


def test_a_transaction_a_reorg_removed_and_that_waits_for_review_suggests_nothing_t506() -> None:
    # even mined again since: what was built on it is checked first
    assert suggest_cospend([MINE, STRANGER], PLAIN, False, confirmed=True, queued=True) == CoSpend(
        (Candidate(ME, (7,)),), (), "queued_for_review"
    )


def test_an_unflagged_transaction_that_looks_like_a_coinjoin_suggests_nothing_t504() -> None:
    outputs = [100_000] * COINJOIN_EQUAL_OUTPUTS + [3_210]
    assert suggest_cospend([MINE, STRANGER], outputs, None, confirmed=True) == CoSpend(
        (Candidate(ME, (7,)),), (), "looks_like_coinjoin"
    )


def test_the_users_explicit_not_mixing_overrides_the_coinjoin_guess() -> None:
    outputs = [100_000] * COINJOIN_EQUAL_OUTPUTS
    found = suggest_cospend([MINE, STRANGER], outputs, False, confirmed=True)
    assert found.withheld is None and [s.script_hex for s in found.suggestions] == [STRANGER.script_hex]


def test_the_coinjoin_guess_needs_enough_outputs_of_one_non_zero_value() -> None:
    assert looks_like_coinjoin([5] * COINJOIN_EQUAL_OUTPUTS)
    assert not looks_like_coinjoin([5] * (COINJOIN_EQUAL_OUTPUTS - 1) + [6])
    assert not looks_like_coinjoin([0] * (COINJOIN_EQUAL_OUTPUTS + 2))  # OP_RETURNs carry no value
    assert not looks_like_coinjoin([])


def _input(script: str | None, entity: int | None, account: int | None) -> CoSpendInput:
    # the schema: the user's address has one account; anyone else's none; an unrecorded one no owner
    if entity is None:
        return CoSpendInput(script, None, None, None)
    return CoSpendInput(script, None, entity, account if entity == ME else None)


inputs = st.builds(
    _input,
    st.one_of(st.none(), st.sampled_from(["", "00", "01", "02", "03"])),
    st.one_of(st.none(), st.sampled_from([ME, EXCHANGE, 5])),
    st.integers(1, 3),
)


@given(
    st.lists(inputs, max_size=8),
    st.lists(st.integers(0, 4), max_size=8),
    st.sampled_from([None, True, False]),
    st.booleans(),
    st.booleans(),
)
def test_suggestions_follow_the_rules_for_any_transaction_t504(
    ins: list[CoSpendInput], outs: list[int], mixing: bool | None, confirmed: bool, queued: bool
) -> None:
    found = suggest_cospend(ins, outs, mixing, confirmed=confirmed, queued=queued)
    unrecorded = {i.script_hex for i in ins if i.entity_id is None and i.script_hex}
    owners = {i.entity_id for i in ins if i.entity_id is not None}
    assert {s.script_hex for s in found.suggestions} <= unrecorded
    assert len({s.script_hex for s in found.suggestions}) == len(found.suggestions)
    assert {c.entity_id for c in found.candidates} == owners
    for c in found.candidates:  # the user's accounts among the recorded inputs; none for anyone else
        accounts = {i.tax_account_id for i in ins if i.entity_id == ME and i.tax_account_id is not None}
        assert c.tax_account_ids == (tuple(sorted(accounts)) if c.entity_id == ME else ())
    if found.withheld is not None or not owners:
        assert found.suggestions == ()
    expected = (
        None
        if not owners
        else "mixing_flag"
        if mixing is True
        else "unconfirmed"
        if not confirmed
        else "queued_for_review"
        if queued
        else "looks_like_coinjoin"
        if mixing is None and max(Counter(o for o in outs if o).values(), default=0) >= COINJOIN_EQUAL_OUTPUTS
        else None
    )
    assert found.withheld == expected
    if expected is None and owners:
        assert {s.script_hex for s in found.suggestions} == unrecorded


@pytest.mark.parametrize(
    ("outputs", "owned", "looks"),
    [
        pytest.param([5, 5, 5], [True, False], True, id="the-users-coin-and-anothers"),
        pytest.param([5, 5, 5], [False, False], True, id="others-coins-only"),
        pytest.param([5, 5, 5], [True, True], False, id="only-the-users-coins"),
        pytest.param([5, 5, 5], [False], False, id="one-input"),
        pytest.param([5, 5, 6], [True, False], False, id="two-of-one-value"),
        pytest.param([0, 0, 0], [True, False], False, id="zero-values"),
    ],
)
def test_a_mix_spends_others_coins_and_pays_equal_outputs_t504(
    outputs: list[int], owned: list[bool], looks: bool
) -> None:
    assert looks_like_mix(outputs, owned) is looks


# --- Remembered rejections (ADR 0047) ---------------------------------------------------------------

S1 = STRANGER.script_hex or ""
S2 = STRANGER_2.script_hex or ""


def test_a_rejected_owner_is_named_with_its_rejection_and_the_others_stay_choices_adr0047() -> None:
    found = suggest_cospend(
        [EXCHANGES, MINE, STRANGER, STRANGER_2], PLAIN, None, confirmed=True, rejected={S1: {EXCHANGE: 11}}
    )
    first, second = found.suggestions
    assert (first.script_hex, first.rejected, first.all_rejected) == (S1, (Rejected(EXCHANGE, 11),), False)
    assert (second.script_hex, second.rejected, second.all_rejected) == (S2, (), False)
    assert found.candidates == (Candidate(ME, (7,)), Candidate(EXCHANGE, ()))  # every one, as before


def test_a_suggestion_whose_every_candidate_is_rejected_is_still_returned_marked_adr0047() -> None:
    found = suggest_cospend(
        [EXCHANGES, MINE, STRANGER], PLAIN, None, confirmed=True, rejected={S1: {ME: 2, EXCHANGE: 3}}
    )
    (only,) = found.suggestions
    assert only.rejected == (Rejected(ME, 2), Rejected(EXCHANGE, 3))
    assert only.all_rejected is True


def test_a_rejection_of_an_owner_not_among_the_candidates_isnt_shown() -> None:
    found = suggest_cospend([MINE, STRANGER], PLAIN, None, confirmed=True, rejected={S1: {EXCHANGE: 3}})
    assert found.suggestions == (Suggestion(S1, "bcrt1qstranger"),)


def test_a_withheld_transaction_withholds_whatever_was_rejected() -> None:
    found = suggest_cospend([MINE, STRANGER], PLAIN, True, confirmed=True, rejected={S1: {ME: 2}})
    assert (found.suggestions, found.withheld) == ((), "mixing_flag")


def test_past_the_limit_nothing_is_listed_only_the_reason_t205() -> None:
    many = {f"{i:04x}": {ME: i} for i in range(COSPEND_LIMIT + 1)}  # more rejections than the limit
    assert suggest_cospend([MINE, STRANGER], PLAIN, None, confirmed=True, rejected=many) == CoSpend(
        (), (), "too_many"
    )
    # the suggestions, candidates and rejections shown count together
    inputs = [MINE] + [CoSpendInput(f"0014{i:040x}", None, None, None) for i in range(COSPEND_LIMIT // 2)]
    rejected = {i.script_hex or "": {ME: n} for n, i in enumerate(inputs[1:], 1)}
    assert suggest_cospend(inputs, PLAIN, None, confirmed=True, rejected=rejected).withheld == "too_many"
    assert suggest_cospend(inputs, PLAIN, None, confirmed=True).withheld is None
    at_limit = inputs[: COSPEND_LIMIT // 2]  # 1 candidate, 999 suggestions, 999 rejections: 1,999
    found = suggest_cospend(at_limit, PLAIN, None, confirmed=True, rejected=rejected)
    assert found.withheld is None and len(found.suggestions) == COSPEND_LIMIT // 2 - 1


def test_exactly_at_the_limit_everything_is_listed_t205() -> None:
    """Audit (M4 close): the limit itself is allowed, on both counts; mutations C4 and C5 (`>=` for `>`)
    survived without this."""
    stored = {f"{i:04x}": {ME: i} for i in range(COSPEND_LIMIT)}  # exactly the limit's rejections stored
    assert suggest_cospend([MINE, STRANGER], PLAIN, None, confirmed=True, rejected=stored).withheld is None
    # 1 candidate, 1,000 suggestions and 999 rejections shown: exactly 2,000
    inputs = [MINE] + [CoSpendInput(f"0014{i:040x}", None, None, None) for i in range(COSPEND_LIMIT // 2)]
    rejected = {i.script_hex or "": {ME: n} for n, i in enumerate(inputs[1 : COSPEND_LIMIT // 2], 1)}
    found = suggest_cospend(inputs, PLAIN, None, confirmed=True, rejected=rejected)
    assert found.withheld is None and len(found.suggestions) == COSPEND_LIMIT // 2
    assert sum(len(s.rejected) for s in found.suggestions) == COSPEND_LIMIT // 2 - 1
