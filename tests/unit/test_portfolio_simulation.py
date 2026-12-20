# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from quant_platform.domain.instruments import InstrumentId, Listing, ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.domain.money import Currency, Money
from quant_platform.portfolio_demo import main, portfolio_demo
from quant_platform.portfolio_simulation import (
    PortfolioProposal,
    PortfolioSimulationLimits,
    simulate_portfolio,
)
from quant_platform.research import PriceHistory
from quant_platform.risk import RiskLimits

CAD = Currency("CAD")
START = datetime(2026, 1, 5, 14, tzinfo=UTC)
IDS = (ListingId(UUID(int=1)), ListingId(UUID(int=2)))
LISTINGS = {
    id_: Listing(id_, InstrumentId(id_), f"DEMO{i}", "XTSE", CAD) for i, id_ in enumerate(IDS)
}


def history(id_: ListingId) -> PriceHistory:
    bars = tuple(
        Bar(
            id_,
            start,
            start + timedelta(hours=6),
            start + timedelta(hours=6),
            10.0,
            11.0,
            10.0,
            11.0,
            100,
        )
        for day in range(3)
        for start in [START + timedelta(days=day)]
    )
    return PriceHistory("synthetic:test", id_, START, bars[-1].end, bars[-1].available_at, bars)


def test_shared_cash_and_delayed_fill() -> None:
    seen = []

    def target(bars, quantities):
        seen.append((tuple(b.available_at for b in bars.values()), quantities.copy()))
        return dict.fromkeys(bars, Decimal(2))

    result = simulate_portfolio(
        [history(i) for i in IDS],
        LISTINGS,
        target,
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(1), CAD),
        slippage_bps=100,
        max_wait=timedelta(days=2),
    )
    assert result.points[0].equity.amount == 100
    assert result.points[0].quantities == {}
    assert result.attempts[0].at > result.attempts[0].decision_at
    assert result.points[1].cash.amount == Decimal("57.60")
    assert result.points[1].equity.amount == Decimal("101.60")
    assert len(result.attempts[0].fills) == 2
    assert seen[0][1] == {}


def test_insufficient_cash_rejects_entire_batch() -> None:
    result = simulate_portfolio(
        [history(i) for i in IDS],
        LISTINGS,
        lambda bars, _: dict.fromkeys(bars, Decimal(4)),
        initial_cash=Money(Decimal(60), CAD),
        fee=Money(Decimal(1), CAD),
        slippage_bps=0,
        max_wait=timedelta(days=2),
    )
    assert all(a.status == "insufficient cash" and not a.fills for a in result.attempts)
    assert all(p.cash.amount == 60 and not p.quantities for p in result.points)


def test_unaligned_or_batch_histories_fail_closed() -> None:
    first, second = map(history, IDS)
    kwargs = dict(
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(0), CAD),
        slippage_bps=0,
        max_wait=timedelta(days=2),
    )
    with pytest.raises(ValueError, match="identical"):
        simulate_portfolio(
            [first, replace(second, bars=second.bars[1:])],
            LISTINGS,
            lambda bars, _: dict.fromkeys(bars, Decimal(1)),
            **kwargs,
        )
    late = replace(first, bars=tuple(replace(b, available_at=first.as_of) for b in first.bars))
    with pytest.raises(ValueError, match="Overlapping"):
        simulate_portfolio(
            [late, second], LISTINGS, lambda bars, _: dict.fromkeys(bars, Decimal(1)), **kwargs
        )
    with pytest.raises(ValueError, match="nonnegative"):
        simulate_portfolio(
            [first, second], LISTINGS, lambda bars, _: dict.fromkeys(bars, Decimal(-1)), **kwargs
        )


