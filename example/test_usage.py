import unittest

from usage import billed_tokens


class UsageTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(billed_tokens([]), 0)

    def test_distinct(self):
        self.assertEqual(billed_tokens([("a", 4), ("b", 4)]), 8)

    def test_replayed_receipt(self):
        self.assertEqual(billed_tokens([("a", 4), ("b", 3), ("a", 4)]), 7)
