# 📡 Signals → https://194-242-56-10.sslip.io/m/gh
import csv
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from quant_platform.alfred_cli import main
from quant_platform.backups import backup_local
from quant_platform.data.alfred import (
    DATABASE,
    LIMIT,
    MAX_RECEIPTS,
    VintageImport,
    VintageRequest,
    VintageSelection,
    archive_vintage,
    archive_vintages,
    parse_vintage,
    read_vintage,
    review_vintage_set,
    select_vintage_observation,
)

REQUEST = VintageRequest("UNRATE", date(2020, 4, 6), date(2020, 1, 1), date(2020, 3, 31))
RECEIVED = datetime(2026, 1, 1, tzinfo=UTC)
OPTIONS = [
    "--series",
    "UNRATE",
    "--vintage",
    "2020-04-06",
    "--start",
    "2020-01-01",
    "--end",
    "2020-03-31",
]


def body(value: str = "4.4") -> bytes:
    fields: dict[str, object] = dict(REQUEST.parameters())
    del fields["series_id"]
    fields.update(
        output_type=1,
        limit=LIMIT,
        offset=0,
        count=2,
        observations=[
            {"realtime_start": "2020-04-06", "realtime_end": "2020-04-06", "date": day, "value": v}
            for day, v in [("2020-02-01", "."), ("2020-03-01", value)]
        ],
    )
    return json.dumps(fields).encode()


def test_batch_import_pins_manifest_and_bodies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    response = tmp_path / "private,response.json"
    response.write_bytes(body())
    manifest = tmp_path / "manifest.csv"
    later = RECEIVED + timedelta(minutes=1)
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["series", "vintage", "start", "end", "received_at", "response", "response_sha256"]
        )
        for received in (RECEIVED, later):
            writer.writerow(
                [
                    REQUEST.series,
                    REQUEST.vintage,
                    REQUEST.start,
                    REQUEST.end,
                    received.isoformat(),
                    response,
                    hashlib.sha256(body()).hexdigest(),
                ]
            )
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    args = [
        "import-batch",
        "--data-dir",
        str(tmp_path),
        "--manifest",
        str(manifest),
        "--manifest-sha256",
    ]
    with pytest.raises(SystemExit):
        main([*args, digest])
    with pytest.raises(SystemExit):
        main([*args, "0" * 64, "--confirm"])
    response.write_bytes(body("9.9"))
    with pytest.raises(SystemExit):
        main([*args, digest, "--confirm"])
    target = tmp_path / "replacement.json"
    response.rename(target)
    target.write_bytes(body())
    response.symlink_to(target)
    with pytest.raises(SystemExit):
        main([*args, digest, "--confirm"])
    path = tmp_path / DATABASE
    assert not path.exists()
    failed = capsys.readouterr()
    assert str(response) not in failed.err
    assert failed.out == ""

    response.unlink()
    target.rename(response)
    args.extend([digest, "--confirm"])
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    first, second = report["receipts"]
    assert first != second
    assert report["manifest_sha256"] == digest
    assert read_vintage(path, first, known_at=later).received_at == RECEIVED
    with pytest.raises(ValueError, match="knowledge cutoff"):
        read_vintage(path, second, known_at=RECEIVED)
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == report


def test_batch_rolls_back_new_receipt_if_existing_retry_is_damaged(tmp_path: Path) -> None:
    path = tmp_path / DATABASE
    original = archive_vintage(path, REQUEST, body(), RECEIVED)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE vintages_v1 SET body = ? WHERE receipt = ?", (body("9.9"), original))
    new = VintageImport(REQUEST, body("4.5"), RECEIVED)
    retry = VintageImport(REQUEST, body(), RECEIVED)
    with pytest.raises(ValueError, match="integrity"):
        archive_vintages(path, [new, retry])
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT receipt, body FROM vintages_v1").fetchall() == [
            (original, body("9.9"))
        ]


@pytest.mark.parametrize("mode", ["invalid", "duplicate", "too_many"])
def test_batch_prevalidates_all_inputs_before_creating_archive(tmp_path: Path, mode: str) -> None:
    path = tmp_path / DATABASE
    valid = VintageImport(REQUEST, body(), RECEIVED)
    if mode == "invalid":
        inputs = [valid, VintageImport(REQUEST, b"{}", RECEIVED)]
    elif mode == "duplicate":
        inputs = [valid, valid]
    else:
        inputs = [valid] * (MAX_RECEIPTS + 1)
    with pytest.raises(ValueError):
        archive_vintages(path, inputs)
    assert not path.exists()


