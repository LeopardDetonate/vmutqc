# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Offline checks for the EODHD dated pilot and exact-request restart."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from quant_platform import eodhd_cli
from quant_platform.data.eodhd import EodhdRejected, HistoricalRequest, parse_response
from quant_platform.data.eodhd_archive import ArchiveRights, EodhdArchive
from quant_platform.data.registry import ReferenceListing, Registry
from quant_platform.domain.instruments import AssetClass, InstrumentId, Listing, ListingId
from quant_platform.domain.money import Currency

KEY = "synthetic-history-token"
PRICE = (
    b'[{"date":"2000-01-03","open":10,"high":11,"low":9,"close":10,'
    b'"adjusted_close":5.125,"volume":100}]'
)


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    registry = Registry(tmp_path / "registry.sqlite")
    listing = ListingId(uuid4())
    registry.register(
        ReferenceListing(
            Listing(listing, InstrumentId(uuid4()), "TEST", "XNYS", Currency("USD")),
            AssetClass.EQUITY,
        )
    )
    args = [
        "--data-dir",
        str(tmp_path),
        "--endpoint",
        "eod",
        "--symbol",
        "TEST.US",
        "--listing-id",
        str(listing),
        "--start",
        "2000-01-01",
        "--end",
        "2000-01-31",
        "--cost-units",
        "1",
    ]
    calls = []
    monkeypatch.setenv("EODHD_API_KEY", KEY)

    class Source:
        def account_headroom(self):
            return 20

        def fetch(self, request):
            calls.append(request)
            return parse_response(
                request, PRICE if request.endpoint == "eod" else b"[]", datetime.now(UTC)
            )

    monkeypatch.setattr(eodhd_cli, "Eodhd", lambda _: Source())
    return args, calls, listing


def acquire(args):
    eodhd_cli.main(["history", *args, "--tier", "free", "--daily-limit", "20", "--confirm"])


@pytest.mark.parametrize(("endpoint", "rows"), [("eod", 1), ("div", 0), ("splits", 0)])
@pytest.mark.usefixtures("advance_clock")
def test_plan_capture_and_resume(tmp_path, capsys, monkeypatch, pilot, endpoint, rows):
    args, calls, listing = pilot
    args = [*args, "--endpoint", endpoint]

    def reject_registry_scan(self):
        pytest.fail("Single history request scanned the entire registry")

    monkeypatch.setattr(Registry, "listings", reject_registry_scan)
    monkeypatch.delenv("EODHD_API_KEY")
    eodhd_cli.main(["plan-history", *args])
    report = json.loads(capsys.readouterr().out)
    assert report["estimated_quota_units"] == 1
    assert report["receipt_id"] is None
    archive = EodhdArchive(tmp_path)
    assert not archive.path.exists()
    assert calls == []

    monkeypatch.setenv("EODHD_API_KEY", KEY)
    acquire(args)
    report = json.loads(capsys.readouterr().out)
    assert report == {"receipt_id": 1, "normalized_rows": rows, "quota_units_reserved": 1}
    capture = archive.read(1)
    assert capture is not None
    assert capture.listing_id == str(listing)

    acquire(args)
    assert json.loads(capsys.readouterr().out) == {
        "receipt_id": 1,
        "normalized_rows": rows,
        "quota_units_reserved": 0,
    }
    eodhd_cli.main(["plan-history", *args])
    assert json.loads(capsys.readouterr().out)["estimated_quota_units"] == 0
    assert len(calls) == 1


def test_history_rejects_unregistered_and_unconfirmed_before_creating_archive(
    tmp_path, capsys, pilot
):
    args, calls, _ = pilot
    with pytest.raises(SystemExit, match="^1$"):
        acquire([*args, "--listing-id", str(uuid4())])
    assert capsys.readouterr().err == "listing_not_registered\n"
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["history", *args, "--tier", "free", "--daily-limit", "20"])
    assert capsys.readouterr().err == "confirmation_required\n"
    assert not EodhdArchive(tmp_path).path.exists()
    assert calls == []


# Disk latency on CI must not determine whether an offline request meets its deadline.
@pytest.mark.usefixtures("advance_clock")
def test_history_binding_conflict_precedes_shared_quota(tmp_path, capsys, pilot):
    args, calls, _ = pilot
    acquire(args)
    capsys.readouterr()
    with pytest.raises(SystemExit, match="^1$"):
        acquire([*args, "--symbol", "OTHER.US", "--endpoint", "div"])
    assert capsys.readouterr().err == "history_binding_conflict\n"
    assert len(calls) == 1


@pytest.fixture
def advance_clock(monkeypatch):
    instant = datetime.now(UTC) - timedelta(minutes=3)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def advance(seconds):
        nonlocal instant
        instant += timedelta(seconds=seconds)

    def sleep(seconds):
        assert seconds == 0.55
        advance(seconds)

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(eodhd_cli, "sleep", sleep)
    # Keep the test away from the UTC boundary so both weighted costs share a day.
    if instant.hour == 23:
        instant -= timedelta(hours=1)
    return advance


def test_failed_fetch_is_pending_but_charged(capsys, monkeypatch, pilot, advance_clock):
    args, calls, _ = pilot

    class Failed:
        def account_headroom(self):
            return 20

        def fetch(self, request):
            calls.append(request)
            raise EodhdRejected("transport_error")

    monkeypatch.setattr(eodhd_cli, "Eodhd", lambda _: Failed())
    with pytest.raises(SystemExit, match="^1$"):
        acquire(args)
    assert capsys.readouterr().err == "transport_error\n"
    eodhd_cli.main(["plan-history", *args])
    assert json.loads(capsys.readouterr().out)["estimated_quota_units"] == 1
    with pytest.raises(SystemExit, match="^1$"):
        acquire(args)
    assert capsys.readouterr().err == "acquisition_cooldown\n"
    assert len(calls) == 1


@pytest.fixture
def batch(tmp_path, pilot):
    _, calls, listing = pilot
    manifest = tmp_path / "scope.csv"
    manifest.write_text(
        "listing_id,symbol,endpoint,start,end,cost_units\n"
        f"{listing},TEST.US,eod,2000-01-01,2000-01-31,1\n"
        f"{listing},TEST.US,div,2000-01-01,2000-01-31,2\n"
    )
    args = [
        "--data-dir",
        str(tmp_path),
        "--manifest",
        str(manifest),
        "--tier",
        "free",
        "--daily-limit",
        "20",
    ]
    return manifest, args, calls, listing


def plan_batch(args, capsys):
    eodhd_cli.main(["plan-batch", *args])
    return json.loads(capsys.readouterr().out)


def run_batch(args, digest, *, cap="2"):
    eodhd_cli.main(
        ["run-batch", *args, "--manifest-sha256", digest, "--max-requests", cap, "--confirm"]
    )


def review_args(tmp_path, manifest, *options):
    return [
        "review-batch",
        "--data-dir",
        str(tmp_path),
        "--manifest",
        str(manifest),
        "--manifest-sha256",
        sha256(manifest.read_bytes()).hexdigest(),
        *options,
    ]


def test_missing_checkpoint_body_blocks_acquisition_before_meter(
    tmp_path, capsys, monkeypatch, pilot, batch
):
    history_args, calls, listing = pilot
    manifest, args, _, _ = batch
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    request = HistoricalRequest("eod", "TEST.US", date(2000, 1, 1), date(2000, 1, 31))
    archive.append(
        parse_response(request, PRICE, at),
        api_key=KEY,
        rights=ArchiveRights("free", at),
        listing_id=listing,
    )
    with closing(sqlite3.connect(archive.path)) as conn, conn:
        conn.execute("DELETE FROM bodies WHERE digest=?", (sha256(PRICE).hexdigest(),))
    original = archive.path.read_bytes()

    class NeverMeter:
        def account_headroom(self):
            pytest.fail("Damaged checkpoint reached the account meter")

    monkeypatch.setattr(eodhd_cli, "Eodhd", lambda _: NeverMeter())
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["plan-history", *history_args])
    assert capsys.readouterr().err == "archive_body_missing\n"
    with pytest.raises(SystemExit, match="^1$"):
        plan_batch(args, capsys)
    assert capsys.readouterr().err == "archive_body_missing\n"
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, sha256(manifest.read_bytes()).hexdigest())
    assert capsys.readouterr().err == "archive_body_missing\n"
    with pytest.raises(SystemExit, match="^1$"):
        acquire(history_args)
    assert capsys.readouterr().err == "archive_body_missing\n"
    assert archive.path.read_bytes() == original
    assert calls == []


def test_batch_review_pages_missing_and_empty_receipts(tmp_path, capsys, monkeypatch, batch):
    manifest, _, calls, listing = batch
    archive = EodhdArchive(tmp_path)
    monkeypatch.delenv("EODHD_API_KEY")
    args = review_args(tmp_path, manifest, "--limit", "1")
    eodhd_cli.main(args)
    first = json.loads(capsys.readouterr().out)
    assert (first["first_row"], first["last_row"], first["next_row"]) == (1, 1, 2)
    assert (first["verified_receipts"], first["pending"]) == (0, 1)
    assert "price_gaps" not in first
    assert not archive.path.exists()

    at = datetime(2026, 11, 1, tzinfo=UTC)
    request = HistoricalRequest("div", "TEST.US", date(2000, 1, 1), date(2000, 1, 31))
    archive.append(
        parse_response(request, b"[]", at),
        api_key=KEY,
        rights=ArchiveRights("free", at),
        listing_id=listing,
    )
    eodhd_cli.main([*args, "--first-row", "2", "--calendar", "XNYS"])
    second = json.loads(capsys.readouterr().out)
    assert (second["first_row"], second["last_row"], second["next_row"]) == (2, 2, None)
    assert (second["verified_receipts"], second["empty_responses"], second["pending"]) == (1, 1, 0)
    assert second["checked_price_receipts"] == 0
    assert second["price_gaps"] == []
    assert calls == []


