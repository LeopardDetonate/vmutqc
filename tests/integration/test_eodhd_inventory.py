"""Offline regressions for confirmed EODHD inventory acquisition."""

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from quant_platform import eodhd_cli
from quant_platform.data.eodhd import EodhdRejected, HistoricalRequest, parse_response
from quant_platform.data.eodhd_archive import ArchiveRights, EodhdArchive

KEY = "synthetic-inventory-token"
REQUEST = HistoricalRequest("exchange-symbol-list", "US", delisted=True)
INVENTORY = (
    b'[{"Code":"TEST","Name":"Synthetic Listing","Exchange":"TEST",'
    b'"Currency":"USD","Type":"Common Stock","Isin":null}]'
)


class SyntheticInventory:
    def __init__(self, *, limited=False):
        self.calls = []
        self.limited = limited

    def account_headroom(self):
        return 20

    def fetch(self, request):
        self.calls.append(request)
        if self.limited:
            raise EodhdRejected("rate_limited")
        return parse_response(request, INVENTORY, datetime.now(UTC))


def capture(archive, source, **overrides):
    options = {
        "api_key": KEY,
        "tier": "free",
        "units": 3,
        "daily_limit": 10,
        "confirmed": True,
        "source": source,
    }
    return eodhd_cli.acquire_inventory(archive, REQUEST, **(options | overrides))


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (INVENTORY, None),
        (b"<html>synthetic-private-marker</html>", "invalid_inventory_json"),
        (b'{"Code":0,"Code":"synthetic-private-marker"}', "invalid_inventory_json"),
        (b'{"account":"synthetic-private-marker"}', "invalid_inventory_envelope"),
        (b'["synthetic-private-marker"]', "invalid_inventory_row"),
    ],
)
def test_inspect_inventory_uses_parser_without_acquisition(
    tmp_path, monkeypatch, capsys, payload, error
):
    response = tmp_path / "response.json"
    response.write_bytes(payload)

    def unexpected_access(*args, **kwargs):
        pytest.fail("Offline inspection attempted acquisition or archival")

    monkeypatch.setattr(eodhd_cli, "Eodhd", unexpected_access)
    monkeypatch.setattr(eodhd_cli, "EodhdArchive", unexpected_access)
    args = [
        "inspect-inventory",
        "--response",
        str(response),
        "--exchange",
        "US",
        "--inventory",
        "delisted",
    ]
    if error is None:
        eodhd_cli.main(args)
        assert json.loads(capsys.readouterr().out) == {"normalized_rows": 1}
    else:
        with pytest.raises(SystemExit, match="^1$"):
            eodhd_cli.main(args)
        output = capsys.readouterr()
        assert output.out == ""
        assert output.err == f"{error}\n"
    assert list(tmp_path.iterdir()) == [response]
    assert response.read_bytes() == payload


@pytest.mark.parametrize("file_type", ["symlink", "oversized", "fifo"])
def test_inspect_inventory_rejects_unsafe_input(tmp_path, monkeypatch, capsys, file_type):
    response = tmp_path / "response.json"
    if file_type == "symlink":
        response.symlink_to(tmp_path)
    elif file_type == "fifo":
        os.mkfifo(response)
    else:
        response.write_bytes(INVENTORY)
        monkeypatch.setattr(eodhd_cli, "MAX_BYTES", len(INVENTORY) - 1)
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["inspect-inventory", "--response", str(response)])
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "invalid_inventory_file\n"


