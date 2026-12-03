"""The holdings report's coins (ADR 0041, PLAN §8): a coin holding a single sat of a lot is shown with
its share of the lot. Hand-worked figures, synthetic outpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from coinacct.tax.engine import Acquisition, Coin, Event, Wallet, run
from coinacct.tax.reports import HeldCoin, Holdings, holdings

D = Decimal
WALLETS = {"w": Wallet(datetime(2024, 1, 1, tzinfo=UTC))}


def test_a_coin_holding_one_sat_of_a_lot_is_shown_with_its_share() -> None:
    """L (3 sats, $0.03) arrives on c:0 (1 sat) and c:1 (2 sats): c:0 holds one sat, a cent of basis."""
    events: list[Event] = [
        Acquisition(
            "L", "w", date(2024, 3, 1), "buy", 3, D("0.03"), coins=(Coin("c:0", 1, 1), Coin("c:1", 2, 2))
        ),
    ]
    result = run(events, wallets=WALLETS)
    found = holdings(events, result, result, date(2025, 3, 2), blocking=())
    assert isinstance(found, Holdings)
    assert found.coins == (
        HeldCoin("c:0", "L", 1, D("0.01"), None, date(2024, 3, 1), True, None),
        HeldCoin("c:1", "L", 2, D("0.02"), None, date(2024, 3, 1), True, None),
    )
