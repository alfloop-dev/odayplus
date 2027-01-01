"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import styles from "../networkFindAreas.module.css";
import type { ListingHistory, ListingHistoryReader, ListingVersion } from "./listingHistoryClient";

export type ListingPhotoStatus = "HAS_PHOTO" | "NO_PHOTO" | "REJECTED" | "INVALIDATED";

export type ListingPhotoDisposition = "USABLE" | "REJECTED" | "INVALIDATED";

export type ListingPhotoVersionKind =
  | "SOURCE_SNAPSHOT"
  | "PUBLISHED_REVISION"
  | "MANUAL_CORRECTION"
  | "LISTING_STATUS";

export interface ListingPhotoVersionRef {
  kind: ListingPhotoVersionKind;
  sourceSnapshotId: string | null;
  parserRunId: string | null;
  listingRevisionId: string | null;
  revisionNo: number | null;
  correctionId: string | null;
  /** The audit event behind a version that has no revision or correction row. */
  auditEventId?: string | null;
}

export interface ListingPhotoRef {
  /** Null when the caller's clearance does not cover photo sources. */
  objectUri: string | null;
  contentSha256: string;
  disposition: ListingPhotoDisposition;
  reason: string | null;
}

export interface ListingPhotoState {
  tenantId: string;
  listingId: string;
  status: ListingPhotoStatus;
  label: string;
  reason: string | null;
  version: ListingPhotoVersionRef | null;
  recordedAt: string | null;
  photos: readonly ListingPhotoRef[];
}

export interface ListingPhotoRecord {
  current: ListingPhotoState | null;
  history: readonly ListingPhotoState[];
}

export interface ListingPhotoHistoryProps {
  listingId: string;
  current?: ListingPhotoState | null;
  history?: readonly ListingPhotoState[] | null;
  /** Reads the bytes of a currently usable photo; omitted, only references show. */
  loadPhoto?: (
    contentSha256: string,
    options?: { signal?: AbortSignal },
  ) => ReturnType<ListingHistoryReader["photo"]>;
  /** Why `current` is absent, when that is known. */
  notice?: { text: string; onRetry?: () => void };
}

const DEFAULT_STATUS_LABEL: Record<ListingPhotoStatus, string> = {
  HAS_PHOTO: "有圖",
  NO_PHOTO: "無圖",
  REJECTED: "拒用",
  INVALIDATED: "失效",
};

const VERSION_KIND_LABEL: Record<ListingPhotoVersionKind, string> = {
  SOURCE_SNAPSHOT: "來源快照",
  PUBLISHED_REVISION: "已發布版本",
  MANUAL_CORRECTION: "人工補件",
  LISTING_STATUS: "物件狀態",
};

const KNOWN_REASON_LABEL: Record<string, string> = {
  PHOTO_SOURCE_MISSING: "尚無照片來源紀錄",
  PHOTO_FIELD_ABSENT: "來源未提供照片欄位",
  PHOTO_VALUE_EMPTY: "照片欄位為空",
  PHOTO_REFERENCE_INCOMPLETE: "照片參照不完整",
  PHOTO_REJECTED: "照片已拒用",
  PHOTO_INVALIDATED: "照片已失效",
  PHOTO_SOURCE_WITHDRAWN: "照片來源已隔離或拒絕",
  PHOTO_VALUE_INVALID: "照片欄位格式無法讀取",
  PHOTO_DISPOSITION_UNKNOWN: "照片使用狀態無法辨識",
  PHOTO_FIELD_MASKED: "照片欄位受限，未顯示",
  PHOTO_VERSION_UNAVAILABLE: "來源已重新擷取，此版本照片無法核對",
};

function displayStatusLabel(state: ListingPhotoState): string {
  const trimmed = state.label.trim();
  return trimmed || DEFAULT_STATUS_LABEL[state.status];
}