def test_confirmed_inventory_reports_only_receipt_and_counts(tmp_path, monkeypatch, capsys):
    source = SyntheticInventory()
    monkeypatch.setenv("EODHD_API_KEY", KEY)
    monkeypatch.setattr(eodhd_cli, "Eodhd", lambda _: source)
    eodhd_cli.main(["readiness"])
    assert json.loads(capsys.readouterr().out) == {"key_configured": True}
    assert source.calls == []
    eodhd_cli.main(
        [
            "inventory",
            "--data-dir",
            str(tmp_path),
            "--tier",
            "free",
            "--exchange",
            "US",
            "--inventory",
            "delisted",
            "--cost-units",
            "3",
            "--daily-limit",
            "10",
            "--confirm",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert report == {"receipt_id": 1, "normalized_rows": 1, "quota_units_reserved": 3}
    assert source.calls == [REQUEST]
    receipt = EodhdArchive(tmp_path).read(report["receipt_id"])
    assert receipt is not None
    assert json.loads(receipt.request)["delisted"] is True
    assert receipt.tier == "free"
    assert receipt.payload == INVENTORY


@pytest.mark.parametrize("stage", ["account_meter", "data_request"])
@pytest.mark.parametrize("diagnose", [False, True])
def test_inventory_request_diagnostics_preserve_cooldown(
    tmp_path, monkeypatch, capsys, stage, diagnose
):
    deadline = datetime.now(UTC) + timedelta(hours=1)

    class Limited(SyntheticInventory):
        def account_headroom(self):
            if stage == "account_meter":
                raise EodhdRejected("rate_limited", retry_at=deadline)
            return super().account_headroom()

        def fetch(self, request):
            self.calls.append(request)
            raise EodhdRejected("rate_limited", retry_at=deadline)

    source = Limited()
    monkeypatch.setenv("EODHD_API_KEY", KEY)
    monkeypatch.setattr(eodhd_cli, "Eodhd", lambda _: source)
    monkeypatch.setattr(eodhd_cli, "sleep", lambda _: None)
    args = [
        "inventory",
        "--data-dir",
        str(tmp_path),
        "--tier",
        "free",
        "--cost-units",
        "3",
        "--daily-limit",
        "10",
        "--confirm",
    ]
    if diagnose:
        args.append("--diagnose-request")
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(args)
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == (f"{stage}:rate_limited\n" if diagnose else "rate_limited\n")
    expected = [HistoricalRequest("exchanges-list")] if stage == "data_request" else []
    assert source.calls == expected
    archive = EodhdArchive(tmp_path)
    assert archive.quota_status(datetime.now(UTC)) == (3, deadline)
    assert archive.read(1) is None


def test_list_inventory_receipts_is_offline_and_scope_exact(tmp_path, monkeypatch, capsys):
    def unexpected_acquisition(*args, **kwargs):
        pytest.fail("Offline receipt discovery attempted acquisition")

    monkeypatch.setattr(eodhd_cli, "Eodhd", unexpected_acquisition)
    archive = EodhdArchive(tmp_path)
    command = ["list-inventory-receipts", "--data-dir", str(tmp_path)]
    delisted = ["--exchange", "US", "--inventory", "delisted"]
    active = ["--exchange", "US", "--inventory", "active"]
    eodhd_cli.main([*command, *delisted])
    assert json.loads(capsys.readouterr().out) == {"receipts": [], "next_before": None}
    assert not archive.path.exists()

    at = datetime(2026, 11, 30, tzinfo=UTC)

    def save(request, seconds, payload=b"[]"):
        response = parse_response(request, payload, at + timedelta(seconds=seconds))
        return archive.append(response, api_key=KEY, rights=ArchiveRights("free", at))

    old = save(REQUEST, 0, INVENTORY)
    active_id = save(HistoricalRequest("exchange-symbol-list", "US", delisted=False), 0)
    directory_id = save(HistoricalRequest("exchanges-list"), 0)
    newest = save(REQUEST, 1)
    eodhd_cli.main([*command, *delisted, "--limit", "1"])
    assert json.loads(capsys.readouterr().out) == {
        "receipts": [
            {
                "receipt_id": newest,
                "received_at": (at + timedelta(seconds=1)).isoformat(),
                "normalized_rows": 0,
            }
        ],
        "next_before": newest,
    }

    save(REQUEST, 2)
    before = archive.path.read_bytes()
    eodhd_cli.main([*command, *delisted, "--limit", "1", "--before", str(newest)])
    assert json.loads(capsys.readouterr().out) == {
        "receipts": [{"receipt_id": old, "received_at": at.isoformat(), "normalized_rows": 1}],
        "next_before": None,
    }
    for scope, expected_id in ((active, active_id), ([], directory_id)):
        eodhd_cli.main([*command, *scope])
        assert json.loads(capsys.readouterr().out) == {
            "receipts": [
                {"receipt_id": expected_id, "received_at": at.isoformat(), "normalized_rows": 0}
            ],
            "next_before": None,
        }
    assert archive.path.read_bytes() == before


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (["--before", str(2**63)], "invalid_inventory_receipt_page"),
        (["--before", "0"], "invalid_inventory_receipt_page"),
        (["--limit", "101"], "invalid_inventory_receipt_page"),
        (["--exchange", "US' OR 1=1", "--inventory", "active"], "invalid_request"),
    ],
)
def test_list_inventory_receipts_rejects_invalid_scope_and_page(tmp_path, capsys, options, error):
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main(["list-inventory-receipts", "--data-dir", str(tmp_path), *options])
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == f"{error}\n"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"confirmed": False}, "confirmation_required"),
        ({"tier": "historian"}, "historian_access_expired"),
        ({"tier": "historian", "daily_limit": 30_001}, "invalid_quota_budget"),
        ({"daily_limit": 21}, "invalid_quota_budget"),
        ({"api_key": ""}, "credential_not_configured"),
        ({"api_key": "US"}, "credential_in_archive_input"),
    ],
)
def test_rejections_before_io(tmp_path, monkeypatch, options, reason):
    monkeypatch.setattr(eodhd_cli, "HISTORIAN_CUTOFF", datetime(2026, 1, 1, tzinfo=UTC))
    archive = EodhdArchive(tmp_path)
    source = SyntheticInventory()
    with pytest.raises(EodhdRejected, match=f"^{reason}$"):
        capture(archive, source, **options)
    assert not source.calls
    assert not archive.path.exists()