def test_zero_volume_is_atomic_and_expiry_is_explicit() -> None:
    first, second = map(history, IDS)
    second = replace(
        second, bars=(second.bars[0], replace(second.bars[1], volume=0), second.bars[2])
    )

    def target(bars, _):
        return dict.fromkeys(bars, Decimal(1))

    result = simulate_portfolio(
        [first, second],
        LISTINGS,
        target,
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(0), CAD),
        slippage_bps=0,
        max_wait=timedelta(days=2),
    )
    assert result.attempts[0].status == "zero-volume bar"
    assert not result.attempts[0].fills
    assert result.attempts[1].status == "filled"
    result = simulate_portfolio(
        [first, second],
        LISTINGS,
        target,
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(0), CAD),
        slippage_bps=0,
        max_wait=timedelta(hours=1),
    )
    assert all(a.status == "expired" for a in result.attempts)


def test_demo_is_deterministic() -> None:
    one = portfolio_demo(Decimal(10), Decimal(102), 10)
    assert one == portfolio_demo(Decimal(10), Decimal(102), 10)
    assert one[0].points != one[1].points


@pytest.mark.parametrize("offset_us", [-1, 0, 1])
def test_proposal_open_must_precede_exclusive_expiry(offset_us: int) -> None:
    first, second = map(history, IDS)
    expiry = first.bars[1].start + timedelta(microseconds=offset_us)

    def target(bars, held):
        targets = dict.fromkeys(bars, Decimal(2))
        if bars[IDS[0]] == first.bars[0]:
            return PortfolioProposal(targets, expiry)
        return targets

    result = simulate_portfolio(
        [first, second],
        LISTINGS,
        target,
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(1), CAD),
        slippage_bps=0,
        max_wait=timedelta(days=2),
        limits=PortfolioSimulationLimits(RiskLimits(10000, 0), 200),
    )
    attempt = result.attempts[0]
    assert attempt.proposal_expires_at == expiry
    assert dict(attempt.targets) == dict.fromkeys(IDS, Decimal(2))
    if offset_us <= 0:
        assert attempt.status == "proposal expired"
        assert attempt.fills == ()
        assert result.points[1].cash.amount == 100
        assert result.points[1].quantities == {}
        retry = result.attempts[1]
        assert retry.status == "filled"
        assert [fill.entry_id for fill in retry.fills] == [UUID(int=1), UUID(int=2)]
    else:
        assert attempt.status == "filled"
        assert len(result.attempts) == 1
    assert result.points[-1].cash.amount == 58
    assert result.points[-1].quantities == dict.fromkeys(IDS, Decimal(2))


@pytest.mark.parametrize("naive", [False, True])
def test_proposal_requires_future_aware_expiry(naive: bool) -> None:
    first, second = map(history, IDS)
    expiry = first.bars[0].available_at
    if naive:
        expiry = (expiry + timedelta(days=1)).replace(tzinfo=None)
    with pytest.raises(ValueError, match="Proposal expiry"):
        simulate_portfolio(
            [first, second],
            LISTINGS,
            lambda bars, _: PortfolioProposal(dict.fromkeys(bars, Decimal(2)), expiry),
            initial_cash=Money(Decimal(100), CAD),
            fee=Money(Decimal(1), CAD),
            slippage_bps=0,
            max_wait=timedelta(days=2),
        )


def test_expired_proposal_does_not_suppress_next_signal_after_equal_open() -> None:
    first, second = map(history, IDS)
    same_open = first.bars[1].start
    histories = [
        replace(h, bars=(replace(h.bars[0], available_at=same_open), *h.bars[1:]))
        for h in (first, second)
    ]

    def target(bars, _):
        targets = dict.fromkeys(bars, Decimal(2))
        if bars[IDS[0]].available_at == same_open:
            return PortfolioProposal(targets, same_open + timedelta(hours=1))
        return targets

    result = simulate_portfolio(
        histories,
        LISTINGS,
        target,
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(0), CAD),
        slippage_bps=0,
        max_wait=timedelta(days=2),
    )
    expired, replacement = result.attempts
    assert expired.status == "proposal expired"
    assert expired.at == first.bars[1].available_at
    assert expired.fills == ()
    assert not result.points[1].quantities
    assert replacement.decision_at == expired.at
    assert replacement.at == first.bars[2].start
    assert replacement.status == "filled"


