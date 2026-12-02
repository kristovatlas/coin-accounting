"""Co-spend suggestions at their edges (`doxx.cospend`, T-504, T-205, ADR 0047): the smallest
non-zero output value, and the reply limit, which counts up to `COSPEND_LIMIT` inclusive. Synthetic
data only."""

from __future__ import annotations

from coinacct.doxx.cospend import (
    COINJOIN_EQUAL_OUTPUTS,
    COSPEND_LIMIT,
    Candidate,
    CoSpend,
    CoSpendInput,
    Rejected,
    Suggestion,
    looks_like_coinjoin,
    suggest_cospend,
)

ME = 1
MINE = CoSpendInput("0014" + "aa" * 20, "bcrt1qmine", ME, 7)
STRANGER = CoSpendInput("0014" + "cc" * 20, "bcrt1qstranger", None, None)
PLAIN = [50_000, 19_000]  # payment and change: not a mix


def _strangers(n: int) -> list[CoSpendInput]:
    return [CoSpendInput(f"0014{i:040x}", None, None, None) for i in range(n)]


def test_equal_outputs_of_one_satoshi_look_like_a_coinjoin() -> None:
    # "non-zero" means any value above zero: one satoshi counts, only OP_RETURN's zero doesn't
    assert looks_like_coinjoin([1] * COINJOIN_EQUAL_OUTPUTS)


def test_exactly_the_limit_of_rejections_on_record_still_suggests_t205() -> None:
    # the limit is a bound, not a threshold one short of it: COSPEND_LIMIT rejections are allowed
    s = STRANGER.script_hex or ""
    rejected: dict[str, dict[int, int]] = {f"{i:04x}": {ME: i} for i in range(COSPEND_LIMIT - 1)}
    rejected[s] = {ME: 99_999}
    assert sum(len(r) for r in rejected.values()) == COSPEND_LIMIT
    assert suggest_cospend([MINE, STRANGER], PLAIN, None, confirmed=True, rejected=rejected) == CoSpend(
        (Candidate(ME, (7,)),),
        (Suggestion(s, "bcrt1qstranger", (Rejected(ME, 99_999),), all_rejected=True),),
        None,
    )


def test_a_reply_of_exactly_the_limit_is_listed_t205() -> None:
    strangers = _strangers(COSPEND_LIMIT // 2)
    rejected = {i.script_hex or "": {ME: n} for n, i in enumerate(strangers[1:], 1)}
    # 1 candidate + 1,000 suggestions + 999 rejections shown: 2,000, the limit itself
    found = suggest_cospend([MINE, *strangers], PLAIN, None, confirmed=True, rejected=rejected)
    assert found.withheld is None
    assert len(found.suggestions) == COSPEND_LIMIT // 2
    assert found.candidates == (Candidate(ME, (7,)),)


def test_a_reply_past_the_limit_lists_nothing_at_all_t205() -> None:
    strangers = _strangers(COSPEND_LIMIT // 2)
    rejected = {i.script_hex or "": {ME: n} for n, i in enumerate(strangers)}
    # 1 + 1,000 + 1,000 shown: one past the limit, so no candidates either, only the reason
    found = suggest_cospend([MINE, *strangers], PLAIN, None, confirmed=True, rejected=rejected)
    assert found == CoSpend((), (), "too_many")