def test_rate_limit_extends_cooldown_across_invocations(tmp_path):
    source = SyntheticInventory(limited=True)
    archive = EodhdArchive(tmp_path)
    with pytest.raises(EodhdRejected, match="^rate_limited$"):
        capture(archive, source)
    later = datetime.now(UTC) + timedelta(minutes=2)
    with pytest.raises(EodhdRejected, match="^acquisition_cooldown$"):
        EodhdArchive(tmp_path).reserve(later, units=1, daily_limit=10)
    assert source.calls == [REQUEST]
    assert archive.read(1) is None


def test_weighted_attempts_survive_restart_and_reset_at_utc_midnight(tmp_path):
    archive = EodhdArchive(tmp_path)
    at = datetime(2026, 11, 30, 23, 55, tzinfo=UTC)
    archive.reserve(at, units=7, daily_limit=10)
    restarted = EodhdArchive(tmp_path)
    with pytest.raises(EodhdRejected, match="^daily_quota_exhausted$"):
        restarted.reserve(at + timedelta(minutes=1), units=4, daily_limit=10)
    restarted.reserve(at + timedelta(minutes=4), units=3, daily_limit=10)
    restarted.reserve(at + timedelta(minutes=5), units=10, daily_limit=10)


def test_concurrent_cli_cannot_pass_archive_lock(tmp_path):
    archive = EodhdArchive(tmp_path)
    source = SyntheticInventory()
    with (
        archive.acquisition_lock(),
        pytest.raises(EodhdRejected, match="^acquisition_in_progress$"),
    ):
        capture(EodhdArchive(tmp_path), source)
    assert not source.calls


def test_insufficient_live_headroom_keeps_reservation_without_data_request(tmp_path):
    class Exhausted(SyntheticInventory):
        def account_headroom(self):
            return 2

    archive = EodhdArchive(tmp_path)
    source = Exhausted()
    with pytest.raises(EodhdRejected, match="^account_quota_exhausted$"):
        capture(archive, source)
    assert not source.calls
    assert archive.quota_status(datetime.now(UTC))[0] == 3
    assert archive.read(1) is None