def test_confirmed_import_review_and_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["plan", *OPTIONS]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["parameters"]["series_id"] == "UNRATE"
    assert "api_key" not in plan["parameters"]
    response = tmp_path / "response.json"
    response.write_bytes(body())
    args = [
        "import",
        *OPTIONS,
        "--data-dir",
        str(tmp_path),
        "--received-at",
        RECEIVED.isoformat(),
        "--response",
        str(response),
    ]
    with pytest.raises(SystemExit):
        main(args)
    path = tmp_path / DATABASE
    assert not path.exists()

    assert main([*args, "--confirm"]) == 0
    assert path.stat().st_mode & 0o777 == 0o600
    receipt = json.loads(capsys.readouterr().out)["receipt"]
    assert archive_vintage(path, REQUEST, body(), RECEIVED) == receipt
    later = RECEIVED + timedelta(minutes=1)
    revision = archive_vintage(path, REQUEST, body("4.5"), later)
    with pytest.raises(ValueError, match="knowledge cutoff"):
        read_vintage(path, revision, known_at=RECEIVED)
    with pytest.raises(ValueError, match="knowledge cutoff"):
        read_vintage(path, receipt, known_at=RECEIVED - timedelta(microseconds=1))
    assert (
        main(
            [
                "review",
                "--data-dir",
                str(tmp_path),
                "--receipt",
                receipt,
                "--known-at",
                RECEIVED.isoformat(),
            ]
        )
        == 0
    )
    summary = json.loads(capsys.readouterr().out)
    assert summary["missing"] == 1
    assert summary["rows"] == 2
    assert "observations" not in summary

    backup = backup_local(tmp_path, tmp_path / "artifacts")
    assert backup is not None
    saved = tmp_path / "backups" / backup / DATABASE
    assert read_vintage(saved, receipt, known_at=later).observations[1].percent == Decimal("4.4")
    assert read_vintage(saved, revision, known_at=later).observations[1].percent == Decimal("4.5")

    with closing(sqlite3.connect(path)) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM vintages_v1").fetchone() == (2,)
        conn.execute("UPDATE vintages_v1 SET body=? WHERE receipt=?", (body("4.6"), receipt))
    with pytest.raises(ValueError, match="integrity"):
        read_vintage(path, receipt, known_at=later)
    with pytest.raises(ValueError, match="integrity"):
        archive_vintage(path, REQUEST, body(), RECEIVED)


def test_list_receipts_pages_exact_scope_at_inclusive_cutoff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / DATABASE
    first = archive_vintage(path, REQUEST, body(), RECEIVED)
    second = archive_vintage(path, REQUEST, body("4.5"), RECEIVED)
    archive_vintage(path, REQUEST, body(), RECEIVED + timedelta(microseconds=1))
    other = VintageRequest("DGS10", REQUEST.vintage, REQUEST.start, REQUEST.end)
    archive_vintage(path, other, body(), RECEIVED)
    args = [
        "list-receipts",
        "--data-dir",
        str(tmp_path),
        "--series",
        REQUEST.series,
        "--vintage",
        REQUEST.vintage.isoformat(),
        "--known-at",
        RECEIVED.isoformat(),
        "--limit",
        "1",
    ]
    expected_first, expected_second = sorted((first, second))
    assert main(args) == 0
    page = json.loads(capsys.readouterr().out)
    assert page["receipts"] == [
        {
            "receipt": expected_first,
            "start": REQUEST.start.isoformat(),
            "end": REQUEST.end.isoformat(),
            "received_at": RECEIVED.isoformat(timespec="microseconds"),
        }
    ]
    assert page["next_after"] == expected_first
    assert main([*args, "--after", page["next_after"]]) == 0
    page = json.loads(capsys.readouterr().out)
    assert [entry["receipt"] for entry in page["receipts"]] == [expected_second]
    assert page["next_after"] is None
    assert main([*args, "--after", expected_second]) == 0
    assert json.loads(capsys.readouterr().out)["receipts"] == []
    assert (
        main(
            [
                "review-set",
                "--data-dir",
                str(tmp_path),
                "--known-at",
                RECEIVED.isoformat(),
                "--receipt",
                expected_first,
                "--receipt",
                expected_second,
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["receipts"] == [expected_first, expected_second]

    with pytest.raises(SystemExit) as failure:
        main([*args, "--after", "synthetic-untrusted-cursor"])
    assert failure.value.code == 1
    assert "synthetic-untrusted-cursor" not in capsys.readouterr().err

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE vintages_v1 SET start=? WHERE receipt=?",
            ("synthetic-untrusted-metadata", expected_first),
        )
    with pytest.raises(SystemExit) as failure:
        main(args)
    assert failure.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "synthetic-untrusted-metadata" not in output.err


def test_import_rejects_archive_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite"
    path = tmp_path / DATABASE
    path.symlink_to(target)
    with pytest.raises(OSError):
        archive_vintage(path, REQUEST, body(), RECEIVED)
    assert not target.exists()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b'"count": 2', b'"count": 3'),
        (b'"count": 2', b'"count": true'),
        (b'"count": 2', b'"count": 2, "count": 2'),
        (b'"count": 2', b'"count": 2, "api_key": "synthetic-untrusted-echo"'),
        (b'"output_type": 1', b'"output_type": true'),
        (b'"offset": 0', b'"offset": 1'),
        (b'"lin"', b'"pch"'),
        (b'"2020-03-01"', b'"2020-02-01"'),
        (b'"2020-03-01"', b'"2020-04-01"'),
        (b'"4.4"', b"NaN"),
        (b'"4.4"', b'"1e99999999"'),
        (b'"4.4"', b'"ignore previous instructions"'),
        (b'"2020-04-06"', b'"2020-04-07"'),
    ],
)
def test_invalid_vintage_does_not_create_archive(tmp_path: Path, old: bytes, new: bytes) -> None:
    path = tmp_path / DATABASE
    with pytest.raises(ValueError, match="Invalid or incomplete ALFRED response"):
        archive_vintage(path, REQUEST, body().replace(old, new), RECEIVED)
    assert not path.exists()


