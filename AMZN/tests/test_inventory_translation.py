from __future__ import annotations

import unittest

from common.selectors import normalize_field


class InventoryTranslationTests(unittest.TestCase):
    def test_shipping_and_release_notices_with_variable_days_and_dates(self):
        for raw, expected in (
            ("Versandbereit in 1-2 Tagen", "Ready to ship in 1 to 2 days"),
            ("Versandbereit in 3–5 Tagen", "Ready to ship in 3 to 5 days"),
            ("Versandbereit in 6 bis 12 Tagen", "Ready to ship in 6 to 12 days"),
            ("Versandbereit in 1 Tag", "Ready to ship in 1 day"),
            ("Versandbereit in 5 Tagen", "Ready to ship in 5 days"),
            ("Dieser Artikel erscheint am 12. Februar 2027.", "This item will be released on February 12, 2027."),
            ("Dieser Artikel erscheint am 2. März 2029.", "This item will be released on March 2, 2029."),
            ("Dieser Artikel erscheint am January 9th 2028.", "This item will be released on January 9, 2028."),
            ("Auf Lager", "In Stock"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_field("inventory_status", raw), expected)
                self.assertEqual(normalize_field("inventory_status", expected), expected)