@pytest.mark.parametrize(
    ("tier", "reason"),
    [
        ("historian", "historian_access_expired"),
        ("free", "quota_day_changed"),
    ],
)
@pytest.mark.parametrize("stage", ["reserve", "meter_deadline", "wait", "data_deadline"])
def test_request_time_boundary_is_checked(tmp_path, monkeypatch, tier, reason, stage):
    boundary = datetime(2026, 12, 29, tzinfo=UTC)
    instant = boundary - timedelta(milliseconds=200)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def cross_boundary():
        nonlocal instant
        instant = boundary

    def wait(_seconds):
        if stage == "wait":
            cross_boundary()

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    archive = EodhdArchive(tmp_path)
    meter_calls = []

    class Source(SyntheticInventory):
        def account_headroom(self):
            meter_calls.append(instant)
            return super().account_headroom()

    monkeypatch.setattr(eodhd_cli, "sleep", wait)
    if stage != "wait":
        method = "reserve" if stage == "reserve" else "extend_cooldown"
        write = getattr(archive, method)

        def delayed_write(*args, **kwargs):
            result = write(*args, **kwargs)
            if stage != "data_deadline" or meter_calls:
                cross_boundary()
            return result

        monkeypatch.setattr(archive, method, delayed_write)

    source = Source()
    with pytest.raises(EodhdRejected, match=f"^{reason}$"):
        capture(archive, source, tier=tier)
    assert len(meter_calls) == (0 if stage in ("reserve", "meter_deadline") else 1)
    assert not source.calls
    assert archive.read(1) is None
    assert archive.quota_status(boundary - timedelta(milliseconds=200))[0] == 3
    assert archive.quota_status(boundary)[0] == 0


def test_backward_clock_after_persisting_data_deadline_blocks_fetch(tmp_path, monkeypatch):
    at = datetime(2026, 11, 30, 12, tzinfo=UTC)
    instant = at

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    archive = EodhdArchive(tmp_path)
    extend = archive.extend_cooldown

    def regress_clock(reservation, until):
        nonlocal instant
        extend(reservation, until)
        if instant > at:
            instant = at

    def advance(seconds):
        nonlocal instant
        instant += timedelta(seconds=seconds)

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(eodhd_cli, "sleep", advance)
    monkeypatch.setattr(archive, "extend_cooldown", regress_clock)
    source = SyntheticInventory()
    with pytest.raises(EodhdRejected, match="^acquisition_clock_regressed$"):
        capture(archive, source)
    assert not source.calls
    assert archive.read(1) is None
    assert archive.quota_status(at) == (3, at + timedelta(milliseconds=1650))


def test_retry_after_from_account_meter_persists_without_data_request(tmp_path, capsys):
    deadline = datetime.now(UTC) + timedelta(hours=1)

    class Limited(SyntheticInventory):
        def account_headroom(self):
            raise EodhdRejected("rate_limited", retry_at=deadline)

    archive = EodhdArchive(tmp_path)
    source = Limited()
    with pytest.raises(EodhdRejected, match="^rate_limited$"):
        capture(archive, source)
    restarted = EodhdArchive(tmp_path)
    assert restarted.quota_status(datetime.now(UTC)) == (3, deadline)
    assert not source.calls
    eodhd_cli.main(
        ["quota-status", "--data-dir", str(tmp_path), "--tier", "free", "--daily-limit", "10"]
    )
    report = json.loads(capsys.readouterr().out)
    assert report["local_quota_units_reserved"] == 3
    assert report["local_quota_units_remaining"] == 7
    assert report["cooldown_until"] == deadline.isoformat()


