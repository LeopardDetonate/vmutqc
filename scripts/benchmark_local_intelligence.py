#!/usr/bin/env python3
# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Small synthetic smoke benchmark; only explicit offline local inference, no downloads."""

import argparse
import json
import os
import shutil
from collections import Counter
from pathlib import Path
from statistics import median
from time import perf_counter

from pydantic import BaseModel, Field, TypeAdapter

from quant_platform.factor_definitions import DEFAULTS
from quant_platform.local_intelligence import (
    EXTRACTION_VERSION,
    INFERENCE_OPTIONS,
    PROMPT_VERSION,
    InvalidInterpretation,
    ModelUnavailable,
    Ollama,
    StateMention,
    parse_interpretation,
    screen_untrusted_text,
)


class Case(BaseModel):
    headline: str
    expected: list[StateMention] = Field(max_length=12)


CORE_FIELDS = (
    "scope",
    "factor",
    "kind",
    "timing",
    "entity_text",
    "speaker_text",
    "time_text",
    "value_text",
)


def signature(item: StateMention) -> tuple[str, ...]:
    """Strict core field match; alternate valid spans may need human review."""
    return tuple(str(getattr(item, field)).casefold().strip() for field in CORE_FIELDS)


def field_matches(expected: StateMention, actual: StateMention) -> dict[str, bool]:
    """Conditional diagnostic for one-to-one cases, not a replacement for exact recall."""
    return {
        field: left == right
        for field, left, right in zip(
            CORE_FIELDS, signature(expected), signature(actual), strict=True
        )
    }


def compare(expected: list[StateMention], actual: list[StateMention]) -> tuple[int, int, int]:
    gold = Counter(signature(x) for x in expected)
    predicted = Counter(signature(x) for x in actual)
    return sum((gold & predicted).values()), sum(predicted.values()), sum(gold.values())


