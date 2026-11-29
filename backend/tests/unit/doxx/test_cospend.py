"""Co-spend suggestions (`doxx.cospend`, ADR 0010, T-504): the common-input heuristic, as suggestions
only, withheld for a transaction that is or looks like a mix. Synthetic data only."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from coinacct.doxx.cospend import (
    COINJOIN_EQUAL_OUTPUTS,
    CoSpend,
    CoSpendInput,
    Suggestion,
    looks_like_coinjoin,
    suggest_cospend,
)

MINE = CoSpendInput("0014" + "aa" * 20, "bcrt1qmine", 7, known=True)
MINE_TOO = CoSpendInput("0014" + "ab" * 20, None, 9, known=True)
STRANGER = CoSpendInput("0014" + "cc" * 20, "bcrt1qstranger", None, known=False)
STRANGER_2 = CoSpendInput("0014" + "cd" * 20, None, None, known=False)
TAGGED_THEIRS = CoSpendInput("0014" + "dd" * 20, None, None, known=True)  # someone else's, recorded
UNKNOWN_COIN = CoSpendInput(None, None, None, known=False)  # a coinbase, or a prevout not held
PLAIN = [50_000, 19_000]  # payment and change: not a mix


def test_an_unknown_input_spent_with_the_users_coin_is_suggested_t504() -> None:
    assert suggest_cospend([MINE, STRANGER], PLAIN, None) == CoSpend(
        (Suggestion(STRANGER.script_hex or "", "bcrt1qstranger", (7,)),), None
    )


def test_nothing_is_suggested_when_the_user_spends_nothing_here() -> None:
    assert suggest_cospend([STRANGER, STRANGER_2], PLAIN, None) == CoSpend((), None)
    assert suggest_cospend([], PLAIN, None) == CoSpend((), None)


def test_an_address_already_recorded_as_anyones_isnt_suggested() -> None:
    # someone else's: the user decided it; the user's own: nothing to suggest
    assert suggest_cospend([MINE, TAGGED_THEIRS, MINE_TOO], PLAIN, None) == CoSpend((), None)


def test_an_input_whose_coin_is_unknown_has_nothing_to_suggest() -> None:
    assert suggest_cospend([MINE, UNKNOWN_COIN], PLAIN, None) == CoSpend((), None)


def test_each_address_is_suggested_once_with_every_account_it_was_co_spent_with() -> None:
    found = suggest_cospend([MINE_TOO, STRANGER, MINE, STRANGER, STRANGER_2], PLAIN, None)
    assert found.withheld is None
    assert [s.script_hex for s in found.suggestions] == [STRANGER.script_hex, STRANGER_2.script_hex]
    assert all(s.tax_account_ids == (7, 9) for s in found.suggestions)


def test_a_transaction_the_user_flagged_as_mixing_suggests_nothing_t504() -> None:
    assert suggest_cospend([MINE, STRANGER], PLAIN, True) == CoSpend((), "mixing_flag")


def test_an_unflagged_transaction_that_looks_like_a_coinjoin_suggests_nothing_t504() -> None:
    outputs = [100_000] * COINJOIN_EQUAL_OUTPUTS + [3_210]
    assert suggest_cospend([MINE, STRANGER], outputs, None) == CoSpend((), "looks_like_coinjoin")


def test_the_users_explicit_not_mixing_overrides_the_coinjoin_guess() -> None:
    outputs = [100_000] * COINJOIN_EQUAL_OUTPUTS
    found = suggest_cospend([MINE, STRANGER], outputs, False)
    assert found.withheld is None and [s.script_hex for s in found.suggestions] == [STRANGER.script_hex]


def test_the_coinjoin_guess_needs_enough_outputs_of_one_non_zero_value() -> None:
    assert looks_like_coinjoin([5] * COINJOIN_EQUAL_OUTPUTS)
    assert not looks_like_coinjoin([5] * (COINJOIN_EQUAL_OUTPUTS - 1) + [6])
    assert not looks_like_coinjoin([0] * (COINJOIN_EQUAL_OUTPUTS + 2))  # OP_RETURNs carry no value
    assert not looks_like_coinjoin([])


inputs = st.builds(
    CoSpendInput,
    st.one_of(st.none(), st.sampled_from(["00", "01", "02", "03"])),
    st.none(),
    st.one_of(st.none(), st.integers(1, 3)),
    st.booleans(),
).filter(lambda i: i.tax_account_id is None or i.known)  # the user's address is always recorded


@given(
    st.lists(inputs, max_size=8),
    st.lists(st.integers(0, 4), max_size=8),
    st.sampled_from([None, True, False]),
)
def test_only_unrecorded_addresses_are_suggested_and_never_through_a_flagged_mix_t504(
    ins: list[CoSpendInput], outs: list[int], mixing: bool | None
) -> None:
    found = suggest_cospend(ins, outs, mixing)
    unrecorded = {i.script_hex for i in ins if not i.known and i.script_hex is not None}
    assert {s.script_hex for s in found.suggestions} <= unrecorded
    assert len({s.script_hex for s in found.suggestions}) == len(found.suggestions)
    if mixing is True or not any(i.tax_account_id is not None for i in ins):
        assert found.suggestions == ()
    if found.withheld is not None:
        assert found.suggestions == ()
