"use client";

/**
 * Franchisee acknowledgement + reporting (ODP-PGAP-SHELL-001, acceptance §6).
 *
 * Identity comes from the franchisee's own session, not from an operator role —
 * these calls go to the franchisee_portal resource, which operations can read
 * but never write. Passing a role id here would be meaningless (and the server
 * would ignore it), so it is deliberately omitted.
 */
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { Button } from "@oday-plus/ui";
import {
  readBrowserAttachments,
  type BrowserAttachmentPayload,
} from "../operator/attachmentUpload.ts";
import { newShellIdempotencyKey, shellWrite } from "./shellClient.ts";
import type { ShellWriteResult } from "./shellClient.ts";
import type { ShellWriteResponse } from "@oday-plus/openapi-client";
import { REPORT_CATEGORY_LABEL } from "./vocabulary.ts";
import styles from "./shell.module.css";

const ALLOWED_ATTACHMENT_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);
const MAX_ATTACHMENT_COUNT = 10;
const MAX_ATTACHMENT_TOTAL_BYTES = 3 * 1024 * 1024;

type Props = {
  mode: "acknowledge" | "report";
  notificationId?: string;
  acknowledged?: boolean;
  storeId: string;
  actorSubjectId?: string;
  categories: string[];
};

function validActorSubject(actorSubjectId?: string): string | undefined {
  const trimmed = actorSubjectId?.trim();
  if (!trimmed || trimmed === "franchisee-unknown") return undefined;
  return trimmed;
}

function mintReportKey(storeId: string, actorSubjectId?: string): string {
  return newShellIdempotencyKey(
    "fr-report",
    actorSubjectId ? `${storeId}-${actorSubjectId}` : storeId,
  );
}

function validateSelectedAttachments(files: readonly File[]): string | null {
  if (files.length > MAX_ATTACHMENT_COUNT) {
    return `單筆回報最多可附加 ${MAX_ATTACHMENT_COUNT} 張照片。`;
  }
  let totalBytes = 0;
  for (const file of files) {
    if (!ALLOWED_ATTACHMENT_TYPES.has(file.type.toLowerCase())) {
      return "僅支援 JPEG、PNG 或 WebP 格式照片。";
    }
    if (!Number.isFinite(file.size) || file.size <= 0) {
      return `檔案內容不可為空：${file.name}`;
    }
    totalBytes += file.size;
    if (totalBytes > MAX_ATTACHMENT_TOTAL_BYTES) {
      return "單筆回報照片總大小不可超過 3 MiB。";
    }
  }
  return null;
}

export function FranchiseeActions(props: Props) {
  return props.mode === "acknowledge" ? (
    <AcknowledgeAction
      key={`${props.storeId}:${props.notificationId ?? ""}`}
      {...props}
    />
  ) : (
    <ReportAction
      key={`${props.storeId}:${props.actorSubjectId ?? ""}`}
      {...props}
    />
  );
}

