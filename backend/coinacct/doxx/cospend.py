"""Co-spend suggestions: the common-input heuristic, as suggestions only (ADR 0010; PLAN §5, M4's
"clustering suggestions in the graph"; THREAT_MODEL T-504).

When one of the user's coins is spent in a transaction alongside an input the user DB knows nothing
about, that input's address may be the user's too: wallets usually spend only their own coins
together. It may also be someone else's (a PayJoin counterparty, a CoinJoin peer, a shared spend),
so this is only ever a suggestion, which the user accepts or ignores. It is never applied here.

A suggestion is withheld for a transaction that is, or looks like, a mix, whose inputs belong to
many people:
- the user flagged it as mixing (`mixing` True); or
- nobody has set the flag (`mixing` None) and it looks like a CoinJoin: at least
  `COINJOIN_EQUAL_OUTPUTS` outputs of one value. A user's explicit "not mixing" (`mixing` False)
  overrides that guess.

Withholding only ever removes a suggestion, so this detection applies nothing either: the mixing flag
itself is the user's alone.

Only inputs whose address is not in the user DB at all are suggested. An address already tagged as
someone else's is the user's decision, and one already the user's needs nothing. An input whose
spent coin is unknown (a coinbase, or a prevout the cache doesn't hold) has no address to suggest.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

COINJOIN_EQUAL_OUTPUTS: Final = 3  # this many outputs of one value: a likely CoinJoin (T-504)

type Withheld = Literal["mixing_flag", "looks_like_coinjoin"]


@dataclass(frozen=True, slots=True)
class CoSpendInput:
    script_hex: str | None  # None when the spent coin is unknown
    address: str | None
    tax_account_id: int | None  # set only for the user's own addresses (each has one)
    known: bool  # the address is in the user DB, as anyone's


@dataclass(frozen=True, slots=True)
class Suggestion:
    script_hex: str
    address: str | None
    tax_account_ids: tuple[int, ...]  # the accounts of the user's inputs it was co-spent with


@dataclass(frozen=True, slots=True)
class CoSpend:
    suggestions: tuple[Suggestion, ...]
    withheld: Withheld | None  # why none are suggested, when the transaction is or looks like a mix


def looks_like_coinjoin(output_sats: Sequence[int]) -> bool:
    """At least `COINJOIN_EQUAL_OUTPUTS` outputs of one non-zero value."""
    counts = Counter(s for s in output_sats if s > 0)
    return any(c >= COINJOIN_EQUAL_OUTPUTS for c in counts.values())


def suggest_cospend(
    inputs: Sequence[CoSpendInput], output_sats: Sequence[int], mixing: bool | None
) -> CoSpend:
    """The suggestions for one transaction (see the module docstring)."""
    accounts = tuple(sorted({i.tax_account_id for i in inputs if i.tax_account_id is not None}))
    if not accounts:
        return CoSpend((), None)  # the user spends nothing here: nothing is co-spent with them
    if mixing is True:
        return CoSpend((), "mixing_flag")
    if mixing is None and looks_like_coinjoin(output_sats):
        return CoSpend((), "looks_like_coinjoin")
    seen: dict[str, Suggestion] = {}
    for i in inputs:
        if i.script_hex is not None and not i.known and i.script_hex not in seen:
            seen[i.script_hex] = Suggestion(i.script_hex, i.address, accounts)
    return CoSpend(tuple(seen.values()), None)
