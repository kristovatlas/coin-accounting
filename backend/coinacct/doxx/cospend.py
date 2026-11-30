"""Co-spend suggestions: the common-input heuristic, as suggestions only (ADR 0010; PLAN §3's
"addresses co-spent with a tagged address are suggested as the same entity", M4's "clustering
suggestions in the graph"; THREAT_MODEL T-504).

When an input whose address the user DB holds (the user's own, or one tagged as someone else's: an
exchange, an employer) is spent in a transaction alongside an input whose address the user DB knows
nothing about, that address may belong to the same owner: wallets usually spend only their own coins
together. It may also be someone else's (a PayJoin counterparty, a CoinJoin peer, a shared spend), so
this is only ever a suggestion, which the user accepts or ignores. It is never applied here.

Each suggestion names every owner it could belong to: one per entity among the transaction's recorded
inputs, with, for the user, the user's accounts among them (the user's address goes into exactly one
of them). Inputs of several owners in one transaction already show a shared spend, so the user sees
each candidate and chooses, or ignores them all.

Nothing is suggested (`withheld` says why) for a transaction that is, or looks like, a mix, whose
inputs belong to many people, or one not yet confirmed, which may be replaced or never confirm
(T-506's rule that unconfirmed data doesn't reach records):
- the user flagged it as mixing (`mixing` True);
- it is unconfirmed;
- a reorg removed it once and it waits for review (`queued`, T-207, T-506), even if it was mined
  again since: what was built on it is checked first;
- nobody has set the flag (`mixing` None) and it looks like a CoinJoin: at least
  `COINJOIN_EQUAL_OUTPUTS` outputs of one value. A user's explicit "not mixing" (`mixing` False)
  overrides that guess.

Withholding only ever removes a suggestion, so this detection applies nothing either: the mixing flag
itself is the user's alone. A transaction with no recorded input suggests nothing and withholds
nothing (`withheld` None): there is no owner to suggest.

Only inputs whose address is not in the user DB at all are suggested. An input whose spent coin is
unknown (a coinbase, or a prevout the cache doesn't hold) has no address to suggest, and neither has
one spending an empty script, which the user DB can't hold.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

COINJOIN_EQUAL_OUTPUTS: Final = 3  # this many outputs of one value: a likely CoinJoin (T-504)

type Withheld = Literal["mixing_flag", "unconfirmed", "queued_for_review", "looks_like_coinjoin"]


@dataclass(frozen=True, slots=True)
class CoSpendInput:
    script_hex: str | None  # None when the spent coin is unknown
    address: str | None
    entity_id: int | None  # the address's owner, if the user DB holds it; None if it doesn't
    tax_account_id: int | None  # set only for the user's own addresses (each has one)


@dataclass(frozen=True, slots=True)
class Candidate:
    entity_id: int
    tax_account_ids: tuple[int, ...]  # the user's accounts it was co-spent with; () for anyone else


@dataclass(frozen=True, slots=True)
class Suggestion:
    script_hex: str
    address: str | None


@dataclass(frozen=True, slots=True)
class CoSpend:
    """Every suggestion of a transaction may belong to any of its `candidates`, the owners of its
    recorded inputs: one set per transaction, not repeated per suggestion, so the reply stays linear in
    the transaction's size. They're given even when nothing is suggested, so that more than one (a
    likely shared spend) can be shown either way."""

    candidates: tuple[Candidate, ...]  # the recorded inputs' owners, by entity id
    suggestions: tuple[Suggestion, ...]
    withheld: Withheld | None  # why none are suggested, for a transaction with a recorded input


def looks_like_coinjoin(output_sats: Sequence[int]) -> bool:
    """At least `COINJOIN_EQUAL_OUTPUTS` outputs of one non-zero value."""
    counts = Counter(s for s in output_sats if s > 0)
    return any(c >= COINJOIN_EQUAL_OUTPUTS for c in counts.values())


def looks_like_mix(output_sats: Sequence[int], owned_inputs: Sequence[bool]) -> bool:
    """A CoinJoin's look, to suggest the mixing flag (never to set it, ADR 0010): it looks like one
    (`looks_like_coinjoin`) and spends at least two coins, one of them not the user's (`owned_inputs`,
    each input's). A transaction spending only the user's coins, such as a split into equal coins or a
    batched payment, is no multi-party mix."""
    return len(owned_inputs) >= 2 and not all(owned_inputs) and looks_like_coinjoin(output_sats)


def candidates(inputs: Sequence[CoSpendInput]) -> tuple[Candidate, ...]:
    """The owners among the recorded inputs, by entity id, each with its accounts among them."""
    accounts: dict[int, set[int]] = {}
    for i in inputs:
        if i.entity_id is not None:
            found = accounts.setdefault(i.entity_id, set())
            if i.tax_account_id is not None:
                found.add(i.tax_account_id)
    return tuple(Candidate(e, tuple(sorted(a))) for e, a in sorted(accounts.items()))


def suggest_cospend(
    inputs: Sequence[CoSpendInput],
    output_sats: Sequence[int],
    mixing: bool | None,
    *,
    confirmed: bool,
    queued: bool = False,
) -> CoSpend:
    """The suggestions for one transaction (see the module docstring)."""
    owners = candidates(inputs)
    if not owners:
        return CoSpend((), (), None)  # nothing recorded is spent here: no owner to suggest
    if mixing is True:
        return CoSpend(owners, (), "mixing_flag")
    if not confirmed:
        return CoSpend(owners, (), "unconfirmed")
    if queued:
        return CoSpend(owners, (), "queued_for_review")
    if mixing is None and looks_like_coinjoin(output_sats):
        return CoSpend(owners, (), "looks_like_coinjoin")
    seen: dict[str, Suggestion] = {}
    for i in inputs:
        if i.script_hex and i.entity_id is None and i.script_hex not in seen:  # "": nothing to store
            seen[i.script_hex] = Suggestion(i.script_hex, i.address)
    return CoSpend(owners, tuple(seen.values()), None)
