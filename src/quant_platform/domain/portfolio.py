# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Trade-date cash and position accounting for equities and ETFs."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from quant_platform.domain.instruments import Listing, ListingId
from quant_platform.domain.market_data import utc_timestamp
from quant_platform.domain.money import Currency, Money, exact_context


@dataclass(frozen=True, slots=True)
class CashMovement:
    entry_id: UUID
    amount: Money


@dataclass(frozen=True, slots=True)
class Fill:
    entry_id: UUID
    listing: Listing
    quantity: Decimal  # Positive for buys, negative for sells.
    price: Money  # Price per share, in the listing's currency.
    fee: Money | None = None

    def __post_init__(self) -> None:
        if type(self.quantity) is not Decimal or not self.quantity.is_finite():
            raise ValueError("Fill quantity must be a finite Decimal")
        if not self.quantity:
            raise ValueError("Fill quantity must be nonzero")
        if self.price.currency != self.listing.currency or self.price.amount <= 0:
            raise ValueError("Fill price must be positive and match the listing currency")
        if self.fee is not None and self.fee.amount < 0:
            raise ValueError("Fill fee must be nonnegative")


@dataclass(frozen=True, slots=True)
class CashDividend:
    """Observed cash distribution, not an entitlement or an accrued receivable."""

    entry_id: UUID
    listing: Listing
    gross: Money
    withholding: Money
    reference: str

    def __post_init__(self) -> None:
        if self.gross.currency != self.withholding.currency:
            raise ValueError("Dividend gross and withholding currencies must match")
        if self.gross.amount <= 0 or not 0 <= self.withholding.amount <= self.gross.amount:
            raise ValueError(
                "Require positive gross dividend and withholding between zero and gross"
            )
        if not self.reference.strip() or self.reference != self.reference.strip():
            raise ValueError("Dividend requires a nonempty source reference")
        if len(self.reference) > 200:
            raise ValueError("Dividend source reference exceeds 200 characters")

    @property
    def net(self) -> Money:
        return self.gross - self.withholding


@dataclass(frozen=True, slots=True)
class CashInLieu:
    """Observed proceeds for fractional shares removed at the split instant."""

    shares: Decimal
    proceeds: Money

    def __post_init__(self) -> None:
        if (
            type(self.shares) is not Decimal
            or not self.shares.is_finite()
            or not 0 < self.shares < 1
        ):
            raise ValueError("Cash in lieu requires a disposed share quantity between zero and one")
        if self.proceeds.amount <= 0:
            raise ValueError("Cash in lieu requires positive proceeds")


@dataclass(frozen=True, slots=True)
class StockSplit:
    """Statement-confirmed share transformation with optional simultaneous proceeds."""

    entry_id: UUID
    listing: Listing
    effective_at: datetime
    new_shares: int
    old_shares: int
    reference: str
    cash_in_lieu: CashInLieu | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "effective_at", utc_timestamp(self.effective_at))
        if (
            type(self.new_shares) is not int
            or type(self.old_shares) is not int
            or not 1 <= self.new_shares <= 1_000_000
            or not 1 <= self.old_shares <= 1_000_000
            or self.new_shares == self.old_shares
        ):
            raise ValueError("Split requires distinct positive ratio terms up to 1000000")
        if (
            not 1 <= len(self.reference) <= 200
            or self.reference != self.reference.strip()
            or not self.reference.isprintable()
        ):
            raise ValueError("Split reference must be 1–200 printable characters, trimmed")


PortfolioEntry = CashMovement | Fill | CashDividend | StockSplit


@dataclass(slots=True)
class PortfolioSnapshot:
    """Derived balances; editing a snapshot never changes the input entries."""

    cash: dict[Currency, Money]
    positions: dict[ListingId, Decimal]
    listings: dict[ListingId, Listing]
    last_splits: dict[ListingId, datetime] = field(
        default_factory=lambda: dict[ListingId, datetime]()
    )


