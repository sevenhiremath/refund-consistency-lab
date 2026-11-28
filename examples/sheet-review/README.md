# Refund spreadsheet review

A finance operator has a workbook of expected INR refunds. Which rows can they close, and which ones still need an explanation? This read-only CLI compares an Excel sheet with one HISAAB workspace. It emits JSON with the original row number, both amounts in paise, and the reason for each decision.

## Try it

From this directory, use Node 24 and Python 3.10+.

```sh
python -m pip install -r requirements.txt
python workbook.py --sample ledger.xlsx
node review.mts ledger.xlsx --snapshot status.json
```

The sample has one match and four items to investigate. R2 is short by 50 paise. R3 is pending. R4 exists only in the sheet and R5 exists only in the workspace. Exit code 0 means everything matched, 2 means review is needed, and 1 means the input or request failed.

## Use an existing workspace

Set LAB_BASE_URL to the HISAAB server and INTEGRATION_API_KEY to its integration key in your environment. Run the following with the workspace ID. The client makes one authenticated GET request. Use HTTPS for remote servers. Set PYTHON to select a different Python interpreter.

```sh
node review.mts ledger.xlsx --workspace WORKSPACE_ID
```

Use a sheet named Refunds with the headers refund_id and expected_inr. Use one row per expected refund, literal IDs and positive INR values with up to two decimal places. Export formulas as values first. Use one payment workspace per run. Treat the output as a point-in-time review.

## Decisions and limits

* Excel reading stays in Python. TypeScript validates the API response and joins on refund ID, so reordering a sheet does not change the result.
* Compare integer paise. A pending or disputed refund needs attention even if a number looks right.
* Flag every repeated spreadsheet ID. Picking the first row could hide a duplicate or a conflicting expectation.
* Workspace-only IDs appear separately. Someone looking only at the sheet would miss them.
* This demo uses synthetic data. It reads a local workbook and can read a HISAAB workspace. It does not connect to a bank or modify a refund.

## Tests

```sh
python -m unittest test_workbook
node --test review.test.mts
```

The end-to-end test creates an actual workbook and checks both offline and authenticated HTTP modes against the same synthetic response served on localhost.
