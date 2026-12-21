import { webcrypto } from "node:crypto";
import { afterEach, expect, it, vi } from "vitest";
import { createAVMDealRoomClient, SupersededAVMRead, type Detail, type ReportFormat } from "./avmDealRoomClient";

const context = { subjectId: "actual-finance", tenantId: "actual-tenant", contextKey: "a".repeat(64), canCreate: true };
const detail = { context, case: { case_id: "actual-case" } } as Detail;
const artifact = { exportId: "avm-export-abcd", filename: "avm-export-abcd.json", sha256: "b".repeat(64), bytes: 14 };
afterEach(() => { vi.unstubAllGlobals(); });

async function fixture(format: ReportFormat, changedHeader?: string) {
  vi.stubGlobal("crypto", webcrypto);
  const bytes = new TextEncoder().encode(format === "json" ? '{"value":12.5}' : "recorded bytes");
  const digest = Buffer.from(await webcrypto.subtle.digest("SHA-256", bytes)).toString("hex");
  const expected = { ...artifact, ...(format === "json" ? { sha256: digest, bytes: bytes.length } : {}) };
  const headers: Record<string, string> = { "X-AVM-Export-Id": expected.exportId, "X-Content-SHA256": digest,
    // Only headers already forwarded by the real authenticated BFF are used.
    "ETag": `"${digest}:${expected.sha256}"`,
    "Content-Type": { json: "application/json", csv: "text/csv", pdf: "application/pdf" }[format] };
  if (changedHeader) headers[changedHeader] = "wrong-binding";
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/auth/session") return new Response(JSON.stringify({ subject: context.subjectId }));
    if (url.endsWith("/context")) return new Response(JSON.stringify(context));
    return new Response(bytes, { headers });
  });
  return { client: createAVMDealRoomClient(() => true, fetcher), expected, bytes, fetcher };
}

it.each(["json", "csv", "pdf"] as const)("verifies %s bytes and the original canonical export binding", async (format) => {
  const { client, expected, bytes, fetcher } = await fixture(format);
  const blob = await client.download(detail, expected, format);
  expect(blob.size).toBe(bytes.length);
  expect(fetcher.mock.calls.some(([url]) => String(url).endsWith(`/avm-export-abcd?format=${format}`))).toBe(true);
});

it.each(["X-AVM-Export-Id", "X-Content-SHA256", "ETag", "Content-Type"])("rejects a mismatched %s before download", async (header) => {
  const { client, expected } = await fixture("pdf", header);
  await expect(client.download(detail, expected, "pdf")).rejects.toThrow("來源格式");
});

it("rejects a late binary response after the authenticated context changes", async () => {
  vi.stubGlobal("crypto", webcrypto);
  let actual = context;
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/auth/session") return new Response(JSON.stringify({ subject: actual.subjectId }));
    if (url.endsWith("/context")) return new Response(JSON.stringify(actual));
    actual = { ...context, contextKey: "c".repeat(64) };
    return new Response("must not download");
  });
  await expect(createAVMDealRoomClient(() => true, fetcher).download(detail, artifact, "csv")).rejects.toBeInstanceOf(SupersededAVMRead);
});
