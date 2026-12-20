"""Regression tests for the published studies."""

import json
import unittest
from pathlib import Path

if __package__:
    from . import long_history, replay
else:
    import long_history
    import replay


class ResearchTests(unittest.TestCase):
    def test_entry_and_exit(self):
        path = replay.portfolio_path({"q": {"X": 1}}, {"q": {"growth": {"X": 1.2}}}, 25, ["q"])
        self.assertAlmostEqual(path["q"], 1.2 * 0.9975 / 1.0025)

    def test_drift_cost(self):
        held, cash = replay.rebalance({"A": 0.7, "B": 0.3}, 0, {"A": 0.5, "B": 0.5}, 0.0025)
        self.assertAlmostEqual(sum(held.values()) + cash, 0.999)

    def test_ties(self):
        self.assertEqual(replay.select(dict(a=2, b=1, c=1), 2), dict(a=0.5, b=0.25, c=0.25))

    def test_date_boundaries(self):
        data = replay.synthetic()
        row = data["annual"]["2011"]["Firm 01"]
        row["filed"] = "2011-03-31"
        with self.assertRaises(ValueError):
            replay.evaluate(data)
        row.update(filed="2011-02-20", disclosed="2011-08-01")
        with self.assertRaises(ValueError):
            replay.evaluate(data)

    def test_missing_return(self):
        data = replay.synthetic()
        del data["histories"]["Synthetic"]["2011-11"]["Firm 01"]
        with self.assertRaises(ValueError):
            replay.evaluate(data)

    def test_demo_and_refresh(self):
        data = replay.synthetic()
        plans = replay.plans(data["annual"], sorted(data["annual"]["2011"]))
        self.assertEqual(plans["delayed"]["2012-08"], plans["blend"]["2012-05"])
        out = replay.evaluate(data)["Synthetic"]
        self.assertGreater(out["0"]["rules"]["blend"], out["25"]["rules"]["blend"])
        self.assertEqual(len(out["25"]["exclusions"]), 12)

    def test_paired_constant_series(self):
        self.assertAlmostEqual(long_history.cagr([1.1] * 5), 10)
        low, high = long_history.interval([1.1] * 5, [1.0] * 5)
        self.assertAlmostEqual(low, 10)
        self.assertAlmostEqual(high, 10)

    def test_published_claim(self):
        page = Path(__file__).with_name("report.html").read_text()
        data = json.loads(
            page.split('<script type="application/json" id="results">')[1].split("</script>")[0]
        )
        for history in data.values():
            row = history["25"]
            self.assertGreater(row["rules"]["blend"], row["benchmark"])
            self.assertLess(row["rules"]["delayed"], row["benchmark"])
            self.assertEqual(
                {k for k, v in row["exclusions"].items() if v < 0}, {"WFC", "JPM", "PFE", "AAPL"}
            )