def test_quota_status_is_offline_and_does_not_create_archive(tmp_path, capsys, monkeypatch):
    at = datetime(2026, 12, 29, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    def unexpected_access(*args, **kwargs):
        pytest.fail("Quota status attempted to construct a provider adapter")

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(eodhd_cli, "Eodhd", unexpected_access)
    args = ["quota-status", "--data-dir", str(tmp_path / "absent"), "--tier", "historian"]
    eodhd_cli.main([*args, "--daily-limit", "30000"])
    assert json.loads(capsys.readouterr().out) == {
        "tier": "historian",
        "local_daily_quota_limit": 30000,
        "local_utc_day": "2026-12-29",
        "local_quota_units_reserved": 0,
        "local_quota_units_remaining": 30000,
        "cooldown_until": None,
        "historian_closed": True,
    }
    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([*args, "--daily-limit", "30001"])
    assert capsys.readouterr().err == "invalid_quota_budget\n"
    assert not list(tmp_path.iterdir())


def test_interrupted_meter_after_delayed_reservation_keeps_pacing(tmp_path, monkeypatch):
    at = datetime(2026, 11, 30, 12, tzinfo=UTC)
    meter_start = at + timedelta(seconds=3)
    instant = at
    archive = EodhdArchive(tmp_path)
    reserve = archive.reserve

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def delayed_reserve(*args, **kwargs):
        nonlocal instant
        reservation = reserve(*args, **kwargs)
        instant = meter_start
        return reservation

    class Interrupted(SyntheticInventory):
        def account_headroom(self):
            raise KeyboardInterrupt

    class NoRequests(SyntheticInventory):
        def account_headroom(self):
            pytest.fail("Restart reached the meter during the persisted cooldown")

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(archive, "reserve", delayed_reserve)
    interrupted = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        capture(archive, interrupted)

    restarted = EodhdArchive(tmp_path)
    assert restarted.quota_status(meter_start) == (3, meter_start + timedelta(milliseconds=1100))
    with pytest.raises(EodhdRejected, match="^acquisition_cooldown$"):
        capture(restarted, NoRequests())
    assert not interrupted.calls
    assert restarted.read(1) is None


def test_expired_pacing_deadline_blocks_meter(tmp_path, monkeypatch):
    at = datetime(2026, 11, 30, 12, tzinfo=UTC)
    instant = at
    archive = EodhdArchive(tmp_path)
    extend = archive.extend_cooldown

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def delay_write(reservation, until):
        nonlocal instant
        extend(reservation, until)
        instant = max(instant, at + timedelta(milliseconds=550))

    class NoRequests(SyntheticInventory):
        def account_headroom(self):
            pytest.fail("Expired pacing deadline reached the account meter")

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(archive, "extend_cooldown", delay_write)
    with pytest.raises(EodhdRejected, match="^acquisition_pacing_elapsed$"):
        capture(archive, NoRequests())
    assert archive.quota_status(at)[0] == 3
    assert archive.read(1) is None


@pytest.mark.parametrize("interrupted_stage", ["meter", "data"])
def test_slow_pacing_write_preserves_spacing_after_interruption(
    tmp_path, monkeypatch, interrupted_stage
):
    instant = datetime(2026, 11, 30, 12, tzinfo=UTC)
    archive = EodhdArchive(tmp_path)
    extend = archive.extend_cooldown

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def advance(seconds):
        nonlocal instant
        instant += timedelta(seconds=seconds)

    def delayed_write(reservation, until):
        extend(reservation, until)
        advance(0.54)

    class Interrupted(SyntheticInventory):
        def account_headroom(self):
            if interrupted_stage == "meter":
                raise KeyboardInterrupt
            return super().account_headroom()

        def fetch(self, request):
            assert interrupted_stage == "data"
            raise KeyboardInterrupt

    class NoRequests(SyntheticInventory):
        def account_headroom(self):
            pytest.fail("Restart reached the meter during the persisted cooldown")

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(eodhd_cli, "sleep", advance)
    monkeypatch.setattr(archive, "extend_cooldown", delayed_write)
    with pytest.raises(KeyboardInterrupt):
        capture(archive, Interrupted())

    restarted = EodhdArchive(tmp_path)
    assert restarted.quota_status(instant) == (3, instant + timedelta(milliseconds=560))
    advance(0.549)
    with pytest.raises(EodhdRejected, match="^acquisition_cooldown$"):
        capture(restarted, NoRequests())
    assert restarted.quota_status(instant)[0] == 3
    assert restarted.read(1) is None


def test_clock_regression_during_meter_blocks_data_request(tmp_path, monkeypatch):
    at = datetime(2026, 11, 30, 12, tzinfo=UTC)
    instant = at
    archive = EodhdArchive(tmp_path)
    reserve = archive.reserve

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    def delayed_reserve(*args, **kwargs):
        nonlocal instant
        reservation = reserve(*args, **kwargs)
        instant = at + timedelta(seconds=3)
        return reservation

    class Source(SyntheticInventory):
        def account_headroom(self):
            nonlocal instant
            instant = at + timedelta(seconds=1)
            return super().account_headroom()

    monkeypatch.setattr(eodhd_cli, "datetime", Clock)
    monkeypatch.setattr(eodhd_cli, "sleep", lambda _: None)
    monkeypatch.setattr(archive, "reserve", delayed_reserve)
    source = Source()
    with pytest.raises(EodhdRejected, match="^acquisition_clock_regressed$"):
        capture(archive, source)
    assert not source.calls
    assert archive.read(1) is None
    assert archive.quota_status(at)[0] == 3


def test_inventory_page_filters_and_preserves_candidate_order(tmp_path, capsys):
    class Listings(SyntheticInventory):
        def fetch(self, request):
            first = json.loads(INVENTORY)[0]
            records = [
                first,
                first | {"Code": "ETF", "Type": "ETF"},
                first | {"Code": "ETF", "Type": "ETF", "Currency": "CAD"},
                first | {"Code": "CAN", "Currency": "CAD"},
                first | {"Code": "LATER", "Name": "Synthetic <untrusted> text"},
            ]
            return parse_response(request, json.dumps(records).encode(), datetime.now(UTC))

    archive = EodhdArchive(tmp_path)
    report = capture(archive, Listings())
    page = [
        "page-inventory",
        "--data-dir",
        str(tmp_path),
        "--receipt-id",
        str(report["receipt_id"]),
    ]
    args = [*page, "--listing-type", "Common Stock", "--currency", "USD", "--limit", "1"]
    eodhd_cli.main(args)
    first = json.loads(capsys.readouterr().out)
    assert first["identity_status"] == "unverified_provider_candidates"
    assert first["inventory_delisted"] is True
    assert first["matched_rows"] == 2
    assert first["rows"][0]["code"] == "TEST"
    assert first["next_offset"] == 1

    eodhd_cli.main([*args, "--offset", "1"])
    second = json.loads(capsys.readouterr().out)
    assert second["rows"][0]["code"] == "LATER"
    assert second["next_offset"] is None

    eodhd_cli.main([*page, "--code", "ETF", "--limit", "1"])
    duplicates = json.loads(capsys.readouterr().out)
    assert duplicates["matched_rows"] == 2
    assert duplicates["next_offset"] == 1
    assert duplicates["rows"][0]["currency"] == "USD"

    eodhd_cli.main([*page, "--listing-type", "ETF", "--currency", "CAD", "--code", "ETF"])
    filtered = json.loads(capsys.readouterr().out)
    assert filtered["matched_rows"] == 1
    assert filtered["rows"][0]["code"] == "ETF"
    assert filtered["rows"][0]["currency"] == "CAD"

    eodhd_cli.main([*args, "--code", "test"])
    assert json.loads(capsys.readouterr().out)["matched_rows"] == 0

    with pytest.raises(SystemExit, match="^1$"):
        eodhd_cli.main([*args, "--limit", "201"])
    assert capsys.readouterr().err == "invalid_inventory_page\n"
    assert archive.quota_status(datetime.now(UTC))[0] == 3