@pytest.mark.parametrize(
    ("payload", "missing", "unexpected"),
    [
        (PRICE, 1, 0),
        (PRICE.replace(b"2000-01-03", b"2000-01-01"), 2, 1),
        (b"[]", 2, 0),
        (PRICE[:-1] + b"," + PRICE[1:].replace(b"2000-01-03", b"2000-01-04"), 0, 0),
    ],
)
def test_batch_review_price_sessions(
    tmp_path, capsys, monkeypatch, batch, payload, missing, unexpected
):
    manifest, _, calls, listing = batch
    manifest.write_bytes(manifest.read_bytes().replace(b"2000-01-31,1", b"2000-01-04,1"))
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    request = HistoricalRequest("eod", "TEST.US", date(2000, 1, 1), date(2000, 1, 4))
    archive.append(
        parse_response(request, payload, at),
        api_key=KEY,
        rights=ArchiveRights("free", at),
        listing_id=listing,
    )
    monkeypatch.delenv("EODHD_API_KEY")
    eodhd_cli.main(review_args(tmp_path, manifest, "--calendar", "XNYS"))
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["calendar"] == "XNYS"
    assert report["checked_price_receipts"] == 1
    assert report["pending"] == 1
    assert report["empty_responses"] == int(payload == b"[]")
    assert report["price_gaps"] == (
        [
            {
                "row": 1,
                "expected_sessions": 2,
                "missing_sessions": missing,
                "unexpected_dates": unexpected,
                "premature_price_sessions": 0,
            }
        ]
        if missing or unexpected
        else []
    )
    assert report["research_eligibility"] == "requires_independent_review"
    assert "TEST.US" not in output.out
    assert str(listing) not in output.out
    assert calls == []


def test_batch_review_rejects_changed_scope_and_tampered_receipt(tmp_path, capsys, batch):
    manifest, _, calls, listing = batch
    args = review_args(tmp_path, manifest)
    manifest.write_bytes(manifest.read_bytes().replace(b",2\n", b",3\n"))
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(args)
    assert capsys.readouterr().err == "manifest_digest_mismatch\n"

    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    request = HistoricalRequest("eod", "TEST.US", date(2000, 1, 1), date(2000, 1, 31))
    archive.append(
        parse_response(request, PRICE, at),
        api_key=KEY,
        rights=ArchiveRights("free", at),
        listing_id=listing,
    )
    with closing(sqlite3.connect(archive.path)) as conn, conn:
        conn.execute("UPDATE bodies SET payload=?", (b"private unexpected payload",))
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(review_args(tmp_path, manifest, "--calendar", "XNYS"))
    report = capsys.readouterr()
    assert report.out == ""
    assert report.err == "row_1_archive_digest_mismatch\n"
    assert calls == []


def test_batch_review_uses_pinned_calendars_for_prices_and_actions(tmp_path, capsys, batch):
    manifest, _, calls, us_listing = batch
    ca_listing = uuid4()
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    day = date(2020, 7, 1)
    lines = ["listing_id,symbol,endpoint,start,end,cost_units,calendar"]
    for listing, symbol, calendar in (
        (us_listing, "TEST.US", "XNYS"),
        (ca_listing, "TEST.TO", "XTSE"),
    ):
        for endpoint in ("eod", "div", "splits"):
            venue = calendar if endpoint == "eod" else ""
            lines.append(f"{listing},{symbol},{endpoint},{day},{day},1,{venue}")
            archive.append(
                parse_response(HistoricalRequest(endpoint, symbol, day, day), b"[]", at),
                api_key=KEY,
                rights=ArchiveRights("free", at),
                listing_id=listing,
            )
    manifest.write_text("\n".join(lines) + "\n")
    args = review_args(tmp_path, manifest, "--check-actions")
    eodhd_cli.main(args)
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["calendar"] == "manifest"
    assert report["checked_price_receipts"] == 2
    assert report["price_gaps"] == [
        {
            "row": 1,
            "expected_sessions": 1,
            "missing_sessions": 1,
            "unexpected_dates": 0,
            "premature_price_sessions": 0,
            "calendar": "XNYS",
        }
    ]
    assert [
        (row["row"], row["calendar"], row["expected_sessions"]) for row in report["action_reviews"]
    ] == [(1, "XNYS", 1), (4, "XTSE", 0)]
    assert "TEST.TO" not in output
    assert str(ca_listing) not in output

    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([*args, "--calendar", "XNYS"])
    assert capsys.readouterr().err == "manifest_calendar_override\n"

    manifest.write_text(manifest.read_text().replace(",XTSE", ",XNYS"))
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(args)
    assert capsys.readouterr().err == "manifest_digest_mismatch\n"
    assert calls == []


@pytest.mark.parametrize(
    ("price_calendar", "div_calendar"), [("", ""), ("unknown", ""), ("XNYS", "XTSE")]
)
def test_manifest_calendar_rejected_before_batch_io(capsys, batch, price_calendar, div_calendar):
    manifest, args, calls, listing = batch
    manifest.write_text(
        "listing_id,symbol,endpoint,start,end,cost_units,calendar\n"
        f"{listing},TEST.US,eod,2000-01-01,2000-01-31,1,{price_calendar}\n"
        f"{listing},TEST.US,div,2000-01-01,2000-01-31,1,{div_calendar}\n"
    )
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, sha256(manifest.read_bytes()).hexdigest())
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "invalid_manifest_calendar\n"
    assert calls == []


def test_batch_action_review_uses_exact_manifest_companions(tmp_path, capsys, monkeypatch, batch):
    manifest, _, calls, listing = batch
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    start, end = date(2000, 1, 1), date(2000, 1, 31)

    def save(endpoint, payload, *, through=end):
        return archive.append(
            parse_response(HistoricalRequest(endpoint, "TEST.US", start, through), payload, at),
            api_key=KEY,
            rights=ArchiveRights("free", at),
            listing_id=listing,
        )

    price_id = save("eod", PRICE)
    save("div", b"[]", through=date(2000, 1, 4))
    split_body = b'[{"date":"2000-01-04","split":"4/1"}]'
    split_id = save("splits", split_body)
    monkeypatch.delenv("EODHD_API_KEY")
    options = ("--calendar", "XNYS", "--check-actions", "--limit", "1")
    eodhd_cli.main(review_args(tmp_path, manifest, *options))
    report = json.loads(capsys.readouterr().out)
    assert report["action_reviews"] == [
        {
            "row": 1,
            "missing_action_receipts": {"div": "pending", "splits": "not_in_manifest"},
            "bundle_consistency": "missing_action_receipts",
        }
    ]

    with manifest.open("a") as stream:
        stream.write(f"{listing},TEST.US,splits,2000-01-01,2000-01-31,1\n")
    dividend_id = save("div", b"[]")
    args = review_args(tmp_path, manifest, *options)
    eodhd_cli.main(args)
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["next_row"] == 2
    review = report["action_reviews"][0]
    assert review["row"] == 1
    assert [item["receipt_id"] for item in review["receipts"]] == [
        price_id,
        dividend_id,
        split_id,
    ]
    assert review["receipts"][1]["normalized_rows"] == 0
    assert review["split_sessions_without_price"] == 1
    assert len(review["bundle_sha256"]) == 64
    assert "TEST.US" not in output.out
    assert str(listing) not in output.out

    with closing(sqlite3.connect(archive.path)) as conn, conn:
        conn.execute(
            "UPDATE bodies SET payload=? WHERE digest=?",
            (b"private unexpected payload", sha256(split_body).hexdigest()),
        )
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(args)
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "row_1_archive_digest_mismatch\n"
    assert calls == []


