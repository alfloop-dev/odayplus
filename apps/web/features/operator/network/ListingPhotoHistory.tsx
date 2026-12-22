"use client";

import styles from "../networkFindAreas.module.css";

export type ListingPhotoStatus = "HAS_PHOTO" | "NO_PHOTO" | "REJECTED" | "INVALIDATED";

export type ListingPhotoDisposition = "USABLE" | "REJECTED" | "INVALIDATED";

export type ListingPhotoVersionKind =
  | "SOURCE_SNAPSHOT"
  | "PUBLISHED_REVISION"
  | "MANUAL_CORRECTION";

export interface ListingPhotoVersionRef {
  kind: ListingPhotoVersionKind;
  sourceSnapshotId: string | null;
  parserRunId: string | null;
  listingRevisionId: string | null;
  revisionNo: number | null;
  correctionId: string | null;
}

export interface ListingPhotoRef {
  objectUri: string;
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
};

const KNOWN_REASON_LABEL: Record<string, string> = {
  PHOTO_SOURCE_MISSING: "尚無照片來源紀錄",
  PHOTO_FIELD_ABSENT: "來源未提供照片欄位",
  PHOTO_VALUE_EMPTY: "照片欄位為空",
  PHOTO_REFERENCE_INCOMPLETE: "照片參照不完整",
  PHOTO_REJECTED: "照片已拒用",
  PHOTO_INVALIDATED: "照片已失效",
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

function PhotoRefList({
  photos,
  testId,
}: {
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
          <code className={styles.listingPhotoUri}>{photo.objectUri}</code>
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
          照片狀態與更新歷程尚未取得。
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
          <>
            <div className={styles.listingPhotoRefHint}>
              僅顯示儲存來源參照，圖片檢視待授權入口接通
            </div>
            <PhotoRefList photos={current.photos} testId="listing-photo-refs" />
          </>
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
