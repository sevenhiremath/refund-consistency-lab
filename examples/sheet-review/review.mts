import { execFileSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";

type LedgerRow = { row: number; refund_id: string; expected_paise: number };
type Refund = { refund_id: string; status: string; confirmed_paise: number };

export function compare(ledger: LedgerRow[], snapshot: unknown) {
  if (!snapshot || typeof snapshot !== "object" || !("refunds" in snapshot) || !Array.isArray(snapshot.refunds))
    throw new Error("Expected a HISAAB workspace response with a refunds array");
  const refunds = new Map<string, Refund>();
  for (const r of snapshot.refunds) {
    if (!r || typeof r.refund_id !== "string" || !r.refund_id || refunds.has(r.refund_id) ||
        !["succeeded", "failed", "review", "pending"].includes(r.status) ||
        !Number.isSafeInteger(r.confirmed_paise) || r.confirmed_paise < 0)
      throw new Error("Invalid or duplicate refund in workspace response");
    refunds.set(r.refund_id, r);
  }
  const counts = new Map<string, number>();
  for (const row of ledger) counts.set(row.refund_id, (counts.get(row.refund_id) ?? 0) + 1);
  const rows = ledger.map(row => {
    const r = refunds.get(row.refund_id);
    let reason = "matched";
    if (counts.get(row.refund_id)! > 1) reason = "duplicate spreadsheet ID";
    else if (!r) reason = "missing from workspace";
    else if (r.status !== "succeeded") reason = "workspace status: " + r.status;
    else if (r.confirmed_paise !== row.expected_paise) reason = "amount mismatch";
    return { ...row, confirmed_paise: r?.confirmed_paise ?? null, reason };
  });
  const workspaceOnly = [...refunds.keys()].filter(id => !counts.has(id)).sort();
  return { rows, workspaceOnly, needsReview: rows.filter(r => r.reason !== "matched").length + workspaceOnly.length };
}

async function main(args: string[]) {
  const [book, mode, source] = args;
  if (args.length !== 3 || !["--snapshot", "--workspace"].includes(mode))
    throw new Error("Usage: node review.mts ledger.xlsx --snapshot status.json | --workspace WORKSPACE_ID");
  const adapter = fileURLToPath(new URL("./workbook.py", import.meta.url));
  const ledger = JSON.parse(execFileSync(process.env.PYTHON || "python", [adapter, resolve(book)], { encoding: "utf8" }));
  let snapshot: unknown;
  if (mode === "--snapshot") snapshot = JSON.parse(await readFile(source, "utf8"));
  else {
    if (!/^[A-Za-z0-9_-]{1,128}$/.test(source)) throw new Error("Invalid workspace ID");
    const origin = new URL(process.env.LAB_BASE_URL || "http://127.0.0.1:8000");
    if (origin.protocol !== "https:" && !(origin.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(origin.hostname)))
      throw new Error("Use HTTPS or local HTTP");
    const key = process.env.INTEGRATION_API_KEY;
    if (!key) throw new Error("Set INTEGRATION_API_KEY");
    const response = await fetch(new URL("/v1/workspaces/" + source, origin), {
      headers: { Authorization: "Bearer " + key }, redirect: "error", signal: AbortSignal.timeout(10000)
    });
    if (!response.ok) throw new Error("Workspace request returned HTTP " + response.status);
    snapshot = await response.json();
  }
  const report = compare(ledger, snapshot);
  console.log(JSON.stringify(report, null, 2));
  process.exitCode = report.needsReview ? 2 : 0;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).catch(error => { console.error(error.message); process.exitCode = 1; });
}
