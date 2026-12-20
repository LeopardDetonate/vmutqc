# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from quant_platform.data import alpha_vantage
from quant_platform.data.bars import BarStore
from quant_platform.data.imports import DailySnapshot, import_daily, provider_mappings
from quant_platform.domain.instruments import ListingId
from quant_platform.domain.market_data import Bar

OBSERVED = datetime(2026, 11, 25, 19, tzinfo=UTC)
START = OBSERVED - timedelta(days=2)
END = START + timedelta(days=1)


class FakeSource:
    def __init__(self, name: str, price: float) -> None:
        self.name = name
        self.dataset = f"{name}:daily:raw"
        self.price = price
        self.calls = 0

    def fetch(self, symbol: str, listing_id: ListingId) -> DailySnapshot:
        self.calls += 1
        bar = Bar(
            listing_id, START, END, OBSERVED, self.price, self.price, self.price, self.price, 1
        )
        return DailySnapshot(str(self.price), OBSERVED, [bar], ".json")


def test_sources_can_share_listing_without_mixing_data(tmp_path: Path) -> None:
    listing = ListingId(uuid4())
    db = tmp_path / "market.sqlite"
    first, second = FakeSource("first", 10), FakeSource("second", 11)
    assert import_daily(first, "ABC.TRT", listing, db) == (1, OBSERVED)
    assert import_daily(second, "ABC.TO", listing, db) == (1, OBSERVED)
    assert import_daily(first, "ABC.TRT", listing, db) == (0, OBSERVED)
    store = BarStore(db)
    for source, price in [(first, 10), (second, 11)]:
        bars = store.read(source.dataset, listing, start=START, end=END, as_of=OBSERVED)
        assert [bar.close for bar in bars] == [price]
        archive = tmp_path / "raw" / source.name / str(listing)
        assert len(list(archive.glob("*.json"))) == 1


def test_mapping_conflict_rejected_before_download(tmp_path: Path) -> None:
    source = FakeSource("first", 10)
    listing = ListingId(uuid4())
    db = tmp_path / "market.sqlite"
    import_daily(source, "ABC", listing, db)
    with pytest.raises(ValueError, match="mapped"):
        import_daily(source, "XYZ", listing, db)
    assert source.calls == 1


def test_archive_conflict_does_not_overwrite(tmp_path: Path) -> None:
    source = FakeSource("first", 10)
    listing = ListingId(uuid4())
    db = tmp_path / "market.sqlite"
    import_daily(source, "ABC", listing, db)
    source.price = 12
    with pytest.raises(ValueError, match="Conflicting archive"):
        import_daily(source, "ABC", listing, db)
    bars = BarStore(db).read(source.dataset, listing, start=START, end=END, as_of=OBSERVED)
    assert bars[0].close == 10


def test_invalid_source_name(tmp_path: Path) -> None:
    source = FakeSource("../other", 10)
    with pytest.raises(ValueError, match="source name"):
        import_daily(source, "ABC", ListingId(uuid4()), tmp_path / "market.sqlite")
    assert source.calls == 0


def test_existing_alpha_vantage_archive_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = ListingId(uuid4())
    archive = tmp_path / "raw" / "alpha-vantage" / str(listing)
    archive.mkdir(parents=True)
    (archive / "symbol.txt").write_text("IBM\n", encoding="utf-8")
    payload = "timestamp,open,high,low,close,volume\n2026-11-23,10,12,9,11,100\n"

    def download(symbol: str, api_key: str) -> tuple[str, datetime]:
        assert symbol == "IBM"
        assert api_key == "test-key"
        return payload, OBSERVED

    monkeypatch.setattr(alpha_vantage, "download_daily", download)
    db = tmp_path / "market.sqlite"
    assert import_daily(alpha_vantage.AlphaVantage("test-key"), "IBM", listing, db) == (
        1,
        OBSERVED,
    )
    assert (archive / "20261125T190000.000000Z.csv").read_text(encoding="utf-8") == payload
    bars = BarStore(db).read(
        alpha_vantage.DATASET,
        listing,
        start=START - timedelta(days=1),
        end=OBSERVED,
        as_of=OBSERVED,
    )
    assert len(bars) == 1
    assert bars[0].close == 11


def test_provider_symbol_cannot_create_duplicate_listing(tmp_path: Path) -> None:
    source = FakeSource("first", 10)
    db = tmp_path / "market.sqlite"
    listing = ListingId(uuid4())
    import_daily(source, "ABC", listing, db)
    with pytest.raises(ValueError, match="already mapped"):
        import_daily(source, "ABC", ListingId(uuid4()), db)
    assert source.calls == 1
    assert BarStore(db).catalog(as_of=OBSERVED) == [(source.dataset, listing, OBSERVED)]
    # Another provider can map the same symbol to a distinct listing.
    other = FakeSource("other", 12)
    assert import_daily(other, "ABC", ListingId(uuid4()), db) == (1, OBSERVED)


def test_import_creates_private_data_directory(tmp_path: Path) -> None:
    db = tmp_path / "data" / "market.sqlite"
    import_daily(FakeSource("first", 10), "ABC", ListingId(uuid4()), db)
    assert db.parent.stat().st_mode & 0o777 == 0o700


def test_archived_mapping_can_be_recovered_before_database_exists(tmp_path: Path) -> None:
    listing = ListingId(uuid4())
    archive = tmp_path / "raw" / "first" / str(listing)
    archive.mkdir(parents=True)
    (archive / "symbol.txt").write_text("ABC\n", encoding="utf-8")
    assert provider_mappings(tmp_path, "first") == {listing: "ABC"}
    source = FakeSource("first", 10)
    assert import_daily(source, "ABC", listing, tmp_path / "market.sqlite") == (1, OBSERVED)


def test_concurrent_imports_cannot_assign_one_symbol_twice(tmp_path: Path) -> None:
    source = FakeSource("first", 10)
    db = tmp_path / "market.sqlite"

    def attempt(id_: ListingId) -> bool:
        try:
            import_daily(source, "ABC", id_, db)
        except ValueError as exc:
            assert "already mapped" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, [ListingId(uuid4()), ListingId(uuid4())]))
    assert results.count(True) == 1
    assert source.calls == 1
    assert len(provider_mappings(tmp_path, source.name)) == 1