def test_batch_review_receipt_ceiling_freezes_pages_and_companions(tmp_path, capsys, batch):
    manifest, _, calls, listing = batch
    with manifest.open("a") as stream:
        stream.write(f"{listing},TEST.US,splits,2000-01-01,2000-01-31,1\n")
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)

    def save(endpoint, payload, received_at, *, through=date(2000, 1, 31)):
        request = HistoricalRequest(endpoint, "TEST.US", date(2000, 1, 1), through)
        return archive.append(
            parse_response(request, payload, received_at),
            api_key=KEY,
            rights=ArchiveRights("free", received_at),
            listing_id=listing,
        )

    anchor_id = save("div", b"[]", at, through=date(2000, 1, 4))
    price_id = save("eod", PRICE, at)
    dividend_id = save("div", b"[]", at)
    split_id = save("splits", b"[]", at)
    args = review_args(tmp_path, manifest, "--calendar", "XNYS", "--check-actions", "--limit", "1")
    pinned = [*args, "--through-receipt", str(split_id)]
    eodhd_cli.main(pinned)
    first = json.loads(capsys.readouterr().out)
    assert first["through_receipt"] == split_id
    assert first["verified_receipt_ids"] == {"1": price_id}
    assert [row["receipt_id"] for row in first["action_reviews"][0]["receipts"]] == [
        price_id,
        dividend_id,
        split_id,
    ]

    later = at + timedelta(seconds=1)
    new_price = save("eod", b"[]", later)
    new_dividend = save("div", b"[]", later)
    eodhd_cli.main(pinned)
    assert json.loads(capsys.readouterr().out) == first
    eodhd_cli.main([*pinned, "--first-row", str(first["next_row"])])
    assert json.loads(capsys.readouterr().out)["verified_receipt_ids"] == {"2": dividend_id}

    eodhd_cli.main(args)
    latest = json.loads(capsys.readouterr().out)
    assert "through_receipt" not in latest
    assert [row["receipt_id"] for row in latest["action_reviews"][0]["receipts"]] == [
        new_price,
        new_dividend,
        split_id,
    ]
    eodhd_cli.main([*args, "--through-receipt", str(price_id)])
    assert json.loads(capsys.readouterr().out)["action_reviews"] == [
        {
            "row": 1,
            "missing_action_receipts": {"div": "pending", "splits": "pending"},
            "bundle_consistency": "missing_action_receipts",
        }
    ]
    eodhd_cli.main([*args, "--through-receipt", str(anchor_id)])
    pending = json.loads(capsys.readouterr().out)
    assert pending["pending"] == 1
    assert pending["action_reviews"] == [{"row": 1, "bundle_consistency": "price_receipt_pending"}]

    conflicting_request = HistoricalRequest("eod", "TEST.US", date(2000, 1, 1), date(2000, 1, 4))
    archive.append(
        parse_response(conflicting_request, PRICE, later),
        api_key=KEY,
        rights=ArchiveRights("free", later),
        listing_id=ListingId(uuid4()),
    )
    eodhd_cli.main(pinned)
    assert json.loads(capsys.readouterr().out) == first
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(args)
    assert capsys.readouterr().err == "row_1_history_binding_conflict\n"
    assert calls == []


@pytest.mark.parametrize("ceiling", ["0", "1", str(2**63)])
def test_batch_review_requires_existing_receipt_ceiling(tmp_path, capsys, batch, ceiling):
    manifest, _, calls, _ = batch
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(review_args(tmp_path, manifest, "--through-receipt", ceiling))
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "invalid_review_receipt_ceiling\n"
    assert not EodhdArchive(tmp_path).path.exists()
    assert calls == []


@pytest.mark.parametrize(
    "options", [("--check-actions",), ("--check-overlaps",), ("--through-receipt", "1")]
)
def test_batch_revision_review_requires_review_mode_and_ceiling(tmp_path, capsys, batch, options):
    manifest, _, calls, _ = batch
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(review_args(tmp_path, manifest, "--check-revisions", *options))
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "revision_review_requires_actions_or_overlaps_and_receipt_ceiling\n"
    assert not EodhdArchive(tmp_path).path.exists()
    assert calls == []


def test_batch_action_review_requires_calendar_and_unique_scopes(tmp_path, capsys, batch):
    manifest, _, _, _ = batch
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(review_args(tmp_path, manifest, "--check-actions"))
    assert capsys.readouterr().err == "action_review_calendar_required\n"

    manifest.write_bytes(manifest.read_bytes() + manifest.read_bytes().splitlines()[1] + b"\n")
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(review_args(tmp_path, manifest, "--check-actions", "--calendar", "XNYS"))
    assert capsys.readouterr().err == "duplicate_manifest_request\n"
    assert not EodhdArchive(tmp_path).path.exists()


@pytest.mark.parametrize("options", [("--first-row", "0"), ("--first-row", "3"), ("--limit", "51")])
def test_batch_review_rejects_invalid_page(tmp_path, capsys, batch, options):
    manifest, _, _, _ = batch
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(review_args(tmp_path, manifest, *options))
    assert capsys.readouterr().err == "invalid_batch_review_range\n"
    assert not EodhdArchive(tmp_path).path.exists()


@pytest.fixture
def reviewed_bindings(tmp_path, monkeypatch, pilot):
    _, calls, listing = pilot
    monkeypatch.delenv("EODHD_API_KEY")
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    candidate = {
        "Code": "TEST",
        "Name": "Synthetic candidate",
        "Exchange": "Synthetic venue",
        "Type": "Common Stock",
        "Currency": "USD",
    }
    for delisted, candidates in (
        (False, [candidate, {**candidate, "Code": "BAD/PATH"}]),
        (True, [candidate, candidate]),
    ):
        request = HistoricalRequest("exchange-symbol-list", "US", delisted=delisted)
        response = parse_response(request, json.dumps(candidates).encode(), at)
        archive.append(response, api_key=KEY, rights=ArchiveRights("free", at))
    bindings = tmp_path / "bindings.csv"
    args = [
        "--data-dir",
        str(tmp_path),
        "--tier",
        "free",
        "--daily-limit",
        "20",
    ]
    prepare_args = [
        *args,
        "--bindings",
        str(bindings),
        "--eod-units",
        "1",
        "--div-units",
        "2",
        "--splits-units",
        "1",
    ]
    return bindings, prepare_args, args, listing, calls


@pytest.mark.parametrize(
    ("header_suffix", "price_suffix", "action_suffix"),
    [("", "", ""), (",calendar", ",XNYS", ","), (",calendar,price_currency", ",XNYS,CAD", ",,")],
)
def test_prepare_batch_produces_plannable_manifest(
    tmp_path, capsys, reviewed_bindings, header_suffix, price_suffix, action_suffix
):
    bindings, prepare_args, batch_args, listing, calls = reviewed_bindings
    bindings.write_text(
        f"receipt_id,code,listing_id,start,end{header_suffix}\n"
        f"1,TEST,{listing},2000-01-01,2000-01-31{price_suffix}\n"
    )
    eodhd_cli.main(["prepare-batch", *prepare_args, "--confirm"])
    manifest = tmp_path / "prepared.csv"
    output = capsys.readouterr().out
    assert output.splitlines() == [
        f"listing_id,symbol,endpoint,start,end,cost_units{header_suffix}",
        f"{listing},TEST.US,eod,2000-01-01,2000-01-31,1{price_suffix}",
        f"{listing},TEST.US,div,2000-01-01,2000-01-31,2{action_suffix}",
        f"{listing},TEST.US,splits,2000-01-01,2000-01-31,1{action_suffix}",
    ]
    manifest.write_text(output)
    plan = plan_batch([*batch_args, "--manifest", str(manifest)], capsys)
    assert plan["pending"] == 3
    assert plan["estimated_pending_quota_units"] == 4
    assert plan["local_quota_units_reserved"] == 0
    assert calls == []


@pytest.mark.parametrize(
    ("receipt", "code", "error"),
    [
        (1, "OTHER", "inventory_code_missing_or_ambiguous"),
        (2, "TEST", "inventory_code_missing_or_ambiguous"),
        (1, "BAD/PATH", "invalid_request"),
        (3, "TEST", "receipt_not_found"),
        (0, "TEST", "invalid_receipt_id"),
    ],
)
def test_prepare_batch_rejects_unusable_selection(capsys, reviewed_bindings, receipt, code, error):
    bindings, prepare_args, _, listing, calls = reviewed_bindings
    bindings.write_text(
        "receipt_id,code,listing_id,start,end\n"
        f"1,TEST,{listing},1999-01-01,1999-01-31\n"
        f"{receipt},{code},{listing},2000-01-01,2000-01-31\n"
    )
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["prepare-batch", *prepare_args, "--confirm"])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == error + "\n"
    assert calls == []


def test_prepare_batch_requires_confirmation(capsys, reviewed_bindings):
    _, prepare_args, _, _, calls = reviewed_bindings
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["prepare-batch", *prepare_args])
    assert capsys.readouterr().err == "confirmation_required\n"
    assert calls == []


def test_prepare_batch_rejects_unrecognized_binding_calendar(capsys, reviewed_bindings):
    bindings, prepare_args, _, listing, calls = reviewed_bindings
    bindings.write_text(
        "receipt_id,code,listing_id,start,end,calendar\n"
        f"1,TEST,{listing},2000-01-01,2000-01-31,private unsupported venue\n"
    )
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["prepare-batch", *prepare_args, "--confirm"])
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "invalid_bindings_calendar\n"
    assert calls == []


def test_batch_cap_pacing_and_resume(tmp_path, capsys, monkeypatch, batch, advance_clock):
    _, args, calls, _ = batch
    plan = plan_batch(args, capsys)
    digest = plan["manifest_sha256"]
    assert plan["estimated_pending_quota_units"] == 3
    assert not EodhdArchive(tmp_path).path.exists()
    assert calls == []

    run_batch(args, digest, cap="1")
    first = json.loads(capsys.readouterr().out)
    assert first["completed"] == 1
    assert first["pending"] == 1
    assert first["local_quota_units_reserved"] == 1

    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, digest)
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["stop_reason"] == "acquisition_cooldown"
    assert blocked["stopped_row"] == 2

    advance_clock(1.1)
    run_batch(args, digest)
    final = json.loads(capsys.readouterr().out)
    assert final["completed"] == 2
    assert final["empty_responses"] == 1
    assert final["local_quota_units_reserved"] == 3
    assert final["local_quota_units_remaining"] == 17
    monkeypatch.delenv("EODHD_API_KEY")
    run_batch(args, digest)
    assert json.loads(capsys.readouterr().out)["fetched_this_run"] == 0
    assert [request.endpoint for request in calls] == ["eod", "div"]