function AcknowledgeAction({ notificationId, acknowledged, storeId }: Props) {
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ShellWriteResult<ShellWriteResponse> | null>(null);
  const mountedRef = useRef(true);
  const [idempotencyKey] = useState(() =>
    newShellIdempotencyKey("fr-ack", notificationId ?? "unknown"),
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  if (acknowledged) {
    return (
      <p className={styles.rowMeta} data-testid={`franchisee-acked-${notificationId}`}>
        ✓ 已確認
      </p>
    );
  }

  async function acknowledge() {
    if (!notificationId || busy) return;
    const submittedStoreId = storeId;
    const submittedNotificationId = notificationId;
    const submittedKey = idempotencyKey;
    setBusy(true);
    const outcome = await shellWrite<ShellWriteResponse>(
      null,
      (client, options) =>
        client.acknowledgeShellFranchiseeNotification(
          { notificationId: submittedNotificationId, storeId: submittedStoreId },
          options,
        ),
      submittedKey,
    );
    if (!mountedRef.current) return;
    setResult(outcome);
    setBusy(false);
    if (outcome.ok) router.refresh();
  }

  return (
    <>
      <Button
        onClick={acknowledge}
        disabled={busy}
        data-testid={`franchisee-ack-${notificationId}`}
      >
        {busy ? "確認中…" : "我已閱讀"}
      </Button>
      {result && !result.ok ? (
        <p className={styles.formNote} role="alert" data-testid={`franchisee-ack-error-${notificationId}`}>
          {result.error.summary} {result.error.nextAction}
        </p>
      ) : null}
    </>
  );
}

function ReportAction({ storeId, actorSubjectId, categories }: Props) {
  const router = useRouter();
  const validActorId = validActorSubject(actorSubjectId);
  const [category, setCategory] = useState(categories[0] ?? "other");
  const [message, setMessage] = useState("");
  const [files, setFiles] = useState<File[]>([]);
  const [attachmentError, setAttachmentError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ShellWriteResult<ShellWriteResponse> | null>(null);
  const mountedRef = useRef(true);
  const busyRef = useRef(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const draftRevisionRef = useRef(0);
  const submittedRevisionRef = useRef<number | null>(null);
  const frozenAttachmentsRef = useRef<{
    revision: number;
    payloads: BrowserAttachmentPayload[];
  } | null>(null);
  const idempotencyKeyRef = useRef("");
  if (idempotencyKeyRef.current === "") {
    idempotencyKeyRef.current = mintReportKey(storeId, validActorId);
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  function recordDraftEdit() {
    draftRevisionRef.current += 1;
    frozenAttachmentsRef.current = null;
    if (submittedRevisionRef.current !== null) {
      idempotencyKeyRef.current = mintReportKey(storeId, validActorId);
      submittedRevisionRef.current = null;
    }
  }

  function handleCategoryChange(nextCategory: string) {
    recordDraftEdit();
    setCategory(nextCategory);
  }

  function handleMessageChange(nextMessage: string) {
    recordDraftEdit();
    setMessage(nextMessage);
  }

  function handleAttachmentsChange(event: React.ChangeEvent<HTMLInputElement>) {
    const selected = Array.from(event.target.files ?? []);
    recordDraftEdit();
    if (selected.length === 0) {
      setFiles([]);
      setAttachmentError(null);
      return;
    }
    const validationError = validateSelectedAttachments(selected);
    if (validationError) {
      setFiles([]);
      setAttachmentError(validationError);
      event.target.value = "";
      return;
    }
    setAttachmentError(null);
    setFiles(selected);
  }

  function handleClearAttachments() {
    recordDraftEdit();
    setFiles([]);
    setAttachmentError(null);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busyRef.current || message.trim().length === 0) return;

    const submittedStoreId = storeId;
    const submittedActorId = validActorId;
    const submittedCategory = category;
    const submittedMessage = message;
    const submittedFiles = [...files];
    const submittedRevision = draftRevisionRef.current;
    const submittedKey = idempotencyKeyRef.current;

    if (submittedFiles.length > 0) {
      if (!submittedActorId) {
        setAttachmentError("無法確認目前登入帳號，請重新整理後再附上照片。");
        return;
      }
      const validationError = validateSelectedAttachments(submittedFiles);
      if (validationError) {
        setAttachmentError(validationError);
        return;
      }
    }

    busyRef.current = true;
    setBusy(true);
    setAttachmentError(null);

    let encodedAttachments: BrowserAttachmentPayload[] = [];
    if (submittedFiles.length > 0) {
      if (frozenAttachmentsRef.current?.revision === submittedRevision) {
        encodedAttachments = frozenAttachmentsRef.current.payloads;
      } else {
        try {
          encodedAttachments = await readBrowserAttachments(submittedFiles);
        } catch (error) {
          if (!mountedRef.current) return;
          busyRef.current = false;
          setBusy(false);
          setAttachmentError(
            error instanceof Error ? error.message : "無法讀取所選照片，請重新選擇。",
          );
          return;
        }
        if (!mountedRef.current) return;
        if (draftRevisionRef.current === submittedRevision) {
          frozenAttachmentsRef.current = {
            revision: submittedRevision,
            payloads: encodedAttachments,
          };
        }
      }
    }

    submittedRevisionRef.current = submittedRevision;
    const outcome = await shellWrite<ShellWriteResponse>(
      null,
      (client, options) =>
        client.submitShellFranchiseeReport(
          {
            category: submittedCategory,
            message: submittedMessage,
            storeId: submittedStoreId,
            ...(encodedAttachments.length > 0 ? { attachments: encodedAttachments } : {}),
          },
          {
            ...options,
            ...(encodedAttachments.length > 0 && submittedActorId
              ? { ifActorMatch: submittedActorId }
              : {}),
          },
        ),
      submittedKey,
    );
    if (!mountedRef.current) return;
    busyRef.current = false;
    setResult(outcome);
    setBusy(false);
    if (outcome.ok) {
      if (draftRevisionRef.current === submittedRevision) {
        setMessage("");
        setFiles([]);
        setAttachmentError(null);
        frozenAttachmentsRef.current = null;
        if (fileInputRef.current) {
          fileInputRef.current.value = "";
        }
        // Each report is a distinct submission — a fresh key, or the second
        // report of the day would replay the first.
        idempotencyKeyRef.current = mintReportKey(submittedStoreId, validActorId);
        submittedRevisionRef.current = null;
      }
      router.refresh();
    }
  }

  return (
    <form className={styles.form} onSubmit={submit} data-testid="franchisee-report-form">
      <div className={styles.field}>
        <label htmlFor="report-category">回報類別</label>
        <select
          id="report-category"
          value={category}
          onChange={(event) => handleCategoryChange(event.target.value)}
          data-testid="franchisee-report-category"
        >
          {categories.map((value) => (
            <option key={value} value={value}>
              {REPORT_CATEGORY_LABEL[value] ?? value}
            </option>
          ))}
        </select>
      </div>
      <div className={styles.field}>
        <label htmlFor="report-message">狀況說明</label>
        <textarea
          id="report-message"
          value={message}
          onChange={(event) => handleMessageChange(event.target.value)}
          required
          data-testid="franchisee-report-message"
          placeholder="請簡述現場狀況"
        />
      </div>
      <div className={styles.field}>
        <label htmlFor="report-attachments">現場照片（選填，JPEG/PNG/WebP，最多 10 張、合計 3 MiB）</label>
        <input
          ref={fileInputRef}
          id="report-attachments"
          type="file"
          multiple
          accept="image/jpeg,image/png,image/webp"
          onChange={handleAttachmentsChange}
          data-testid="franchisee-report-attachments"
        />
        {files.length > 0 ? (
          <div data-testid="franchisee-report-selected-attachments">
            <ul className={styles.list}>
              {files.map((file, index) => (
                <li key={`${file.name}-${file.size}-${index}`} className={styles.rowMeta}>
                  {file.name}
                </li>
              ))}
            </ul>
            <Button
              type="button"
              onClick={handleClearAttachments}
              disabled={busy}
              data-testid="franchisee-report-clear-attachments"
            >
              清除照片
            </Button>
          </div>
        ) : null}
        {attachmentError ? (
          <p
            className={styles.formNote}
            role="alert"
            data-testid="franchisee-report-attachment-error"
          >
            {attachmentError}
          </p>
        ) : null}
      </div>
      {result ? (
        <p
          className={styles.formNote}
          role="status"
          data-testid={result.ok ? "franchisee-report-sent" : "franchisee-report-error"}
        >
          {result.ok
            ? "已送出回報，營運團隊會收到通知。"
            : `${result.error.summary} ${result.error.nextAction}`}
        </p>
      ) : null}
      <div>
        <Button
          type="submit"
          disabled={busy || message.trim().length === 0}
          data-testid="franchisee-report-submit"
        >
          {busy ? "送出中…" : "送出回報"}
        </Button>
      </div>
    </form>
  );
}