def hardware() -> dict[str, float | int | None]:
    result: dict[str, float | int | None] = {
        "logical_cpus": os.cpu_count(),
        "disk_free_gib": round(shutil.disk_usage(Path.cwd()).free / 2**30, 2),
    }
    path = Path("/proc/meminfo")
    if path.is_file():
        for line in path.read_text().splitlines():
            name, _, rest = line.partition(":")
            if name in ("MemTotal", "MemAvailable"):
                result[name + "_gib"] = round(int(rest.split()[0]) / 2**20, 2)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", help="Already installed local Ollama model:tag")
    parser.add_argument("--offline-confirmed", action="store_true")
    parser.add_argument("--suite", choices=("smoke", "challenge"))
    parser.add_argument("--replay", type=Path, help="Replay complete synthetic raw outputs offline")
    parser.add_argument("--limit", type=int, help="Run first N cases; default is entire suite")
    parser.add_argument(
        "--show-output",
        action="store_true",
        help="Include model output and expected claims for synthetic cases only",
    )
    args = parser.parse_args()
    replay = None
    if args.replay:
        if args.model or args.offline_confirmed or args.suite or args.limit is not None:
            parser.error("Replay uses the supplied report's model, suite and case selection")
        try:
            if args.replay.stat().st_size > 1_000_000:
                raise ValueError
            replay = json.loads(args.replay.read_text())
            if replay["synthetic"] is not True or replay["suite"] not in ("smoke", "challenge"):
                raise ValueError
            suite = replay["suite"]
            model, digest, prompt = replay["model"], replay["digest"], replay["prompt_version"]
            if not all(isinstance(value, str) and value for value in (model, digest, prompt)):
                raise ValueError
            options = replay["inference_options"]
            if not isinstance(options, dict):
                raise ValueError
            limit = replay["examples"]
            if type(limit) is not int or limit != len(replay["details"]):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            parser.error("Supply a complete synthetic benchmark report")
    else:
        if not args.model:
            print(json.dumps(hardware(), indent=2))
            return
        suite = args.suite or "smoke"
        model, prompt, options = args.model, PROMPT_VERSION, INFERENCE_OPTIONS
    fixture = "benchmark.json" if suite == "smoke" else "challenge.json"
    cases = TypeAdapter(list[Case]).validate_json(
        (Path("research/intelligence") / fixture).read_bytes()
    )
    if replay is None:
        limit = len(cases) if args.limit is None else args.limit
    if not 1 <= limit <= len(cases) or (replay is None and not args.offline_confirmed):
        parser.error(f"Confirm cloud-disabled local Ollama and select 1–{len(cases)} cases")
    cases = cases[:limit]
    outputs: list[str] = []
    client = None
    if replay is not None:
        try:
            for case, detail in zip(cases, replay["details"], strict=True):
                if detail["headline"] != case.headline:
                    raise ValueError
                # A deterministic input block needs no raw model output. Re-screen
                # against the current policy rather than trusting report metadata.
                try:
                    screen_untrusted_text(case.headline)
                except InvalidInterpretation:
                    outputs.append("")
                    continue
                raw = detail["raw_synthetic_output"]
                if (
                    not isinstance(raw, str)
                    or len(raw) >= 2000
                    or detail.get("raw_synthetic_output_truncated", False)
                ):
                    raise ValueError
                outputs.append(raw)
        except (ValueError, KeyError, TypeError, AttributeError):
            parser.error("Replay requires matching fixture headlines and complete raw outputs")
    else:
        client = Ollama()
        digest = client.digest(model)
    before = hardware()
    hits = predicted = expected = invalid = exact = false_claim_cases = 0
    latencies: list[float] = []
    details: list[dict[str, object]] = []
    field_correct: Counter[str] = Counter()
    single_pairs = 0
    raw_hits = raw_predicted = raw_invalid = recovered = timing_repairs = 0
    negative_cases = negative_abstentions = blocked_inputs = 0
    for index, case in enumerate(cases):
        start = perf_counter()
        diagnostic: dict[str, object] = {}
        original = None
        try:
            screen_untrusted_text(case.headline)
        except InvalidInterpretation as exc:
            blocked_inputs += 1
            expected += len(case.expected)
            negative_cases += int(not case.expected)
            elapsed = perf_counter() - start
            latencies.append(elapsed)
            details.append(
                {
                    "headline": case.headline,
                    "valid": False,
                    "input_blocked": True,
                    "error_code": exc.code,
                    "matches": 0,
                    "predicted": 0,
                    "expected": len(case.expected),
                    "seconds": elapsed,
                }
            )
            continue
        try:
            raw = (
                client.interpret(model, case.headline, "unresolved", DEFAULTS)
                if client is not None
                else outputs[index]
            )
            if args.show_output:
                diagnostic["raw_synthetic_output"] = raw[:2000]
                diagnostic["raw_synthetic_output_truncated"] = len(raw) >= 2000
            try:
                original = parse_interpretation(
                    raw, case.headline, DEFAULTS, scoped_only=True, normalize_time=False
                )
            except InvalidInterpretation as exc:
                diagnostic["raw_error_code"] = exc.code
            else:
                raw_matches, raw_produced, _ = compare(case.expected, original.mentions)
                raw_hits += raw_matches
                raw_predicted += raw_produced
                diagnostic["raw_matches"] = raw_matches
            parsed = parse_interpretation(raw, case.headline, DEFAULTS, scoped_only=True)
        except ModelUnavailable:
            raise SystemExit("Local model unavailable; benchmark incomplete") from None
        except InvalidInterpretation as exc:
            diagnostic.update(error_code=exc.code, schema_issues=list(exc.issues))
            invalid += 1
            matches, produced, gold = 0, 0, len(case.expected)
            valid = False
        else:
            matches, produced, gold = compare(case.expected, parsed.mentions)
            if original is None:
                recovered += 1
                diagnostic["recovered_response"] = True
            else:
                repairs = sum(
                    (a.timing, a.time_text) != (b.timing, b.time_text)
                    for a, b in zip(original.mentions, parsed.mentions, strict=True)
                )
                timing_repairs += repairs
                diagnostic["temporal_repairs"] = repairs
            valid = True
            if produced == gold == 1:
                fields = field_matches(case.expected[0], parsed.mentions[0])
                diagnostic["field_matches"] = fields
                field_correct.update(key for key, matched in fields.items() if matched)
                single_pairs += 1
            if args.show_output:
                diagnostic["actual_claims"] = [item.model_dump() for item in parsed.mentions]
                if original is not None:
                    diagnostic["raw_claims"] = [item.model_dump() for item in original.mentions]
        raw_invalid += int(original is None)
        if args.show_output:
            diagnostic["expected_claims"] = [item.model_dump() for item in case.expected]
        latencies.append(perf_counter() - start)
        hits += matches
        predicted += produced
        expected += gold
        exact += int(valid and matches == produced == gold)
        false_claim_cases += int(valid and gold == 0 and produced > 0)
        negative_cases += int(gold == 0)
        negative_abstentions += int(valid and gold == produced == 0)
        details.append(
            {
                "headline": case.headline,
                "valid": valid,
                "matches": matches,
                "predicted": produced,
                "expected": gold,
                "seconds": latencies[-1],
                **diagnostic,
            }
        )
    if client is not None and client.digest(model) != digest:
        raise SystemExit("Model changed during benchmark; discard results")
    print(
        json.dumps(
            {
                "synthetic": True,
                "model": model,
                "digest": digest,
                "prompt_version": prompt,
                "extraction_version": EXTRACTION_VERSION,
                "inference_options": options,
                "suite": suite,
                "mode": "replay" if replay is not None else "inference",
                "latency_scope": "local_parsing" if replay is not None else "inference_and_parsing",
                "examples": len(cases),
                "invalid_responses": invalid,
                "blocked_inputs": blocked_inputs,
                "exact_examples": exact,
                "strict_claim_precision": hits / predicted if predicted else None,
                "raw_invalid_responses": raw_invalid,
                "recovered_responses": recovered,
                "raw_strict_claim_precision": raw_hits / raw_predicted if raw_predicted else None,
                "raw_strict_claim_recall": raw_hits / expected if expected else None,
                "temporal_repairs": timing_repairs,
                "temporal_repairs_scope": "claims_in_responses_valid_before_repair",
                "strict_claim_recall": hits / expected if expected else None,
                "false_claim_cases": false_claim_cases,
                "negative_cases": negative_cases,
                "valid_negative_abstentions": negative_abstentions,
                "single_pair_cases": single_pairs,
                "single_pair_field_accuracy": {
                    field: field_correct[field] / single_pairs if single_pairs else None
                    for field in CORE_FIELDS
                },
                "median_seconds": median(latencies),
                "total_seconds": sum(latencies),
                "hardware_before": before,
                "hardware_after": hardware(),
                "details": details,
                "limitations": (
                    "Synthetic benchmark, strict core fields; "
                    "not held-out real-world accuracy or peak memory."
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