def test_batch_advances_on_success_and_stops_on_rate_limit(capsys, monkeypatch, batch):
    _, args, calls, _ = batch
    instant = datetime.now(UTC) - timedelta(minutes=3)
    if instant.hour == 23:
        instant -= timedelta(hours=1)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def advance(seconds):
        nonlocal instant
        instant += timedelta(seconds=seconds)

    class Source:
        def account_headroom(self):
            return 20

        def fetch(self, request):
            calls.append(request)
            if request.endpoint == "div":
                raise EodhdRejected("rate_limited")
            return parse_response(request, PRICE, datetime.now(UTC))

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(eodhd_cli, "sleep", advance)
    monkeypatch.setattr(eodhd_cli, "Eodhd", lambda _: Source())
    digest = plan_batch(args, capsys)["manifest_sha256"]
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, digest)
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] == 1
    assert report["estimated_pending_quota_units"] == 2
    assert report["stop_reason"] == "rate_limited"
    assert report["stopped_row"] == 2
    assert report["local_quota_units_reserved"] == 3
    assert datetime.fromisoformat(report["cooldown_until"]) == instant + timedelta(minutes=15)
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("extra_row", "error"),
    [
        ("TEST.US,eod,2000-01-01,2000-01-31,1", "duplicate_manifest_request"),
        ("OTHER.US,splits,2000-01-01,2000-01-31,1", "history_binding_conflict"),
        ("TEST.US/../../x,splits,2000-01-01,2000-01-31,1", "invalid_request"),
        ("TEST.US,splits,2000-01-01,2000-01-31,21", "invalid_quota_budget"),
    ],
)
def test_batch_preflights_every_row_before_acquisition(tmp_path, capsys, batch, extra_row, error):
    manifest, args, calls, listing = batch
    manifest.write_text(f"{manifest.read_text()}{listing},{extra_row}\n")
    digest = sha256(manifest.read_bytes()).hexdigest()
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, digest, cap="1")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == error + "\n"
    assert not EodhdArchive(tmp_path).path.exists()
    assert calls == []


def test_changed_manifest_requires_new_review(tmp_path, capsys, batch):
    manifest, args, calls, _ = batch
    digest = plan_batch(args, capsys)["manifest_sha256"]
    manifest.write_text(manifest.read_text().replace(",2\n", ",3\n"))
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, digest)
    assert capsys.readouterr().err == "manifest_digest_mismatch\n"
    assert not EodhdArchive(tmp_path).path.exists()
    assert calls == []


def test_batch_stops_before_over_budget_request(capsys, monkeypatch, batch):
    _, args, calls, _ = batch
    args = [*args, "--daily-limit", "2"]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2001, 1, 1, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    digest = plan_batch(args, capsys)["manifest_sha256"]
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, digest)
    report = json.loads(capsys.readouterr().out)
    assert report["stop_reason"] == "daily_quota_exhausted"
    assert report["local_quota_units_reserved"] == 1
    assert report["pending"] == 1
    assert len(calls) == 1


def test_batch_wait_crossing_midnight_requires_resuming(tmp_path, capsys, monkeypatch, batch):
    _, args, calls, _ = batch
    midnight = datetime(2026, 12, 1, tzinfo=UTC)
    instant = midnight - timedelta(seconds=1)
    meter_calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def advance(seconds):
        nonlocal instant
        instant += timedelta(seconds=seconds)

    class Source:
        def account_headroom(self):
            meter_calls.append(instant)
            return 20

        def fetch(self, request):
            calls.append(request)
            return parse_response(request, PRICE if request.endpoint == "eod" else b"[]", instant)

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(eodhd_cli, "sleep", advance)
    monkeypatch.setattr(eodhd_cli, "Eodhd", lambda _: Source())
    digest = plan_batch(args, capsys)["manifest_sha256"]
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, digest)
    report = json.loads(capsys.readouterr().out)
    assert report["stop_reason"] == "quota_day_changed"
    assert report["stopped_row"] == 2
    assert report["completed"] == report["pending"] == 1
    archive = EodhdArchive(tmp_path)
    assert archive.quota_status(midnight)[0] == 0
    assert len(meter_calls) == len(calls) == 1

    run_batch(args, digest)
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["completed"] == 2
    assert resumed["fetched_this_run"] == 1
    assert resumed["local_quota_units_reserved"] == 2
    assert [request.endpoint for request in calls] == ["eod", "div"]