class PortfolioAccumulator:
    """Incremental, staged in-memory accounting; persistent ledgers remain authoritative."""

    def __init__(self) -> None:
        self._cash: dict[Currency, Money] = {}
        self._positions: dict[ListingId, Decimal] = {}
        self._listings: dict[ListingId, Listing] = {}
        self._last_splits: dict[ListingId, datetime] = {}
        self._seen: set[UUID] = set()

    def snapshot(self) -> PortfolioSnapshot:
        positions = {key: value for key, value in self._positions.items() if value}
        return PortfolioSnapshot(
            self._cash.copy(),
            positions,
            {key: self._listings[key] for key in positions},
            self._last_splits.copy(),
        )

    def append(
        self,
        entries: Iterable[PortfolioEntry],
        *,
        accept: Callable[[PortfolioSnapshot], bool] | None = None,
    ) -> bool:
        """Stage all entries; reject or raise without changing prior balances or identities.

        The optional acceptance callback is a caller policy, not a ledger rule.
        Closed listing identities and committed IDs remain available for validation.
        """
        cash = self._cash.copy()
        positions = self._positions.copy()
        listings = self._listings.copy()
        last_splits = self._last_splits.copy()
        seen: set[UUID] = set()
        context = exact_context()

        def apply_cash(amount: Money, *, debit: bool = False) -> None:
            current = cash.get(amount.currency, Money(Decimal(0), amount.currency))
            cash[amount.currency] = current - amount if debit else current + amount

        for entry in entries:
            if entry.entry_id in self._seen or entry.entry_id in seen:
                raise ValueError("Duplicate portfolio entry ID")
            seen.add(entry.entry_id)
            if isinstance(entry, CashMovement):
                apply_cash(entry.amount)
                continue
            listing_id = entry.listing.listing_id
            previous = listings.get(listing_id)
            if previous is not None and (
                previous.instrument_id != entry.listing.instrument_id
                or previous.currency != entry.listing.currency
                or previous.venue_mic != entry.listing.venue_mic
            ):
                raise ValueError("Conflicting listing identity in portfolio history")
            if isinstance(entry, CashDividend):
                if previous is None:
                    listings[listing_id] = entry.listing
                apply_cash(entry.net)
                continue
            listings[listing_id] = entry.listing
            if isinstance(entry, StockSplit):
                last = last_splits.get(listing_id)
                if last is not None and entry.effective_at <= last:
                    raise ValueError("Duplicate or out-of-order split for listing")
                quantity = positions.get(listing_id)
                if not quantity:
                    raise ValueError("Split requires an existing position")
                adjusted = context.divide(
                    context.multiply(quantity, Decimal(entry.new_shares)),
                    Decimal(entry.old_shares),
                )
                cash_in_lieu = entry.cash_in_lieu
                if cash_in_lieu is not None:
                    if adjusted < cash_in_lieu.shares:
                        raise ValueError("Cash in lieu exceeds the post-split long position")
                    adjusted = context.subtract(adjusted, cash_in_lieu.shares)
                    apply_cash(cash_in_lieu.proceeds)
                positions[listing_id] = adjusted
                last_splits[listing_id] = entry.effective_at
                continue
            positions[listing_id] = context.add(
                positions.get(listing_id, Decimal(0)), entry.quantity
            )
            apply_cash(entry.price * entry.quantity, debit=True)
            if entry.fee is not None:
                apply_cash(entry.fee, debit=True)
        if accept is not None:
            open_positions = {key: value for key, value in positions.items() if value}
            candidate = PortfolioSnapshot(
                cash.copy(),
                open_positions,
                {key: listings[key] for key in open_positions},
                last_splits.copy(),
            )
            if not accept(candidate):
                return False
        self._cash, self._positions, self._listings = cash, positions, listings
        self._last_splits = last_splits
        self._seen.update(seen)
        return True


def replay(entries: Iterable[PortfolioEntry]) -> PortfolioSnapshot:
    """Rebuild trade-date balances from supplied, already-known entries in order."""
    state = PortfolioAccumulator()
    state.append(entries)
    return state.snapshot()
