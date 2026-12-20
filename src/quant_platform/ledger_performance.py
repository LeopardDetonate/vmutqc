# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
"""Explicit cash-flow-aware marked performance, not tax or settlement accounting."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal
from uuid import UUID

from quant_platform.data.bars import BarStore
from quant_platform.data.fx import CAD, FxRate, FxStore, consolidate
from quant_platform.data.portfolios import LedgerEntry
from quant_platform.data.valuation import stored_valuations
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar, utc_timestamp
from quant_platform.domain.money import Currency, Money, exact_context
from quant_platform.domain.portfolio import (
    CashDividend,
    CashMovement,
    Fill,
    PortfolioSnapshot,
    replay,
)


@dataclass(frozen=True, slots=True)
class CashFlow:
    at: datetime
    amount: Decimal


@dataclass(frozen=True, slots=True)
class PerformanceFx:
    source: str
    max_age: timedelta
    store: FxStore | None

    def __post_init__(self) -> None:
        if not self.source or self.source != self.source.strip() or len(self.source) > 80:
            raise ValueError("Choose a named FX source")
        if self.max_age < timedelta(0):
            raise ValueError("Invalid FX age")

    def convert(self, values: dict[Currency, Money], cutoff: datetime) -> Decimal:
        total, _ = self.convert_with_rates(values, cutoff)
        return total

    def convert_with_rates(
        self,
        values: dict[Currency, Money],
        cutoff: datetime,
        *,
        rates: list[FxRate] | None = None,
    ) -> tuple[Decimal, tuple[FxRate, ...]]:
        if rates is None:
            rates = (
                self.store.rates(self.source, cutoff)
                if self.store is not None and any(c != CAD and m.amount for c, m in values.items())
                else []
            )
        total, used = consolidate(
            values, rates, source=self.source, as_of=cutoff, max_age=self.max_age
        )
        return total.amount, tuple(sorted(used, key=lambda rate: rate.currency.code))


@dataclass(frozen=True, slots=True)
class DietzResult:
    opening: Decimal
    closing: Decimal
    external: Decimal
    weighted_external: Decimal
    gain: Decimal
    return_fraction: Decimal


@dataclass(frozen=True, slots=True)
class EndpointPosition:
    listing_id: ListingId
    quantity: Decimal
    currency: Currency


@dataclass(frozen=True, slots=True)
class PerformanceEndpoint:
    cutoff: datetime
    native_values: tuple[Money, ...]
    marks: tuple[Bar, ...]
    fx_rates: tuple[FxRate, ...]
    cash: tuple[Money, ...]
    positions: tuple[EndpointPosition, ...]


@dataclass(frozen=True, slots=True)
class ExternalFlowInput:
    entry_id: UUID
    effective_at: datetime
    available_at: datetime
    native_amount: Money
    reporting_amount: Decimal
    fx_rates: tuple[FxRate, ...]


@dataclass(frozen=True, slots=True)
class PerformanceInputs:
    opening: PerformanceEndpoint
    closing: PerformanceEndpoint
    external_flows: tuple[ExternalFlowInput, ...]


def _microseconds(duration: timedelta) -> Decimal:
    return Decimal((duration.days * 86_400 + duration.seconds) * 1_000_000 + duration.microseconds)


def modified_dietz(
    opening: Decimal,
    closing: Decimal,
    start: datetime,
    end: datetime,
    flows: Iterable[CashFlow],
) -> DietzResult:
    """Approximate return using time-weighted external cash flows in (start, end]."""
    start, end = utc_timestamp(start), utc_timestamp(end)
    if end <= start or not opening.is_finite() or opening <= 0:
        raise ValueError("Require an increasing period and positive opening marked equity")
    if not closing.is_finite() or closing < 0:
        raise ValueError("Closing equity must be finite and nonnegative")
    ctx = Context(prec=28, rounding=ROUND_HALF_EVEN)
    exact = exact_context()
    duration = _microseconds(end - start)
    # Reserve digits for scaling ledger amounts by the integer duration.
    scaled = exact.copy()
    scaled.prec += len(duration.as_tuple().digits)
    external = Decimal(0)
    weighted_numerator = Decimal(0)
    for flow in flows:
        at = utc_timestamp(flow.at)
        if not start < at <= end or not flow.amount.is_finite():
            raise ValueError("External flow must be finite and within (start, end]")
        external = exact.add(external, flow.amount)
        weighted_numerator = scaled.add(
            weighted_numerator, scaled.multiply(flow.amount, _microseconds(end - at))
        )
    capital_numerator = scaled.fma(opening, duration, weighted_numerator)
    if capital_numerator <= 0:
        raise ValueError("Nonpositive weighted capital; return is undefined")
    gain = exact.subtract(exact.subtract(closing, opening), external)
    weighted = ctx.divide(weighted_numerator, duration)
    return_fraction = ctx.divide(scaled.multiply(gain, duration), capital_numerator)
    return DietzResult(opening, closing, external, weighted, gain, return_fraction)


def known_period(
    records: Iterable[LedgerEntry], start: datetime, end: datetime, as_of: datetime
) -> tuple[tuple[LedgerEntry, ...], tuple[LedgerEntry, ...]]:
    """Return known history through end and entries in the performance interval."""
    start, end, as_of = map(utc_timestamp, (start, end, as_of))
    if not start < end <= as_of:
        raise ValueError("Invalid performance period or knowledge cutoff")
    known = tuple(r for r in records if r.available_at <= as_of and r.effective_at <= end)
    return known, tuple(r for r in known if start < r.effective_at)


def ledger_performance(
    records: Iterable[LedgerEntry],
    market: BarStore | None,
    *,
    currency: Currency,
    dataset: str,
    start: datetime,
    end: datetime,
    as_of: datetime,
    max_age: timedelta,
    external_ids: set[UUID],
    internal_ids: set[UUID],
    fx: PerformanceFx | None = None,
) -> DietzResult:
    """Calculate marked performance without returning the input observations."""
    result, _ = ledger_performance_with_inputs(
        records,
        market,
        currency=currency,
        dataset=dataset,
        start=start,
        end=end,
        as_of=as_of,
        max_age=max_age,
        external_ids=external_ids,
        internal_ids=internal_ids,
        fx=fx,
    )
    return result


def ledger_performance_with_inputs(
    records: Iterable[LedgerEntry],
    market: BarStore | None,
    *,
    currency: Currency,
    dataset: str,
    start: datetime,
    end: datetime,
    as_of: datetime,
    max_age: timedelta,
    external_ids: set[UUID],
    internal_ids: set[UUID],
    fx: PerformanceFx | None = None,
    check_balances: Callable[[Mapping[datetime, PortfolioSnapshot]], None] | None = None,
) -> tuple[DietzResult, PerformanceInputs]:
    """Restate ledger balances using known entries; use marks known at each endpoint.

    Caller must classify every untyped cash movement in the interval; no inferred flows.
    Paid dividends and split cash-in-lieu are internal at cash received. With explicit FX,
    convert endpoints and external flows using rates known at their respective times.
    An optional balance check inspects the same endpoint snapshots before valuation.
    """
    start, end, as_of = map(utc_timestamp, (start, end, as_of))
    if max_age < timedelta(0):
        raise ValueError("Invalid mark age")
    if fx is not None and currency != CAD:
        raise ValueError("FX performance requires CAD reporting currency")
    known, period = known_period(records, start, end, as_of)
    snapshots = {
        cutoff: replay(r.entry for r in known if r.effective_at <= cutoff)
        for cutoff in (start, end)
    }
    if check_balances is not None:
        check_balances(snapshots)
    cash = {r.entry.entry_id for r in period if isinstance(r.entry, CashMovement)}
    if external_ids & internal_ids or external_ids | internal_ids != cash:
        raise ValueError("Classify every cash movement in the period exactly once")
    external: list[tuple[LedgerEntry, Money]] = []
    for record in period:
        entry = record.entry
        if fx is None:
            currencies: tuple[Currency, ...]
            if isinstance(entry, CashMovement):
                currencies = (entry.amount.currency,)
            elif isinstance(entry, CashDividend):
                currencies = (entry.gross.currency,)
            elif isinstance(entry, Fill):
                currencies = (entry.price.currency, entry.fee.currency if entry.fee else currency)
            elif entry.cash_in_lieu is not None:
                currencies = (entry.cash_in_lieu.proceeds.currency,)
            else:
                currencies = ()
            if any(c != currency for c in currencies):
                raise ValueError("Performance preview requires a single currency")
        if isinstance(entry, CashMovement) and entry.entry_id in external_ids:
            external.append((record, entry.amount))

    valuations = stored_valuations(snapshots, market, dataset=dataset, max_age=max_age)
    if fx is None:
        for cutoff, snap in snapshots.items():
            totals, _ = valuations[cutoff]
            if (
                any(c != currency and m.amount != 0 for c, m in totals.items())
                or any(listing.currency != currency for listing in snap.listings.values())
                or any(c != currency and m.amount != 0 for c, m in snap.cash.items())
            ):
                raise ValueError("Performance preview requires a single currency")

    opening_values, opening_marks = valuations[start]
    closing_values, closing_marks = valuations[end]
    rates_by_cutoff: dict[datetime, list[FxRate]] = {}
    if fx is not None and fx.store is not None:
        cutoffs = {
            record.effective_at
            for record, amount in external
            if amount.currency != CAD and amount.amount
        }
        cutoffs.update(
            cutoff
            for cutoff, totals in ((start, opening_values), (end, closing_values))
            if any(code != CAD and money.amount for code, money in totals.items())
        )
        rates_by_cutoff = fx.store.rates_at(fx.source, cutoffs)

    def convert(
        values: dict[Currency, Money], cutoff: datetime
    ) -> tuple[Decimal, tuple[FxRate, ...]]:
        if fx is not None:
            return fx.convert_with_rates(values, cutoff, rates=rates_by_cutoff.get(cutoff, []))
        return values.get(currency, Money(Decimal(0), currency)).amount, ()

    def endpoint(
        cutoff: datetime, totals: dict[Currency, Money], marks: dict[ListingId, Bar]
    ) -> tuple[Decimal, PerformanceEndpoint]:
        total, rates = convert(totals, cutoff)
        snapshot = snapshots[cutoff]
        return total, PerformanceEndpoint(
            cutoff,
            tuple(sorted(totals.values(), key=lambda money: money.currency.code)),
            tuple(marks[key] for key in sorted(marks)),
            rates,
            tuple(snapshot.cash[key] for key in sorted(snapshot.cash, key=lambda c: c.code)),
            tuple(
                EndpointPosition(key, snapshot.positions[key], snapshot.listings[key].currency)
                for key in sorted(snapshot.positions)
            ),
        )

    opening, opening_inputs = endpoint(start, opening_values, opening_marks)
    closing, closing_inputs = endpoint(end, closing_values, closing_marks)
    flows: list[ExternalFlowInput] = []
    for record, amount in external:
        converted, rates = convert({amount.currency: amount}, record.effective_at)
        flows.append(
            ExternalFlowInput(
                record.entry.entry_id,
                record.effective_at,
                record.available_at,
                amount,
                converted,
                rates,
            )
        )
    return (
        modified_dietz(
            opening,
            closing,
            start,
            end,
            (CashFlow(flow.effective_at, flow.reporting_amount) for flow in flows),
        ),
        PerformanceInputs(opening_inputs, closing_inputs, tuple(flows)),
    )