@pytest.mark.parametrize(
    ("case", "status", "compared", "mismatched", "window_status"),
    [
        ("match", "matched", 2, 0, "matched"),
        ("at_close", "matched", 2, 0, "matched"),
        ("before_close", "price_received_before_close", 0, 0, "not_compared"),
        ("early_empty_dividends", "action_receipt_before_window_close", 0, 0, "not_compared"),
        ("early_empty_splits", "action_receipt_before_window_close", 0, 0, "not_compared"),
        ("tolerance_boundary", "matched", 2, 0, "matched"),
        ("adjusted_revision", "adjustment_mismatch", 2, 1, "adjustment_mismatch"),
        ("compounded_drift", "matched", 2, 0, "adjustment_mismatch"),
        ("temporary_drift", "matched", 3, 0, "matched"),
        ("interior_increase", "matched", 3, 0, "matched"),
        ("interior_decrease", "matched", 3, 0, "matched"),
        ("offsetting_errors", "adjustment_mismatch", 2, 2, "matched"),
        ("window_boundary", "adjustment_mismatch", 2, 1, "matched"),
        ("rounded_boundary", "adjustment_mismatch", 2, 2, "indeterminate"),
        ("path_boundary", "adjustment_mismatch", 2, 1, "indeterminate"),
        ("uncertain_match", "matched", 2, 0, "indeterminate"),
        ("missing_price", "price_session_mismatch", 0, 0, "not_compared"),
        ("missing_cash", "missing_unadjusted_dividend", 0, 0, "not_compared"),
        ("zero_cash", "nonpositive_unadjusted_dividend", 0, 0, "not_compared"),
        ("negative_cash", "nonpositive_unadjusted_dividend", 0, 0, "not_compared"),
        ("wrong_currency", "dividend_currency_mismatch", 0, 0, "not_compared"),
        ("unknown_currency", "dividend_currency_mismatch", 0, 0, "not_compared"),
        ("duplicate_split", "ambiguous_action_rows", 0, 0, "not_compared"),
        ("same_date", "split_and_dividend_same_session", 0, 0, "not_compared"),
    ],
)
def test_review_history_adjustment_check(
    tmp_path, capsys, case, status, compared, mismatched, window_status
):
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 1, tzinfo=UTC)
    if case in ("at_close", "before_close", "early_empty_dividends", "early_empty_splits"):
        at = datetime(2000, 1, 5, 21, tzinfo=UTC)
        if case == "before_close":
            at -= timedelta(microseconds=1)
    listing = ListingId(uuid4())
    four_sessions = case in ("temporary_drift", "interior_increase", "interior_decrease")
    end = date(2000, 1, 6 if four_sessions else 5)

    def save(endpoint, rows, *, indent=None, received_at=None):
        request = HistoricalRequest(endpoint, "TEST.US", date(2000, 1, 3), end)
        captured_at = at if received_at is None else received_at
        return archive.append(
            parse_response(request, json.dumps(rows, indent=indent).encode(), captured_at),
            api_key=KEY,
            rights=ArchiveRights("free", captured_at),
            listing_id=listing,
        )

    last_adjusted = {
        "adjusted_revision": 121,
        "tolerance_boundary": 120.1,
        "compounded_drift": 119.82,
        "temporary_drift": 119.91,
        "interior_increase": 119.916,
        "interior_decrease": 120.084,
    }.get(case, 120)
    middle_adjusted = {
        "compounded_drift": 99.925,
        "offsetting_errors": 99.8,
        "rounded_boundary": 99,
        "path_boundary": 99.99,
        "uncertain_match": 99.95,
        "temporary_drift": 99.925,
        "interior_increase": 100.07,
        "interior_decrease": 99.93,
    }.get(case, 100)
    boundary_cases = ("window_boundary", "rounded_boundary", "path_boundary", "uncertain_match")
    last_close = 2.753 if case in boundary_cases else 2.75
    middle_close = 2.5
    # Without the action check, both unsupported amounts would reconcile exactly.
    if case in ("early_empty_dividends", "zero_cash"):
        last_close = 3
    elif case == "negative_cash":
        last_close = 3.125
    elif case == "early_empty_splits":
        middle_close, last_close = 10, 11.75
    extra_session = [("2000-01-05", 2.5, 99.85 if case == "temporary_drift" else 100)]
    prices = [
        {
            "date": day,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "adjusted_close": adjusted,
            "volume": 100,
        }
        for day, close, adjusted in (
            (end.isoformat(), last_close, last_adjusted),
            ("2000-01-03", 10, 100),
            ("2000-01-04", middle_close, middle_adjusted),
            *(extra_session if four_sessions else []),
        )
        if case != "missing_price" or day != "2000-01-04"
    ]
    dividend = {
        "date": "2000-01-04" if case == "same_date" else end.isoformat(),
        "currency": {"wrong_currency": "CAD", "unknown_currency": None}.get(case, "USD"),
        "unadjustedValue": {
            "missing_cash": None,
            "zero_cash": 0,
            "negative_cash": -0.125,
        }.get(case, 0.25),
        "value": 0.0625,
    }
    split = {"date": "2000-01-04", "split": "4/1"}
    price_id = save("eod", prices)
    early_times = {}
    if case == "early_empty_dividends":
        early_times["div"] = at - timedelta(days=1)
    elif case == "early_empty_splits":
        early_times["splits"] = at - timedelta(microseconds=1)
    dividend_id = save(
        "div", [] if "div" in early_times else [dividend], received_at=early_times.get("div")
    )
    split_rows = [split, split] if case == "duplicate_split" else [split]
    split_id = save(
        "splits",
        [] if "splits" in early_times else split_rows,
        received_at=early_times.get("splits"),
    )
    args = [
        "review-history",
        "--data-dir",
        str(tmp_path),
        "--calendar",
        "XNYS",
        "--price-receipt",
        str(price_id),
        "--dividend-receipt",
        str(dividend_id),
        "--split-receipt",
        str(split_id),
    ]
    eodhd_cli.main(args)
    baseline = json.loads(capsys.readouterr().out)
    assert "adjustment_check" not in baseline
    assert baseline["bundle_consistency"] == "price_currency_required"
    assert baseline["premature_price_sessions"] == int(case == "before_close")
    expected_early = ["div", "splits"] if case == "before_close" else list(early_times)
    assert baseline["premature_action_endpoints"] == expected_early
    eodhd_cli.main([*args, "--price-currency", "USD"])
    report = json.loads(capsys.readouterr().out)
    adjustment = report.pop("adjustment_check")
    subwindow_mismatches = {
        "temporary_drift",
        "interior_increase",
        "interior_decrease",
        "offsetting_errors",
        "rounded_boundary",
    }
    assert adjustment == {
        "method": "gross_ex_date_close_v2",
        "price_currency": "USD",
        "tolerance_basis_points": 10,
        "status": status,
        "compared_intervals": compared,
        "mismatched_intervals": mismatched,
        "window_status": window_status,
        "path_status": (
            "adjustment_mismatch"
            if case in ("temporary_drift", "offsetting_errors", "rounded_boundary")
            else window_status
        ),
        "subwindow_status": (
            "adjustment_mismatch" if case in subwindow_mismatches else window_status
        ),
    }
    consistency = {
        "match": "observations_match",
        "at_close": "observations_match",
        "tolerance_boundary": "observations_match",
        "adjusted_revision": "adjustment_mismatch",
        "compounded_drift": "adjustment_mismatch",
        "temporary_drift": "adjustment_mismatch",
        "interior_increase": "adjustment_mismatch",
        "interior_decrease": "adjustment_mismatch",
        "offsetting_errors": "adjustment_mismatch",
        "window_boundary": "adjustment_mismatch",
        "rounded_boundary": "adjustment_mismatch",
        "path_boundary": "adjustment_mismatch",
        "uncertain_match": "indeterminate",
    }.get(case, "comparison_blocked")
    assert report == {**baseline, "bundle_consistency": consistency}
    assert report["research_eligibility"] == "requires_independent_review"
    # Exclude only the expected timestamp fields when scanning for private row dates.
    receipts_without_timestamps = []
    assert len(report["receipts"]) == 3
    for receipt in report["receipts"]:
        receipt_copy = receipt.copy()
        assert (
            receipt_copy.pop("received_at")
            == early_times.get(receipt_copy["endpoint"], at).isoformat()
        )
        receipts_without_timestamps.append(receipt_copy)
    private_values = ("TEST.US", str(listing), "2000-01-05", end.isoformat(), "0.0625")
    sanitized_report = {**report, "receipts": receipts_without_timestamps}
    report_without_timestamps = json.dumps({**sanitized_report, "adjustment_check": adjustment})
    for private_value in private_values:
        assert private_value not in report_without_timestamps

    manifest = tmp_path / "scope.csv"
    manifest.write_text(
        "listing_id,symbol,endpoint,start,end,cost_units,calendar,price_currency\n"
        f"{listing},TEST.US,eod,2000-01-03,{end},1,XNYS,USD\n"
        f"{listing},TEST.US,div,2000-01-03,{end},1,,\n"
        f"{listing},TEST.US,splits,2000-01-03,{end},1,,\n"
    )
    batch_args = review_args(tmp_path, manifest, "--limit", "1", "--through-receipt", str(split_id))
    if case == "match":
        # This superseding capture must not enter the comparison on a pinned page.
        at += timedelta(seconds=1)
        revised_dividend_id = save("div", [{**dividend, "currency": "CAD"}])
    eodhd_cli.main(batch_args)
    assert "action_reviews" not in json.loads(capsys.readouterr().out)
    eodhd_cli.main([*batch_args, "--check-actions"])
    batch_report = json.loads(capsys.readouterr().out)
    assert batch_report["action_reviews"] == [{"row": 1, **report, "adjustment_check": adjustment}]
    assert batch_report["verified_receipt_ids"] == {"1": price_id}
    assert batch_report["next_row"] == 2
    if case == "before_close":
        assert batch_report["price_gaps"] == [
            {
                "row": 1,
                "calendar": "XNYS",
                "expected_sessions": 3,
                "missing_sessions": 0,
                "unexpected_dates": 0,
                "premature_price_sessions": 1,
            }
        ]
    elif case == "at_close":
        assert batch_report["price_gaps"] == []
    batch_report_without_timestamps = json.dumps(
        {
            **batch_report,
            "action_reviews": [{**sanitized_report, "row": 1, "adjustment_check": adjustment}],
        }
    )
    for private_value in private_values:
        assert private_value not in batch_report_without_timestamps

    if case == "match":
        revision_options = ("--check-actions", "--check-revisions")
        eodhd_cli.main([*batch_args, *revision_options])
        pinned_bundle = json.loads(capsys.readouterr().out)["action_reviews"][0]
        assert pinned_bundle == {
            **batch_report["action_reviews"][0],
            "revision_check": {
                "status": "no_differing_payload_found",
                "alternative_receipt_ids": {},
            },
        }
        exact_args = [*args, "--price-currency", "USD", "--through-receipt"]
        eodhd_cli.main([*exact_args, str(split_id)])
        original = json.loads(capsys.readouterr().out)
        expected = {key: value for key, value in pinned_bundle.items() if key != "row"}
        assert original == {**expected, "through_receipt": split_id}

        eodhd_cli.main([*exact_args, str(revised_dividend_id)])
        exact_output = capsys.readouterr().out
        exact_revision = json.loads(exact_output)
        assert exact_revision["bundle_sha256"] == original["bundle_sha256"]
        assert exact_revision["receipts"] == original["receipts"]
        assert exact_revision["through_receipt"] == revised_dividend_id
        assert exact_revision["bundle_consistency"] == "revision_quarantined"
        assert exact_revision["revision_check"]["alternative_receipt_ids"] == {
            "div": revised_dividend_id
        }
        assert "adjustment_check" not in exact_revision
        for private_value in ("TEST.US", str(listing), "0.0625"):
            assert private_value not in exact_output

        for invalid in (0, dividend_id, revised_dividend_id + 1, 2**63):
            with pytest.raises(SystemExit, match="^1$"):
                eodhd_cli.main([*exact_args, str(invalid)])
            failure = capsys.readouterr()
            assert failure.out == ""
            assert failure.err == "invalid_history_revision_ceiling\n"

        # A later identical capture must not mask the older differing body.
        at += timedelta(seconds=1)
        repeated_dividend_id = save("div", [{**dividend, "currency": "CAD"}])
        assert repeated_dividend_id > revised_dividend_id
        eodhd_cli.main(
            review_args(
                tmp_path,
                manifest,
                *revision_options,
                "--through-receipt",
                str(repeated_dividend_id),
            )
        )
        quarantined_output = capsys.readouterr().out
        quarantined = json.loads(quarantined_output)["action_reviews"][0]
        assert quarantined["revision_check"] == {
            "status": "different_payloads",
            "alternative_receipt_ids": {"div": dividend_id},
        }
        assert quarantined["receipts"][1]["receipt_id"] == repeated_dividend_id
        assert quarantined["revision_comparisons"] == {
            "div": {
                "status": "normalized_rows_differ",
                "rows_added_in_selected": 1,
                "rows_removed_in_selected": 1,
            }
        }
        assert "adjustment_check" not in quarantined
        assert quarantined["bundle_consistency"] == "revision_quarantined"
        for private_value in ("TEST.US", str(listing), "2000-01-05", "0.0625"):
            assert private_value not in quarantined_output

        manifest.write_text(manifest.read_text().replace(",USD\n", ",CAD\n"))
        with pytest.raises(SystemExit, match="^1$"):
            eodhd_cli.main([*batch_args, "--check-actions"])
        assert capsys.readouterr().err == "manifest_digest_mismatch\n"

        eodhd_cli.main(review_args(tmp_path, manifest, "--check-actions"))
        revised = json.loads(capsys.readouterr().out)["action_reviews"][0]["adjustment_check"]
        assert revised == {**adjustment, "price_currency": "CAD"}

        manifest.write_text(manifest.read_text().replace(",CAD\n", ",\n"))
        eodhd_cli.main(review_args(tmp_path, manifest, "--check-actions"))
        assert "adjustment_check" not in json.loads(capsys.readouterr().out)["action_reviews"][0]

        manifest.write_text(manifest.read_text().replace(",XNYS,\n", ",XNYS,CAD\n"))
        at += timedelta(seconds=1)
        reformatted_id = save("div", [{**dividend, "currency": "CAD"}], indent=2)
        revision_args = review_args(
            tmp_path, manifest, *revision_options, "--through-receipt", str(reformatted_id)
        )
        eodhd_cli.main(revision_args)
        reformatted = json.loads(capsys.readouterr().out)["action_reviews"][0]
        assert reformatted["revision_check"] == {
            "status": "different_payloads",
            "alternative_receipt_ids": {"div": repeated_dividend_id},
        }
        assert reformatted["revision_comparisons"] == {
            "div": {
                "status": "normalized_rows_match",
                "rows_added_in_selected": 0,
                "rows_removed_in_selected": 0,
            }
        }
        assert "adjustment_check" not in reformatted
        assert reformatted["bundle_consistency"] == "revision_quarantined"

        assert reformatted["additional_revision_comparisons"] == {
            "div": [
                {
                    "receipt_id": dividend_id,
                    "status": "normalized_rows_differ",
                    "rows_added_in_selected": 1,
                    "rows_removed_in_selected": 1,
                }
            ]
        }
        assert "revision_search_truncated_endpoints" not in reformatted

        later_ids = []
        for indent in (3, 4, 5, 6):
            at += timedelta(seconds=1)
            later_ids.append(save("div", [{**dividend, "currency": "CAD"}], indent=indent))
        eodhd_cli.main(
            review_args(
                tmp_path, manifest, *revision_options, "--through-receipt", str(later_ids[-1])
            )
        )
        truncated = json.loads(capsys.readouterr().out)["action_reviews"][0]
        assert truncated["revision_search_truncated_endpoints"] == ["div"]
        assert truncated["revision_check"]["alternative_receipt_ids"] == {"div": later_ids[2]}
        assert [
            row["receipt_id"] for row in truncated["additional_revision_comparisons"]["div"]
        ] == [later_ids[1], later_ids[0]]
        assert "adjustment_check" not in truncated

        eodhd_cli.main(revision_args)
        assert json.loads(capsys.readouterr().out)["action_reviews"][0] == reformatted
        eodhd_cli.main([*exact_args, str(split_id)])
        assert json.loads(capsys.readouterr().out) == original

        for corrupt_id in (repeated_dividend_id, dividend_id):
            candidate = archive.read(corrupt_id)
            assert candidate is not None
            with closing(sqlite3.connect(archive.path)) as conn, conn:
                conn.execute(
                    "UPDATE bodies SET payload=? WHERE digest=?",
                    (b"synthetic private corrupt content", candidate.digest),
                )
            with pytest.raises(SystemExit, match="^1$"):
                eodhd_cli.main(revision_args)
            output = capsys.readouterr()
            assert output.out == ""
            assert output.err == "row_1_archive_digest_mismatch\n"
            with closing(sqlite3.connect(archive.path)) as conn, conn:
                conn.execute(
                    "UPDATE bodies SET payload=? WHERE digest=?",
                    (candidate.payload, candidate.digest),
                )