def test_missing_listing_history_is_rejected() -> None:
    with pytest.raises(ValueError, match="exactly one explicit history"):
        simulate_portfolio(
            [history(IDS[0])],
            LISTINGS,
            lambda bars, _: dict.fromkeys(bars, Decimal(1)),
            initial_cash=Money(Decimal(100), CAD),
            fee=Money(Decimal(0), CAD),
            slippage_bps=0,
            max_wait=timedelta(days=2),
        )


def test_open_gap_blocks_entire_batch_and_next_attempt_recovers() -> None:
    first, second = map(history, IDS)
    gap = replace(second.bars[1], open=30.0, high=30.0)
    second = replace(second, bars=(second.bars[0], gap, second.bars[2]))
    result = simulate_portfolio(
        [first, second],
        LISTINGS,
        lambda bars, _: dict.fromkeys(bars, Decimal(2)),
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(1), CAD),
        slippage_bps=100,
        max_wait=timedelta(days=2),
        limits=PortfolioSimulationLimits(RiskLimits(5000, 5000), 200),
    )
    blocked, filled = result.attempts
    assert blocked.status == "risk limits"
    assert blocked.risk_breaches == ("minimum cash reserve", f"maximum position: {IDS[1]}")
    assert blocked.fills == ()
    assert dict(blocked.targets) == dict.fromkeys(IDS, Decimal(2))
    assert result.points[1].cash.amount == 100
    assert result.points[1].quantities == {}
    assert filled.status == "filled"
    assert [fill.entry_id for fill in filled.fills] == [UUID(int=1), UUID(int=2)]
    assert result.points[2].cash.amount == Decimal("57.60")


def test_prior_volume_cap_uses_signal_vintage_and_signed_delta() -> None:
    first, second = map(history, IDS)
    second = replace(
        second, bars=(second.bars[0], replace(second.bars[1], volume=25), second.bars[2])
    )
    result = simulate_portfolio(
        [first, second],
        LISTINGS,
        lambda bars, held: dict.fromkeys(bars, Decimal(0 if held else 2)),
        initial_cash=Money(Decimal(100), CAD),
        fee=Money(Decimal(0), CAD),
        slippage_bps=0,
        max_wait=timedelta(days=2),
        limits=PortfolioSimulationLimits(RiskLimits(10000, 0), 200),
    )
    bought, blocked = result.attempts
    assert bought.status == "filled"
    assert blocked.status == "prior volume cap"
    assert blocked.fills == ()
    assert dict(blocked.targets) == dict.fromkeys(IDS, Decimal(0))
    assert result.points[-1].quantities == dict.fromkeys(IDS, Decimal(2))
    assert result.points[-1].cash.amount == 60


def test_controlled_simulation_rejects_duplicate_instrument_and_invalid_cap() -> None:
    with pytest.raises(ValueError, match="Maximum participation"):
        PortfolioSimulationLimits(RiskLimits(10000, 0), True)
    duplicate = replace(LISTINGS[IDS[1]], instrument_id=LISTINGS[IDS[0]].instrument_id)
    with pytest.raises(ValueError, match="distinct instruments"):
        simulate_portfolio(
            [history(i) for i in IDS],
            LISTINGS | {IDS[1]: duplicate},
            lambda bars, _: dict.fromkeys(bars, Decimal(1)),
            initial_cash=Money(Decimal(100), CAD),
            fee=Money(Decimal(0), CAD),
            slippage_bps=0,
            max_wait=timedelta(days=2),
            limits=PortfolioSimulationLimits(RiskLimits(10000, 0), 100),
        )


def test_demo_cli_keeps_rejected_batches_in_both_reports(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["portfolio_demo", "--max-position-bps", "0"])
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["synthetic"] is True
    assert report["limits"]["max_position_bps"] == 0
    for run in (report["strategy"], report["benchmark"]):
        assert run["attempts"]
        assert all(
            a["status"] == "risk limits" and not a["fills"] and a["risk_breaches"]
            for a in run["attempts"]
        )
        assert Decimal(run["total_return"]) == 0
