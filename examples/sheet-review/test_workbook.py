import tempfile
import unittest
from pathlib import Path
from openpyxl import Workbook
from workbook import COLUMNS, read


class WorkbookTests(unittest.TestCase):
    def ledger(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            book = Workbook()
            sheet = book.active
            sheet.title = "Refunds"
            for row in rows:
                sheet.append(row)
            path = Path(tmp, "test.xlsx")
            book.save(path)
            return read(path)

    def test_fractional_rupees(self):
        self.assertEqual(self.ledger([COLUMNS, ("A", 1.07)])[0]["expected_paise"], 107)

    def test_invalid_amounts(self):
        for value in ("=1+2", "1.001", 0, -5, True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Row 2"):
                self.ledger([COLUMNS, ("A", value)])

    def test_headers(self):
        with self.assertRaisesRegex(ValueError, "columns"):
            self.ledger([("refund_id", "expected_usd")])
