# 📡 free trading signals — daily picks: https://194-242-56-10.sslip.io/m/gh
import unittest
from datetime import timedelta

from . import example as ex


class AccountingTests(unittest.TestCase):
    def test_split_dividend_fee_and_mark(self):
        book = ex.replay(ex.entries())
        self.assertEqual(book.cash[ex.USD], ex.usd("607.50"))
        self.assertEqual(book.positions[ex.LISTING.listing_id], 20)
        self.assertEqual(ex.marked(book, ex.CLOSE + timedelta(minutes=1)), ex.usd("1027.50"))

    def test_future_and_stale(self):
        book = ex.replay(ex.entries())
        with self.assertRaisesRegex(ValueError, "Future"):
            ex.marked(book, ex.CLOSE)
        with self.assertRaisesRegex(ValueError, "Stale"):
            ex.marked(book, ex.CLOSE + timedelta(days=1))

    def test_duplicate_event(self):
        rows = ex.entries()
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            ex.replay([*rows, rows[0]])
