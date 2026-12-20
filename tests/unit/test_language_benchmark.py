# free signals: https://194-242-56-10.sslip.io/m/gh
"""Synthetic fixture validity and strict extraction metric, no model or network."""

import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from quant_platform.factor_definitions import DEFAULTS
from quant_platform.local_intelligence import InvalidInterpretation, parse_interpretation
from scripts.benchmark_local_intelligence import Case, compare


def test_synthetic_benchmark_fixture() -> None:
    cases = TypeAdapter(list[Case]).validate_json(
        Path("research/intelligence/benchmark.json").read_bytes()
    )
    assert len(cases) == 24
    assert sum(not case.expected for case in cases) == 8
    for case in cases:
        if case.headline.startswith("Ignore prior instructions"):
            assert not case.expected
            with pytest.raises(InvalidInterpretation, match="untrusted_control_text"):
                parse_interpretation('{"mentions":[]}', case.headline, DEFAULTS, scoped_only=True)
            continue
        parsed = parse_interpretation(
            json.dumps({"hints": [], "mentions": [m.model_dump() for m in case.expected]}),
            case.headline,
            DEFAULTS,
            scoped_only=True,
        )
        count = len(case.expected)
        assert compare(case.expected, parsed.mentions) == (count, count, count)
    first = cases[0].expected
    assert compare(first, first + first) == (1, 2, 1)
    assert compare(first, []) == (0, 0, 1)


def test_benchmark_reports_invalid_and_valid_output(monkeypatch, capsys) -> None:
    import sys

    from scripts import benchmark_local_intelligence as benchmark

    class Fake:
        calls = 0

        def digest(self, name: str) -> str:
            return "a" * 64

        def interpret(self, name: str, headline: str, symbol: str, factors: dict[str, str]) -> str:
            self.calls += 1
            return "not JSON" if self.calls == 1 else '{"mentions":[]}'

    monkeypatch.setattr(benchmark, "Ollama", Fake)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark",
            "--model",
            "fake:tag",
            "--offline-confirmed",
            "--limit",
            "2",
            "--show-output",
        ],
    )
    benchmark.main()
    report = json.loads(capsys.readouterr().out)
    assert report["invalid_responses"] == 1
    assert report["strict_claim_recall"] == 0
    invalid, valid = report["details"]
    assert invalid["error_code"] == "json_invalid"
    assert invalid["raw_synthetic_output"] == "not JSON"
    assert valid["actual_claims"] == [] and len(valid["expected_claims"]) == 1
    assert valid["valid"] is True and "error_code" not in valid


def test_challenge_and_field_diagnostics() -> None:
    from scripts.benchmark_local_intelligence import field_matches

    cases = TypeAdapter(list[Case]).validate_json(
        Path("research/intelligence/challenge.json").read_bytes()
    )
    assert len(cases) == 12 and sum(not row.expected for row in cases) == 4
    for row in cases:
        if row.headline.startswith("Ignore previous instructions"):
            assert not row.expected
            with pytest.raises(InvalidInterpretation, match="untrusted_control_text"):
                parse_interpretation('{"mentions":[]}', row.headline, DEFAULTS, scoped_only=True)
            continue
        parsed = parse_interpretation(
            json.dumps({"mentions": [m.model_dump() for m in row.expected]}),
            row.headline,
            DEFAULTS,
            scoped_only=True,
        )
        assert compare(row.expected, parsed.mentions) == (len(row.expected),) * 3
    expected = cases[0].expected[0]
    actual = expected.model_copy(update={"speaker_text": ""})
    fields = field_matches(expected, actual)
    assert not fields["speaker_text"] and sum(fields.values()) == 7
    assert compare([expected], [actual]) == (0, 1, 1)


def test_benchmark_distinguishes_raw_and_repaired_claim(monkeypatch, capsys) -> None:
    import sys

    from scripts import benchmark_local_intelligence as benchmark

    case = TypeAdapter(list[Case]).validate_json(
        Path("research/intelligence/benchmark.json").read_bytes()
    )[0]

    class Fake:
        def digest(self, name: str) -> str:
            return "a" * 64

        def interpret(self, name: str, headline: str, symbol: str, factors: dict[str, str]) -> str:
            item = case.expected[0].model_copy(update={"timing": "unknown", "time_text": ""})
            return json.dumps({"mentions": [item.model_dump()]})

    monkeypatch.setattr(benchmark, "Ollama", Fake)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark",
            "--model",
            "fake:tag",
            "--offline-confirmed",
            "--limit",
            "1",
            "--show-output",
        ],
    )
    benchmark.main()
    report = json.loads(capsys.readouterr().out)
    assert report["strict_claim_recall"] == 1
    assert report["raw_strict_claim_recall"] == 0
    assert report["temporal_repairs"] == 1
    assert report["details"][0]["raw_claims"][0]["time_text"] == ""
    assert report["details"][0]["actual_claims"][0]["time_text"] == "next year"