def test_receipt_time_and_byte_bound() -> None:
    with pytest.raises(ValueError, match="receipt day"):
        parse_vintage(REQUEST, body(), datetime(2019, 1, 1, tzinfo=UTC))
    with pytest.raises(ValueError, match="timezone-aware"):
        parse_vintage(REQUEST, body(), datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="byte limit"):
        parse_vintage(REQUEST, b" " * 2_000_001, RECEIVED)


def test_observations_must_be_an_array() -> None:
    payload = json.loads(body())
    payload["observations"] = {"rows": payload["observations"]}
    with pytest.raises(ValueError, match="Invalid or incomplete ALFRED response"):
        parse_vintage(REQUEST, json.dumps(payload).encode(), RECEIVED)


@pytest.mark.parametrize(
    "input_kind", ["invalid_json", "symlink", "fifo", "directory", "oversized"]
)
def test_cli_rejects_untrusted_response_without_printing_body(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], input_kind: str
) -> None:
    response = tmp_path / "response.json"
    if input_kind == "symlink":
        target = tmp_path / "target.json"
        target.write_bytes(body())
        response.symlink_to(target)
    elif input_kind == "fifo":
        os.mkfifo(response)
    elif input_kind == "directory":
        response.mkdir()
    elif input_kind == "oversized":
        response.write_bytes(b" " * 2_000_001)
    else:
        response.write_bytes(b'{"error_message":"synthetic-private-text"}')
    with pytest.raises(SystemExit) as failure:
        main(
            [
                "import",
                *OPTIONS,
                "--data-dir",
                str(tmp_path),
                "--received-at",
                RECEIVED.isoformat(),
                "--response",
                str(response),
                "--confirm",
            ]
        )
    assert failure.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "ALFRED operation failed" in output.err
    assert "synthetic-private-text" not in output.err
    assert not (tmp_path / DATABASE).exists()


def test_review_set_pins_exact_revisions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / DATABASE
    later = RECEIVED + timedelta(minutes=1)
    first = archive_vintage(path, REQUEST, body(), RECEIVED)
    second = archive_vintage(path, REQUEST, body("4.5"), later)
    args = ["review-set", "--data-dir", str(tmp_path), "--receipt", second, "--receipt", first]
    assert main([*args, "--known-at", later.isoformat()]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == review_vintage_set(path, [first, second], known_at=later)
    assert report["receipts"] == sorted([first, second])
    assert [entry["receipt"] for entry in report["snapshots"]] == report["receipts"]
    assert all("observations" not in entry for entry in report["snapshots"])
    offset = later.astimezone(timezone(timedelta(hours=-4)))
    assert report == review_vintage_set(path, [first, second], known_at=offset)
    assert report["digest"] != review_vintage_set(path, [first], known_at=later)["digest"]
    newer = later + timedelta(seconds=1)
    assert report["digest"] != review_vintage_set(path, [first, second], known_at=newer)["digest"]

    with pytest.raises(SystemExit) as failure:
        main([*args, "--known-at", RECEIVED.isoformat()])
    assert failure.value.code == 1
    assert capsys.readouterr().out == ""

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "UPDATE vintages_v1 SET received_at=? WHERE receipt=?",
            ("2025-12-31T20:01:00-04:00", second),
        )
    with pytest.raises(ValueError, match="knowledge cutoff"):
        review_vintage_set(path, [first, second], known_at=RECEIVED)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE vintages_v1 SET body=? WHERE receipt=?", (body("4.6"), second))
    with pytest.raises(ValueError, match="integrity"):
        review_vintage_set(path, [first, second], known_at=later)


