# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
"""Separate long-history style diagnostic using two local public research tables."""

import argparse
import csv
import hashlib
import html
import io
import json
import math
import os
import random
import re
import stat
import zipfile
from pathlib import Path
from statistics import mean


def read_regular_file(path: Path, *, max_bytes: int) -> bytes:
    """Reject special files and leaf symlinks before reading the input."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Input must be a regular file")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise ValueError("Input exceeds size limit")
    return raw


YEARS = range(1961, 2011)
LATER = range(2011, 2016)
SAMPLE = range(1961, 2016)
LIMIT = 8_000_000


def styles(raw, quality=False):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        (member,) = archive.infolist()
        if member.file_size > LIMIT:
            raise ValueError("Oversized style table")
        lines = archive.read(member).decode("latin1").splitlines()
    heading = "Average Value Weighted Returns -- Annual"
    (start,) = [i + 1 for i, line in enumerate(lines) if line.strip() == heading]
    header = lines[start].strip()
    expected = ["SMALL LoBM", "ME1 BM2", "ME1 BM3", "ME1 BM4", "SMALL HiBM"]
    expected.extend(f"ME{i} BM{j}" for i in range(2, 5) for j in range(1, 6))
    expected.extend(["BIG LoBM", "ME5 BM2", "ME5 BM3", "ME5 BM4", "BIG HiBM"])
    if quality:
        expected = [f"BM{i} OP{j}" for i in range(1, 6) for j in range(1, 6)]
        expected[0], expected[4] = "LoBM LoOP", "LoBM HiOP"
        expected[20], expected[24] = "HiBM LoOP", "HiBM HiOP"
    if header.split(",") != ["", *expected]:
        raise ValueError("Unknown portfolio ordering")
    rows = {}
    for row in csv.reader(lines[start + 1 :]):
        if not row or not row[0].strip().isdigit() or int(row[0]) > SAMPLE[-1]:
            break
        year = int(row[0])
        if year in SAMPLE:
            values = list(map(float, row[1:]))
            if (
                year in rows
                or len(values) != 25
                or any(not math.isfinite(v) or v <= -99.99 for v in values)
            ):
                raise ValueError("Invalid portfolio year")
            rows[year] = [1 + v / 100 for v in values]
    return rows


def benchmark(raw):
    text = html.unescape(raw.decode("latin1"))
    rows = {}
    recognized = False
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.I | re.S):
        cells = [
            " ".join(re.sub("<[^>]*>", "", v).split())
            for v in re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.I | re.S)
        ]
        if len(cells) < 2:
            continue
        if cells[1].startswith("S&P 500 (includes dividends)"):
            recognized = True
        if not cells[0].isdigit():
            continue
        y = int(cells[0])
        if y >= SAMPLE.stop:
            break
        if y in SAMPLE:
            if not recognized or y in rows or not cells[1].endswith("%"):
                raise ValueError("Unknown or duplicate index row")
            g = 1 + float(cells[1][:-1]) / 100
            if not math.isfinite(g) or g <= 0:
                raise ValueError("Invalid index growth")
            rows[y] = g
    return rows


def cagr(path):
    return 100 * math.expm1(mean(map(math.log, path)))


def interval(a, b):
    """Paired circular five-year blocks, resampling the same years on both sides."""
    rng = random.Random(3701)
    n = len(a)

    def draw():
        ids = [(start + j) % n for start in rng.choices(range(n), k=n // 5) for j in range(5)]
        return cagr([a[i] for i in ids]) - cagr([b[i] for i in ids])

    draws = sorted(draw() for _ in range(4000))
    return [draws[99], draws[3899]]


def study(rows, index):
    if set(rows) != set(SAMPLE) or set(index) != set(SAMPLE):
        raise ValueError("Require all 55 paired years")
    groups = {
        "large_value": [24],
        "upper_three_value": range(14, 25, 5),
        "upper_three_control": range(10, 25),
        "large_control": range(20, 25),
        "all_sizes_value": range(4, 25, 5),
        "all_sizes_control": range(25),
    }
    controls = {k + "_value": k + "_control" for k in ("large", "upper_three", "all_sizes")}
    return compare(rows, index, YEARS, groups, controls)


def quality_study(rows, index):
    years = range(1966, 2011)
    if not set(range(1966, 2016)) <= rows.keys() & index.keys():
        raise ValueError("Incomplete profitability history")
    groups = {
        "joint": [18, 19, 23, 24],
        "value": [*range(15, 25)],
        "profitable": [i for i in range(25) if i % 5 >= 3],
        "all": range(25),
    }
    return compare(
        rows, index, years, groups, {"joint": "value", "value": "all", "profitable": "all"}
    )


def compare(rows, index, years, groups, controls):
    market = [index[y] for y in years]
    result = dict(
        status="style_diagnostic_only",
        index_cagr=cagr(market),
        later_index_cagr=cagr([index[y] for y in LATER]),
        rules={},
    )
    paths = {}
    for name, columns in groups.items():
        gross = [mean(rows[y][i] for i in columns) for y in years]
        # One fully funded round trip per year, a cost scenario with unknown internal turnover.
        net = {b: [g * (10000 - b) / (10000 + b) for g in gross] for b in (0, 10, 25, 50, 100)}
        path = paths[name] = net[25]

        def gaps(a, b, n, step):
            return [cagr(a[i : i + n]) - cagr(b[i : i + n]) for i in range(0, len(a) - n + 1, step)]

        rolling = gaps(path, market, 10, 1)
        result["rules"][name] = dict(
            cagr={b: cagr(p) for b, p in net.items()},
            later_cagr_at_25=cagr(
                [mean(rows[y][i] for i in columns) * 9975 / 10025 for y in LATER]
            ),
            decade_gap_at_25=gaps(path, market, 10, 10),
            worst_rolling_gap=min(rolling),
            winning_windows=sum(v > 0 for v in rolling),
            index_interval_pp=interval(path, market),
        )
    for rule, control in controls.items():
        a, b = paths[rule], paths[control]
        result["rules"][rule].update(
            control=control, control_gap_pp=cagr(a) - cagr(b), control_interval_pp=interval(a, b)
        )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("french_zip", type=Path)
    parser.add_argument("index_html", type=Path)
    parser.add_argument("--quality", type=Path)
    args = parser.parse_args()
    files = [read_regular_file(p, max_bytes=LIMIT) for p in (args.french_zip, args.index_html)]
    result = study(styles(files[0]), benchmark(files[1]))
    if args.quality:
        files.append(read_regular_file(args.quality, max_bytes=LIMIT))
        result["profitability"] = quality_study(styles(files[2], quality=True), benchmark(files[1]))
    result["sha256"] = [hashlib.sha256(f).hexdigest() for f in files]
    print(json.dumps(result, indent=2, allow_nan=False))