@pytest.mark.parametrize(("price", "action"), [("usd", ""), ("USD", "CAD"), ("PRIVATE!", "")])
def test_manifest_rejects_invalid_price_currency(capsys, batch, price, action):
    manifest, args, calls, listing = batch
    manifest.write_text(
        "listing_id,symbol,endpoint,start,end,cost_units,calendar,price_currency\n"
        f"{listing},TEST.US,eod,2000-01-01,2000-01-31,1,XNYS,{price}\n"
        f"{listing},TEST.US,div,2000-01-01,2000-01-31,1,,{action}\n"
    )
    with pytest.raises(SystemExit, match="^1$"):
        run_batch(args, sha256(manifest.read_bytes()).hexdigest())
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "invalid_manifest_price_currency\n"
    assert calls == []


def test_prepare_batch_rejects_invalid_price_currency(capsys, reviewed_bindings):
    bindings, prepare_args, _, listing, calls = reviewed_bindings
    bindings.write_text(
        "receipt_id,code,listing_id,start,end,calendar,price_currency\n"
        f"1,TEST,{listing},2000-01-01,2000-01-31,XNYS,PRIVATE!\n"
    )
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["prepare-batch", *prepare_args, "--confirm"])
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "invalid_bindings_price_currency\n"
    assert calls == []


@pytest.fixture
def overlap_receipts(tmp_path):
    archive = EodhdArchive(tmp_path)
    listing = ListingId(uuid4())
    at = datetime(2026, 11, 1, tzinfo=UTC)

    def save(
        start, end, rows, *, endpoint="eod", symbol="TEST.US", listing_id=listing, received_at=at
    ):
        request = HistoricalRequest(
            endpoint, symbol, date.fromisoformat(start), date.fromisoformat(end)
        )
        return archive.append(
            parse_response(request, json.dumps(rows).encode(), received_at),
            api_key=KEY,
            rights=ArchiveRights("free", received_at),
            listing_id=listing_id,
        )

    def args(left, right):
        return [
            "review-overlap",
            "--data-dir",
            str(tmp_path),
            "--calendar",
            "XNYS",
            "--left-receipt",
            str(left),
            "--right-receipt",
            str(right),
        ]

    return archive, save, args


def test_batch_overlap_is_pinned_across_pages(tmp_path, overlap_receipts, capsys):
    archive, save, _ = overlap_receipts
    left_day, right_day, end = "2000-01-03", "2000-01-04", "2000-01-06"
    [price] = json.loads(PRICE)
    price["date"] = right_day
    earlier = save(left_day, "2000-01-05", [{**price, "volume": 102}])
    right = save(right_day, end, [price])
    nearest = save("2000-01-01", right_day, [{**price, "volume": 101}])
    capture = archive.read(nearest)
    assert capture is not None
    listing = capture.listing_id
    assert listing is not None
    manifest = tmp_path / "overlap.csv"
    manifest.write_text(
        "listing_id,symbol,endpoint,start,end,cost_units\n"
        f"{listing},TEST.US,eod,{left_day},2000-01-05,1\n"
        f"{listing},TEST.US,eod,2000-01-01,{right_day},1\n"
        f"{listing},TEST.US,eod,{right_day},{end},1\n"
    )
    args = review_args(tmp_path, manifest, "--first-row", "3", "--limit", "1", "--check-overlaps")
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([*args, "--calendar", "XNYS"])
    assert capsys.readouterr().err == "overlap_review_requires_receipt_ceiling\n"
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([*args, "--through-receipt", str(right)])
    assert capsys.readouterr().err == "overlap_review_calendar_required\n"
    args.extend(["--calendar", "XNYS", "--through-receipt"])
    eodhd_cli.main([*args, str(earlier)])
    pending = json.loads(capsys.readouterr().out)
    assert pending["pending"] == 1
    assert pending["verified_receipt_ids"] == {}
    assert pending["overlap_reviews"] == [
        {
            "row": 3,
            "prior_row": 2,
            "status": "current_receipt_pending",
            "next_prior_before": 2,
        }
    ]
    eodhd_cli.main([*args, str(earlier), "--overlap-prior-before", "2"])
    assert json.loads(capsys.readouterr().out)["overlap_reviews"] == [
        {"row": 3, "prior_row": 1, "status": "current_receipt_pending"}
    ]
    eodhd_cli.main([*args, str(right)])
    assert json.loads(capsys.readouterr().out)["overlap_reviews"] == [
        {
            "row": 3,
            "prior_row": 2,
            "status": "prior_receipt_pending",
            "next_prior_before": 2,
        }
    ]
    save(left_day, "2000-01-05", [price], received_at=datetime(2026, 11, 2, tzinfo=UTC))
    resume = [*args, str(right), "--overlap-prior-before", "2"]
    eodhd_cli.main(resume)
    [resumed] = json.loads(capsys.readouterr().out)["overlap_reviews"]
    assert resumed["receipt_ids"] == [earlier, right]
    assert resumed["overlap_verdict"] == "observations_differ"
    assert resumed["different_ohlcv_rows"] == 1
    assert "next_prior_before" not in resumed
    for options in (
        ["--overlap-prior-before", "0"],
        ["--overlap-prior-before", "3"],
        ["--overlap-prior-before", "2", "--limit", "2"],
    ):
        with pytest.raises(SystemExit, match="^1$"):
            eodhd_cli.main([*args, str(right), *options])
        assert capsys.readouterr().err == "invalid_overlap_prior_cursor\n"

    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([option for option in resume if option != "--check-overlaps"])
    assert capsys.readouterr().err == "invalid_overlap_prior_cursor\n"

    eodhd_cli.main([*args, str(nearest)])
    output = capsys.readouterr()
    [review] = json.loads(output.out)["overlap_reviews"]
    assert review["receipt_ids"] == [nearest, right]
    assert review["prior_row"] == 2
    assert review["next_prior_before"] == 2
    assert review["status"] == "reviewed"
    assert review["overlap_verdict"] == "observations_differ"
    assert review["expected_sessions"] == 1
    assert review["missing_price_sessions"] == [0, 0]
    assert review["compared_ohlcv_rows"] == 1
    assert review["different_ohlcv_rows"] == 1
    assert review["compared_adjusted_intervals"] == 0
    assert "TEST.US" not in output.out
    assert listing not in output.out
    assert not output.err
    with closing(sqlite3.connect(archive.path)) as conn, conn:
        conn.execute(
            "UPDATE bodies SET payload=? WHERE digest=?",
            (b"synthetic corrupt evidence", capture.digest),
        )
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([*args, str(nearest)])
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "row_3_archive_digest_mismatch\n"


