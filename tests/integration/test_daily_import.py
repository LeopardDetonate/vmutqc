from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from quant_platform.data.alpha_vantage import DATASET, parse_daily_csv
from quant_platform.data.bars import BarStore
from quant_platform.domain.instruments import ListingId


def test_snapshot_revisions_are_not_backdated(tmp_path: Path) -> None:
    listing = ListingId(uuid4())
    observed = datetime(2026, 3, 10, 12, tzinfo=UTC)
    later = observed + timedelta(days=1)
    header = "timestamp,open,high,low,close,volume\n"
    first = parse_daily_csv(header + "2026-03-06,10,12,9,11,100\n", listing, observed)
    second = parse_daily_csv(header + "2026-03-06,10,12,9,10,100\n", listing, later)
    store = BarStore(tmp_path / "market.sqlite")
    assert store.write(DATASET, first) == 1
    assert store.write(DATASET, second) == 1
    start, end = first[0].start, first[0].end
    assert store.read(DATASET, listing, start=start, end=end, as_of=end) == []
    assert store.read(DATASET, listing, start=start, end=end, as_of=observed) == first
    assert store.read(DATASET, listing, start=start, end=end, as_of=later) == second