function formatReason(state: ListingPhotoState): string {
  if (state.reason != null && state.reason.trim()) {
    const code = state.reason.trim();
    const gloss = KNOWN_REASON_LABEL[code];
    return gloss ? `${gloss}（${code}）` : code;
  }
  if (state.status === "HAS_PHOTO") {
    return `已收錄 ${state.photos.length} 筆來源參照`;
  }
  return "未提供原因";
}

function formatVersionIds(version: ListingPhotoVersionRef | null): string[] {
  if (!version) return [];
  const parts: string[] = [];
  if (version.revisionNo != null) {
    parts.push(`版本 #${version.revisionNo}`);
  }
  if (version.listingRevisionId) {
    parts.push(`發布版本 ${version.listingRevisionId}`);
  }
  if (version.correctionId) {
    parts.push(`補件 ${version.correctionId}`);
  }
  if (version.auditEventId) {
    parts.push(`稽核 ${version.auditEventId}`);
  }
  if (version.sourceSnapshotId) {
    parts.push(`來源快照 ${version.sourceSnapshotId}`);
  }
  if (version.parserRunId) {
    parts.push(`解析批次 ${version.parserRunId}`);
  }
  return parts;
}

function hasIdentityMismatch(
  expectedListingId: string,
  current: ListingPhotoState | null | undefined,
  historyEntries: readonly ListingPhotoState[],
): boolean {
  if (!expectedListingId && (current != null || historyEntries.length > 0)) {
    return true;
  }
  if (current != null && current.listingId !== expectedListingId) {
    return true;
  }
  if (historyEntries.some((entry) => entry.listingId !== expectedListingId)) {
    return true;
  }
  if (current != null) {
    if (historyEntries.some((entry) => entry.tenantId !== current.tenantId)) {
      return true;
    }
  } else if (new Set(historyEntries.map((entry) => entry.tenantId)).size > 1) {
    return true;
  }
  return false;
}

function Timestamp({ value }: { value: string | null }) {
  if (!value) {
    return <span className={styles.listingPhotoMuted}>未記錄時間</span>;
  }
  return <time dateTime={value}>{value}</time>;
}

function VersionSummary({ version }: { version: ListingPhotoVersionRef | null }) {
  const kindLabel = version ? VERSION_KIND_LABEL[version.kind] : "無版本來源";
  const idParts = formatVersionIds(version);
  return (
    <div className={styles.listingPhotoMeta}>
      <span className={styles.listingPhotoVersionKind}>{kindLabel}</span>
      {idParts.length > 0 ? (
        <span className={styles.listingPhotoVersionIds}>{idParts.join(" · ")}</span>
      ) : null}
    </div>
  );
}

type PhotoImageState = { kind: "idle" | "loading" } | { kind: "ready"; url: string } | { kind: "failed"; message: string };

function PhotoImage({ contentSha256, initiallyLoaded, loadPhoto }: {
  contentSha256: string;
  initiallyLoaded: boolean;
  loadPhoto: NonNullable<ListingPhotoHistoryProps["loadPhoto"]>;
}) {
  const [state, setState] = useState<PhotoImageState>({ kind: "idle" });
  const sequence = useRef(0), url = useRef<string | null>(null);
  const controllerRef = useRef<AbortController | null>(null);
  const release = () => { if (url.current) URL.revokeObjectURL(url.current); url.current = null; };
  const abortCurrent = () => { controllerRef.current?.abort(); controllerRef.current = null; };
  async function load() {
    const read = ++sequence.current;
    abortCurrent();
    const controller = new AbortController();
    controllerRef.current = controller;
    release();
    setState({ kind: "loading" });
    const result = await loadPhoto(contentSha256, { signal: controller.signal });
    if (read !== sequence.current || controller.signal.aborted) return;
    if (controllerRef.current === controller) controllerRef.current = null;
    if (result.ok) {
      url.current = URL.createObjectURL(result.value);
      setState({ kind: "ready", url: url.current });
    } else {
      setState("superseded" in result ? { kind: "idle" } : { kind: "failed", message: result.message });
    }
  }
  useEffect(() => {
    if (initiallyLoaded) void load();
    else setState({ kind: "idle" });
    return () => { ++sequence.current; abortCurrent(); release(); };
  }, [contentSha256, loadPhoto]);

  if (state.kind === "ready") {
    return (
      // The bytes were read through the authorized API and verified; next/image cannot take a blob URL.
      // eslint-disable-next-line @next/next/no-img-element
      <img
        alt="物件照片"
        className={styles.listingPhotoImage}
        data-testid="listing-photo-image"
        onError={() => { release(); setState({ kind: "failed", message: "照片內容無法顯示。" }); }}
        src={state.url}
      />
    );
  }
  return (
    <div className={styles.listingPhotoNotice} data-image-state={state.kind} data-testid="listing-photo-image-state">
      {state.kind === "loading" ? "照片讀取中…" : null}
      {state.kind === "failed" ? <span role="alert">{state.message}</span> : null}
      {state.kind === "loading" ? null : (
        <button onClick={() => void load()} type="button">{state.kind === "failed" ? "重新讀取照片" : "顯示照片"}</button>
      )}
    </div>
  );
}

