import { payloadContainsSeedData } from "../operatorDataMode";
import type { ListingPhotoRecord, ListingPhotoVersionRef } from "./ListingPhotoHistory";

// Read side of one Radar listing: photo status, published value changes and
// the bytes of a currently usable photo. Every read is bound to the
// authenticated session that asked for it; a superseded read is discarded.

export type ListingFieldChange = {
  field: string; before: string | number | null; after: string | number | null;
  correctionRef: string | null; masked: boolean;
};
export type ListingVersion = {
  version: ListingPhotoVersionRef; recordedAt: string; changeKind: string;
  changes: ListingFieldChange[]; unavailableReason: string | null;
};
export type ListingHistory = {
  tenantId: string; listingId: string; photos: ListingPhotoRecord; versions: ListingVersion[];
};
export type ListingHistoryResult<T> = { ok: true; value: T } | { ok: false; superseded: true }
  | { ok: false; denied: boolean; message: string };
export type ListingHistoryRequestOptions = { signal?: AbortSignal };
export type ListingHistoryReader = {
  read: (listingId: string, options?: ListingHistoryRequestOptions) => Promise<ListingHistoryResult<ListingHistory>>;
  photo: (listingId: string, contentSha256: string, options?: ListingHistoryRequestOptions) => Promise<ListingHistoryResult<Blob>>;
};

const IMAGE_TYPES = ["image/jpeg", "image/png", "image/webp"];
const object = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === "object" && !Array.isArray(value);
const photoState = (value: unknown): boolean => object(value) && typeof value.listingId === "string"
  && typeof value.label === "string" && ["HAS_PHOTO", "NO_PHOTO", "REJECTED", "INVALIDATED"].includes(String(value.status))
  && Array.isArray(value.photos)
  && value.photos.every((photo) => object(photo) && /^[a-f0-9]{64}$/.test(String(photo.contentSha256)));

function isListingHistory(value: unknown, listingId: string): value is ListingHistory {
  return object(value) && value.listingId === listingId && object(value.photos) && photoState(value.photos.current)
    && Array.isArray(value.photos.history) && value.photos.history.every(photoState)
    && Array.isArray(value.versions) && value.versions.every((row) => object(row) && object(row.version)
      && typeof row.recordedAt === "string" && Array.isArray(row.changes) && row.changes.every(object));
}

export function createListingHistoryReader(
  headers: Record<string, string>, capture: () => () => Promise<boolean>, transport: typeof fetch = fetch,
): ListingHistoryReader {
  async function request<T>(
    listingId: string, suffix: string, label: string, consume: (response: Response) => Promise<T>,
    options?: ListingHistoryRequestOptions,
  ): Promise<ListingHistoryResult<T>> {
    const signal = options?.signal;
    const guard = capture(), correlationId = crypto.randomUUID();
    const current = async () => {
      if (signal?.aborted) return false;
      try { return (await guard()) && !signal?.aborted; } catch { return false; }
    };
    try {
      if (!await current()) return { ok: false, superseded: true };
      const response = await transport(
        `/api/v1/operator/network-listings/listings/${encodeURIComponent(listingId)}/${suffix}`,
        {
          cache: "no-store",
          credentials: "include",
          headers: { ...headers, "X-Correlation-Id": correlationId },
          ...(signal ? { signal } : {}),
        },
      );
      if (!await current()) return { ok: false, superseded: true };
      if (!response.ok) {
        const denied = [401, 403, 404].includes(response.status);
        return { ok: false, denied, message: `${label}${denied ? "目前無法存取" : "讀取失敗"}（HTTP ${response.status}）。追蹤：${correlationId}` };
      }
      const value = await consume(response);
      return await current() ? { ok: true, value } : { ok: false, superseded: true };
    } catch {
      return await current()
        ? { ok: false, denied: false, message: `${label}未通過讀取或核對，未顯示。追蹤：${correlationId}` }
        : { ok: false, superseded: true };
    }
  }
  return {
    read: (listingId, options) => request(listingId, "history", "照片與更新歷程", async (response) => {
      const value: unknown = await response.json();
      if (!isListingHistory(value, listingId) || payloadContainsSeedData(value)) throw new Error("invalid-history");
      return value;
    }, options),
    photo: (listingId, contentSha256, options) => request(listingId, `photos/${contentSha256}`, "照片", async (response) => {
      const type = response.headers.get("content-type") ?? "";
      if (!IMAGE_TYPES.includes(type) || response.headers.get("x-content-type-options") !== "nosniff") throw new Error("unsafe-response");
      const bytes = await response.arrayBuffer();
      const actual = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)))
        .map((value) => value.toString(16).padStart(2, "0")).join("");
      if (actual !== contentSha256) throw new Error("bytes-mismatch");
      return new Blob([bytes], { type });
    }, options),
  };
}
