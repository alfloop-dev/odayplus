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

it("verifies original attachment bytes, SHA-256, ETag, and size before returning a blob", async () => {
  vi.stubGlobal("crypto", webcrypto);
  const bytes = new TextEncoder().encode("%PDF-1.4 original lease");
  const digest = Buffer.from(await webcrypto.subtle.digest("SHA-256", bytes)).toString("hex");
  const attachment = {
    fileId: "avm-att-1",
    documentId: "lease",
    version: 2,
    filename: "lease_v2.pdf",
    contentType: "application/pdf",
    sizeBytes: bytes.length,
    sha256: digest,
    uploadedBy: "actual-finance",
    uploadedAt: "2026-12-21T00:00:00Z",
    expiresAt: null,
    revokedAt: null,
    revokedBy: null,
    revokedReason: null,
    status: "available" as const,
  };
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/auth/session") return new Response(JSON.stringify({ subject: context.subjectId }));
    if (url.endsWith("/context")) return new Response(JSON.stringify(context));
    return new Response(bytes, {
      headers: {
        "Content-Type": "application/pdf",
        "X-Content-SHA256": digest,
        "ETag": `"${digest}:v2"`,
      },
    });
  });
  const blob = await createAVMDealRoomClient(() => true, fetcher).downloadAttachment(detail, attachment);
  expect(blob.size).toBe(bytes.length);
  expect(blob.type).toBe("application/pdf");
  expect(fetcher.mock.calls.some(([url]) => String(url).endsWith("/attachments/avm-att-1?version=2"))).toBe(true);
});

it("rejects attachment download when ETag or SHA-256 does not match", async () => {
  vi.stubGlobal("crypto", webcrypto);
  const bytes = new TextEncoder().encode("%PDF-1.4 original lease");
  const digest = Buffer.from(await webcrypto.subtle.digest("SHA-256", bytes)).toString("hex");
  const attachment = {
    fileId: "avm-att-1",
    documentId: "lease",
    version: 1,
    filename: "lease.pdf",
    contentType: "application/pdf",
    sizeBytes: bytes.length,
    sha256: digest,
    uploadedBy: "actual-finance",
    uploadedAt: "2026-12-21T00:00:00Z",
    expiresAt: null,
    revokedAt: null,
    revokedBy: null,
    revokedReason: null,
    status: "available" as const,
  };
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/auth/session") return new Response(JSON.stringify({ subject: context.subjectId }));
    if (url.endsWith("/context")) return new Response(JSON.stringify(context));
    return new Response(bytes, {
      headers: {
        "Content-Type": "application/pdf",
        "X-Content-SHA256": digest,
        "ETag": `"${digest}:v99"`,
      },
    });
  });
  await expect(createAVMDealRoomClient(() => true, fetcher).downloadAttachment(detail, attachment)).rejects.toThrow("來源格式");
});

it("rejects late attachment bytes after auth context changes", async () => {
  vi.stubGlobal("crypto", webcrypto);
  let actual = context;
  const bytes = new TextEncoder().encode("%PDF-1.4 original lease");
  const digest = Buffer.from(await webcrypto.subtle.digest("SHA-256", bytes)).toString("hex");
  const attachment = {
    fileId: "avm-att-1",
    documentId: "lease",
    version: 1,
    filename: "lease.pdf",
    contentType: "application/pdf",
    sizeBytes: bytes.length,
    sha256: digest,
    uploadedBy: "actual-finance",
    uploadedAt: "2026-12-21T00:00:00Z",
    expiresAt: null,
    revokedAt: null,
    revokedBy: null,
    revokedReason: null,
    status: "available" as const,
  };
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url === "/auth/session") return new Response(JSON.stringify({ subject: actual.subjectId }));
    if (url.endsWith("/context")) return new Response(JSON.stringify(actual));
    actual = { ...context, contextKey: "c".repeat(64) };
    return new Response(bytes, { headers: { "Content-Type": "application/pdf", "X-Content-SHA256": digest, "ETag": `"${digest}:v1"` } });
  });
  await expect(createAVMDealRoomClient(() => true, fetcher).downloadAttachment(detail, attachment)).rejects.toBeInstanceOf(SupersededAVMRead);
});
