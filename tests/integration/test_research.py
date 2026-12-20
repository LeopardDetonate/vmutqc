# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data.bars import BarStore
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar
from quant_platform.research import price_history, replay_history

DATASET = "synthetic:daily:raw"


@pytest.fixture
def bars() -> tuple[Bar, Bar]:
    start = datetime(2026, 1, 5, tzinfo=UTC)
    day = timedelta(days=1)
    listing = ListingId(uuid4())
    first = Bar(listing, start, start + day, start + day, 10, 12, 9, 10, 100)
    second = Bar(listing, start + day, start + 2 * day, start + 2 * day, 10, 12, 9, 11, 100)
    return first, second


def test_history_metadata_and_changes(tmp_path: Path, bars: tuple[Bar, Bar]) -> None:
    first, second = bars
    store = BarStore(tmp_path / "synthetic.sqlite")
    store.write(DATASET, bars)
    store.write("other:daily:raw", [replace(first, close=12)])
    history = price_history(
        store,
        DATASET,
        first.listing_id,
        start=first.start,
        end=second.end,
        as_of=second.available_at,
    )
    assert history.dataset == DATASET
    assert history.listing_id == first.listing_id
    assert history.as_of == second.available_at
    assert history.start == first.start
    assert history.end == second.end
    assert history.bars == bars
    assert history.close_changes() == pytest.approx((0.1,))


def test_replay_delayed_availability_and_revisions(tmp_path: Path, bars: tuple[Bar, Bar]) -> None:
    first, second = bars
    store = BarStore(tmp_path / "synthetic.sqlite")
    late = replace(second, available_at=second.end + timedelta(days=2))
    revised = replace(first, close=12, available_at=late.available_at + timedelta(seconds=1))
    store.write(DATASET, [revised, late, first])
    snapshots = list(
        replay_history(
            store,
            DATASET,
            first.listing_id,
            start=first.start,
            end=second.end,
            cutoffs=[
                first.start,
                first.available_at,
                second.end,
                late.available_at,
                revised.available_at,
            ],
        )
    )
    assert [snapshot.bars for snapshot in snapshots] == [
        (),
        (first,),
        (first,),
        (first, late),
        (revised, late),
    ]
    assert snapshots[0].close_changes() == ()
    assert snapshots[1].close_changes() == ()


def test_replay_rejects_nonmonotonic_clock(tmp_path: Path, bars: tuple[Bar, Bar]) -> None:
    first, second = bars
    store = BarStore(tmp_path / "synthetic.sqlite")
    for cutoff in (first.start, first.available_at):
        with pytest.raises(ValueError, match="strictly increasing"):
            list(
                replay_history(
                    store,
                    DATASET,
                    first.listing_id,
                    start=first.start,
                    end=second.end,
                    cutoffs=[first.available_at, cutoff],
                )
            )


def test_overlapping_bars_rejected(tmp_path: Path, bars: tuple[Bar, Bar]) -> None:
    first, second = bars
    store = BarStore(tmp_path / "synthetic.sqlite")
    store.write(DATASET, [first, replace(second, start=first.start)])
    with pytest.raises(ValueError, match="Overlapping bars"):
        price_history(
            store,
            DATASET,
            first.listing_id,
            start=first.start,
            end=second.end,
            as_of=second.available_at,
        )
