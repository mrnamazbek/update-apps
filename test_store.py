"""The static site sells through hosted checkout only."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import build_site


class StoreTests(unittest.TestCase):
    receipt = "https://example-shop.gumroad.com/l/update-receipt"
    coffee = "https://example-shop.gumroad.com/coffee"

    def build(self, receipt="", coffee=""):
        with TemporaryDirectory() as directory:
            dest = Path(directory) / "site"
            with patch.dict("os.environ", {"GUMROAD_RECEIPT_URL": receipt,
                                           "GUMROAD_COFFEE_URL": coffee}):
                build_site.build(dest)
            self.assertEqual({file.name for file in dest.iterdir()},
                             {"index.html", "styles.css", "app.js"})
            return (dest / "index.html").read_text()

    def test_no_checkout_by_default(self):
        page = self.build()
        self.assertNotIn(".gumroad.com", page)
        for section in ("receipt", "coffee"):
            self.assertIn(f'id="{section}"', page)

    def test_independent_links(self):
        for receipt, coffee in ((self.receipt, ""), ("", self.coffee), (self.receipt, self.coffee)):
            page = self.build(receipt, coffee)
            self.assertEqual(page.count('href="' + self.receipt + '"'), int(bool(receipt)))
            self.assertEqual(page.count('href="' + self.coffee + '"'), int(bool(coffee)))
            self.assertEqual("Sales are not open yet" in page, not receipt)
            self.assertEqual("Tips are not open yet" in page, not coffee)

    def test_wrong_seller_or_untrusted_checkout_fails_build(self):
        for url in (self.coffee, self.receipt + '?ref=foo', self.receipt + '#fragment',
                    self.receipt.replace("https:", "http:"), self.receipt + '" onclick="x',
                    self.receipt.replace(".com", ".com.example.org"),
                    self.receipt.replace("example-shop", "another-seller"),
                    self.receipt.replace("example-shop", "alice@another"),
                    self.receipt + "\n", "https://gumroad.com/l/item"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.build(url, self.coffee)
        with self.assertRaises(ValueError):
            self.build(self.receipt, self.receipt)