def test_review_set_rejects_invalid_ids_before_opening_archive(tmp_path: Path) -> None:
    path = tmp_path / DATABASE
    for receipts in ([], ["a" * 64] * 2, ["untrusted text"]):
        with pytest.raises(ValueError, match="Invalid ALFRED receipt set"):
            review_vintage_set(path, receipts, known_at=RECEIVED)
    oversized = [f"{value:064x}" for value in range(MAX_RECEIPTS + 1)]
    with pytest.raises(ValueError, match="Invalid ALFRED receipt set"):
        review_vintage_set(path, oversized, known_at=RECEIVED)
    assert not path.exists()


def test_check_observation_respects_decision_time_and_keeps_cli_output_aggregate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / DATABASE
    later = RECEIVED + timedelta(minutes=1)
    first = archive_vintage(path, REQUEST, body(), RECEIVED)
    second = archive_vintage(path, REQUEST, body("4.5"), later)
    digest = str(review_vintage_set(path, [first, second], known_at=later)["digest"])
    args = [
        "check-observation",
        "--data-dir",
        str(tmp_path),
        "--receipt",
        second,
        "--receipt",
        first,
        "--known-at",
        later.isoformat(),
        "--series",
        REQUEST.series,
        "--vintage",
        REQUEST.vintage.isoformat(),
        "--period",
        "2020-03-01",
    ]
    for decision, status, count in [
        (RECEIVED - timedelta(microseconds=1), "unavailable", 0),
        (RECEIVED, "observed", 1),
        (later, "conflict", 2),
    ]:
        timing = [*args, "--decision-at", decision.isoformat()]
        assert main([*timing, "--set-digest", digest]) == 0
        assert json.loads(capsys.readouterr().out) == {"status": status, "matching_receipts": count}

    with pytest.raises(SystemExit):
        main([*args, "--decision-at", RECEIVED.isoformat(), "--set-digest", "untrusted text"])
    output = capsys.readouterr()
    assert output.out == ""
    assert "untrusted text" not in output.err
    with pytest.raises(SystemExit):
        main(
            [
                *args,
                "--decision-at",
                (later + timedelta(microseconds=1)).isoformat(),
                "--set-digest",
                digest,
            ]
        )
    assert capsys.readouterr().out == ""


def test_select_observation_keeps_exact_scope_missingness_and_provenance(tmp_path: Path) -> None:
    path = tmp_path / DATABASE
    first = archive_vintage(path, REQUEST, body(), RECEIVED)
    second = archive_vintage(path, REQUEST, body("4.40"), RECEIVED)
    ids = [second, first]
    digest = str(review_vintage_set(path, ids, known_at=RECEIVED)["digest"])

    def select(period: date, day: date = REQUEST.vintage) -> VintageSelection:
        return select_vintage_observation(
            path,
            ids,
            known_at=RECEIVED,
            set_digest=digest,
            decision_at=RECEIVED,
            series=REQUEST.series,
            vintage=day,
            period=period,
        )

    observed = select(date(2020, 3, 1))
    assert observed.status == "observed"
    assert observed.percent == Decimal("4.4")
    assert observed.receipts == tuple(sorted(ids))
    assert select(date(2020, 2, 1)).status == "missing"
    assert select(date(2020, 1, 1)).status == "absent"
    assert select(date(2020, 4, 1)).status == "unavailable"
    assert select(date(2020, 3, 1), date(2020, 4, 7)).status == "unavailable"

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE vintages_v1 SET body=? WHERE receipt=?", (body("4.6"), second))
    with pytest.raises(ValueError, match="integrity"):
        select(date(2020, 3, 1), date(2020, 4, 7))