def test_batch_overlap_revision_screen_is_pinned(tmp_path, overlap_receipts, capsys):
    archive, save, _ = overlap_receipts
    left_scope = ("2000-01-03", "2000-01-05")
    right_scope = ("2000-01-04", "2000-01-06")
    at = datetime(2026, 11, 2, tzinfo=UTC)
    left_revision = save(*left_scope, [{"date": "2000-01-03", "split": "4/1"}], endpoint="splits")
    left = save(*left_scope, [], endpoint="splits", received_at=at)
    right = save(*right_scope, [], endpoint="splits", received_at=at)
    capture = archive.read(left)
    assert capture is not None and capture.listing_id is not None
    manifest = tmp_path / "overlap.csv"
    manifest.write_text(
        "listing_id,symbol,endpoint,start,end,cost_units\n"
        f"{capture.listing_id},TEST.US,splits,{','.join(left_scope)},1\n"
        f"{capture.listing_id},TEST.US,splits,{','.join(right_scope)},1\n"
    )
    args = review_args(
        tmp_path, manifest, "--first-row", "2", "--calendar", "XNYS", "--check-overlaps"
    )
    pinned = [*args, "--through-receipt", str(right)]
    eodhd_cli.main(pinned)
    [review] = json.loads(capsys.readouterr().out)["overlap_reviews"]
    assert review["overlap_verdict"] == "observations_match"
    assert review["receipt_ids"] == [left, right]

    eodhd_cli.main([*pinned, "--check-revisions"])
    first = json.loads(capsys.readouterr().out)
    assert first["overlap_reviews"] == [
        {
            "row": 2,
            "prior_row": 1,
            "status": "revision_quarantined",
            "receipt_ids": [left, right],
            "alternative_receipt_ids": {"prior": left_revision},
        }
    ]
    later = save(
        *right_scope,
        [{"date": "2000-01-06", "split": "3/1"}],
        endpoint="splits",
        received_at=at + timedelta(days=1),
    )
    before = archive.path.read_bytes()
    eodhd_cli.main([*pinned, "--check-revisions"])
    assert json.loads(capsys.readouterr().out) == first
    eodhd_cli.main([*args, "--through-receipt", str(later), "--check-revisions"])
    output = capsys.readouterr()
    [review] = json.loads(output.out)["overlap_reviews"]
    assert review["status"] == "revision_quarantined"
    assert review["receipt_ids"] == [left, later]
    assert review["alternative_receipt_ids"] == {"prior": left_revision, "current": right}
    assert "overlap_verdict" not in review
    assert "TEST.US" not in output.out and capture.listing_id not in output.out
    assert archive.path.read_bytes() == before

    revision = archive.read(left_revision)
    assert revision is not None
    with closing(sqlite3.connect(archive.path)) as conn, conn:
        conn.execute("UPDATE bodies SET payload=? WHERE digest=?", (b"corrupt", revision.digest))
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([*pinned, "--check-revisions"])
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "row_2_archive_digest_mismatch\n"


@pytest.mark.parametrize("right_calendar", ["XNYS", "XTSE"])
def test_batch_action_overlaps_use_exact_price_calendars(
    tmp_path, overlap_receipts, capsys, right_calendar
):
    archive, save, _ = overlap_receipts
    left = save("2000-01-03", "2000-01-05", [], endpoint="splits")
    right = save("2000-01-04", "2000-01-06", [], endpoint="splits")
    capture = archive.read(right)
    assert capture is not None
    listing = capture.listing_id
    manifest = tmp_path / "overlap.csv"
    manifest.write_text(
        "listing_id,symbol,endpoint,start,end,cost_units,calendar\n"
        f"{listing},TEST.US,splits,2000-01-03,2000-01-05,1,\n"
        f"{listing},TEST.US,eod,2000-01-03,2000-01-05,1,XNYS\n"
        f"{listing},TEST.US,eod,2000-01-04,2000-01-06,1,{right_calendar}\n"
        f"{listing},TEST.US,splits,2000-01-04,2000-01-06,1,\n"
    )
    eodhd_cli.main(
        review_args(
            tmp_path,
            manifest,
            "--first-row",
            "4",
            "--limit",
            "1",
            "--check-overlaps",
            "--through-receipt",
            str(right),
        )
    )
    [review] = json.loads(capsys.readouterr().out)["overlap_reviews"]
    assert (review["prior_row"], review["row"]) == (1, 4)
    if right_calendar == "XNYS":
        assert review["receipt_ids"] == [left, right]
        assert review["overlap_verdict"] == "observations_match"
        assert review["action_comparison_status"] == "observed_rows_comparable"
        assert review["expected_sessions"] == 2
    else:
        assert review == {
            "row": 4,
            "prior_row": 1,
            "status": "overlap_calendar_unavailable_or_mismatched",
        }


@pytest.mark.parametrize("endpoint", ["eod", "div", "splits"])
@pytest.mark.parametrize("prior_currency", ["CAD", "USD", ""])
def test_batch_overlap_respects_reviewed_price_currency(
    tmp_path, overlap_receipts, capsys, endpoint, prior_currency
):
    archive, save, _ = overlap_receipts
    earlier_start, prior_start, current_start = "2000-01-03", "2000-01-04", "2000-01-05"
    end = "2000-01-07"
    [price] = json.loads(PRICE)
    prices = [{**price, "date": day} for day in (current_start, "2000-01-06", end)]
    dividends = [{"date": current_start, "currency": "CAD", "value": 2, "unadjustedValue": 1}]
    rows = {"eod": prices, "div": dividends, "splits": []}[endpoint]
    earlier = save(earlier_start, end, rows, endpoint=endpoint)
    save(prior_start, end, rows, endpoint=endpoint)
    current = save(current_start, end, rows, endpoint=endpoint)
    capture = archive.read(current)
    assert capture is not None
    listing = capture.listing_id
    assert listing is not None
    manifest = tmp_path / "overlap-currencies.csv"
    content = "listing_id,symbol,endpoint,start,end,cost_units,calendar,price_currency\n"
    for start, currency in (
        (earlier_start, "USD"),
        (prior_start, prior_currency),
        (current_start, "USD"),
    ):
        content += f"{listing},TEST.US,eod,{start},{end},1,XNYS,{currency}\n"
        if endpoint != "eod":
            content += f"{listing},TEST.US,{endpoint},{start},{end},1,,\n"
    manifest.write_text(content)
    current_row, prior_row = (3, 2) if endpoint == "eod" else (6, 4)
    args = review_args(
        tmp_path,
        manifest,
        "--first-row",
        str(current_row),
        "--limit",
        "1",
        "--check-overlaps",
        "--through-receipt",
        str(current),
    )
    eodhd_cli.main(args)
    output = capsys.readouterr()
    [review] = json.loads(output.out)["overlap_reviews"]
    assert review["next_prior_before"] == prior_row
    assert "CAD" not in output.out
    assert "TEST.US" not in output.out
    assert listing not in output.out
    assert not output.err
    if prior_currency == "CAD":
        assert review == {
            "row": current_row,
            "prior_row": prior_row,
            "status": "overlap_price_currency_mismatch",
            "next_prior_before": prior_row,
        }
    else:
        assert review["status"] == "reviewed"
        assert review["overlap_verdict"] == (
            "unsupported_actions" if endpoint == "div" else "observations_match"
        )
    eodhd_cli.main([*args, "--overlap-prior-before", str(prior_row)])
    [resumed] = json.loads(capsys.readouterr().out)["overlap_reviews"]
    assert resumed["receipt_ids"] == [earlier, current]
    if endpoint == "div":
        assert resumed["overlap_verdict"] == "unsupported_actions"
        assert resumed["dividend_input_issue"] == "dividend_currency_mismatch"
    else:
        assert resumed["overlap_verdict"] == "observations_match"
    assert "next_prior_before" not in resumed


@pytest.mark.parametrize(
    ("middle", "last", "ohlcv_changes", "compared", "adjusted_changes", "verdict"),
    [
        (20, 30, 0, 2, 0, "observations_match"),
        (20, 31, 0, 2, 1, "observations_differ"),
        (20, 31, 1, 2, 1, "observations_differ"),
        (None, 30, 1, 0, 0, "observations_differ"),
        (None, 30, 0, 0, 0, "incomplete_coverage"),
    ],
)
def test_overlap_price_comparison(
    overlap_receipts, capsys, middle, last, ohlcv_changes, compared, adjusted_changes, verdict
):
    _, save, args = overlap_receipts

    def price(day, adjusted, close=100):
        return {
            "date": day,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "adjusted_close": adjusted,
            "volume": 100,
        }

    left = save(
        "2000-01-03",
        "2000-01-06",
        [price(f"2000-01-0{day}", i) for day, i in [(3, 4), (4, 5), (5, 10), (6, 15)]],
    )
    right_rows = [(4, 10, 100), (5, middle, 100), (6, last, 100 + ohlcv_changes)]
    right = save(
        "2000-01-04",
        "2000-01-07",
        [
            price(f"2000-01-0{day}", adjusted, close)
            for day, adjusted, close in right_rows
            if adjusted is not None
        ],
    )
    eodhd_cli.main(args(left, right))
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["receipt_ids"] == [left, right]
    assert result["overlap_start"] == "2000-01-04"
    assert result["overlap_end"] == "2000-01-06"
    assert result["expected_sessions"] == 3
    assert result["missing_price_sessions"] == [0, int(middle is None)]
    assert result["unexpected_price_dates"] == [0, 0]
    assert result["premature_price_sessions"] == [0, 0]
    assert result["compared_ohlcv_rows"] == 3 - int(middle is None)
    assert result["different_ohlcv_rows"] == ohlcv_changes
    assert result["compared_adjusted_intervals"] == compared
    assert result["different_adjusted_intervals"] == adjusted_changes
    assert result["overlap_verdict"] == verdict
    assert "TEST.US" not in output.out
    assert '"adjusted_close"' not in output.out
    assert not output.err