function PhotoRefList({
  loadPhoto,
  photos,
  testId,
}: {
  loadPhoto?: ListingPhotoHistoryProps["loadPhoto"];
  photos: readonly ListingPhotoRef[];
  testId?: string;
}) {
  if (photos.length === 0) return null;
  return (
    <ul className={styles.listingPhotoRefs} data-testid={testId}>
      {photos.map((photo, index) => (
        <li
          className={styles.listingPhotoRefItem}
          key={`${photo.contentSha256}-${photo.objectUri}-${index}`}
        >
          {loadPhoto && photo.disposition === "USABLE" && photo.objectUri !== null ? (
            <PhotoImage contentSha256={photo.contentSha256} initiallyLoaded={index === 0} loadPhoto={loadPhoto} />
          ) : null}
          {photo.objectUri === null
            ? <span className={styles.listingPhotoMuted}>照片來源受限，未顯示</span>
            : <code className={styles.listingPhotoUri}>{photo.objectUri}</code>}
          <span
            className={styles.listingPhotoDigest}
            data-content-sha256={photo.contentSha256}
            title={photo.contentSha256}
          >
            sha256:{photo.contentSha256.slice(0, 12)}
          </span>
          <span className={styles.listingPhotoDisposition}>{photo.disposition}</span>
          {photo.reason ? (
            <span className={styles.listingPhotoMuted}>{photo.reason}</span>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

export function ListingPhotoHistory({
  listingId,
  current,
  history,
  loadPhoto,
  notice,
}: ListingPhotoHistoryProps) {
  const expectedListingId = listingId.trim();
  const historyEntries = history ?? [];

  if (hasIdentityMismatch(expectedListingId, current, historyEntries)) {
    return (
      <section
        aria-label="物件照片狀態與更新歷程"
        className={styles.listingPhotoSection}
        data-photo-state="mismatch"
        data-testid="listing-photo-history"
      >
        <div className={styles.listingPhotoHeader}>
          <h4 className={styles.listingPhotoTitle}>物件照片</h4>
          <span
            className={styles.listingPhotoStatusBadge}
            data-photo-status="MISMATCH"
            data-testid="listing-photo-status"
          >
            資料不符
          </span>
        </div>
        <div className={styles.listingPhotoNotice} data-testid="listing-photo-mismatch">
          照片資料與目前選取物件不符，未顯示。
        </div>
      </section>
    );
  }

  if (current == null) {
    return (
      <section
        aria-label="物件照片狀態與更新歷程"
        className={styles.listingPhotoSection}
        data-photo-state="unavailable"
        data-testid="listing-photo-history"
      >
        <div className={styles.listingPhotoHeader}>
          <h4 className={styles.listingPhotoTitle}>物件照片</h4>
          <span
            className={styles.listingPhotoStatusBadge}
            data-photo-status="UNAVAILABLE"
            data-testid="listing-photo-status"
          >
            尚未取得
          </span>
        </div>
        <div className={styles.listingPhotoNotice} data-testid="listing-photo-unavailable">
          {notice?.text ?? "照片狀態與更新歷程尚未取得。"}
          {notice?.onRetry ? <button onClick={notice.onRetry} type="button">重新讀取</button> : null}
        </div>
      </section>
    );
  }

  return (
    <section
      aria-label="物件照片狀態與更新歷程"
      className={styles.listingPhotoSection}
      data-photo-state="ready"
      data-testid="listing-photo-history"
    >
      <div className={styles.listingPhotoCurrent} data-testid="listing-photo-current">
        <div className={styles.listingPhotoHeader}>
          <h4 className={styles.listingPhotoTitle}>物件照片</h4>
          <span
            className={styles.listingPhotoStatusBadge}
            data-photo-status={current.status}
            data-testid="listing-photo-status"
          >
            {displayStatusLabel(current)}
          </span>
        </div>
        <div className={styles.listingPhotoReason} data-testid="listing-photo-reason">
          {formatReason(current)}
        </div>
        <div className={styles.listingPhotoMeta}>
          <Timestamp value={current.recordedAt} />
        </div>
        <VersionSummary version={current.version} />
        {current.photos.length > 0 ? (
          <PhotoRefList
            loadPhoto={current.status === "HAS_PHOTO" ? loadPhoto : undefined}
            photos={current.photos}
            testId="listing-photo-refs"
          />
        ) : null}
      </div>

      <div className={styles.listingPhotoHistorySection} data-testid="listing-photo-history-list">
        <h4 className={styles.listingPhotoHistoryTitle}>
          更新歷程（{historyEntries.length}）
        </h4>
        {historyEntries.length === 0 ? (
          <div className={styles.listingPhotoNotice} data-testid="listing-photo-history-empty">
            尚無更新歷程
          </div>
        ) : (
          <ol className={styles.listingPhotoHistoryList}>
            {historyEntries.map((entry, index) => (
              <li
                className={styles.listingPhotoHistoryItem}
                data-photo-status={entry.status}
                data-testid={`listing-photo-history-item-${index}`}
                data-version-kind={entry.version?.kind ?? "NONE"}
                key={`${entry.version?.kind ?? "NONE"}-${entry.recordedAt ?? "no-time"}-${index}`}
              >
                <div className={styles.listingPhotoHistoryHead}>
                  <span
                    className={styles.listingPhotoStatusBadge}
                    data-photo-status={entry.status}
                  >
                    {displayStatusLabel(entry)}
                  </span>
                  <Timestamp value={entry.recordedAt} />
                </div>
                <VersionSummary version={entry.version} />
                {entry.reason != null || entry.status === "HAS_PHOTO" ? (
                  <div className={styles.listingPhotoReason}>{formatReason(entry)}</div>
                ) : null}
                <PhotoRefList photos={entry.photos} />
              </li>
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}

const FIELD_LABEL: Record<string, string> = {
  address: "地址", rent: "租金", areaPing: "坪數", floor: "樓層", listingType: "物件類型",
  listingStatus: "來源上下架狀態", status: "物件處理狀態",
};
const CHANGE_LABEL: Record<string, string> = {
  CREATED: "建立物件", CONTENT_CHANGED: "內容更新", STATUS_CHANGED: "狀態變更", CORRECTED: "人工更正",
  RELISTED: "重新上架", IDENTITY_REBOUND: "身分重新綁定", DUPLICATE_CONFIRMED: "確認為同一物件",
  SOURCE_WITHDRAWN: "來源撤回", ARCHIVED: "封存", MERGED: "併入其他物件",
};
const SOURCE_STATUS_LABEL: Record<string, string> = { active: "上架", inactive: "下架", removed: "下架" };

function displayValue(field: string, value: string | number | null): string {
  if (value === null || value === "") return "未記錄";
  if (field === "rent" && typeof value === "number") return `NT$ ${value.toLocaleString("en-US")}`;
  if (field === "listingStatus") return SOURCE_STATUS_LABEL[String(value).toLowerCase()] ?? String(value);
  return String(value);
}

function ListingValueHistory({ versions }: { versions: readonly ListingVersion[] }) {
  return (
    <section
      aria-label="物件欄位更新歷程"
      className={styles.listingPhotoSection}
      data-testid="listing-value-history"
    >
      <h4 className={styles.listingPhotoTitle}>欄位更新歷程（{versions.length}）</h4>
      {versions.length === 0 ? (
        <div className={styles.listingPhotoNotice}>尚無已發布的欄位更新紀錄</div>
      ) : (
        <ol className={styles.listingPhotoHistoryList}>
          {versions.map((row, index) => (
            <li
              className={styles.listingPhotoHistoryItem}
              data-change-kind={row.changeKind}
              data-testid={`listing-value-history-item-${index}`}
              key={`${row.changeKind}-${row.recordedAt}-${index}`}
            >
              <div className={styles.listingPhotoHistoryHead}>
                <span className={styles.listingPhotoVersionKind}>{CHANGE_LABEL[row.changeKind] ?? row.changeKind}</span>
                <Timestamp value={row.recordedAt} />
              </div>
              <VersionSummary version={row.version} />
              {row.unavailableReason ? (
                <div className={styles.listingPhotoMuted}>來源已重新擷取，此版本部分欄位無法核對</div>
              ) : null}
              {row.changes.map((change) => (
                <div className={styles.listingPhotoReason} data-field={change.field} key={change.field}>
                  {FIELD_LABEL[change.field] ?? change.field}：
                  {change.masked ? "權限不足，未顯示"
                    : `${displayValue(change.field, change.before)} → ${displayValue(change.field, change.after)}`}
                  {change.correctionRef ? <span className={styles.listingPhotoMuted}>（人工更正 {change.correctionRef}）</span> : null}
                </div>
              ))}
              {row.changes.length === 0 && !row.unavailableReason ? (
                <div className={styles.listingPhotoMuted}>物件欄位未變更</div>
              ) : null}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

/** Reads the selected listing's history; a new reader means a refreshed snapshot or identity. */
export function ListingHistoryDetail({ listingId, reader }: { listingId: string; reader?: ListingHistoryReader | null }) {
  const [read, setRead] = useState<{ reader: ListingHistoryReader; listingId: string; value: ListingHistory | null; error: string | null } | null>(null);
  const [attempt, setAttempt] = useState(0);
  const loadPhoto = useMemo<ListingPhotoHistoryProps["loadPhoto"]>(
    () => reader ? (contentSha256, options) => reader.photo(listingId, contentSha256, options) : undefined, [listingId, reader]);
  useEffect(() => {
    if (!reader) return;
    let cancelled = false;
    const controller = new AbortController();
    setRead(null);
    void reader.read(listingId, { signal: controller.signal }).then((result) => {
      if (cancelled || controller.signal.aborted || (!result.ok && "superseded" in result)) return;
      setRead({ reader, listingId, value: result.ok ? result.value : null, error: result.ok ? null : result.message });
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [attempt, listingId, reader]);

  if (!reader) return <ListingPhotoHistory listingId={listingId} />;
  // Never paint one listing's or identity's answer under another.
  const current = read && read.reader === reader && read.listingId === listingId ? read : null;
  if (!current?.value) {
    return (
      <ListingPhotoHistory
        listingId={listingId}
        notice={current?.error
          ? { text: current.error, onRetry: () => setAttempt((value) => value + 1) }
          : { text: "照片與更新歷程讀取中…" }}
      />
    );
  }
  return (
    <>
      <ListingPhotoHistory
        current={current.value.photos.current}
        history={current.value.photos.history}
        listingId={listingId}
        loadPhoto={loadPhoto}
      />
      <ListingValueHistory versions={current.value.versions} />
    </>
  );
}