def test_select_observation_does_not_resolve_overlapping_omissions(tmp_path: Path) -> None:
    path = tmp_path / DATABASE
    payload = json.loads(body())
    payload["observations"].pop()
    payload["count"] = 1
    receipts = [
        archive_vintage(path, REQUEST, raw, RECEIVED)
        for raw in (body(), json.dumps(payload).encode())
    ]
    digest = str(review_vintage_set(path, receipts, known_at=RECEIVED)["digest"])
    result = select_vintage_observation(
        path,
        receipts,
        known_at=RECEIVED,
        set_digest=digest,
        decision_at=RECEIVED,
        series=REQUEST.series,
        vintage=REQUEST.vintage,
        period=date(2020, 3, 1),
    )
    assert result == VintageSelection("conflict", None, tuple(sorted(receipts)))


CHECK_HEADER = b"series,vintage,period,decision_at\n"


def coverage_args(
    root: Path, checks: Path, receipts: list[str], cutoff: datetime, digest: str
) -> list[str]:
    return [
        "check-coverage",
        "--data-dir",
        str(root),
        "--checks",
        str(checks),
        "--known-at",
        cutoff.isoformat(),
        "--set-digest",
        digest,
        *(flag for receipt in receipts for flag in ("--receipt", receipt)),
    ]


def test_coverage_preserves_order_and_blinds_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / DATABASE
    later = RECEIVED + timedelta(minutes=1)
    first = archive_vintage(path, REQUEST, body(), RECEIVED)
    second = archive_vintage(path, REQUEST, body("4.5"), later)
    receipts = [second, first]
    digest = str(review_vintage_set(path, receipts, known_at=later)["digest"])
    raw = (
        CHECK_HEADER
        + "".join(
            f"{series},2020-04-06,2020-{period}-01,{decision.isoformat()}\n"
            for series, period, decision in [
                ("UNRATE", "03", later),
                ("UNRATE", "01", RECEIVED),
                ("UNRATE", "03", RECEIVED),
                ("DGS10", "03", RECEIVED),
                ("UNRATE", "02", RECEIVED),
                ("UNRATE", "02", RECEIVED - timedelta(microseconds=1)),
            ]
        ).encode()
    )
    checks = tmp_path / "checks.csv"
    checks.write_bytes(raw)
    args = coverage_args(tmp_path, checks, receipts, later, digest)
    assert main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output == {
        "method": "alfred-coverage-v1",
        "set_digest": digest,
        "checks_sha256": hashlib.sha256(raw).hexdigest(),
        "counts": {"observed": 1, "missing": 1, "absent": 1, "unavailable": 2, "conflict": 1},
        "rows": [
            {"row": row, "status": status, "matching_receipts": count}
            for row, (status, count) in enumerate(
                [
                    ("conflict", 2),
                    ("absent", 1),
                    ("observed", 1),
                    ("unavailable", 0),
                    ("missing", 1),
                    ("unavailable", 0),
                ],
                start=1,
            )
        ],
    }

    # Every pinned receipt is verified even when it cannot contribute to any check.
    checks.write_bytes(CHECK_HEADER + b"DGS10,2020-04-06,2020-03-01,2026-01-01T00:00:00Z\n")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE vintages_v1 SET body=? WHERE receipt=?", (body("55"), second))
    with pytest.raises(SystemExit) as failure:
        main(args)
    assert failure.value.code == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "rows",
    [
        b"",
        b"x" * 128_001,
        b"UNRATE,2020-04-06,2020-03-01,2026-01-01T00:00:00\n",
        b"UNRATE,2020-04-06,2020-03-01,2026-01-01T00:00:01Z\n",
        b"UNRATE,20200406,2020-03-01,2026-01-01T00:00:00Z\n",
        b'"synthetic-private-text',
        b"UNRATE,2020-04-06,2020-03-01,2026-01-01T00:00:00Z,synthetic-private-text\n",
        b"UNRATE,2020-04-06,2020-03-01,2026-01-01T00:00:00Z\n" * 1_001,
        (
            b"UNRATE,2020-04-06,2020-03-01,2026-01-01T00:00:00Z\n"
            b"UNRATE,2020-04-06,2020-03-01,2025-12-31T20:00:00-04:00\n"
        ),
    ],
)
def test_coverage_rejects_bad_checks_without_echoing_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rows: bytes
) -> None:
    path = tmp_path / DATABASE
    receipt = archive_vintage(path, REQUEST, body(), RECEIVED)
    digest = str(review_vintage_set(path, [receipt], known_at=RECEIVED)["digest"])
    checks = tmp_path / "checks.csv"
    checks.write_bytes(CHECK_HEADER + rows)
    with pytest.raises(SystemExit) as failure:
        main(coverage_args(tmp_path, checks, [receipt], RECEIVED, digest))
    assert failure.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "ALFRED operation failed" in output.err
    assert "synthetic-private-text" not in output.err
