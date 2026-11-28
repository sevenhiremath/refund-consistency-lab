"""Read an INR refund ledger or generate the sample workbook."""
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook, load_workbook

COLUMNS = ("refund_id", "expected_inr")


def sample(path):
    if Path(path).exists():
        raise ValueError("Choose a new filename for the sample")
    book = Workbook()
    sheet = book.active
    sheet.title = "Refunds"
    for row in [COLUMNS, ("R1", 300), ("R2", 75.50), ("R3", 20), ("R4", 99)]:
        sheet.append(row)
    book.save(path)


def read(path):
    book = load_workbook(path, read_only=True, data_only=False)
    try:
        if "Refunds" not in book.sheetnames:
            raise ValueError("Expected a sheet named Refunds")
        rows = iter(book["Refunds"].values)
        header = next(rows, ())
        if tuple(header[:2]) != COLUMNS or any(v is not None for v in header[2:]):
            raise ValueError("Expected columns refund_id and expected_inr")
        result = []
        for number, row in enumerate(rows, 2):
            if all(value is None for value in row):
                continue
            key, amount = row[:2]
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key):
                raise ValueError(f"Row {number}: invalid refund ID")
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", str(amount)):
                raise ValueError(f"Row {number}: enter a positive INR amount with at most two decimals")
            paise = int(Decimal(str(amount)) * 100)
            if not 0 < paise <= 2**53 - 1:
                raise ValueError(f"Row {number}: amount outside supported range")
            result.append(dict(row=number, refund_id=key, expected_paise=paise))
        return result
    finally:
        book.close()


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--sample"]:
            sample(sys.argv[2])
        else:
            print(json.dumps(read(sys.argv[1])))
    except Exception as exc:
        sys.exit(str(exc))