@pytest.mark.parametrize(
    ("end", "off_session_row", "verdict"),
    [
        ("2020-11-27", False, "no_return_intervals"),
        ("2020-11-28", True, "incomplete_coverage"),
    ],
)
def test_price_overlap_without_return_intervals(
    overlap_receipts, capsys, end, off_session_row, verdict
):
    _, save, args = overlap_receipts
    [price] = json.loads(PRICE)
    price["date"] = "2020-11-27"
    left_rows = [price, {**price, "date": "2020-11-28"}] if off_session_row else [price]
    left = save("2020-11-27", end, left_rows)
    right = save("2020-11-27", "2020-11-29", [price])
    eodhd_cli.main(args(left, right))
    report = json.loads(capsys.readouterr().out)
    assert report["compared_ohlcv_rows"] == 1
    assert report["unexpected_price_dates"] == [int(off_session_row), 0]
    assert report["compared_adjusted_intervals"] == 0
    assert report["overlap_verdict"] == verdict


def test_overlap_keeps_preclose_row_out_of_comparisons(tmp_path, overlap_receipts, capsys):
    archive, save, args = overlap_receipts
    base = {"open": 100, "high": 100, "low": 100, "close": 100, "volume": 100}
    previous = {**base, "date": "2020-11-25", "adjusted_close": 100}
    early_close = {**base, "date": "2020-11-27", "adjusted_close": 100}
    close = datetime(2020, 11, 27, 18, tzinfo=UTC)
    left = save(
        "2020-11-25",
        "2020-11-27",
        [previous, {**early_close, "adjusted_close": 200}],
        received_at=close - timedelta(microseconds=1),
    )
    right = save("2020-11-25", "2020-11-27", [previous, early_close], received_at=close)
    before = archive.path.read_bytes()
    eodhd_cli.main(args(left, right))
    report = json.loads(capsys.readouterr().out)
    assert report["method"] == "eodhd_history_overlap_v2"
    assert report["overlap_verdict"] == "incomplete_coverage"
    assert report["premature_price_sessions"] == [1, 0]
    assert report["missing_price_sessions"] == [0, 0]
    assert report["compared_ohlcv_rows"] == 1
    assert report["compared_adjusted_intervals"] == 0
    assert report["different_adjusted_intervals"] == 0

    eodhd_cli.main(
        [
            "review-receipt",
            "--data-dir",
            str(tmp_path),
            "--calendar",
            "XNYS",
            "--receipt-id",
            str(left),
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert report["premature_price_sessions"] == 1
    assert report["missing_sessions"] == 0
    assert archive.path.read_bytes() == before


@pytest.mark.parametrize("endpoint", ["div", "splits"])
@pytest.mark.parametrize(
    ("right_count", "verdict"), [(1, "observations_differ"), (2, "ambiguous_actions")]
)
def test_overlap_action_comparison_preserves_multiplicity(
    overlap_receipts, capsys, endpoint, right_count, verdict
):
    _, save, args = overlap_receipts

    def action(day):
        if endpoint == "div":
            return {"date": day, "currency": "USD", "value": 1, "unadjustedValue": 1}
        return {"date": day, "split": "4/1"}

    shared = action("2000-01-04")
    left_rows = [action("2000-01-03"), shared, shared]
    left = save("2000-01-03", "2000-01-05", left_rows, endpoint=endpoint)
    right_rows = [shared] * right_count + [action("2000-01-06")]
    right = save("2000-01-04", "2000-01-06", right_rows, endpoint=endpoint)
    eodhd_cli.main(args(left, right))
    result = json.loads(capsys.readouterr().out)
    assert result["action_rows"] == [2, right_count]
    assert result["left_only_action_rows"] == 2 - right_count
    assert result["right_only_action_rows"] == 0
    assert result["action_comparison_status"] == "observed_rows_comparable"
    assert result["action_rows_outside_sessions"] == [0, 0]
    assert result["overlap_verdict"] == verdict


@pytest.mark.parametrize(
    ("amount", "currency", "price_currency", "issue"),
    [
        (None, "USD", None, "missing_unadjusted_dividend"),
        (0, "USD", None, "nonpositive_unadjusted_dividend"),
        (-0.125, "USD", None, "nonpositive_unadjusted_dividend"),
        (1, None, None, "missing_dividend_currency"),
        (1, None, "USD", "dividend_currency_mismatch"),
        (1, "CAD", "USD", "dividend_currency_mismatch"),
        (1, "USD", "USD", None),
        (1, "CAD", None, None),
    ],
)
def test_matching_dividends_check_return_inputs(
    overlap_receipts, capsys, amount, currency, price_currency, issue
):
    _, save, args = overlap_receipts
    dividend = {
        "date": "2000-01-04",
        "currency": currency,
        "value": 1,
        "unadjustedValue": amount,
    }
    left = save("2000-01-03", "2000-01-05", [dividend], endpoint="div")
    right = save("2000-01-04", "2000-01-06", [dividend], endpoint="div")
    command = args(left, right)
    if price_currency is not None:
        command.extend(["--price-currency", price_currency])
    eodhd_cli.main(command)
    result = json.loads(capsys.readouterr().out)
    assert result["action_comparison_status"] == "observed_rows_comparable"
    assert result["overlap_verdict"] == ("unsupported_actions" if issue else "observations_match")
    assert result.get("dividend_input_issue") == issue
    assert result["left_only_action_rows"] == result["right_only_action_rows"] == 0
    assert result["action_rows"] == [1, 1]


@pytest.mark.parametrize("endpoint", ["div", "splits"])
@pytest.mark.parametrize(
    ("offset", "premature"),
    [(timedelta(days=1), True), (timedelta(microseconds=1), True), (timedelta(0), False)],
)
def test_overlap_action_cutoff_uses_final_common_session(
    overlap_receipts, capsys, endpoint, offset, premature
):
    archive, save, args = overlap_receipts
    close = datetime(2020, 11, 27, 18, tzinfo=UTC)
    left = save("2020-11-25", "2020-11-29", [], endpoint=endpoint, received_at=close - offset)
    right = save("2020-11-27", "2020-12-01", [], endpoint=endpoint, received_at=close)
    before = archive.path.read_bytes()
    eodhd_cli.main(args(left, right))
    report = json.loads(capsys.readouterr().out)
    assert report["expected_sessions"] == 1
    assert report["action_rows"] == [0, 0]
    assert report["left_only_action_rows"] == report["right_only_action_rows"] == 0
    assert report["premature_action_receipts"] == [premature, False]
    assert report["action_comparison_status"] == (
        "action_receipt_before_overlap_close" if premature else "observed_rows_comparable"
    )
    assert report["overlap_verdict"] == (
        "incomplete_coverage" if premature else "observations_match"
    )
    assert archive.path.read_bytes() == before


@pytest.mark.parametrize(
    ("start", "sessions", "status"),
    [
        ("2020-11-27", 1, "action_outside_sessions"),
        ("2020-11-28", 0, "no_overlap_sessions"),
    ],
)
def test_overlap_action_flags_non_session_rows(overlap_receipts, capsys, start, sessions, status):
    _, save, args = overlap_receipts
    weekend = {"date": "2020-11-28", "split": "4/1"}
    left = save(start, "2020-11-29", [weekend, weekend], endpoint="splits")
    right = save(start, "2020-12-01", [], endpoint="splits")
    eodhd_cli.main(args(left, right))
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["expected_sessions"] == sessions
    assert report["action_comparison_status"] == status
    assert report["overlap_verdict"] == "incomplete_coverage"
    assert report["action_rows_outside_sessions"] == [2, 0]
    assert report["left_only_action_rows"] == 2
    assert "TEST.US" not in output
    assert "4/1" not in output


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("listing", "overlap_scope_mismatch"),
        ("symbol", "overlap_scope_mismatch"),
        ("endpoint", "overlap_scope_mismatch"),
        ("disjoint", "no_history_overlap"),
        ("corrupt", "archive_digest_mismatch"),
    ],
)
def test_overlap_rejects_unusable_receipts(overlap_receipts, capsys, case, error):
    archive, save, args = overlap_receipts
    left = save("2000-01-03", "2000-01-05", [])
    options = {
        "listing": {"listing_id": ListingId(uuid4())},
        "symbol": {"symbol": "OTHER.US"},
        "endpoint": {"endpoint": "splits"},
    }.get(case, {})
    start = "2000-01-06" if case == "disjoint" else "2000-01-04"
    right = save(start, "2000-01-07", [], **options)
    if case == "corrupt":
        with closing(sqlite3.connect(archive.path)) as conn, conn:
            conn.execute("UPDATE bodies SET payload=?", (b"private unexpected payload",))
    with pytest.raises(SystemExit) as exc:
        eodhd_cli.main(args(left, right))
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert not output.out
    assert output.err == f"{error}\n"
