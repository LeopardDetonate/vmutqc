# 📡 Trading signals: https://194-242-56-10.sslip.io/m/gh
"""Reproduce the valuation stress test with synthetic or user-supplied data."""

import argparse
import json
import math
import random
from datetime import date
from pathlib import Path
from statistics import mean


def rebalance(held, cash, weights, rate):
    """Solve for fully funded positions after charging on the traded amount."""
    nav = cash + math.fsum(held.values())
    after = nav
    for _ in range(40):
        traded = math.fsum(abs(after * weights.get(s, 0) - value) for s, value in held.items())
        updated = nav - rate * traded
        if math.isclose(updated, after, rel_tol=1e-15):
            return {s: updated * weights.get(s, 0) for s in held}, (0.0 if weights else updated)
        after = updated
    raise ValueError("Portfolio costs did not reconcile")


def portfolio_path(targets, inputs, bps, dates):
    universe = tuple(inputs[dates[0]]["growth"])
    held, cash = dict.fromkeys(universe, 0.0), 1.0
    path = {}
    for entry in dates:
        weights = targets[entry]
        if (
            inputs[entry]["growth"].keys() != held.keys()
            or not weights.keys() <= held.keys()
            or any(not math.isfinite(v) or v < 0 for v in weights.values())
            or not math.isclose(math.fsum(weights.values()), 1)
        ):
            raise ValueError("Invalid holdings or changing return universe")
        held, cash = rebalance(held, cash, weights, bps / 10000)
        for s in universe:
            g = inputs[entry]["growth"][s]
            if not math.isfinite(g) or g <= 0:
                raise ValueError(f"Invalid return for {s} at {entry}")
            held[s] *= g
        path[entry] = cash + math.fsum(held.values())
    _, cash = rebalance(held, cash, {}, bps / 10000)
    path[dates[-1]] = cash
    return path


def select(scores, k=5):
    if len(scores) < k or k < 1:
        raise ValueError("Insufficient stocks")
    boundary = sorted(scores.values(), reverse=True)[k - 1]
    remaining = k - sum(v > boundary for v in scores.values())
    ties = sum(v == boundary for v in scores.values())
    return {
        s: 1 / k if v > boundary else remaining / (k * ties)
        for s, v in scores.items()
        if v >= boundary
    }


RULES = ("blend", "broad", "delayed", "latest", "average", "improvement", "equal")
COSTS = (0, 10, 25)
YEARS = range(2011, 2016)
DATES = tuple(
    f"{y}-{m:02}" for y in YEARS for m in (2, 5, 8, 11) if "2011-11" <= f"{y}-{m:02}" <= "2015-08"
)


def scores(rows, year, names):
    values = {}
    for name in names:
        row = rows[name]
        mark = date(year, 3, 31)
        if not (
            date.fromisoformat(row["filed"])
            < mark
            < date.fromisoformat(row["disclosed"])
            < date(year, 8, 1)
        ):
            raise ValueError("Filing or price disclosure outside its information cutoff")
        price = row["price"]
        eps = row["eps"]
        if (
            len(eps) != 3
            or not math.isfinite(price)
            or price <= 0
            or not all(math.isfinite(v) for v in eps)
        ):
            raise ValueError("Invalid price or EPS triplet")
        a, b, c = [v / price for v in eps]
        values[name] = dict(latest=c, average=mean((a, b, c)), improvement=c - b)
    factors = {k: {n: values[n][k] for n in names} for k in ("latest", "average", "improvement")}

    def rank(f, n):
        return sum((x < f[n]) + (x <= f[n]) for x in f.values())

    factors["blend"] = {
        n: sum(rank(factors[k], n) for k in ("average", "improvement")) for n in names
    }
    weights = {k: select(f) for k, f in factors.items()}
    weights["broad"] = select(factors["blend"], 10)
    weights["equal"] = dict.fromkeys(names, 1 / len(names))
    return weights


def plans(annual, names):
    weights = {y: scores(annual[str(y)], y, names) for y in YEARS}

    def target(d, rule):
        delayed = rule == "delayed"
        year = int(d[:4]) - (d[5:] < ("11" if delayed else "08"))
        return weights[year]["blend" if delayed else rule]

    return {k: {d: target(d, k) for d in DATES} for k in RULES}


def evaluate(data):
    annual = data["annual"]
    names = sorted(annual["2011"])
    if len(names) < 11 or any(set(annual[str(y)]) != set(names) for y in YEARS):
        raise ValueError("Need a fixed roster of at least eleven issuers")
    index = data["index"]
    if set(index) != set(DATES) or any(not math.isfinite(v) or v <= 0 for v in index.values()):
        raise ValueError("Incomplete or invalid benchmark")
    benchmark = 100 * (math.prod(index.values()) - 1)
    targets = plans(annual, names)
    alternatives = {n: plans(annual, [s for s in names if s != n])["blend"] for n in names}
    result = {}
    for source, returns in data["histories"].items():
        if set(returns) != set(DATES) or any(set(row) != set(names) for row in returns.values()):
            raise ValueError("Incomplete return panel")
        panel = {d: {"growth": returns[d]} for d in DATES}

        def total(weights, bps, inputs=panel):
            return 100 * (portfolio_path(weights, inputs, bps, DATES)[DATES[-1]] - 1)

        result[source] = {
            str(b): dict(
                benchmark=benchmark,
                rules={k: total(w, b) for k, w in targets.items()},
                exclusions={n: total(w, b) - benchmark for n, w in alternatives.items()},
            )
            for b in COSTS
        }
    return result


def synthetic():
    rng = random.Random(391)
    names = [f"Firm {i:02}" for i in range(1, 13)]
    annual = {
        str(y): {
            n: dict(
                filed=f"{y}-02-24",
                disclosed=f"{y}-05-31",
                price=rng.uniform(30, 90),
                eps=[rng.uniform(-1, 6) for _ in range(3)],
            )
            for n in names
        }
        for y in YEARS
    }
    market = {d: rng.uniform(0.88, 1.16) for d in DATES}
    growth = {d: {n: market[d] * rng.uniform(0.82, 1.18) for n in names} for d in DATES}
    return dict(annual=annual, index=market, histories={"Synthetic": growth})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="Local JSON in the example schema")
    parser.add_argument("--example", action="store_true", help="Print synthetic inputs")
    args = parser.parse_args()
    if args.example:
        print(json.dumps(synthetic(), indent=2))
    else:
        data = json.loads(args.input.read_bytes()) if args.input else synthetic()
        print(
            json.dumps(
                dict(sample="supplied" if args.input else "synthetic", results=evaluate(data)),
                indent=2,
                allow_nan=False,
            )
        )
