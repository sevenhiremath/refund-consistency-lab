import test from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { mkdtemp, rm, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { compare } from "./review.mts";

const run = promisify(execFile);
const row = { row: 2, refund_id: "A", expected_paise: 105 };
const refund = { refund_id: "A", status: "succeeded", confirmed_paise: 105 };

test("exact matches clear the review queue", () => {
  assert.equal(compare([row], {refunds: [refund]}).needsReview, 0);
});
test("both copies of a duplicate are flagged", () => {
  const report = compare([row, {...row, row: 3}], {refunds: [refund]});
  assert.deepEqual(report.rows.map(r => r.reason), Array(2).fill("duplicate spreadsheet ID"));
});
test("incomplete or ambiguous service data fails validation", () => {
  for (const snapshot of [{}, {refunds: [refund, refund]}, {refunds: [{...refund, confirmed_paise: 1.2}]}])
    assert.throws(() => compare([row], snapshot));
});
test("review and failed states are preserved for the operator", () => {
  for (const status of ["review", "failed"])
    assert.equal(compare([row], {refunds: [{...refund, status}]}).rows[0].reason, "workspace status: " + status);
});
test("real workbook and HTTP client produce the same report as the snapshot", async t => {
  const dir = await mkdtemp(join(tmpdir(), "sheet-review-"));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const book = join(dir, "ledger.xlsx");
  await run(process.env.PYTHON || "python", ["workbook.py", "--sample", book]);
  const fixture = await readFile("status.json", "utf8");
  let calls = 0;
  const server = createServer((req, res) => {
    calls++;
    assert.equal(req.method, "GET");
    assert.equal(req.url, "/v1/workspaces/demo");
    assert.equal(req.headers.authorization, "Bearer fixture-key");
    res.end(fixture);
  });
  await new Promise<void>(done => server.listen(0, "127.0.0.1", done));
  t.after(() => server.close());
  const addr = server.address();
  assert.ok(addr && typeof addr === "object");
  const env = {...process.env, LAB_BASE_URL: "http://127.0.0.1:" + addr.port, INTEGRATION_API_KEY: "fixture-key"};
  const reports = [];
  for (const args of [["--snapshot", "status.json"], ["--workspace", "demo"]]) {
    try { await run(process.execPath, ["review.mts", book, ...args], {env}); assert.fail("expected exceptions"); }
    catch (err) {
      const e = err as {code: number, stdout: string};
      assert.equal(e.code, 2);
      reports.push(JSON.parse(e.stdout));
    }
  }
  assert.equal(calls, 1);
  assert.deepEqual(reports[0], reports[1]);
  assert.equal(reports[0].needsReview, 4);
  assert.deepEqual(reports[0].workspaceOnly, ["R5"]);
  assert.deepEqual(reports[0].rows.map(r => r.reason), ["matched", "amount mismatch", "workspace status: pending", "missing from workspace"]);
});