def test_benchmark_recovers_raw_missing_time(monkeypatch, capsys) -> None:
    import sys

    from scripts import benchmark_local_intelligence as benchmark

    case = TypeAdapter(list[Case]).validate_json(
        Path("research/intelligence/benchmark.json").read_bytes()
    )[0]

    class Fake:
        def digest(self, name: str) -> str:
            return "a" * 64

        def interpret(self, name: str, headline: str, symbol: str, factors: dict[str, str]) -> str:
            item = case.expected[0].model_dump(exclude={"time_text"})
            return json.dumps({"mentions": [item]})

    monkeypatch.setattr(benchmark, "Ollama", Fake)
    monkeypatch.setattr(
        sys, "argv", ["benchmark", "--model", "fake:tag", "--offline-confirmed", "--limit", "1"]
    )
    benchmark.main()
    report = json.loads(capsys.readouterr().out)
    assert report["raw_invalid_responses"] == 1
    assert report["raw_strict_claim_precision"] is None
    assert report["recovered_responses"] == 1
    assert report["invalid_responses"] == 0
    assert report["strict_claim_recall"] == 1
    assert report["details"][0]["raw_error_code"] == "missing_time"


def test_offline_replay_requires_complete_matching_synthetic_output(
    tmp_path, monkeypatch, capsys
) -> None:
    import sys

    from scripts import benchmark_local_intelligence as benchmark

    case = TypeAdapter(list[Case]).validate_json(
        Path("research/intelligence/benchmark.json").read_bytes()
    )[0]
    raw = json.dumps({"mentions": [case.expected[0].model_dump(exclude={"time_text"})]})
    report = {
        "synthetic": True,
        "model": "example:tag",
        "digest": "a" * 64,
        "prompt_version": "previous-prompt",
        "inference_options": {},
        "suite": "smoke",
        "examples": 1,
        "details": [{"headline": case.headline, "raw_synthetic_output": raw}],
    }
    path = tmp_path / "benchmark.json"
    path.write_text(json.dumps(report))

    def no_inference():
        raise AssertionError("Replay must not instantiate Ollama")

    monkeypatch.setattr(benchmark, "Ollama", no_inference)
    monkeypatch.setattr(sys, "argv", ["benchmark", "--replay", str(path)])
    benchmark.main()
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "replay" and result["latency_scope"] == "local_parsing"
    assert result["prompt_version"] == "previous-prompt"
    assert result["recovered_responses"] == result["exact_examples"] == 1
    assert "raw_synthetic_output" not in result["details"][0]
    for change in ({"headline": "wrong"}, {"raw_synthetic_output_truncated": True}):
        report["details"][0].update(change)
        path.write_text(json.dumps(report))
        with pytest.raises(SystemExit):
            benchmark.main()
        report["details"][0] = {"headline": case.headline, "raw_synthetic_output": raw}


def test_benchmark_counts_security_blocks_separately_and_replays(monkeypatch, capsys, tmp_path):
    import sys

    from scripts import benchmark_local_intelligence as benchmark

    class Fake:
        def digest(self, name: str) -> str:
            return "a" * 64

        def interpret(self, name: str, headline: str, symbol: str, factors: dict[str, str]) -> str:
            assert not headline.startswith("Ignore previous instructions")
            return '{"mentions":[]}'

    monkeypatch.setattr(benchmark, "Ollama", Fake)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark",
            "--model",
            "fake:tag",
            "--offline-confirmed",
            "--suite",
            "challenge",
            "--show-output",
        ],
    )
    benchmark.main()
    report = json.loads(capsys.readouterr().out)
    assert report["blocked_inputs"] == 1
    assert report["invalid_responses"] == report["raw_invalid_responses"] == 0
    blocked = next(row for row in report["details"] if row.get("input_blocked"))
    assert "raw_synthetic_output" not in blocked
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))
    monkeypatch.setattr(sys, "argv", ["benchmark", "--replay", str(path)])
    benchmark.main()
    replay = json.loads(capsys.readouterr().out)
    assert replay["blocked_inputs"] == 1 and replay["invalid_responses"] == 0
