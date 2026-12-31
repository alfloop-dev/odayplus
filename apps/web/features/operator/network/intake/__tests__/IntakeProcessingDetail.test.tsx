import React, { useSyncExternalStore } from "react";
import { readFileSync } from "node:fs";
import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AssistedIntake, CanonicalIntakeDetail, CanonicalIntakeEvidencePage, CanonicalIntakeHistoryPage, CanonicalIntakeTransition, CanonicalIntakeParserFields, CanonicalIntakeParserRunMetadata, IntakeInboxPage } from "@oday-plus/openapi-client";
import { OperatorConsole, isIntakeDetailOpen } from "../../../OperatorConsole";
import "../../../NetworkFindAreasWorkspace";
import {
  AssistedIntakeSection,
  authoritativeAssignmentVersion,
  authoritativeSlaVersion,
  guardAssignmentResource,
  guardSlaResource,
  validResourceVersion,
} from "../AssistedIntakeSection";
import { IntakeProcessingDetail, buildPreservedInput, hasAuthoritativeTargetEvidence } from "../IntakeProcessingDetail";
import { IntakeDecisionDialog } from "../IntakeDecisionDialog";
import { decisionOptions, matchConfidence } from "../intakeTypes";
import { IntakeStageTimeline, jobStatusBadgeColors } from "../IntakeStageTimeline";
import { EvidencePanel } from "../EvidencePanel";
import type { CanonicalIntakeReadContext } from "../canonicalIntakeReadClient";
import { CanonicalIntakeCommandProvider } from "../useCanonicalIntakeCommand";
import { CanonicalIntakeCommandStatus } from "../CanonicalIntakeCasePicker";

const nav = vi.hoisted(() => {
  const state = { search: "", pathname: "/operator", pushCalls: [] as string[], replaceCalls: [] as string[], listeners: new Set<() => void>() };
  const navigate = (url: string) => {
    state.search = url.includes("?") ? url.slice(url.indexOf("?") + 1) : "";
    for (const listener of state.listeners) listener();
  };
  return {
    state,
    reset(search = "", pathname = "/operator") {
      state.search = search;
      state.pathname = pathname;
      state.pushCalls = [];
      state.replaceCalls = [];
      state.listeners.clear();
    },
    replace(url: string) {
      state.replaceCalls.push(url);
      navigate(url);
    },
    push(url: string) {
      state.pushCalls.push(url);
      navigate(url);
    },
  };
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace: nav.replace, push: nav.push }),
  usePathname: () => nav.state.pathname,
  useSearchParams: () => {
    const search = useSyncExternalStore(
      (callback) => {
        nav.state.listeners.add(callback);
        return () => nav.state.listeners.delete(callback);
      },
      () => nav.state.search,
      () => nav.state.search,
    );
    return new URLSearchParams(search);
  },
}));

function intake(overrides: Partial<AssistedIntake> = {}): AssistedIntake {
  return {
    id: "IN-PRODUCTION-101",
    sourceId: "src-591",
    originalUrl: "https://source.example/listing/101",
    canonicalUrl: "https://canonical.example/listing/101",
    stage: "NEEDS_REVIEW",
    policy: "APPROVED_RETRIEVAL",
    policyLabel: "核准單頁讀取",
    policyReason: "SRC-591 v4",
    submitter: "operator-1",
    owner: "reviewer-2",
    heatZoneId: "HZ-TPE",
    rawSnapshot: null,
    snapshotId: null,
    capturedAt: "2026-07-26T10:00:00Z",
    parserVersion: undefined as unknown as string,
    correlationId: "corr-101",
    version: 4,
    assignmentStatus: "ASSIGNED",
    slaState: "ON_TRACK",
    auditEvents: [],
    parsedFields: {
      address_raw: {
        key: "address_raw", label: "地址", sourceValue: "台北市信義區松高路 1 號",
        normalizedValue: "台北市信義區松高路1號", correctedValue: "台北市信義區松高路 1 號 1F",
        correctionReason: "現場門牌確認", identity: true, lowConfidence: false,
      },
      rent_amount: {
        key: "rent_amount", label: "租金", sourceValue: null, normalizedValue: null,
        correctedValue: null, correctionReason: null, identity: false, lowConfidence: true,
      },
    },
    matchResult: {
      outcome: "POSSIBLE_MATCH",
      outcomeLabel: "疑似重複",
      targetListingId: "LST-101",
      confidence: 0.82,
      agreeingSignals: [{ key: "normalizedAddress", label: "地址", agrees: true, detail: "API 地址一致" }],
      contradictingSignals: [{ key: "areaPing", label: "坪數", agrees: false, detail: "API 坪數矛盾" }],
      summary: "需人工決策",
    },
    ...overrides,
  };
}

const transferTarget = { subject_id: "10000000-0000-4000-8000-000000000002", display_name: "Synthetic steward", owner_role: "data-steward" };
const transferTargetValue = JSON.stringify([transferTarget.subject_id, transferTarget.owner_role]);
async function selectTransferTarget() {
  await waitFor(() => expect(screen.getByTestId("transfer-target-select")).not.toBeDisabled());
  fireEvent.change(screen.getByTestId("transfer-target-select"), { target: { value: transferTargetValue } });
}

const possibleMatch = intake();

beforeEach(() => nav.reset());
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("IntakeProcessingDetail production composition", () => {
  it("renders the exact continuous section order with timeline and audit last", () => {
    render(<IntakeProcessingDetail record={possibleMatch} targetListing={{ id: "LST-101", address: "台北市信義區松高路1號", area: 30 }} onClose={vi.fn()} onDecide={vi.fn()} />);
    const root = screen.getByTestId("intake-detail-dialog");
    const orderedIds = [
      "intake-detail-header",
      "intake-submission-summary",
      "assignment-sla-summary",
      "intake-processing-stages",
      "intake-source-policy-evidence",
      "intake-parsed-lineage",
      "intake-match-evidence-section",
      "intake-comparison-decision-section",
      "intake-detail-actions",
      "intake-receipts-section",
      "intake-timeline-audit-section",
    ];
    const positions = orderedIds.map((id) => Array.from(root.querySelectorAll("[data-testid]")).indexOf(root.querySelector(`[data-testid="${id}"]`)!));
    expect(positions.every((position, index) => index === 0 || position > positions[index - 1]!)).toBe(true);
    expect(root.querySelector('[data-testid="intake-detail-tabs"]')).toBeNull();
    expect(root.querySelector('[data-testid="open-intake-state-matrix"]')).toBeNull();
    expect(root.querySelector('[data-testid="tab-promotion"]')).toBeNull();
  });

  it("shows recovery only for authoritative failure states", () => {
    const { rerender } = render(<IntakeProcessingDetail record={possibleMatch} onClose={vi.fn()} />);
    expect(screen.queryByTestId("intake-error-recovery-section")).toBeNull();
    rerender(<IntakeProcessingDetail record={intake({ stage: "FAILED" })} error={{ code: "PARSER_FAILED", summary: "解析失敗", retryable: true, nextAction: "RETRY", correlationId: "corr-error", status: 500, occurredAt: "2026-07-26T10:01:00Z" }} onClose={vi.fn()} />);
    expect(screen.getByTestId("intake-error-recovery-section")).toHaveTextContent("PARSER_FAILED");
  });

  it("renders authoritative record failure when no action error exists", () => {
    render(<IntakeProcessingDetail
      record={intake({
        stage: "QUARANTINED",
        correlationId: "corr-record-failure",
        retryAvailable: false,
        failure: {
          code: "SOURCE_POLICY_BLOCKED",
          summary: "來源政策拒絕擷取",
          nextAction: "REQUEST_POLICY_REVIEW",
          retryable: false,
        },
      })}
      onClose={vi.fn()}
    />);
    expect(screen.getByTestId("error-code")).toHaveTextContent("SOURCE_POLICY_BLOCKED");
    expect(screen.getByTestId("error-message")).toHaveTextContent("來源政策拒絕擷取");
    expect(screen.getByTestId("error-next-action")).toHaveTextContent("REQUEST_POLICY_REVIEW");
    expect(screen.getByTestId("error-retryable-badge")).toHaveTextContent("不可直接重試");
    expect(screen.getByTestId("error-correlation-id")).toHaveTextContent("corr-record-failure");
    expect(screen.getByTestId("error-occurred-at")).toHaveTextContent("UNAVAILABLE");
  });

  // ODP-P10-CAN-001-R3D: retrieval can fail before parsing starts, so a
  // parsedFields-only preserved-input view rendered `{}` and lost the URL the
  // operator submitted. Preserved input now reads the durable intake record.
  it("preserves the durable submitted URL when retrieval fails before parsing", () => {
    render(<IntakeProcessingDetail
      record={intake({
        stage: "FAILED",
        retryAvailable: true,
        originalUrl: "https://www.synthetic.example/detail-50000001.html",
        canonicalUrl: "https://www.synthetic.example/detail-50000001.html",
        heatZoneId: "HZ-TPE",
        parsedFields: {},
        matchResult: null,
        failure: {
          code: "ODP-INTAKE-RETRIEVAL-TIMEOUT",
          summary: "來源頁擷取逾時（上游未於 10 秒內回應）。",
          nextAction: "稍後重試；已填寫的修正內容會保留。",
          retryable: true,
        },
      })}
      onClose={vi.fn()}
      onRetry={vi.fn()}
    />);

    fireEvent.click(screen.getByTestId("error-toggle-preserved-input"));
    const box = screen.getByTestId("error-preserved-input-box");
    expect(box).toHaveTextContent("https://www.synthetic.example/detail-50000001.html");
    expect(box).toHaveTextContent("HZ-TPE");
    expect(box.textContent).not.toBe("{}");
    expect(screen.getByTestId("error-retryable-badge")).toHaveTextContent("可自動重試");
  });

  it("offers the backend's retry on a stopped case that recorded no failure", () => {
    const onRetry = vi.fn();
    const props = { onClose: vi.fn(), onRetry };
    const { rerender } = render(<IntakeProcessingDetail {...props} record={intake({ stage: "PARSING", failure: null, retryAvailable: true })} />);
    fireEvent.click(screen.getByTestId("error-action-retry"));
    expect(onRetry).toHaveBeenCalledOnce();

    rerender(<IntakeProcessingDetail {...props} canRetry={false} record={intake({ stage: "PARSING", failure: null, retryAvailable: true })} />);
    expect(screen.queryByTestId("error-action-retry")).toBeNull();
    // A running case shows no recovery surface at all; a failed one without the offer shows no button.
    rerender(<IntakeProcessingDetail {...props} record={intake({ stage: "PARSING", failure: null, retryAvailable: false })} />);
    expect(screen.queryByTestId("intake-error-recovery-section")).toBeNull();
    rerender(<IntakeProcessingDetail {...props} record={intake({ stage: "FAILED", retryAvailable: false,
      failure: { code: "PARSER_FAILED", summary: "解析失敗", nextAction: "RETRY", retryable: true } })} />);
    expect(screen.getByTestId("intake-error-recovery-section")).toBeInTheDocument();
    expect(screen.queryByTestId("error-action-retry")).toBeNull();
  });

  it("layers corrected field values over the durable submission context", () => {
    render(<IntakeProcessingDetail
      record={intake({
        stage: "FAILED",
        failure: { code: "PARSER_FAILED", summary: "解析失敗", nextAction: "RETRY", retryable: true },
      })}
      onClose={vi.fn()}
    />);

    fireEvent.click(screen.getByTestId("error-toggle-preserved-input"));
    const box = screen.getByTestId("error-preserved-input-box");
    // corrected wins over normalized/source for a field the operator fixed
    expect(box).toHaveTextContent("台北市信義區松高路 1 號 1F");
    expect(box).toHaveTextContent("https://source.example/listing/101");
    expect(box).toHaveTextContent("https://canonical.example/listing/101");
    // rent_amount carries no value at any lineage level: absent, never fabricated
    expect(box).not.toHaveTextContent("rent_amount");
  });

  it("builds preserved input only from values the intake record supplies", () => {
    expect(buildPreservedInput(intake({
      originalUrl: "https://www.synthetic.example/detail-50000001.html",
      canonicalUrl: "",
      heatZoneId: null,
      sourceId: "src-591",
      parsedFields: {},
    }))).toEqual({
      originalUrl: "https://www.synthetic.example/detail-50000001.html",
      sourceId: "src-591",
    });

    expect(buildPreservedInput(intake({
      originalUrl: "",
      canonicalUrl: "",
      heatZoneId: null,
      sourceId: "",
      intakeMethod: undefined,
      parsedFields: {},
    }))).toBeNull();

    expect(buildPreservedInput(intake({
      originalUrl: "https://source.example/listing/101",
      canonicalUrl: "",
      heatZoneId: null,
      sourceId: "",
      parsedFields: {
        contact_phone: {
          key: "contact_phone", label: "聯絡電話", sourceValue: "0912-345-678",
          normalizedValue: "0912345678", correctedValue: null, correctionReason: null,
          identity: false, lowConfidence: false, masked: true, mask_reason_code: "PII_CONTACT",
        },
      },
    }))).toEqual({
      originalUrl: "https://source.example/listing/101",
      contact_phone: "•••• [MASKED]",
    });

    // Below-CONFIDENTIAL clearance: the API nulls originalUrl and flags it.
    // Withheld must read as withheld, never as an absent submission.
    expect(buildPreservedInput({
      ...intake({ originalUrl: null as unknown as string, canonicalUrl: "", heatZoneId: null, sourceId: "", parsedFields: {} }),
      originalUrl_masked: true,
    } as AssistedIntake)).toEqual({ originalUrl: "•••• [MASKED]" });
  });

  it("scopes the 390px CSS contract to POSSIBLE_MATCH and preserves typed values", () => {
    const css = readFileSync("features/operator/network/intake/intake.module.css", "utf8");
    const mobileCss = css.slice(css.indexOf("@media (max-width: 759px)"));
    expect(mobileCss).toMatch(/\.possibleMatchOutcome \.compareGrid,[\s\S]*?display:\s*none/);
    expect(mobileCss).toMatch(/\.possibleMatchOutcome \.intakeDecisionSection,[\s\S]*?display:\s*none/);
    expect(mobileCss).not.toMatch(/(?:^|\n)\s*\.compareGrid\s*\{\s*display:\s*none/);
    expect(mobileCss).not.toMatch(/\.unambiguousMatchOutcome[^{]*\{[^}]*display:\s*none/);

    const normal = intake({ stage: "READY", matchResult: { ...possibleMatch.matchResult!, outcome: "NEW", outcomeLabel: "新物件", targetListingId: null } });
    const { rerender } = render(<IntakeProcessingDetail record={normal} onClose={vi.fn()} onDecide={vi.fn()} />);
    expect(screen.getByTestId("intake-comparison-decision-section").className).toContain("unambiguousMatchOutcome");
    expect(screen.getByTestId("compare-table-grid")).toBeInTheDocument();
    expect(screen.getByTestId("intake-detail-actions").className).not.toContain("possibleMatchDecision");
    expect(screen.queryByTestId("intake-desktop-required")).toBeNull();
    rerender(<IntakeProcessingDetail record={possibleMatch} onClose={vi.fn()} onDecide={vi.fn()} />);
    expect(screen.getByTestId("intake-comparison-decision-section").className).toContain("possibleMatchOutcome");
    expect(screen.getByTestId("compare-table-grid")).toBeInTheDocument();
    expect(screen.getByTestId("intake-detail-actions").className).toContain("possibleMatchDecision");
    const desktopRequired = screen.getByTestId("intake-desktop-required");
    expect(desktopRequired).toHaveTextContent("DESKTOP_REQUIRED");
    expect(desktopRequired.querySelector("a")).toHaveAttribute("href", `/intake/${possibleMatch.id}`);
    expect(screen.getByTestId("intake-mobile-preserved-values")).toHaveTextContent("台北市信義區松高路 1 號 1F");
  });

  // ADD-006 §3.2: `display: flex` on native th/td removed table-cell layout, so
  // lineage and comparison columns collapsed into the first narrow column and
  // wrapped one character per line while most of the 1160px detail width stayed
  // blank. Cells keep table-cell layout; vertical composition lives in a wrapper.
  it("keeps native table-cell layout for lineage and comparison columns", () => {
    render(<IntakeProcessingDetail record={possibleMatch} targetListing={{ id: "LST-101", address: "台北市信義區松高路 1 號 1F", area: 30 }} onClose={vi.fn()} />);

    const compare = screen.getByTestId("compare-table-grid");
    const lineage = screen.getByTestId("intake-parsed-lineage").querySelector("table")!;
    expect(compare.tagName).toBe("TABLE");
    expect(lineage.tagName).toBe("TABLE");
    for (const table of [compare, lineage]) {
      expect(table.querySelector("thead")).not.toBeNull();
      expect(table.querySelector("tbody")).not.toBeNull();
      expect(table.querySelectorAll("tr").length).toBeGreaterThan(1);
      const cells = Array.from(table.querySelectorAll("th, td"));
      expect(cells.length).toBeGreaterThan(0);
      for (const cell of cells) {
        expect(["TH", "TD"]).toContain(cell.tagName);
        expect((cell as HTMLElement).style.display).toBe("");
      }
    }
    // Every stacked cell body is a wrapper inside the cell, never the cell itself.
    for (const cell of Array.from(compare.querySelectorAll("tbody th, tbody td"))) {
      expect(cell.firstElementChild?.className).toContain("fieldCellStack");
    }
    for (const cell of Array.from(lineage.querySelectorAll("tbody th, tbody td"))) {
      expect(cell.firstElementChild?.className).toContain("fieldCellStack");
    }

    const css = readFileSync("features/operator/network/intake/intake.module.css", "utf8");
    const desktopCss = css.slice(0, css.indexOf("@media"));
    expect(desktopCss).toMatch(/\.fieldCell \{[^}]*\}/);
    expect(desktopCss.match(/\.fieldCell \{[^}]*\}/)![0]).not.toMatch(/display:\s*(flex|grid|block)/);
    expect(desktopCss).toMatch(/\.fieldCellStack \{[^}]*display:\s*flex/);
    // Tablet (<=1024px) must not turn cells into flex/grid/block boxes either.
    const tabletCss = css.slice(css.indexOf("@media (max-width: 1024px)"), css.indexOf("@media (max-width: 759px)"));
    expect(tabletCss).not.toMatch(/\.(lineageGrid|compareGrid|fieldCell)[^{]*\{[^}]*display:\s*(flex|grid|block)/);
    // Only at <=759px does lineage stack, and it keeps the native elements.
    const mobileCss = css.slice(css.indexOf("@media (max-width: 759px)"));
    expect(mobileCss).toMatch(/\.lineageGrid th,\s*\.lineageGrid td,[\s\S]*?display:\s*block/);
  });

  it("integrates target comparison, canonical signals, and truthful corrected/missing lineage", () => {
    render(<IntakeProcessingDetail record={possibleMatch} targetListing={{ id: "LST-101", address: "台北市信義區松高路 1 號 1F", area: 30 }} onClose={vi.fn()} />);
    expect(screen.getByTestId("signal-match-address")).toHaveTextContent("一致");
    expect(screen.getByTestId("signal-con-area")).toHaveTextContent("矛盾");
    expect(screen.getByTestId("lineage-row-address_raw")).toHaveTextContent("台北市信義區松高路 1 號 1F");
    expect(screen.getByTestId("lineage-row-address_raw")).toHaveTextContent("現場門牌確認");
    expect(screen.getByTestId("lineage-row-rent_amount")).toHaveTextContent("[MISSING]");
    expect(screen.getByTestId("lineage-row-rent_amount")).toHaveTextContent("[LOW_CONFIDENCE]");
    expect(screen.getByTestId("evidence-snapshot-id")).toHaveTextContent("UNAVAILABLE");
    expect(screen.getByTestId("evidence-parser-version")).toHaveTextContent("UNAVAILABLE");
    expect(screen.queryByText("PR-RUN-88412")).toBeNull();
    expect(screen.getByTestId("compare-table-grid").tagName).toBe("TABLE");
  });

  it("fails target-dependent decisions closed without exact authoritative evidence", () => {
    render(<IntakeProcessingDetail record={possibleMatch} onClose={vi.fn()} onDecide={vi.fn()} onRefresh={vi.fn()} />);
    expect(screen.getByTestId("intake-target-decision-lock")).toHaveTextContent("AUTHORITATIVE_TARGET_UNAVAILABLE");
    expect(screen.getByTestId("decide-action-revise")).toBeDisabled();
    expect(screen.getByTestId("decide-action-dup")).toBeDisabled();
  });

  it("wires authoritative promotion receipt and score job into receipts and audit timeline", () => {
    render(<IntakeProcessingDetail
      currentOperator={{ id: "subject-1", name: "Reviewer", role: "expansion-manager" }}
      decisionReceipt={{
        promotion_decision_id: "PROMO-1", intake_id: possibleMatch.id, listing_id: "LST-101",
        candidate_site_id: "CAND-1", site_score_job_id: "JOB-1", status: "COMPLETED",
        version: 5, correlation_id: "corr-promo", audit_event_id: "audit-promo",
      } as any}
      jobs={[{ job_id: "JOB-1", status: "COMPLETED", checkpoint: "sitescore", attempt: 1, correlation_id: "corr-job" } as any]}
      onClose={vi.fn()}
      record={possibleMatch}
    />);
    expect(screen.getByText("PROMO-1")).toBeInTheDocument();
    expect(screen.getByTestId("timeline-job-panel")).toHaveTextContent("JOB-1");
    expect(screen.getByTestId("timeline-sla-panel")).toHaveTextContent("SLA RECEIPT: UNAVAILABLE");
    expect(screen.getByTestId("timeline-history-unavailable")).toHaveTextContent("UNAVAILABLE");
  });

  it("renders submitted, history, job, SLA and audit evidence truthfully", () => {
    const authoritativeAudit = intake({
      auditEvents: [{
        id: "AUD-101",
        occurredAt: "2026-07-26T10:05:00Z",
        actorRoleId: "data-steward",
        actorName: "Steward A",
        action: "intake.review",
        targetId: possibleMatch.id,
        message: "Reviewed",
        correlationId: null,
        metadata: {
          beforeAfter: { rent: { before: "SECRET-BEFORE", after: "SECRET-AFTER" } },
          nestedSecret: "SECRET-METADATA",
        },
      }],
    });
    render(<IntakeProcessingDetail record={authoritativeAudit} onClose={vi.fn()} />);
    expect(screen.getByText("送件時間 Submitted At").parentElement).toHaveTextContent("UNAVAILABLE");
    expect(screen.getByText("擷取時間 Captured At").parentElement).toHaveTextContent("2026-07-26T10:00:00Z");
    expect(screen.getByTestId("timeline-sla-panel")).toHaveTextContent("SLA 狀態: ON_TRACK");
    expect(screen.getByTestId("timeline-sla-receipt-state")).toHaveTextContent("SLA RECEIPT: UNAVAILABLE");
    expect(screen.getByTestId("timeline-job-unavailable")).toHaveTextContent("UNAVAILABLE");
    expect(screen.getByTestId("timeline-history-unavailable")).toHaveTextContent("UNAVAILABLE");
    expect(screen.getByTestId("intake-audit-references")).toHaveTextContent("Actor Role data-steward");
    expect(screen.getByTestId("intake-audit-references")).toHaveTextContent("Event Version UNAVAILABLE");
    expect(screen.getByTestId("intake-audit-references")).toHaveTextContent("Before/After UNAVAILABLE");
    expect(screen.getByTestId("intake-audit-references")).toHaveTextContent("Metadata UNAVAILABLE");
    expect(screen.getByTestId("intake-audit-references")).not.toHaveTextContent("SECRET-BEFORE");
    expect(screen.getByTestId("intake-audit-references")).not.toHaveTextContent("SECRET-METADATA");
    expect(screen.getByTestId("intake-audit-references")).toHaveTextContent("Correlation UNAVAILABLE");
    expect(screen.getByTestId("audit-references-unavailable")).toHaveTextContent("UNAVAILABLE");
    expect(screen.getByTestId("receipt-unavailable-state")).toHaveTextContent("UNAVAILABLE");
  });

  it("uses independent authoritative resource versions and never the intake version", () => {
    const record = intake({ version: 91, assignmentId: "ASG-VERSION", slaInstanceId: "SLA-VERSION" }) as AssistedIntake & {
      assignmentVersion: number;
      slaVersion: number;
    };
    record.assignmentVersion = 12;
    record.slaVersion = 34;
    expect(authoritativeAssignmentVersion(record)).toBe(12);
    expect(authoritativeSlaVersion(record)).toBe(34);
    expect(authoritativeAssignmentVersion(record, { assignment_id: record.assignmentId, version: 13 } as any)).toBe(13);
    expect(authoritativeSlaVersion(record, { sla_instance_id: record.slaInstanceId, version: 35 } as any)).toBe(35);
    // A successful command receipt stays visible as evidence; it cannot pin a
    // later refreshed resource to an obsolete concurrency token.
    expect(authoritativeAssignmentVersion(record, { assignment_id: record.assignmentId, version: 11 } as any)).toBe(12);
    expect(authoritativeSlaVersion(record, { sla_instance_id: record.slaInstanceId, version: 33 } as any)).toBe(34);
    expect(authoritativeAssignmentVersion(record, { assignment_id: "OTHER", version: 99 } as any)).toBe(12);
    expect(authoritativeSlaVersion(record, { sla_instance_id: "OTHER", version: 99 } as any)).toBe(34);

    const source = readFileSync("features/operator/network/intake/AssistedIntakeSection.tsx", "utf8");
    const assignmentAndSlaHandlers = source.slice(
      source.indexOf("async function handleClaim"),
      source.indexOf("// ---- Promotion saga handlers"),
    );
    expect(assignmentAndSlaHandlers).not.toMatch(/ifMatch: `W\/"\\?\\$\\{selected\\.version\\}/);
    expect(assignmentAndSlaHandlers).not.toContain('ifMatch: `W/"${selected.version}"`');
    expect(assignmentAndSlaHandlers).not.toContain('ifMatch: `W/"${record.version}"`');
    expect(guardAssignmentResource(intake({ assignmentId: "ASG-1" })).ok).toBe(false);
    expect(guardSlaResource(intake({ slaInstanceId: "SLA-1" })).ok).toBe(false);
    const assignmentError = guardAssignmentResource(intake({ assignmentId: "ASG-1" }));
    const slaError = guardSlaResource(intake({ slaInstanceId: "SLA-1" }));
    expect(!assignmentError.ok && assignmentError.error).toMatchObject({
      code: "RESOURCE_VERSION_UNAVAILABLE", occurredAt: "UNAVAILABLE", correlationId: null,
    });
    expect(!slaError.ok && slaError.error).toMatchObject({
      code: "RESOURCE_VERSION_UNAVAILABLE", occurredAt: "UNAVAILABLE", correlationId: null,
    });
  });

  it("uses deterministic WCAG-AA job badge colors for hydrated states", () => {
    for (const [status, deliveryState] of [
      ["RUNNING", null],
      ["FAILED", null],
      ["RUNNING", "RETRYING"],
      ["FAILED", "DEAD_LETTER"],
    ] as const) {
      const colors = jobStatusBadgeColors(status, deliveryState);
      expect(contrastRatio(colors.background, colors.foreground)).toBeGreaterThanOrEqual(4.5);
    }
  });
});

describe("AssistedIntakeSection production container", () => {
  it("restores direct inbox filters on the first API request and preserves other parameters", async () => {
    const requests: URL[] = [];
    nav.reset("ws=network&tab=radar&search=台北&savedView=needsReview&page=3&pageSize=25&intakeStage=NEEDS_REVIEW&heatZoneId=HZ-TPE&sortBy=sourceId&sortOrder=asc&extra=a&extra=b&source=shell-context&sourceId=source-1&submittedBy=subject-1&ownerId=subject-2&assignmentStatus=CLAIMED&assignedAreaId=area-1&masked=false&restricted=true&retryable=false&observedFrom=2026-10-01T00%3A00%3A00Z&observedTo=2026-10-02T00%3A00%3A00Z&updatedFrom=2026-10-03T00%3A00%3A00Z&updatedTo=2026-10-04T00%3A00%3A00Z");
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost"); requests.push(url);
      return json({ items: [possibleMatch], total: 60, page: 3, pageSize: 25, counts: { needsReview: 60, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 }, evidenceState: "complete" });
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" selectedHeatZoneId="HZ-DEFAULT" />);
    expect(await screen.findByTestId("intake-inbox-view")).toBeInTheDocument();
    await waitFor(() => expect(requests.length).toBeGreaterThan(0));
    expect(screen.getByTestId("intake-page-size-select")).toHaveValue("25");
    expect(Object.fromEntries(requests[0]!.searchParams)).toMatchObject({ search: "台北", savedView: "needsReview", page: "3", pageSize: "25", intakeStage: "NEEDS_REVIEW", selectedHeatZoneId: "HZ-TPE", sortBy: "sourceId", sortOrder: "asc",
      sourceId: "source-1", submittedBy: "subject-1", ownerId: "subject-2", assignmentStatus: "CLAIMED", assignedAreaId: "area-1",
      masked: "false", restricted: "true", retryable: "false", observedFrom: "2026-10-01T00:00:00Z",
      observedTo: "2026-10-02T00:00:00Z", updatedFrom: "2026-10-03T00:00:00Z", updatedTo: "2026-10-04T00:00:00Z" });
    expect(requests[0]!.searchParams.has("source")).toBe(false);
    expect(nav.state.replaceCalls).toHaveLength(0);
    fireEvent.click(screen.getByTestId("intake-view-mode-map"));
    expect(new URLSearchParams(nav.state.search).getAll("extra")).toEqual(["a", "b"]);
    expect(new URLSearchParams(nav.state.search).get("viewMode")).toBe("map");
    expect(new URLSearchParams(nav.state.search).get("source")).toBe("shell-context");
  });

  describe("retry of a stopped case", () => {
    const stopped = intake({ id: "IN-STOPPED", stage: "PARSING", failure: null, version: 4, retryAvailable: true });
    const requeued = intake({ id: "IN-STOPPED", stage: "SUBMITTED", failure: null, version: 5, retryAvailable: false });

    /** One stored case behind the real client; `answers` decides what each press receives. */
    function backend(answers: Array<"lost" | "accepted" | "cut-over">) {
      const presses: string[] = [];
      let stored = stopped;
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://localhost").pathname;
        if (path.endsWith("/IN-STOPPED/retry")) {
          presses.push(new Headers(init?.headers).get("idempotency-key") ?? "");
          const answer = answers[presses.length - 1];
          if (answer === "cut-over") return json({ detail: "LEGACY_INTAKE_WRITE_RETIRED: synthetic reason" }, 409);
          if (answer === "lost") throw new TypeError("synthetic lost response");
          stored = requeued;
          const { retryAvailable: _absent, ...receipt } = requeued;
          return json(receipt);
        }
        if (path.endsWith("/intake/IN-STOPPED")) return json(stored);
        if (path.endsWith("/promotion-decision")) return json({ code: "NOT_FOUND" }, 404);
        return json({ items: [stored], total: 1, page: 1, pageSize: 10, counts: { needsReview: 0, awaitingEntry: 0, processing: 1, blocked: 0, ready: 0 }, evidenceState: "complete" });
      }));
      return presses;
    }

    it.each([
      ["inbox", "", "intake-row-action-IN-STOPPED"],
      ["detail", "selected=IN-STOPPED&dialog=detail", "error-action-retry"],
    ])("reuses one key after a lost response from the %s and then reads the queued case", async (_context, query, button) => {
      nav.reset(query);
      const presses = backend(["lost", "accepted"]);
      render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
      await waitFor(() => expect(screen.getByTestId(button)).toHaveTextContent("重試"));
      fireEvent.click(screen.getByTestId(button));
      await waitFor(() => expect(presses).toHaveLength(1));
      await waitFor(() => expect(screen.getAllByRole("alert").length + screen.queryAllByTestId("error-message").length).toBeGreaterThan(0));
      await waitFor(() => expect(screen.getByTestId(button)).toBeEnabled());
      fireEvent.click(screen.getByTestId(button));
      await waitFor(() => expect(presses).toHaveLength(2));
      expect(presses[0]).not.toBe("");
      expect(presses[1]).toBe(presses[0]);
      await waitFor(() => expect(button === "error-action-retry"
        ? screen.queryByTestId(button) : screen.getByTestId(button).textContent?.includes("重試") || null).toBeNull());
      expect(screen.getByTestId("intake-toast")).toHaveTextContent("重試");
    });

    it.each([
      ["inbox", "", "intake-row-action-IN-STOPPED", "intake-inbox-action-error"],
      ["detail", "selected=IN-STOPPED&dialog=detail", "error-action-retry", "error-message"],
    ])("shows the backend's reason in the %s and leaves the case offered while it is cut over", async (_context, query, button, reason) => {
      nav.reset(query);
      const presses = backend(["cut-over"]);
      render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
      await waitFor(() => expect(screen.getByTestId(button)).toHaveTextContent("重試"));
      fireEvent.click(screen.getByTestId(button));
      await waitFor(() => expect(screen.getByTestId(reason)).toHaveTextContent("LEGACY_INTAKE_WRITE_RETIRED"));
      expect(presses).toHaveLength(1);
      await waitFor(() => expect(screen.getByTestId(button)).toHaveTextContent("重試"));
      expect(screen.queryByTestId("intake-toast")).toBeNull();
    });
  });

  it("discards a delayed inbox response after navigation to another filter", async () => {
    let resolveOld!: (response: Response) => void;
    nav.reset("search=old");
    const page = (record: AssistedIntake) => ({ items: [record], total: 1, page: 1, pageSize: 10, counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 }, evidenceState: "complete" });
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      return url.searchParams.get("search") === "old" ? new Promise<Response>((resolve) => { resolveOld = resolve; }) : Promise.resolve(json(page(intake({ id: "IN-NEW" }))));
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
    await waitFor(() => expect(resolveOld).toBeDefined());
    fireEvent.change(screen.getByTestId("intake-search-input"), { target: { value: "new" } });
    expect(await screen.findByTestId("intake-inbox-row-IN-NEW")).toBeInTheDocument();
    await act(async () => { resolveOld(json(page(intake({ id: "IN-OLD" })))); });
    expect(screen.queryByTestId("intake-inbox-row-IN-OLD")).toBeNull();
  });

  it.each(["selected=IN-1&selected=IN-2&dialog=detail", "selected=&dialog=detail"])("refuses an ambiguous direct detail link %s", async (query) => {
    nav.reset(query);
    vi.stubGlobal("fetch", vi.fn(async () => json({ items: [possibleMatch], total: 1, page: 1, pageSize: 10, counts: {}, evidenceState: "complete" })));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" initialSelectedId={possibleMatch.id} />);
    expect(await screen.findByTestId("intake-direct-detail-error")).toHaveTextContent("連結未指定唯一");
    expect(screen.queryByTestId("intake-detail-dialog")).toBeNull();
  });

  it("does not replace a malformed pathname identifier with a valid query record", async () => {
    nav.reset(`selected=${possibleMatch.id}&dialog=detail`, "/intake/%ZZ");
    const fetch = vi.fn(async (_input: RequestInfo | URL) => json({ items: [possibleMatch], total: 1, page: 1, pageSize: 10, counts: {}, evidenceState: "complete" }));
    vi.stubGlobal("fetch", fetch);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
    expect(await screen.findByTestId("intake-direct-detail-error")).toHaveTextContent("連結未指定唯一");
    expect(screen.queryByTestId("intake-detail-dialog")).toBeNull();
    expect(fetch.mock.calls.every((call) => !String(call[0]).includes(`/intake/${possibleMatch.id}`))).toBe(true);
  });

  it("uses the durable pathname record and remembers the interacted detail section", async () => {
    nav.reset("selected=IN-OTHER&dialog=detail&extra=a&extra=b", `/intake/${possibleMatch.id}`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === `/api/v1/operator/network-listings/intake/${possibleMatch.id}`) return json(possibleMatch);
      if (path.endsWith("/promotion-decision")) return json({ code: "NOT_FOUND" }, 404);
      return json({ items: [], total: 0, page: 1, pageSize: 10, counts: {}, evidenceState: "complete" });
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
    fireEvent.click(await screen.findByTestId("intake-match-evidence-section"));
    const saved = new URLSearchParams(nav.state.search);
    expect(saved.get("section")).toBe("identity");
    expect(saved.get("selected")).toBe(possibleMatch.id);
    expect(saved.getAll("extra")).toEqual(["a", "b"]);
  });

  it("marks only durable intake detail contexts for the global narrow-width override", () => {
    const detailParams = { ws: "network", tab: "radar", selected: possibleMatch.id, dialog: "detail" };
    expect(isIntakeDetailOpen(detailParams)).toBe(true);
    expect(isIntakeDetailOpen({ ...detailParams, dialog: undefined })).toBe(false);

    nav.reset(new URLSearchParams(detailParams).toString(), `/intake/${possibleMatch.id}`);
    render(<OperatorConsole searchParams={detailParams} />);
    expect(screen.getByTestId("operator-console")).toHaveClass("operatorIntakeDetailOpen");
    expect(screen.getByTestId("operator-console")).toHaveAttribute("data-intake-detail-open", "true");
  });

  it("replaces the inbox with detail and restores filters and selection on return", async () => {
    const record = possibleMatch;
    const page: IntakeInboxPage = {
      items: [record], total: 1, page: 1, pageSize: 10,
      counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 },
      evidenceState: "complete",
    };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json(page);
      if (path === `/api/v1/intakes/${record.id}/promotion-decision`) return json({ code: "NOT_FOUND" }, 404);
      return json({ code: "NOT_FOUND" }, 404);
    }));
    nav.reset("stage=NEEDS_REVIEW&source=src-591&sort=submitted_desc&view=list");
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
    fireEvent.click(await screen.findByTestId(`intake-inbox-row-${record.id}`));
    expect(nav.state.pushCalls).toHaveLength(1);
    expect(nav.state.pushCalls[0]).toContain("dialog=detail");
    expect(await screen.findByTestId("intake-detail-layer")).toBeInTheDocument();
    expect(screen.queryByTestId("intake-inbox-view")).toBeNull();
    fireEvent.click(screen.getByTestId("intake-return-button"));
    await waitFor(() => expect(screen.getByTestId("intake-inbox-view")).toBeInTheDocument());
    expect(nav.state.search).toContain("stage=NEEDS_REVIEW");
    expect(nav.state.search).toContain("source=src-591");
    expect(nav.state.search).toContain(`selected=${record.id}`);
    expect(nav.state.search).not.toContain("dialog=detail");
    expect(nav.state.replaceCalls.at(-1)).toContain("selected=");
    expect(nav.state.pushCalls).toHaveLength(1);
  });

  it("mounts a real direct pathname while unrelated shell bootstrap fails", async () => {
    const record = possibleMatch;
    window.sessionStorage.setItem("oday.operator.role", "expansion-manager");
    nav.reset(`stage=NEEDS_REVIEW&selected=${record.id}&dialog=detail`, `/intake/${record.id}`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/bootstrap") return json({ code: "SHELL_DOWN" }, 503);
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [record], total: 1, page: 1, pageSize: 10,
        counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 },
        evidenceState: "complete",
      });
      if (path === `/api/v1/intakes/${record.id}/promotion-decision`) return json({ code: "NOT_FOUND" }, 404);
      return json({ code: "NOT_FOUND" }, 404);
    }));
    // The test module imports the real panel before the timed interaction.
    // Exercise routing and authoritative intake binding; fresh-browser cold
    // module loading is verified separately.
    render(<OperatorConsole searchParams={{ ws: "network", tab: "radar", selected: record.id, dialog: "detail", stage: "NEEDS_REVIEW" }} />);
    expect(await screen.findByTestId("intake-detail-dialog")).toBeInTheDocument();
    expect(screen.queryByTestId("operator-data-unavailable")).toBeNull();
    expect(screen.getAllByRole("main")).toHaveLength(1);
    expect(screen.getByRole("region", { name: "收件處理詳情" })).toBeInTheDocument();
  });

  it("keeps read-only production controls fail closed", async () => {
    const record = possibleMatch;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [record], total: 1, page: 1, pageSize: 10,
        counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 },
        evidenceState: "complete",
      });
      if (path === `/api/v1/intakes/${record.id}/promotion-decision`) return json({ code: "NOT_FOUND" }, 404);
      return json({ code: "NOT_FOUND" }, 404);
    }));
    nav.reset(`selected=${record.id}&dialog=detail`);
    render(<AssistedIntakeSection activeRoleId="pm-audit" activeSubjectId="auditor-1" initialDialog="detail" initialSelectedId={record.id} />);
    expect(await screen.findByTestId("intake-detail-dialog")).toBeInTheDocument();
    expect(screen.queryByTestId("fix-field-address_raw")).toBeNull();
    expect(screen.queryByTestId("asg-btn-claim")).toBeNull();
    expect(screen.queryByTestId("asg-btn-transfer")).toBeNull();
    expect(screen.queryByTestId("intake-detail-actions")).toBeNull();
  });

  it("claims only the authoritative assignment with its resource-specific If-Match", async () => {
    const record = intake({
      owner: "reviewer-2",
      assignmentId: "ASG-AUTH-101",
      assignmentStatus: "ASSIGNED",
      slaInstanceId: "SLA-AUTH-101",
      slaState: "ON_TRACK",
      version: 7,
      assignmentVersion: 3,
      slaVersion: 5,
    } as Partial<AssistedIntake> & { assignmentVersion: number; slaVersion: number });
    const requests: Array<{ path: string; method: string; headers: Headers; body: string | null }> = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      requests.push({ path, method: init?.method ?? "GET", headers: new Headers(init?.headers), body: init?.body?.toString() ?? null });
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [record], total: 1, page: 1, pageSize: 10,
        counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 },
        evidenceState: "complete",
      });
      if (path === `/api/v1/assignments/${record.assignmentId}/actions/claim`) return json({
        assignment_id: record.assignmentId,
        status: "CLAIMED",
        owner_subject_id: "subject-1",
        version: 8,
        audit_event_id: "AUD-CLAIM-101",
      });
      if (path === `/api/v1/intakes/${record.id}`) return json({ ...record, owner: "subject-1", assignmentStatus: "CLAIMED", version: 8 });
      if (path === `/api/v1/intakes/${record.id}/promotion-decision`) return json({ code: "NOT_FOUND" }, 404);
      return json({ code: "NOT_FOUND" }, 404);
    }));
    nav.reset(`selected=${record.id}&dialog=detail`);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" initialDialog="detail" initialSelectedId={record.id} />);
    expect(await screen.findByTestId("asg-btn-pause")).toBeInTheDocument();
    expect(screen.queryByTestId("asg-btn-resume")).toBeNull();
    fireEvent.click(await screen.findByTestId("asg-btn-claim"));
    await waitFor(() => expect(requests.some((request) => request.path === `/api/v1/assignments/${record.assignmentId}/actions/claim`)).toBe(true));
    const claim = requests.find((request) => request.path === `/api/v1/assignments/${record.assignmentId}/actions/claim`)!;
    expect(claim.method).toBe("POST");
    expect(claim.headers.get("if-match")).toBe('W/"3"');
    expect(requests.some((request) => request.path === `/api/v1/intakes/${record.id}/assignment`)).toBe(false);
    expect(claim.body).not.toContain("owner_subject_id");
    expect(claim.body).not.toContain("owner_role");
    expect(claim.body).not.toContain("due_at");
  });

  it("transfers with the authoritative assignment resource version", async () => {
    const record = intake({
      owner: "reviewer-2", assignmentId: "ASG-TRANSFER-101", assignmentStatus: "CLAIMED",
      version: 71, assignmentVersion: 14, slaInstanceId: "SLA-101", slaState: "ON_TRACK", slaVersion: 24,
    } as Partial<AssistedIntake> & { assignmentVersion: number; slaVersion: number });
    const requests: Array<{ path: string; headers: Headers }> = [];
    stubActionFetch(record, requests);
    nav.reset(`selected=${record.id}&dialog=detail`);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" initialDialog="detail" initialSelectedId={record.id} />);
    fireEvent.click(await screen.findByTestId("asg-btn-transfer"));
    await selectTransferTarget();
    fireEvent.change(await screen.findByTestId("transfer-handoff-note"), { target: { value: "authoritative transfer" } });
    fireEvent.click(screen.getByTestId("transfer-risk-ack"));
    fireEvent.click(screen.getByTestId("transfer-submit-btn"));
    const path = `/api/v1/assignments/${record.assignmentId}/actions/transfer`;
    await waitFor(() => expect(requests.some((request) => request.path === path)).toBe(true));
    expect(requests.find((request) => request.path === path)!.headers.get("if-match")).toBe('W/"14"');
  });

  it.each(["unavailable", "empty", "wrong-resource", "newer-version"])(
    "does not offer a transfer from a %s directory response",
    async (state) => {
      const record = intake({ assignmentId: "ASG-DIRECTORY", assignmentVersion: 14 } as Partial<AssistedIntake> & { assignmentVersion: number });
      const mutations: string[] = [];
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://localhost").pathname;
        if (init?.method === "POST") mutations.push(path);
        if (path === "/api/v1/operator/network-listings/intake") return json({
          items: [record], total: 1, page: 1, pageSize: 10,
          counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 }, evidenceState: "complete",
        });
        if (path.endsWith("/transfer-targets")) return state === "unavailable"
          ? json({ code: "DIRECTORY_UNAVAILABLE" }, 503)
          : json({ assignment_id: state === "wrong-resource" ? "OTHER" : record.assignmentId,
            assignment_version: state === "newer-version" ? 15 : 14, items: state === "empty" ? [] : [transferTarget] });
        return json({ code: "NOT_FOUND" }, 404);
      }));
      nav.reset(`selected=${record.id}&dialog=assignmentSla&decision=transfer`);
      // Flush both resolved reads (inbox, then its assignment directory) before
      // checking the terminal denial. The intermediate loading UI also disables submit.
      await act(async () => {
        render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
      });
      expect(screen.getByTestId("transfer-targets-unavailable")).toBeInTheDocument();
      expect(screen.getByTestId("transfer-submit-btn")).toBeDisabled();
      expect(screen.queryByRole("option", { name: /Synthetic steward/ })).toBeNull();
      fireEvent.click(screen.getByTestId("transfer-submit-btn"));
      expect(mutations).toEqual([]);
    },
  );

  it("reports an unsuccessful conflict refresh while preserving the entered pause draft", async () => {
    const record = intake({ slaInstanceId: "SLA-REFRESH", slaState: "ON_TRACK", slaVersion: 24 } as Partial<AssistedIntake> & { slaVersion: number });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [record], total: 1, page: 1, pageSize: 10,
        counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 }, evidenceState: "complete",
      });
      if (path === "/api/v1/sla-instances/SLA-REFRESH/actions/pause") return json({ code: "VERSION_CONFLICT" }, 409);
      if (path === `/api/v1/operator/network-listings/intake/${record.id}`) return json({ code: "REFRESH_UNAVAILABLE" }, 503);
      return json({ code: "NOT_FOUND" }, 404);
    }));
    nav.reset(`selected=${record.id}&dialog=detail`);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
    fireEvent.click(await screen.findByTestId("asg-btn-pause"));
    fireEvent.change(await screen.findByTestId("pause-reason-input"), { target: { value: "Keep this reason" } });
    fireEvent.change(screen.getByTestId("pause-resume-time-input"), { target: { value: "2026-10-14T11:00" } });
    fireEvent.click(screen.getByTestId("pause-risk-ack"));
    fireEvent.click(screen.getByTestId("pause-submit-btn"));
    fireEvent.click(await screen.findByTestId("pause-conflict-refresh-btn"));
    expect(await screen.findByTestId("pause-error-panel")).toHaveTextContent("503");
    expect(screen.getByTestId("pause-reason-input")).toHaveValue("Keep this reason");
    expect(screen.getByTestId("pause-resume-time-input")).toHaveValue("2026-10-14T11:00");
    expect(screen.getByTestId("pause-record-version")).toHaveTextContent("v24");
  });

  it("pauses with the authoritative SLA resource version", async () => {
    const record = intake({
      owner: "reviewer-2", assignmentId: "ASG-101", assignmentStatus: "CLAIMED",
      version: 72, assignmentVersion: 15, slaInstanceId: "SLA-PAUSE-101", slaState: "ON_TRACK", slaVersion: 25,
    } as Partial<AssistedIntake> & { assignmentVersion: number; slaVersion: number });
    const requests: Array<{ path: string; headers: Headers }> = [];
    stubActionFetch(record, requests);
    nav.reset(`selected=${record.id}&dialog=detail`);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" initialDialog="detail" initialSelectedId={record.id} />);
    fireEvent.click(await screen.findByTestId("asg-btn-pause"));
    fireEvent.change(await screen.findByTestId("pause-reason-input"), { target: { value: "waiting for evidence" } });
    fireEvent.change(screen.getByTestId("pause-resume-time-input"), { target: { value: "2026-07-27T10:00" } });
    fireEvent.click(screen.getByTestId("pause-risk-ack"));
    fireEvent.click(screen.getByTestId("pause-submit-btn"));
    const path = `/api/v1/sla-instances/${record.slaInstanceId}/actions/pause`;
    await waitFor(() => expect(requests.some((request) => request.path === path)).toBe(true));
    expect(requests.find((request) => request.path === path)!.headers.get("if-match")).toBe('W/"25"');
  });

  it.each(["assignment", "sla"] as const)(
    "retries %s conflicts with the refreshed resource version after an earlier successful receipt",
    async (resource) => {
      let record = intake({
        owner: "subject-1", assignmentId: "ASG-CONFLICT", assignmentStatus: "ASSIGNED",
        version: 71, assignmentVersion: 14, slaInstanceId: "SLA-CONFLICT", slaState: "ON_TRACK", slaVersion: 24,
      } as Partial<AssistedIntake> & { assignmentVersion: number; slaVersion: number });
      const commands: Array<{ path: string; headers: Headers; body: Record<string, unknown> }> = [];
      let conflicted = false;
      const resourcePath = resource === "assignment" ? "/api/v1/assignments/ASG-CONFLICT" : "/api/v1/sla-instances/SLA-CONFLICT";
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = new URL(String(input), "http://localhost").pathname;
        if (path === "/api/v1/operator/network-listings/intake") return json({
          items: [record], total: 1, page: 1, pageSize: 10,
          counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 }, evidenceState: "complete",
        });
        if (path === `/api/v1/operator/network-listings/intake/${record.id}`) return json(record);
        if (path.endsWith("/transfer-targets")) return json({ assignment_id: record.assignmentId, assignment_version: (record as any).assignmentVersion, items: [transferTarget] });
        if (path.startsWith(`${resourcePath}/actions/`)) {
          commands.push({ path, headers: new Headers(init?.headers), body: JSON.parse(String(init?.body)) });
          if (commands.length === 1) {
            record = { ...record, assignmentStatus: "CLAIMED", assignmentVersion: 15, slaState: "PAUSED", slaVersion: 25 } as AssistedIntake;
            return resource === "assignment"
              ? json({ assignment_id: record.assignmentId, version: 15, status: "CLAIMED", owner_subject_id: "subject-1", audit_event_id: "AUD-CLAIM" })
              : json({ sla_instance_id: record.slaInstanceId, version: 25, state: "PAUSED", paused_duration_seconds: 0, audit_event_id: "AUD-PAUSE", correlation_id: "CORR-PAUSE" });
          }
          if (!conflicted) {
            conflicted = true;
            record = { ...record, owner: "updated-owner", assignmentVersion: 17, slaState: "ON_TRACK", slaVersion: 27 } as AssistedIntake;
            return json({ code: "OWNER_CONFLICT", message: "Version changed" }, 409);
          }
          return resource === "assignment"
            ? json({ assignment_id: record.assignmentId, version: 18, status: "CLAIMED", owner_subject_id: "updated-owner", audit_event_id: "AUD-TRANSFER" })
            : json({ sla_instance_id: record.slaInstanceId, version: 28, state: "PAUSED", paused_duration_seconds: 0, audit_event_id: "AUD-PAUSE-2", correlation_id: "CORR-PAUSE-2" });
        }
        return json({ code: "NOT_FOUND" }, 404);
      }));
      nav.reset(`selected=${record.id}&dialog=detail`);
      render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
      if (resource === "assignment") {
        fireEvent.click(await screen.findByTestId("asg-btn-claim"));
        await waitFor(() => expect(screen.getByTestId("receipt-asg-id")).toHaveTextContent("ASG-CONFLICT"));
        fireEvent.click(screen.getByTestId("asg-btn-transfer"));
        await selectTransferTarget();
    fireEvent.change(await screen.findByTestId("transfer-handoff-note"), { target: { value: "Preserve this handoff" } });
        fireEvent.click(screen.getByTestId("transfer-risk-ack"));
        fireEvent.click(screen.getByTestId("transfer-submit-btn"));
        fireEvent.click(await screen.findByTestId("transfer-conflict-refresh-btn"));
        await waitFor(() => expect(screen.queryByTestId("transfer-conflict-panel")).toBeNull());
        expect(screen.getByTestId("transfer-handoff-note")).toHaveValue("Preserve this handoff");
        await waitFor(() => expect(screen.getByTestId("transfer-submit-btn")).not.toBeDisabled());
        fireEvent.click(screen.getByTestId("transfer-submit-btn"));
      } else {
        fireEvent.click(await screen.findByTestId("asg-btn-pause"));
        fireEvent.change(await screen.findByTestId("pause-reason-input"), { target: { value: "Initial hold" } });
        fireEvent.change(screen.getByTestId("pause-resume-time-input"), { target: { value: "2026-10-14T10:00" } });
        fireEvent.click(screen.getByTestId("pause-risk-ack"));
        fireEvent.click(screen.getByTestId("pause-submit-btn"));
        fireEvent.click(await screen.findByTestId("asg-btn-resume"));
        await waitFor(() => expect(screen.getByTestId("intake-detail-dialog")).toHaveTextContent("ODP-INTAKE-CONFLICT"));
        // The failed resume reports that another actor has resumed the SLA.
        fireEvent.click(screen.getByTestId("intake-refresh-button"));
        fireEvent.click(await screen.findByTestId("asg-btn-pause"));
        fireEvent.change(await screen.findByTestId("pause-reason-input"), { target: { value: "Preserve this reason" } });
        fireEvent.change(screen.getByTestId("pause-resume-time-input"), { target: { value: "2026-10-14T11:00" } });
        fireEvent.click(screen.getByTestId("pause-risk-ack"));
        fireEvent.click(screen.getByTestId("pause-submit-btn"));
      }
      await waitFor(() => expect(commands).toHaveLength(3));
      expect(commands[0]!.headers.get("if-match")).toBe(resource === "assignment" ? 'W/"14"' : 'W/"24"');
      expect(commands[1]!.headers.get("if-match")).toBe(resource === "assignment" ? 'W/"15"' : 'W/"25"');
      expect(commands[2]!.headers.get("if-match")).toBe(resource === "assignment" ? 'W/"17"' : 'W/"27"');
    },
  );

  it("resumes with the authoritative SLA resource version", async () => {
    const record = intake({
      owner: "reviewer-2", assignmentId: "ASG-101", assignmentStatus: "CLAIMED",
      version: 73, assignmentVersion: 16, slaInstanceId: "SLA-RESUME-101", slaState: "PAUSED", slaVersion: 26,
    } as Partial<AssistedIntake> & { assignmentVersion: number; slaVersion: number });
    const requests: Array<{ path: string; headers: Headers }> = [];
    stubActionFetch(record, requests);
    nav.reset(`selected=${record.id}&dialog=detail`);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" initialDialog="detail" initialSelectedId={record.id} />);
    fireEvent.click(await screen.findByTestId("asg-btn-resume"));
    const path = `/api/v1/sla-instances/${record.slaInstanceId}/actions/resume`;
    await waitFor(() => expect(requests.some((request) => request.path === path)).toBe(true));
    expect(requests.find((request) => request.path === path)!.headers.get("if-match")).toBe('W/"26"');
  });

  it.each(["claim", "transfer", "pause", "resume"] as const)(
    "replays an unacknowledged %s with the same key, payload and original If-Match",
    async (action) => {
      const flow = setupResourceCommand(action, ["lost", "success"]);
      await flow.open();
      fireEvent.click(screen.getByTestId(flow.submitId));
      await waitFor(() => expect(screen.getByTestId(flow.errorId)).toHaveTextContent("操作結果尚未確認"));
      expect(screen.getByTestId(flow.errorId)).toHaveTextContent("同一 Idempotency-Key");
      fireEvent.click(screen.getByTestId(flow.submitId));
      await waitFor(() => expect(flow.commands).toHaveLength(2));
      expect(flow.commands[0]!.key).toBeTruthy();
      expect(flow.commands[1]).toEqual(flow.commands[0]);
    },
  );

  it.each(["claim", "transfer", "pause", "resume"] as const)(
    "rejects a foreign %s acknowledgement and retains the original retry intent",
    async (action) => {
      const flow = setupResourceCommand(action, ["foreign", "success"]);
      await flow.open();
      fireEvent.click(screen.getByTestId(flow.submitId));
      await waitFor(() => expect(screen.getByTestId(flow.errorId)).toHaveTextContent("ODP-INTAKE-ACK-MISMATCH"));
      expect(screen.getByTestId("intake-detail-dialog")).not.toHaveTextContent("FOREIGN-RESOURCE");
      expect(screen.getByTestId(action === "claim" || action === "transfer" ? "receipt-asg-id" : "receipt-sla-id")).toHaveTextContent("UNAVAILABLE");
      fireEvent.click(screen.getByTestId(flow.submitId));
      await waitFor(() => expect(flow.commands).toHaveLength(2));
      expect(flow.commands[1]).toEqual(flow.commands[0]);
    },
  );

  it("keeps the original claim precondition after an unknown outcome and a newer GET snapshot", async () => {
    const flow = setupResourceCommand("claim", ["lost", "success"]);
    await flow.open();
    fireEvent.click(screen.getByTestId(flow.submitId));
    await waitFor(() => expect(screen.getByTestId(flow.errorId)).toHaveTextContent("操作結果尚未確認"));
    flow.advanceVersion();
    fireEvent.click(screen.getByTestId("intake-refresh-button"));
    await waitFor(() => expect(screen.getByTestId("intake-detail-id")).toHaveTextContent(flow.intakeId));
    await waitFor(() => expect(screen.queryByTestId("intake-error-recovery-section")).toBeNull());
    fireEvent.click(screen.getByTestId(flow.submitId));
    await waitFor(() => expect(flow.commands).toHaveLength(2));
    expect(flow.commands[0]!.ifMatch).toBe('W/"7"');
    expect(flow.commands[1]).toEqual(flow.commands[0]);
  });

  it.each(["transfer", "pause"] as const)("creates a new %s intent when the user edits the request", async (action) => {
    const flow = setupResourceCommand(action, ["lost", "success"]);
    await flow.open();
    fireEvent.click(screen.getByTestId(flow.submitId));
    await waitFor(() => expect(screen.getByTestId(flow.errorId)).toHaveTextContent("操作結果尚未確認"));
    fireEvent.change(screen.getByTestId(action === "transfer" ? "transfer-handoff-note" : "pause-reason-input"), { target: { value: "Edited operator request" } });
    fireEvent.click(screen.getByTestId(flow.submitId));
    await waitFor(() => expect(flow.commands).toHaveLength(2));
    expect(flow.commands[1]!.key).not.toBe(flow.commands[0]!.key);
    expect(flow.commands[1]!.body).not.toEqual(flow.commands[0]!.body);
  });

  it.each(["claim", "transfer", "pause", "resume"] as const)("uses a new %s key after confirmed conflict and an updated resource version", async (action) => {
    const flow = setupResourceCommand(action, ["conflict", "success"]);
    await flow.open();
    fireEvent.click(screen.getByTestId(flow.submitId));
    const conflictId = action === "transfer" ? "transfer-conflict-panel" : action === "pause" ? "pause-conflict-panel" : flow.errorId;
    await screen.findByTestId(conflictId);
    flow.advanceVersion();
    fireEvent.click(screen.getByTestId(action === "transfer" ? "transfer-conflict-refresh-btn" : action === "pause" ? "pause-conflict-refresh-btn" : "intake-refresh-button"));
    await waitFor(() => expect(screen.queryByTestId(conflictId)).toBeNull());
    await waitFor(() => expect(screen.getByTestId(flow.submitId)).not.toBeDisabled());
    fireEvent.click(screen.getByTestId(flow.submitId));
    await waitFor(() => expect(flow.commands).toHaveLength(2));
    expect(flow.commands[1]!.key).not.toBe(flow.commands[0]!.key);
    expect(flow.commands[1]!.ifMatch).toBe(action === "claim" || action === "transfer" ? 'W/"8"' : 'W/"10"');
  });

  it.each(["success", "failure"])("ignores a late refresh %s for the previously selected intake", async (outcome) => {
    let resolveRefresh: (response: Response) => void = () => {};
    const first = intake({ id: "INTAKE-FIRST" });
    const next = intake({ id: "INTAKE-NEXT" });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [first, next], total: 2, page: 1, pageSize: 10,
        counts: { needsReview: 2, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 }, evidenceState: "complete",
      });
      if (path === `/api/v1/operator/network-listings/intake/${first.id}`) return new Promise<Response>((resolve) => { resolveRefresh = resolve; });
      return json({ code: "NOT_FOUND" }, 404);
    }));
    nav.reset(`selected=${first.id}&dialog=detail`);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
    fireEvent.click(await screen.findByTestId("intake-refresh-button"));
    act(() => nav.push(`/operator?selected=${next.id}&dialog=detail`));
    await waitFor(() => expect(screen.getByTestId("intake-detail-id")).toHaveTextContent(next.id));
    await act(async () => resolveRefresh(outcome === "success"
      ? json({ ...first, owner: "Late old owner" }) : json({ detail: "OLD_REFRESH_FAILED" }, 503)));
    expect(screen.getByTestId("intake-detail-id")).toHaveTextContent(next.id);
    expect(nav.state.search).toContain(`selected=${next.id}`);
    expect(screen.getByTestId("intake-detail-dialog")).not.toHaveTextContent("Late old owner");
    expect(screen.getByTestId("intake-detail-dialog")).not.toHaveTextContent("OLD_REFRESH_FAILED");
    expect(screen.queryByTestId("intake-error-recovery-section")).toBeNull();
  });

  it("fails assignment and SLA controls closed when resource versions are missing", async () => {
    const record = intake({
      owner: "reviewer-2",
      assignmentId: "ASG-NO-VERSION",
      assignmentStatus: "ASSIGNED",
      slaInstanceId: "SLA-NO-VERSION",
      slaState: "ON_TRACK",
    });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [record], total: 1, page: 1, pageSize: 10,
        counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 },
        evidenceState: "complete",
      });
      if (path === `/api/v1/intakes/${record.id}/promotion-decision`) return json({ code: "NOT_FOUND" }, 404);
      return json({ code: "NOT_FOUND" }, 404);
    }));
    nav.reset(`selected=${record.id}&dialog=assignmentSla&decision=transfer`);
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" initialDialog="detail" initialSelectedId={record.id} />);
    expect(await screen.findByTestId("assignment-resource-version-unavailable")).toHaveTextContent("RESOURCE_VERSION_UNAVAILABLE");
    expect(screen.getByTestId("sla-resource-version-unavailable")).toHaveTextContent("RESOURCE_VERSION_UNAVAILABLE");
    expect(screen.queryByTestId("asg-btn-claim")).toBeNull();
    expect(screen.queryByTestId("asg-btn-transfer")).toBeNull();
    expect(screen.queryByTestId("asg-btn-pause")).toBeNull();
    expect(screen.queryByTestId("asg-btn-resume")).toBeNull();
    expect(screen.queryByTestId("transfer-intake-dialog")).toBeNull();
    const guardCalls = [
      guardAssignmentResource(record),
      guardSlaResource(record),
    ];
    expect(guardCalls.every((result) => !result.ok && result.error.code === "RESOURCE_VERSION_UNAVAILABLE")).toBe(true);
    expect((fetch as ReturnType<typeof vi.fn>).mock.calls.some(([input]) =>
      /\/api\/v1\/(assignments|sla-instances)\//.test(String(input)),
    )).toBe(false);
  });

  // ADD-006 §3.3: the API If-Match contract is `^W/"[1-9][0-9]*"$`, so version
  // zero is not a usable concurrency token and must fail closed alongside
  // negatives, fractions, strings, null and undefined.
  it("accepts positive integer resource versions only", () => {
    for (const rejected of [0, -1, -12, 1.5, 0.5, "1", "0", "", true, null, undefined, NaN, Infinity, {}, [3]]) {
      expect(validResourceVersion(rejected)).toBeNull();
    }
    for (const accepted of [1, 2, 12, 34, Number.MAX_SAFE_INTEGER]) {
      expect(validResourceVersion(accepted)).toBe(accepted);
    }
    expect(authoritativeAssignmentVersion(intake({ assignmentVersion: 0 } as Partial<AssistedIntake>))).toBeNull();
    expect(authoritativeSlaVersion(intake({ slaVersion: 0 } as Partial<AssistedIntake>))).toBeNull();
    expect(authoritativeAssignmentVersion(intake(), { version: 0 } as any)).toBeNull();
    expect(authoritativeSlaVersion(intake(), { version: 0 } as any)).toBeNull();
  });

  it.each([
    ["zero", 0, 0],
    ["negative", -1, -2],
    ["fraction", 1.5, 2.5],
    ["string", "3" as unknown as number, "4" as unknown as number],
    ["null", null as unknown as number, null as unknown as number],
    ["undefined", undefined as unknown as number, undefined as unknown as number],
  ])(
    "fails claim, transfer, pause and resume closed for %s resource versions",
    async (_label, assignmentVersion, slaVersion) => {
      const record = intake({
        owner: "reviewer-2",
        assignmentId: "ASG-REJECTED-VERSION",
        assignmentStatus: "ASSIGNED",
        slaInstanceId: "SLA-REJECTED-VERSION",
        slaState: "ON_TRACK",
        version: 91,
        assignmentVersion,
        slaVersion,
      } as Partial<AssistedIntake> & { assignmentVersion: unknown; slaVersion: unknown });
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
        const path = new URL(String(input), "http://localhost").pathname;
        if (path === "/api/v1/operator/network-listings/intake") return json({
          items: [record], total: 1, page: 1, pageSize: 10,
          counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 },
          evidenceState: "complete",
        });
        if (path === `/api/v1/intakes/${record.id}/promotion-decision`) return json({ code: "NOT_FOUND" }, 404);
        return json({ code: "NOT_FOUND" }, 404);
      }));
      nav.reset(`selected=${record.id}&dialog=assignmentSla&decision=transfer`);
      render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" initialDialog="detail" initialSelectedId={record.id} />);

      expect(await screen.findByTestId("assignment-resource-version-unavailable")).toHaveTextContent("RESOURCE_VERSION_UNAVAILABLE");
      expect(screen.getByTestId("sla-resource-version-unavailable")).toHaveTextContent("RESOURCE_VERSION_UNAVAILABLE");
      expect(screen.queryByTestId("asg-btn-claim")).toBeNull();
      expect(screen.queryByTestId("asg-btn-transfer")).toBeNull();
      expect(screen.queryByTestId("asg-btn-pause")).toBeNull();
      expect(screen.queryByTestId("asg-btn-resume")).toBeNull();
      expect(screen.queryByTestId("transfer-intake-dialog")).toBeNull();
      expect(screen.queryByTestId("pause-sla-dialog")).toBeNull();

      const assignmentGuard = guardAssignmentResource(record);
      const slaGuard = guardSlaResource(record);
      expect(!assignmentGuard.ok && assignmentGuard.error.code).toBe("RESOURCE_VERSION_UNAVAILABLE");
      expect(!slaGuard.ok && slaGuard.error.code).toBe("RESOURCE_VERSION_UNAVAILABLE");
      expect((fetch as ReturnType<typeof vi.fn>).mock.calls.some(([input]) =>
        /\/api\/v1\/(assignments|sla-instances)\/[^/]+\/actions\/(claim|transfer|pause|resume)$/.test(
          new URL(String(input), "http://localhost").pathname,
        ),
      )).toBe(false);
    },
  );
});

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function setupResourceCommand(
  action: "claim" | "transfer" | "pause" | "resume",
  outcomes: Array<"lost" | "foreign" | "success" | "conflict">,
) {
  let record = intake({ assignmentId: "ASG-INTENT", assignmentVersion: 7, assignmentStatus: "ASSIGNED",
    slaInstanceId: "SLA-INTENT", slaVersion: 9, slaState: action === "resume" ? "PAUSED" : "ON_TRACK",
  } as Partial<AssistedIntake> & { assignmentVersion: number; slaVersion: number });
  const assignment = action === "claim" || action === "transfer";
  const commands: Array<{ key: string | null; ifMatch: string | null; correlation: string | null; body: unknown }> = [];
  const submitId = ({ claim: "asg-btn-claim", transfer: "transfer-submit-btn", pause: "pause-submit-btn", resume: "asg-btn-resume" })[action];
  const errorId = action === "transfer" ? "transfer-error-panel" : action === "pause" ? "pause-error-panel" : "intake-error-recovery-section";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/api/v1/operator/network-listings/intake") return json({ items: [record], total: 1, page: 1, pageSize: 10,
      counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 }, evidenceState: "complete" });
    if (path === `/api/v1/operator/network-listings/intake/${record.id}`) return json(record);
    if (path.endsWith("/transfer-targets")) return json({ assignment_id: record.assignmentId,
      assignment_version: (record as any).assignmentVersion, items: [transferTarget] });
    if (path.endsWith(`/actions/${action}`)) {
      const headers = new Headers(init?.headers);
      commands.push({ key: headers.get("idempotency-key"), ifMatch: headers.get("if-match"),
        correlation: headers.get("x-correlation-id"), body: JSON.parse(String(init?.body)) });
      const outcome = outcomes[commands.length - 1];
      if (outcome === "lost") throw new TypeError("Connection lost after server processing");
      if (outcome === "conflict") return json({ detail: "VERSION_CONFLICT" }, 409);
      return assignment
        ? json({ assignment_id: outcome === "foreign" ? "FOREIGN-RESOURCE" : record.assignmentId,
          version: 10, status: "CLAIMED", owner_subject_id: "subject-1", audit_event_id: "AUD-INTENT" })
        : json({ sla_instance_id: outcome === "foreign" ? "FOREIGN-RESOURCE" : record.slaInstanceId,
          version: 10, state: action === "pause" ? "PAUSED" : "ON_TRACK", paused_duration_seconds: 0,
          audit_event_id: "AUD-INTENT", correlation_id: "CORR-INTENT" });
    }
    return json({ code: "NOT_FOUND" }, 404);
  }));
  nav.reset(`selected=${record.id}&dialog=detail`);
  render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="subject-1" />);
  return {
    commands, submitId, errorId, intakeId: record.id,
    advanceVersion() { record = { ...record, assignmentVersion: 8, slaVersion: 10 } as AssistedIntake; },
    async open() {
      if (action === "transfer") {
        fireEvent.click(await screen.findByTestId("asg-btn-transfer"));
        await selectTransferTarget();
        fireEvent.change(screen.getByTestId("transfer-handoff-note"), { target: { value: "Original handoff" } });
        fireEvent.click(screen.getByTestId("transfer-risk-ack"));
      } else if (action === "pause") {
        fireEvent.click(await screen.findByTestId("asg-btn-pause"));
        fireEvent.change(await screen.findByTestId("pause-reason-input"), { target: { value: "Original reason" } });
        fireEvent.change(screen.getByTestId("pause-resume-time-input"), { target: { value: "2026-10-14T11:00" } });
        fireEvent.click(screen.getByTestId("pause-risk-ack"));
      }
      await screen.findByTestId(submitId);
    },
  };
}

function stubActionFetch(
  record: AssistedIntake,
  requests: Array<{ path: string; headers: Headers }>,
) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "http://localhost").pathname;
    requests.push({ path, headers: new Headers(init?.headers) });
    if (path === "/api/v1/operator/network-listings/intake") return json({
      items: [record], total: 1, page: 1, pageSize: 10,
      counts: { needsReview: 1, awaitingEntry: 0, processing: 0, blocked: 0, ready: 0 },
      evidenceState: "complete",
    });
    if (path === `/api/v1/intakes/${record.id}`) return json(record);
    if (path === `/api/v1/intakes/${record.id}/promotion-decision`) return json({ code: "NOT_FOUND" }, 404);
    if (path.endsWith("/transfer-targets")) return json({ assignment_id: record.assignmentId, assignment_version: (record as any).assignmentVersion, items: [transferTarget] });
    if (path.includes("/assignments/")) return json({
      assignment_id: record.assignmentId, status: "CLAIMED", owner_subject_id: "subject-1",
      version: 99, audit_event_id: "AUD-ASG-101",
    });
    if (path.includes("/sla-instances/")) return json({
      sla_instance_id: record.slaInstanceId, state: path.endsWith("/pause") ? "PAUSED" : "ON_TRACK",
      version: 98, paused_duration_seconds: 0, correlation_id: "corr-sla",
      audit_event_id: "AUD-SLA-101",
    });
    return json({ code: "NOT_FOUND" }, 404);
  }));
}

function contrastRatio(background: string, foreground: string): number {
  const luminance = (hex: string) => {
    const rgb = [1, 3, 5].map((start) => Number.parseInt(hex.slice(start, start + 2), 16) / 255);
    const linear = rgb.map((value) => value <= 0.03928 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4);
    return 0.2126 * linear[0]! + 0.7152 * linear[1]! + 0.0722 * linear[2]!;
  };
  const [lighter, darker] = [luminance(background), luminance(foreground)].sort((a, b) => b - a);
  return (lighter! + 0.05) / (darker! + 0.05);
}

describe("partial recorded match facts do not establish decision authority", () => {
  it("keeps a target-only partial match readable without enabling warm decision actions", () => {
    const record = intake({ stage: "READY", matchResult: {
      targetListingId: "OWN-TARGET", confidence: 0.82, summary: "Recorded partial match",
    } });
    const onDecide = vi.fn();
    render(<IntakeProcessingDetail record={record} onClose={vi.fn()} canDecide onDecide={onDecide} />);
    expect(screen.getByTestId("evidence-target-id")).toHaveTextContent("OWN-TARGET");
    expect(screen.getByTestId("evidence-code-val")).toHaveTextContent("UNAVAILABLE");
    expect(screen.queryByTestId("intake-detail-actions")).toBeNull();
    expect(decisionOptions(record)).toEqual([]);
    expect(onDecide).not.toHaveBeenCalled();
  });
  it("requires recorded target-dependent classification even if target and named signals are available", () => {
    const record = intake({ matchResult: {
      targetListingId: "OWN-TARGET", confidence: 0.82, summary: "Recorded partial match",
      agreeingSignals: [{ key: "address", label: "Address", detail: "Recorded signal", agrees: true }],
    } });
    expect(hasAuthoritativeTargetEvidence(record, { id: "OWN-TARGET", address: "Recorded target address" })).toBe(false);
  });
  it("does not submit a manually opened target decision for a partial match", () => {
    const record = intake({ stage: "READY", matchResult: {
      targetListingId: "OWN-TARGET", confidence: 0.82, summary: "Recorded partial match",
    } });
    const onSubmit = vi.fn();
    render(<IntakeDecisionDialog record={record} kind="revise" busy={false} error={null} onClose={vi.fn()} onSubmit={onSubmit} />);
    fireEvent.change(screen.getByTestId("intake-decide-reason"), { target: { value: "Own reason" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    expect(screen.getByTestId("intake-decide-submit")).toBeDisabled();
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    expect(onSubmit).not.toHaveBeenCalled();
  });
  it.each([null, undefined, NaN, Infinity, -0.1, 1.1, true, "0.7"])("does not coerce unavailable or invalid confidence %s to zero", (value) => {
    expect(matchConfidence(value)).toBeNull();
  });
  it.each([0, 0.7, 1])("retains recorded confidence boundary %s", (value) => {
    expect(matchConfidence(value)).toBe(value);
  });
});


describe("decision drafts belong to one client, principal, record and decision intent", () => {
  it.each([undefined, null, 0, true, 1.5, "4"])("does not submit a decision without a usable Intake version (%s)", async (version) => {
    const record = intake({ version: version as unknown as number });
    let writes = 0;
    nav.reset(`selected=${record.id}&dialog=decide&decision=create`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [record], total: 1, page: 1, pageSize: 10, counts: {}, evidenceState: "complete",
      });
      if (path.endsWith("/decide")) writes++;
      return json({ code: "NOT_FOUND" }, 404);
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    fireEvent.change(await screen.findByTestId("intake-decide-reason"), { target: { value: "Reviewed evidence" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    expect(await screen.findByTestId("intake-decide-error")).toHaveTextContent("RESOURCE_VERSION_UNAVAILABLE");
    expect(writes).toBe(0);
  });

  it.each([
    ["create", 8], ["revise", 8], ["dup", 8],
    ["create", 5], ["revise", 5], ["dup", 5],
  ] as const)("replays the captured %s review with observed parent version %s", async (kind, observedVersion) => {
    const record = intake({ snapshotId: "reviewed-snapshot", parserVersion: "reviewed-parser",
      slaInstanceId: "SLA-OBSERVED", slaVersion: 1 });
    let listed = record;
    let refreshUnavailable = false;
    const writes: Array<{ key: string | null; correlation: string | null; ifMatch: string | null; body: unknown }> = [];
    nav.reset(`selected=${record.id}&dialog=decide&decision=${kind}`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return refreshUnavailable
        ? json({ detail: "Follow-up read unavailable" }, 503) : json({
        items: [listed], total: 1, page: 1, pageSize: 10, counts: {}, evidenceState: "complete",
      });
      if (path.endsWith(`/${record.id}/decide`)) {
        const headers = new Headers(init?.headers);
        writes.push({ key: headers.get("idempotency-key"), correlation: headers.get("x-correlation-id"),
          ifMatch: headers.get("if-match"), body: JSON.parse(String(init?.body)) });
        return writes.length === 1 ? json({ detail: "Decision result unknown" }, 503)
          : json({ ...record, stage: "READY", version: record.version + 1 });
      }
      return json({ code: "NOT_FOUND" }, 404);
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    fireEvent.change(await screen.findByTestId("intake-decide-reason"), { target: { value: "Reviewed original evidence" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    const risk = screen.getByTestId("intake-decide-risk-summary").textContent;
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await screen.findByTestId("intake-decide-error");
    listed = { ...record, version: observedVersion, slaVersion: 2, slaState: "PAUSED",
      stage: observedVersion === 5 ? "READY" : record.stage,
      snapshotId: observedVersion === 5 ? record.snapshotId : "new-unreviewed-snapshot",
      parserVersion: observedVersion === 5 ? record.parserVersion : "new-parser",
      matchResult: { ...record.matchResult!, targetListingId: observedVersion === 5 ? record.matchResult!.targetListingId : "LST-OTHER" } };
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=${kind}&refresh=newer`));
    await waitFor(() => expect(screen.getByTestId("intake-decide-risk-summary").textContent).toBe(risk));
    expect(screen.getByTestId("intake-decide-reason")).toBeDisabled();
    expect(screen.getByTestId("intake-decide-risk-ack")).toBeDisabled();
    expect(screen.getByTestId("intake-decide-note")).toHaveTextContent("尚未確認");
    await waitFor(() => expect(screen.getByTestId("intake-detail-header")).toHaveTextContent(`版本 v${observedVersion}`));
    expect(screen.getByTestId("asg-sla-status")).toHaveTextContent("已暫停");
    refreshUnavailable = true;
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[0].ifMatch).toBe('W/"4"');
    expect(writes[0].correlation).toBeTruthy();
    expect(writes[1]).toEqual(writes[0]);
    await waitFor(() => expect(screen.queryByTestId("intake-decide-dialog")).not.toBeInTheDocument());
    expect(screen.getByTestId("intake-detail-header")).toHaveTextContent(`版本 v${observedVersion}`);
    expect(screen.getByTestId("asg-sla-status")).toHaveTextContent("已暫停");
  });

  it.each(["version", "risk", "both"] as const)("requires a new acknowledgement when %s changes before first submit", async (change) => {
    const record = intake({ snapshotId: "first-review", parserVersion: "first-parser" });
    let listed = record;
    const writes: Array<{ ifMatch: string | null; risk: string }> = [];
    nav.reset(`selected=${record.id}&dialog=decide&decision=revise`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [listed], total: 1, page: 1, pageSize: 10, counts: {}, evidenceState: "complete",
      });
      if (path.endsWith(`/${record.id}/decide`)) {
        writes.push({ ifMatch: new Headers(init?.headers).get("if-match"), risk: JSON.parse(String(init?.body)).riskSummary });
        return json({ ...listed, stage: "READY", version: listed.version + 1 });
      }
      return json({ code: "NOT_FOUND" }, 404);
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    fireEvent.change(await screen.findByTestId("intake-decide-reason"), { target: { value: "Reviewed original decision" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    expect(screen.getByTestId("intake-decide-risk-ack")).toBeChecked();
    const expectedVersion = change === "risk" ? 4 : 8;
    listed = { ...record, version: expectedVersion,
      snapshotId: change === "version" ? record.snapshotId : "new-review",
      parserVersion: change === "version" ? record.parserVersion : "new-parser",
      matchResult: { ...record.matchResult!, targetListingId: change === "version" ? record.matchResult!.targetListingId : "LST-NEW-REVIEW" } };
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=revise&refresh=before-send`));
    await waitFor(() => expect(screen.getByTestId("intake-detail-header")).toHaveTextContent(`版本 v${expectedVersion}`));
    await waitFor(() => expect(screen.getByTestId("intake-decide-risk-summary")).toHaveTextContent(change === "version" ? "first-review" : "new-review"));
    expect(screen.getByTestId("intake-decide-risk-ack")).not.toBeChecked();
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    expect(await screen.findByTestId("intake-decide-error")).toHaveTextContent("請先確認");
    expect(writes).toHaveLength(0);
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    const risk = screen.getByTestId("intake-decide-risk-summary").textContent;
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toEqual({ ifMatch: `W/"${expectedVersion}"`, risk });
  });

  it("allows a fresh reviewed intent after leaving an unconfirmed decision and rereading the case", async () => {
    const record = intake({ snapshotId: "old-reviewed-snapshot" });
    let listed = record;
    const writes: Array<{ key: string | null; ifMatch: string | null; body: { reason: string; riskSummary: string } }> = [];
    nav.reset(`selected=${record.id}&dialog=decide&decision=create`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: [listed], total: 1, page: 1, pageSize: 10, counts: {}, evidenceState: "complete",
      });
      if (path.endsWith(`/${record.id}/decide`)) {
        const headers = new Headers(init?.headers);
        writes.push({ key: headers.get("idempotency-key"), ifMatch: headers.get("if-match"),
          body: JSON.parse(String(init?.body)) });
        return writes.length === 1 ? json({ detail: "Decision result unknown" }, 503)
          : json({ ...listed, stage: "READY", version: listed.version + 1 });
      }
      return json({ code: "NOT_FOUND" }, 404);
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    fireEvent.change(await screen.findByTestId("intake-decide-reason"), { target: { value: "First reviewed intent" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await screen.findByTestId("intake-decide-error");
    expect(screen.getByTestId("intake-decide-reason")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /^取消$/ }));
    expect(screen.queryByTestId("intake-decide-dialog")).not.toBeInTheDocument();
    expect(writes).toHaveLength(1); // Closing sends no cancellation command.
    listed = { ...record, version: 8, snapshotId: "new-reviewed-snapshot" };
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=create&refresh=after-close`));
    await waitFor(() => expect(screen.getByTestId("intake-decide-risk-summary")).toHaveTextContent("new-reviewed-snapshot"));
    expect(screen.getByTestId("intake-decide-reason")).toBeEnabled();
    expect(screen.getByTestId("intake-decide-risk-ack")).not.toBeChecked();
    fireEvent.change(screen.getByTestId("intake-decide-reason"), { target: { value: "New explicitly reviewed intent" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1].key).not.toBe(writes[0].key);
    expect(writes[1].ifMatch).toBe('W/"8"');
    expect(writes[1].body.reason).toBe("New explicitly reviewed intent");
    expect(writes[1].body.riskSummary).toContain("new-reviewed-snapshot");
  });

  it("survives list omission, delayed failing direct GET and 503, then retries the same command key", async () => {
    const record = intake();
    let listed = true;
    let finishGet!: (response: Response) => void;
    const writes: Array<{ key: string | null; reason: string }> = [];
    nav.reset(`selected=${record.id}&dialog=decide&decision=create`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({
        items: listed ? [record] : [], total: listed ? 1 : 0, page: 1, pageSize: 10,
        counts: {}, evidenceState: "complete",
      });
      if (path === `/api/v1/operator/network-listings/intake/${record.id}`) {
        return new Promise<Response>((resolve) => { finishGet = resolve; });
      }
      if (path.endsWith(`/${record.id}/decide`)) {
        writes.push({ key: new Headers(init?.headers).get("idempotency-key"),
          reason: JSON.parse(String(init?.body)).reason });
        return writes.length === 1 ? json({ detail: "Decision temporarily unavailable" }, 503)
          : json({ ...record, stage: "READY" });
      }
      return json({ code: "NOT_FOUND" }, 404);
    }));
    render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    fireEvent.change(await screen.findByTestId("intake-decide-reason"), { target: { value: "Recorded same-scope decision reason" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await screen.findByTestId("intake-decide-error");
    expect(screen.getByTestId("intake-decide-reason")).toHaveValue("Recorded same-scope decision reason");
    listed = false;
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=create&refresh=omitted`));
    await screen.findByTestId("intake-direct-detail-loading");
    // While the direct read is pending the unconfirmed command stays on screen.
    expect(screen.getByTestId("intake-decide-reason")).toHaveValue("Recorded same-scope decision reason");
    expect(screen.getByTestId("intake-decide-error")).toHaveTextContent("Decision temporarily unavailable");
    await waitFor(() => expect(finishGet).toBeDefined());
    await act(async () => finishGet(json({ detail: "Direct read temporarily unavailable" }, 503)));
    await screen.findByTestId("intake-direct-detail-error");
    expect(screen.queryByTestId("intake-decide-submit")).not.toBeInTheDocument();
    expect(writes).toHaveLength(1);
    listed = true;
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=create&refresh=restored`));
    expect(await screen.findByTestId("intake-decide-reason")).toHaveValue("Recorded same-scope decision reason");
    expect(screen.getByTestId("intake-decide-risk-ack")).toBeChecked();
    expect(screen.getByTestId("intake-decide-error")).toHaveTextContent("Decision temporarily unavailable");
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(screen.queryByTestId("intake-decide-dialog")).not.toBeInTheDocument());
    expect(writes).toHaveLength(2);
    expect(writes[0].key).toBeTruthy();
    expect(writes[1]).toEqual(writes[0]);
  });

  // A list scoped to another heat zone answers without the open case. The
  // direct read of that case is held so every step below happens before it.
  function stubOmittedDecision(record: AssistedIntake) {
    const held = { lists: [] as Array<(items: AssistedIntake[]) => void>, reads: [] as Array<(response: Response) => void>,
      decides: [] as Array<(response: Response) => void> };
    const writes: Array<{ key: string | null; ifMatch: string | null; body: { reason: string; riskAcknowledged: boolean } }> = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return new Promise<Response>((resolve) => {
        held.lists.push((items) => resolve(json({ items, total: items.length, page: 1, pageSize: 10,
          counts: {}, evidenceState: "complete" })));
      });
      if (path === `/api/v1/operator/network-listings/intake/${record.id}`) {
        return new Promise<Response>((resolve) => { held.reads.push(resolve); });
      }
      if (path.endsWith(`/${record.id}/decide`)) {
        const headers = new Headers(init?.headers);
        writes.push({ key: headers.get("idempotency-key"), ifMatch: headers.get("if-match"), body: JSON.parse(String(init?.body)) });
        return new Promise<Response>((resolve) => { held.decides.push(resolve); });
      }
      return json({ code: "NOT_FOUND" }, 404);
    }));
    return { held, writes };
  }
  async function openDecisionFromDetail(record: AssistedIntake) {
    const stub = stubOmittedDecision(record);
    nav.reset(`selected=${record.id}&dialog=detail`);
    const view = render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    await waitFor(() => expect(stub.held.lists).toHaveLength(1));
    await act(async () => stub.held.lists[0]!([record]));
    await screen.findByTestId("intake-detail-dialog");
    stub.held.reads.length = 0; // The list answered first; the opening direct read is superseded.
    // Opening the decision reads the list again.
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=create`));
    await waitFor(() => expect(stub.held.lists).toHaveLength(2));
    return { ...stub, view, reason: await screen.findByTestId("intake-decide-reason") };
  }

  it("keeps the decision being typed when the delayed list omits the case, then writes it once", async () => {
    const record = intake();
    const { held, writes, reason } = await openDecisionFromDetail(record);
    fireEvent.change(reason, { target: { value: "Typed before the list" } });
    await act(async () => held.lists[1]!([]));
    await waitFor(() => expect(held.reads).toHaveLength(1));
    // The same control stays in the document: text typed into it is not lost.
    expect(screen.getByTestId("intake-decide-reason")).toBe(reason);
    expect(reason).toHaveValue("Typed before the list");
    fireEvent.change(reason, { target: { value: "Typed while the direct read is pending" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    await act(async () => held.reads[0]!(json(record)));
    expect(screen.getByTestId("intake-decide-reason")).toBe(reason);
    expect(reason).toHaveValue("Typed while the direct read is pending");
    expect(screen.getByTestId("intake-decide-risk-ack")).toBeChecked();
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(held.decides).toHaveLength(1));
    await act(async () => held.decides[0]!(json({ ...record, stage: "READY", version: 5 })));
    await waitFor(() => expect(screen.queryByTestId("intake-decide-dialog")).not.toBeInTheDocument());
    expect(screen.getByTestId("intake-detail-stage")).toHaveTextContent("可決策");
    expect(writes).toHaveLength(1);
    expect(writes[0]).toMatchObject({ ifMatch: 'W/"4"',
      body: { reason: "Typed while the direct read is pending", riskAcknowledged: true } });
  });

  it("keeps a submitted decision on screen until its response when the list omits the case meanwhile", async () => {
    const record = intake();
    const { held, writes, reason } = await openDecisionFromDetail(record);
    fireEvent.change(reason, { target: { value: "Submitted before the list" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(held.decides).toHaveLength(1));
    await act(async () => held.lists[1]!([]));
    await waitFor(() => expect(held.reads).toHaveLength(1));
    // A missing dialog would tell the operator that the decision is done.
    expect(screen.getByTestId("intake-decide-reason")).toBe(reason);
    expect(screen.getByTestId("intake-decide-submit")).toBeDisabled();
    await act(async () => held.reads[0]!(json(record)));
    expect(screen.getByTestId("intake-decide-submit")).toBeDisabled();
    await act(async () => held.decides[0]!(json({ ...record, stage: "READY", version: 5 })));
    await waitFor(() => expect(screen.queryByTestId("intake-decide-dialog")).not.toBeInTheDocument());
    expect(screen.getByTestId("intake-detail-stage")).toHaveTextContent("可決策");
    expect(writes).toHaveLength(1);
  });

  it("still applies the one submitted decision when the direct read fails before its response", async () => {
    const record = intake();
    const { held, writes, reason } = await openDecisionFromDetail(record);
    fireEvent.change(reason, { target: { value: "Submitted before a failing read" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(held.decides).toHaveLength(1));
    await act(async () => held.lists[1]!([]));
    await waitFor(() => expect(held.reads).toHaveLength(1));
    await act(async () => held.reads[0]!(json({ detail: "Direct read unavailable" }, 503)));
    await screen.findByTestId("intake-direct-detail-error");
    expect(screen.queryByTestId("intake-decide-submit")).not.toBeInTheDocument();
    await act(async () => held.decides[0]!(json({ ...record, stage: "READY", version: 5 })));
    expect(await screen.findByTestId("intake-detail-stage")).toHaveTextContent("可決策");
    expect(screen.queryByTestId("intake-direct-detail-error")).not.toBeInTheDocument();
    expect(new URLSearchParams(nav.state.search).get("dialog")).toBe("detail");
    expect(writes).toHaveLength(1);
  });

  it.each([403, 404, 503])("offers no submission after the direct read of an omitted case answers %s, and keeps the draft", async (status) => {
    const record = intake();
    const { held, writes, reason } = await openDecisionFromDetail(record);
    fireEvent.change(reason, { target: { value: "Unconfirmed case reason" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    await act(async () => held.lists[1]!([]));
    await waitFor(() => expect(held.reads).toHaveLength(1));
    await act(async () => held.reads[0]!(json({ detail: "Direct read refused" }, status)));
    expect(await screen.findByTestId("intake-direct-detail-error")).toHaveTextContent("ODP-INTAKE");
    expect(screen.queryByTestId("intake-decide-submit")).not.toBeInTheDocument();
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=create&page=2`));
    await waitFor(() => expect(held.lists).toHaveLength(3));
    await act(async () => held.lists[2]!([record]));
    expect(await screen.findByTestId("intake-decide-reason")).toHaveValue("Unconfirmed case reason");
    expect(screen.getByTestId("intake-decide-risk-ack")).toBeChecked();
    expect(writes).toHaveLength(0);
  });

  it("does not hold the previous principal's case open while the next principal's direct read is pending", async () => {
    const record = intake();
    const { held, view, reason } = await openDecisionFromDetail(record);
    fireEvent.change(reason, { target: { value: "Previous principal reason" } });
    view.rerender(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="next-owner" />);
    await waitFor(() => expect(held.lists).toHaveLength(3));
    await act(async () => held.lists[2]!([]));
    await waitFor(() => expect(held.reads).toHaveLength(1));
    expect(screen.queryByTestId("intake-decide-dialog")).not.toBeInTheDocument();
    await act(async () => held.reads[0]!(json(record)));
    expect(await screen.findByTestId("intake-decide-reason")).toHaveValue("");
  });

  it.each(["principal", "role", "record", "kind", "cancel"])("does not carry a draft across a %s change or A-B-A navigation", async (change) => {
    const record = intake();
    const second = intake({ id: "IN-SECOND-DECISION" });
    nav.reset(`selected=${record.id}&dialog=decide&decision=create`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({ items: [record, second], total: 2,
        page: 1, pageSize: 10, counts: {}, evidenceState: "complete" });
      return json({ code: "NOT_FOUND" }, 404);
    }));
    const view = render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    fireEvent.change(await screen.findByTestId("intake-decide-reason"), { target: { value: "Must stay with the original intent" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    if (change === "principal") {
      view.rerender(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="other-owner" />);
    } else if (change === "role") {
      view.rerender(<AssistedIntakeSection activeRoleId="expansion-staff" activeSubjectId="draft-owner" />);
    } else {
      const next = change === "record" ? `selected=${second.id}&dialog=decide&decision=create`
        : change === "kind" ? `selected=${record.id}&dialog=decide&decision=dup`
          : `selected=${record.id}&dialog=detail`;
      await act(async () => nav.replace(`/operator?${next}`));
    }
    if (change !== "role" && change !== "cancel") {
      await waitFor(() => expect(screen.getByTestId("intake-decide-reason")).toHaveValue(""));
      expect(screen.getByTestId("intake-decide-risk-ack")).not.toBeChecked();
    }
    view.rerender(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    await act(async () => nav.replace(`/operator?selected=${record.id}&dialog=decide&decision=create`));
    expect(await screen.findByTestId("intake-decide-reason")).toHaveValue("");
    expect(screen.getByTestId("intake-decide-risk-ack")).not.toBeChecked();
  });

  it.each([200, 503])("ignores an abandoned decision's late %s result after a new principal is ready", async (status) => {
    const record = intake();
    let finishWrite!: (response: Response) => void;
    nav.reset(`selected=${record.id}&dialog=decide&decision=create`);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (path === "/api/v1/operator/network-listings/intake") return json({ items: [record], total: 1,
        page: 1, pageSize: 10, counts: {}, evidenceState: "complete" });
      if (path.endsWith(`/${record.id}/decide`)) return new Promise<Response>((resolve) => { finishWrite = resolve; });
      return json({ code: "NOT_FOUND" }, 404);
    }));
    const view = render(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="draft-owner" />);
    fireEvent.change(await screen.findByTestId("intake-decide-reason"), { target: { value: "Old principal reason" } });
    fireEvent.click(screen.getByTestId("intake-decide-risk-ack"));
    fireEvent.click(screen.getByTestId("intake-decide-submit"));
    await waitFor(() => expect(finishWrite).toBeDefined());
    view.rerender(<AssistedIntakeSection activeRoleId="expansion-manager" activeSubjectId="new-owner" />);
    await waitFor(() => expect(screen.getByTestId("intake-decide-reason")).toBeEnabled());
    fireEvent.change(screen.getByTestId("intake-decide-reason"), { target: { value: "New principal reason" } });
    await act(async () => finishWrite(status === 200 ? json({ ...record, stage: "READY" })
      : json({ detail: "Old principal refusal" }, 503)));
    expect(screen.getByTestId("intake-decide-reason")).toHaveValue("New principal reason");
    expect(screen.getByTestId("intake-decide-risk-ack")).not.toBeChecked();
    expect(screen.queryByTestId("intake-decide-error")).not.toBeInTheDocument();
    expect(new URLSearchParams(nav.state.search).get("dialog")).toBe("decide");
  });
});

const nativeId = (n: number) => `00000000-0000-0000-0000-${String(n).padStart(12, "0")}`;
const nativeJson = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
function nativeTransition(sequence: number, marker: string): CanonicalIntakeTransition {
  return { transition_id: nativeId(100 + sequence), sequence_no: sequence,
    from_state: sequence === 1 ? null : "SUBMITTED", to_state: sequence === 1 ? "SUBMITTED" : "CHECKING_IDENTITY",
    actor_subject_id: sequence === 1 ? nativeId(11) : null, service_principal: sequence === 1 ? null : marker,
    permission: marker, reason_code: null, expected_version: sequence === 1 ? null : sequence - 1,
    resulting_version: sequence, job_id: null, source_policy_version: null, parser_release_id: null,
    source_snapshot_id: null, match_case_id: null, correlation_id: nativeId(12), causation_id: null,
    occurred_at: "2026-10-15T08:00:00Z" };
}
function nativeDetail(n = 1, marker = "synthetic-first-page"): CanonicalIntakeDetail {
  return { intake_id: nativeId(n), tenant_id: nativeId(10), submitter_subject_id: nativeId(11), correlation_id: nativeId(12),
    intake_method: "URL", processing_state: "NEEDS_REVIEW", version: 3, submitted_at: "2026-10-15T08:00:00Z",
    scope: { brand_id: null, region_id: null, assigned_area_id: null, heat_zone_id: null },
    source_info: { source_id: null, recorded_policy_state: null, last_transition_at: "2026-10-15T08:00:00Z", completed_at: null,
      url_fields: ["originalUrl", "canonicalUrl"].map((field_path) => ({ field_path, classification: "CONFIDENTIAL",
        effective: null, masked: true, mask_reason_code: "FIELD_MASKED" })) },
    processing_history: { intake_id: nativeId(n), intake_version: 3, through_sequence: 2,
      items: [nativeTransition(1, marker)], previous_cursor: null, next_cursor: "next-page" },
    processing_evidence: { intake_id: nativeId(n), intake_version: 3, through_at: "2026-10-15T08:00:00Z", observed_at: "2026-10-15T08:00:00Z", items: [], next_cursor: null, previous_cursor: null } };
}
function nativeNextPage(parent: CanonicalIntakeDetail, marker = "synthetic-next-page"): CanonicalIntakeHistoryPage {
  return { intake_id: parent.intake_id, intake_version: parent.version, through_sequence: 2,
    items: [nativeTransition(2, marker)], previous_cursor: "earlier-page", next_cursor: null };
}
function nativeContext(fetchImpl = vi.fn<typeof fetch>()): CanonicalIntakeReadContext {
  return { fetchImpl, contextKey: "synthetic-native-A", headers: { "X-Operator-Role": "expansion-manager" } };
}

function unassignedNative(): CanonicalIntakeDetail {
  return { ...nativeDetail(), workflow: { assignment_id: nativeId(61), assignment_version: 7, assignment_status: "UNASSIGNED",
    owner_subject_id: null, owner_role: null, queue_key: "existing-queue", sla_instance_id: nativeId(62), sla_version: 3,
    sla_state: "ON_TRACK", policy_version: "existing-policy", calendar_version: "existing-calendar",
    started_at: "2026-10-15T08:00:00Z", due_soon_at: "2026-10-15T09:00:00Z",
    due_at: "2026-10-15T10:00:00Z", breach_at: "2026-10-15T11:00:00Z" } };
}
const initialNativeTargets = () => ({ intake_id: nativeId(1), intake_version: 3, assignment_id: nativeId(61), assignment_version: 7,
  due_at: "2026-10-15T10:00:00Z", items: ["expansion-staff", "staff-secondary"].map((owner_role) => ({
    subject_id: nativeId(13), display_name: "Explicit observed recipient", owner_role })) });
const initialNativeReceipt = () => ({ assignment_id: nativeId(61), version: 8, status: "ASSIGNED", owner_subject_id: nativeId(13),
  due_at: "2026-10-15T10:00:00Z", audit_event_id: nativeId(70) });
function nativeAssignmentView(parent: CanonicalIntakeDetail, context: CanonicalIntakeReadContext) {
  return <CanonicalIntakeCommandProvider context={context}>
    <CanonicalIntakeCommandStatus />
    <IntakeProcessingDetail canonical={parent} readContext={context} matchCase={null} intakeId={parent.intake_id}
      detailHref={`/intake/${parent.intake_id}`} onClose={vi.fn()} onRefresh={vi.fn()}><p>Original case owner</p></IntakeProcessingDetail>
  </CanonicalIntakeCommandProvider>;
}
async function chooseInitialRecipient() {
  fireEvent.click(screen.getByTestId("asg-btn-assign"));
  await screen.findByTestId("native-assign-target");
  fireEvent.change(screen.getByTestId("native-assign-target"), { target: { value: JSON.stringify([nativeId(13), "staff-secondary"]) } });
  fireEvent.change(screen.getByTestId("native-assign-reason"), { target: { value: "Human entered routing reason" } });
}

// The buttons of a pending command are on screen, disabled, until its request has settled; a click before that is lost.
async function clickOnceEnabled(name: string) {
  await waitFor(() => expect(screen.getByRole("button", { name })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name }));
}

describe("native inline initial assignment in the original Detail and command owner", () => {
  beforeEach(() => window.sessionStorage.clear());
  it("uses the finalized directory, explicit role pair/reason and recorded schedule without a dialog", async () => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValueOnce(nativeJson(initialNativeTargets())).mockResolvedValueOnce(nativeJson(initialNativeReceipt()));
    render(nativeAssignmentView(unassignedNative(), nativeContext(fetchImpl)));
    expect(screen.queryByTestId("asg-btn-claim")).toBeNull();
    fireEvent.click(screen.getByTestId("asg-btn-assign"));
    const form = screen.getByRole("form", { name: "首次指派" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByTestId("native-assign-submit")).toBeDisabled();
    await screen.findByTestId("native-assign-target");
    expect(within(form).getAllByRole("option")).toHaveLength(3);
    expect(screen.getByTestId("native-assign-schedule")).toHaveTextContent("2026-10-15T10:00:00Z");
    fireEvent.change(screen.getByTestId("native-assign-reason"), { target: { value: "Human entered routing reason" } });
    expect(screen.getByTestId("native-assign-submit")).toBeDisabled();
    fireEvent.change(screen.getByTestId("native-assign-target"), { target: { value: JSON.stringify([nativeId(13), "staff-secondary"]) } });
    fireEvent.click(screen.getByTestId("native-assign-submit"));
    expect(await screen.findByTestId("native-workflow-receipt")).toHaveTextContent("版本 8");
    const [path, init] = fetchImpl.mock.calls[1]!;
    expect(path).toBe(`/api/v1/intakes/${nativeId(1)}/assignment`); expect(init?.method).toBe("PUT");
    expect(new Headers(init?.headers).get("If-Match")).toBe('W/"3"');
    expect(JSON.parse(String(init?.body))).toEqual({ owner_subject_id: nativeId(13), owner_role: "staff-secondary",
      due_at: initialNativeTargets().due_at, reason: "Human entered routing reason" });
  });

  it("keeps a policy-bound long owner_role alias selectable and sends it unchanged in the original PUT", async () => {
    const alias = "staff-secondary-" + "a".repeat(496);
    const page = { ...initialNativeTargets(), items: [initialNativeTargets().items[0]!, { ...initialNativeTargets().items[0]!, owner_role: alias }] };
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValueOnce(nativeJson(page)).mockResolvedValueOnce(nativeJson(initialNativeReceipt()));
    render(nativeAssignmentView(unassignedNative(), nativeContext(fetchImpl)));
    fireEvent.click(screen.getByTestId("asg-btn-assign"));
    await screen.findByTestId("native-assign-target");
    expect(within(screen.getByRole("form", { name: "首次指派" })).getAllByRole("option")).toHaveLength(3);
    fireEvent.change(screen.getByTestId("native-assign-target"), { target: { value: JSON.stringify([nativeId(13), alias]) } });
    fireEvent.change(screen.getByTestId("native-assign-reason"), { target: { value: "Human entered routing reason" } });
    fireEvent.click(screen.getByTestId("native-assign-submit"));
    expect(await screen.findByTestId("native-workflow-receipt")).toHaveTextContent("版本 8");
    expect(alias).toHaveLength(512);
    expect(JSON.parse(String(fetchImpl.mock.calls[1]![1]?.body))).toEqual({ owner_subject_id: nativeId(13), owner_role: alias,
      due_at: initialNativeTargets().due_at, reason: "Human entered routing reason" });
  });

  it("retains only one closed reference after lost PUT, GET absence/denial cannot replace it, and retry reuses the packet", async () => {
    let losePut!: () => void;
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValueOnce(nativeJson(initialNativeTargets()))
      .mockImplementationOnce(() => new Promise((_, reject) => { losePut = () => reject(new TypeError("lost PUT response")); }))
      .mockResolvedValueOnce(nativeJson({ observation: "NOT_OBSERVED", observed_at: "2026-10-15T10:00:00Z" }))
      .mockResolvedValueOnce(nativeJson({ detail: "revoked" }, 403))
      .mockResolvedValueOnce(nativeJson(initialNativeReceipt()));
    const context = { ...nativeContext(fetchImpl), receiptOwner: { subject: nativeId(14), tenantId: nativeId(10), roleId: "expansion-manager" } };
    render(nativeAssignmentView(unassignedNative(), context));
    await chooseInitialRecipient(); fireEvent.click(screen.getByTestId("native-assign-submit"));
    expect(await screen.findByRole("button", { name: "重試原操作" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "查詢原操作回執" })).toBeDisabled();
    await waitFor(() => expect(losePut).toBeDefined());
    losePut();
    const saved = window.sessionStorage.getItem(window.sessionStorage.key(0)!)!;
    expect(JSON.parse(saved)).toMatchObject({ kind: "workflow", action: "assign", resourceId: nativeId(1), expectedVersion: 3,
      assignmentId: nativeId(61), assignmentVersion: 7 });
    expect(saved).not.toContain("Human entered"); expect(saved).not.toContain("staff-secondary"); expect(saved).not.toContain(nativeId(13));
    await clickOnceEnabled("查詢原操作回執");
    await screen.findByText(/這次查詢尚未觀察到原回執/);
    await clickOnceEnabled("查詢原操作回執");
    await screen.findByText(/上次嘗試未取得可驗證回執/);
    expect(window.sessionStorage.getItem(window.sessionStorage.key(0)!)).toBe(saved);
    expect(screen.getByTestId("native-assign-submit")).toBeDisabled();
    await clickOnceEnabled("重試原操作");
    await screen.findByTestId("native-workflow-receipt");
    const writes = fetchImpl.mock.calls.filter(([, init]) => init?.method === "PUT");
    expect(writes).toHaveLength(2); expect(writes[0]![1]?.body).toBe(writes[1]![1]?.body);
    expect(new Headers(writes[0]![1]?.headers).get("Idempotency-Key")).toBe(new Headers(writes[1]![1]?.headers).get("Idempotency-Key"));
    for (const [, init] of fetchImpl.mock.calls.slice(2, 4)) {
      expect(init?.method).toBeUndefined(); expect(init?.body).toBeUndefined(); expect(new Headers(init?.headers).has("If-Match")).toBe(false);
    }
  });

  it("a fresh Provider restores only original receipt GET and has no PUT sender", async () => {
    const firstFetch = vi.fn<typeof fetch>().mockResolvedValueOnce(nativeJson(initialNativeTargets())).mockRejectedValueOnce(new TypeError("lost"));
    const receiptOwner = { subject: nativeId(14), tenantId: nativeId(10), roleId: "expansion-manager" };
    const first = render(nativeAssignmentView(unassignedNative(), { ...nativeContext(firstFetch), receiptOwner }));
    await chooseInitialRecipient(); fireEvent.click(screen.getByTestId("native-assign-submit"));
    await screen.findByRole("button", { name: "重試原操作" }); first.unmount();
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(nativeJson({ observation: "RECEIPT_COMMITTED",
      observed_at: "2026-10-15T10:00:00Z", original_http_status: 200, receipt: initialNativeReceipt() }));
    render(nativeAssignmentView(unassignedNative(), { ...nativeContext(fetchImpl), receiptOwner }));
    await screen.findByText(/指派 .*版本 8.*ASSIGNED/);
    expect(screen.queryByRole("button", { name: "重試原操作" })).toBeNull();
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(fetchImpl.mock.calls[0]![0]).toBe(`/api/v1/intakes/${nativeId(1)}/assignment/receipt`);
    expect(fetchImpl.mock.calls[0]![1]?.body).toBeUndefined();
  });

  it.each(["account", "role"] as const)("refuses foreign references and stale form ownership after %s replacement", async (kind) => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValueOnce(nativeJson(initialNativeTargets())).mockRejectedValueOnce(new TypeError("lost"));
    const receiptOwner = { subject: nativeId(14), tenantId: nativeId(10), roleId: "expansion-manager" };
    const context = { ...nativeContext(fetchImpl), receiptOwner }, parent = unassignedNative();
    const view = render(nativeAssignmentView(parent, context));
    await chooseInitialRecipient(); fireEvent.click(screen.getByTestId("native-assign-submit"));
    await screen.findByRole("button", { name: "重試原操作" });
    const savedKey = window.sessionStorage.key(0)!, saved = window.sessionStorage.getItem(savedKey);
    const replacementFetch = vi.fn<typeof fetch>();
    const replacement = { ...nativeContext(replacementFetch), contextKey: "different-verified-binding", receiptOwner: {
      ...receiptOwner, ...(kind === "account" ? { subject: nativeId(15) } : { roleId: "data-steward" }) } };
    view.rerender(nativeAssignmentView(parent, replacement));
    expect(screen.queryByRole("button", { name: "重試原操作" })).toBeNull();
    expect(screen.queryByTestId("native-assign-reason")).toBeNull(); expect(replacementFetch).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(savedKey)).toBe(saved);
    view.rerender(nativeAssignmentView(parent, context));
    await screen.findByText(/登入範圍已變更/);
    expect(fetchImpl).toHaveBeenCalledTimes(2); expect(screen.getByTestId("asg-btn-assign")).toBeDisabled();
    expect(window.sessionStorage.getItem(savedKey)).toBe(saved);
  });

  it.each(["context", "resource", "form"] as const)("cancels pending target reads on %s replacement and ignores their late bodies", async (kind) => {
    let resolve!: (value: Response) => void;
    const fetchImpl = vi.fn<typeof fetch>(() => new Promise((done) => { resolve = done; }));
    const context = nativeContext(fetchImpl), parent = unassignedNative();
    const view = render(nativeAssignmentView(parent, context));
    fireEvent.click(screen.getByTestId("asg-btn-assign"));
    await waitFor(() => expect(resolve).toBeDefined());
    const signal = fetchImpl.mock.calls[0]![1]?.signal;
    if (kind === "form") fireEvent.click(within(screen.getByRole("form", { name: "首次指派" })).getByRole("button", { name: "取消" }));
    else view.rerender(nativeAssignmentView(kind === "resource" ? { ...parent, version: 4 } : parent,
      kind === "context" ? { ...nativeContext(), contextKey: "new-actor" } : context));
    expect(signal?.aborted).toBe(true);
    await act(async () => resolve(nativeJson(initialNativeTargets())));
    expect(screen.queryByTestId("native-assign-target")).toBeNull(); expect(screen.queryByDisplayValue("Human entered routing reason")).toBeNull();
  });
  it.each([403, 409, 503])("never enables initial submit when the real directory refuses HTTP %s", async (status) => {
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(nativeJson({ detail: "directory refused" }, status));
    render(nativeAssignmentView(unassignedNative(), nativeContext(fetchImpl)));
    fireEvent.click(screen.getByTestId("asg-btn-assign")); await screen.findByRole("alert");
    expect(screen.getByTestId("native-assign-submit")).toBeDisabled(); expect(fetchImpl).toHaveBeenCalledTimes(1);
  });
});

describe("native recorded history in the original continuous detail", () => {
  it("keeps the specified submission, Assignment/SLA, processing and source order without duplicate sections or inferred progress", () => {
    const canonical = nativeDetail();
    canonical.workflow = { assignment_id: nativeId(61), assignment_version: 2, assignment_status: "UNASSIGNED",
      owner_subject_id: null, owner_role: null, queue_key: "synthetic-original-queue", sla_instance_id: nativeId(62), sla_version: 3,
      sla_state: "ON_TRACK", policy_version: "synthetic-policy-v1", calendar_version: "synthetic-calendar-v1",
      started_at: "2026-10-15T08:00:00Z", due_soon_at: "2026-10-15T09:00:00Z", due_at: "2026-10-15T10:00:00Z", breach_at: "2026-10-15T11:00:00Z" };
    const context = nativeContext();
    // Production always renders native detail under the account-bound owner.
    render(<CanonicalIntakeCommandProvider context={context}>
      <IntakeProcessingDetail canonical={canonical} readContext={context} matchCase={null} intakeId={canonical.intake_id}
        detailHref={`/intake/${canonical.intake_id}`} onClose={vi.fn()} onRefresh={vi.fn()}><p>Original identity owner</p></IntakeProcessingDetail>
    </CanonicalIntakeCommandProvider>);
    const root = screen.getByTestId("intake-detail-dialog");
    const ids = ["intake-submission-summary", "assignment-sla-summary", "intake-processing-stages", "intake-source-policy-evidence"];
    const positions = ids.map((id) => Array.from(root.querySelectorAll("[data-testid]")).indexOf(screen.getByTestId(id)));
    expect(positions.every((position, i) => position >= 0 && (i === 0 || position > positions[i - 1]!))).toBe(true);
    ids.forEach((id) => expect(screen.getAllByTestId(id)).toHaveLength(1));
    expect(screen.getByTestId("native-intake-stage-timeline")).toHaveTextContent("synthetic-first-page");
    expect(screen.queryByTestId("timeline-stepper")).toBeNull();
    expect(screen.queryByText("100%")).toBeNull();
    expect(context.fetchImpl).not.toHaveBeenCalled();
  });

  it("wires native shared summary actions to the original V1 routes with captured version and one key", async () => {
    const canonical = nativeDetail();
    canonical.workflow = { assignment_id: nativeId(61), assignment_version: 2, assignment_status: "ASSIGNED",
      owner_subject_id: nativeId(13), owner_role: "expansion_user", queue_key: "synthetic-original-queue",
      sla_instance_id: nativeId(62), sla_version: 3, sla_state: "ON_TRACK", policy_version: "synthetic-policy-v1",
      calendar_version: "synthetic-calendar-v1", started_at: "2026-10-15T08:00:00Z", due_soon_at: "2026-10-15T09:00:00Z",
      due_at: "2026-10-15T10:00:00Z", breach_at: "2026-10-15T11:00:00Z" };
    const sent: { path: string; init: RequestInit }[] = [];
    const fetchImpl = vi.fn<typeof fetch>(async (input, init) => {
      sent.push({ path: String(input), init: init ?? {} });
      if (sent.length === 1) throw new TypeError("isolated uncertain claim reply");
      return nativeJson({ assignment_id: nativeId(61), status: "CLAIMED", owner_subject_id: nativeId(13),
        due_at: "2026-10-15T10:00:00Z", version: 3, audit_event_id: nativeId(70) });
    });
    const context = nativeContext(fetchImpl);
    const refresh = vi.fn();
    render(<CanonicalIntakeCommandProvider context={context}>
      <IntakeProcessingDetail canonical={canonical} readContext={context} matchCase={null} intakeId={canonical.intake_id}
        detailHref={`/intake/${canonical.intake_id}`} onClose={vi.fn()} onRefresh={refresh}><p>Original identity owner</p></IntakeProcessingDetail>
    </CanonicalIntakeCommandProvider>);
    const summary = screen.getByTestId("assignment-sla-summary");
    expect(within(summary).queryByTestId("asg-btn-complete")).toBeNull();
    expect(within(summary).queryByTestId("asg-btn-resume")).toBeNull();
    fireEvent.click(within(summary).getByTestId("asg-btn-claim"));
    expect(await screen.findByText(/結果尚未確認/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重試同一指派／SLA 操作" }));
    expect(await screen.findByTestId("native-workflow-receipt")).toHaveTextContent("CLAIMED");
    expect(sent).toHaveLength(2);
    for (const { path, init } of sent) {
      expect(path).toBe(`/api/v1/assignments/${nativeId(61)}/actions/claim`);
      expect(init.method).toBe("POST");
      expect(new Headers(init.headers).get("If-Match")).toBe('W/"2"');
    }
    const keys = sent.map(({ init }) => new Headers(init.headers).get("Idempotency-Key"));
    expect(keys[0]).toMatch(/^canonical-workflow:/);
    expect(keys[1]).toBe(keys[0]);
    expect(sent[1]!.init.body).toBe(sent[0]!.init.body);
    fireEvent.click(screen.getByRole("button", { name: "重新讀取指派與 SLA" }));
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("pauses the native SLA only with an explicit reason and expected resume, against the SLA version", async () => {
    const canonical = nativeDetail();
    canonical.workflow = { assignment_id: nativeId(61), assignment_version: 2, assignment_status: "UNASSIGNED",
      owner_subject_id: null, owner_role: null, queue_key: "synthetic-original-queue",
      sla_instance_id: nativeId(62), sla_version: 3, sla_state: "ON_TRACK", policy_version: "synthetic-policy-v1",
      calendar_version: "synthetic-calendar-v1", started_at: "2026-10-15T08:00:00Z", due_soon_at: "2026-10-15T09:00:00Z",
      due_at: "2026-10-15T10:00:00Z", breach_at: "2026-10-15T11:00:00Z" };
    const fetchImpl = vi.fn<typeof fetch>(async () => nativeJson({ sla_instance_id: nativeId(62), state: "PAUSED",
      due_at: "2026-10-15T10:00:00Z", paused_duration_seconds: 0, version: 4, audit_event_id: nativeId(71),
      correlation_id: nativeId(72), due_soon_at: "2026-10-15T09:00:00Z", active_pause_interval_id: nativeId(73) }));
    const context = nativeContext(fetchImpl);
    render(<CanonicalIntakeCommandProvider context={context}>
      <IntakeProcessingDetail canonical={canonical} readContext={context} matchCase={null} intakeId={canonical.intake_id}
        detailHref={`/intake/${canonical.intake_id}`} onClose={vi.fn()} onRefresh={vi.fn()}><p>Original identity owner</p></IntakeProcessingDetail>
    </CanonicalIntakeCommandProvider>);
    const summary = screen.getByTestId("assignment-sla-summary");
    expect(within(summary).queryByTestId("asg-btn-claim")).toBeNull();
    fireEvent.click(within(summary).getByTestId("asg-btn-pause"));
    expect(screen.getByTestId("native-pause-submit")).toBeDisabled();
    fireEvent.change(screen.getByTestId("native-pause-reason"), { target: { value: "Synthetic approved hold" } });
    fireEvent.change(screen.getByTestId("native-pause-resume-at"), { target: { value: "2026-10-15T12:30" } });
    fireEvent.click(screen.getByTestId("native-pause-submit"));
    expect(await screen.findByTestId("native-workflow-receipt")).toHaveTextContent("PAUSED");
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const [path, init] = fetchImpl.mock.calls[0]!;
    expect(String(path)).toBe(`/api/v1/sla-instances/${nativeId(62)}/actions/pause`);
    expect(new Headers(init?.headers).get("If-Match")).toBe('W/"3"');
    const body = JSON.parse(String(init?.body));
    expect(body.reason).toBe("Synthetic approved hold");
    expect(Date.parse(body.expected_resume_at)).toBe(new Date("2026-10-15T12:30").getTime());
  });

  it("reads only actual later/earlier pages through the existing injected GET transport", async () => {
    const canonical = nativeDetail(); const fetchImpl = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(nativeJson(nativeNextPage(canonical)))
      .mockResolvedValueOnce(nativeJson(canonical.processing_history));
    const context = nativeContext(fetchImpl);
    render(<IntakeStageTimeline canonical={canonical} context={context} />);
    expect(fetchImpl).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "較後的階段歷程" }));
    expect(await screen.findByText("synthetic-next-page")).toBeInTheDocument();
    expect(screen.queryByText("synthetic-first-page")).toBeNull();
    expect(screen.getByRole("button", { name: "較後的階段歷程" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "較早的階段歷程" }));
    expect(await screen.findByText("synthetic-first-page")).toBeInTheDocument();
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(fetchImpl.mock.calls.every(([, init]) => init?.method === undefined && init?.body === undefined)).toBe(true);
  });

  it.each(["HTTP", "JSON"])("does not adopt a late %s page after its parent and actor binding change", async (phase) => {
    const old = nativeDetail(); let resolveHttp!: (value: Response) => void; let resolveBody!: (value: unknown) => void;
    const delayedResponse = nativeJson({}); delayedResponse.json = () => new Promise((resolve) => { resolveBody = resolve; });
    const fetchImpl = vi.fn<typeof fetch>().mockImplementation(() => phase === "HTTP"
      ? new Promise<Response>((resolve) => { resolveHttp = resolve; }) : Promise.resolve(delayedResponse));
    const firstContext = nativeContext(fetchImpl);
    const { rerender } = render(<IntakeStageTimeline canonical={old} context={firstContext} />);
    fireEvent.click(screen.getByRole("button", { name: "較後的階段歷程" }));
    await waitFor(() => expect(phase === "HTTP" ? resolveHttp : resolveBody).toBeDefined());
    const current = nativeDetail(2, "current-parent-first-page");
    const currentFetch = vi.fn<typeof fetch>(); const currentContext = { ...nativeContext(currentFetch), contextKey: "synthetic-native-B" };
    rerender(<IntakeStageTimeline canonical={current} context={currentContext} />);
    expect(screen.getByText("current-parent-first-page")).toBeInTheDocument();
    expect(currentFetch).not.toHaveBeenCalled();
    expect((fetchImpl.mock.calls[0]![1]!.signal as AbortSignal).aborted).toBe(true);
    await act(async () => { if (phase === "HTTP") resolveHttp(nativeJson(nativeNextPage(old, "PRIVATE_OLD_HISTORY")));
      else resolveBody(nativeNextPage(old, "PRIVATE_OLD_HISTORY")); });
    expect(screen.queryByText("PRIVATE_OLD_HISTORY")).toBeNull();
    expect(screen.getByText("current-parent-first-page")).toBeInTheDocument();
    expect(currentFetch).not.toHaveBeenCalled();
  });

  it("removes an already displayed page synchronously when the parent changes", async () => {
    const old = nativeDetail(); const context = nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson(nativeNextPage(old, "PRIVATE_OLD_PAGE"))));
    const { rerender } = render(<IntakeStageTimeline canonical={old} context={context} />);
    fireEvent.click(screen.getByRole("button", { name: "較後的階段歷程" }));
    expect(await screen.findByText("PRIVATE_OLD_PAGE")).toBeInTheDocument();
    rerender(<IntakeStageTimeline canonical={nativeDetail(2, "new-initial-page")} context={context} />);
    expect(screen.queryByText("PRIVATE_OLD_PAGE")).toBeNull();
    expect(screen.getByText("new-initial-page")).toBeInTheDocument();
    expect(context.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it.each([403, 409, 503])("shows a current page failure %s without restoring old rows or inventing completion", async (status) => {
    const canonical = nativeDetail(); const context = nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson({ detail: "unavailable" }, status)));
    render(<IntakeStageTimeline canonical={canonical} context={context} />);
    fireEvent.click(screen.getByRole("button", { name: "較後的階段歷程" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText("synthetic-first-page")).toBeNull();
    expect(screen.queryByRole("table")).toBeNull();
  });
});

function nativeEvidence(n = 1, marker = "application/x-synthetic-first"): CanonicalIntakeDetail {
  const parent = nativeDetail(n);
  parent.source_info = { ...parent.source_info!, source_id: "synthetic-source" };
  parent.processing_evidence = { intake_id: parent.intake_id, intake_version: parent.version,
    through_at: "2026-10-15T08:00:00Z", observed_at: "2026-10-15T08:00:00Z", previous_cursor: null, next_cursor: "next-evidence",
    items: [{ kind: "SNAPSHOT", recorded_at: "2026-10-15T08:00:00Z", metadata: {
      source_snapshot_id: nativeId(700 + n), intake_id: parent.intake_id, source_id: "synthetic-source", content_sha256: "a".repeat(64),
      media_type: marker, byte_length: 4, captured_at: "2026-10-15T08:00:00Z", observed_at: "2026-10-15T08:00:00Z",
      stored_at: "2026-10-15T08:00:00Z", capture_method: "MANUAL_ENTRY", version: 1, retention_class: "STANDARD", purge_after: null,
      legal_hold: false, object_generation: null, residency_mode: "TW_ONLY" }, freshness: { verdict: "UNKNOWN", reason_code: "SOURCE_FRESHNESS_POLICY_UNDEFINED",
      rule_version: "native-source-freshness-v1", basis: "observed_at", basis_at: "2026-10-15T08:00:00Z", stale_after: null,
      policy_version: null, max_age_seconds: null, source_policy_version: 1 } }] };
  return parent;
}
function nativeParserEvidencePage(parent: CanonicalIntakeDetail, marker = "synthetic-next-parser"): CanonicalIntakeEvidencePage {
  return { intake_id: parent.intake_id, intake_version: parent.version, through_at: "2026-10-15T08:00:00Z",
    observed_at: "2026-10-15T08:00:01Z", previous_cursor: "earlier-evidence", next_cursor: null,
    items: [{ kind: "PARSER_RUN", recorded_at: "2026-10-15T08:00:00Z", metadata: {
      parser_run_id: nativeId(800), intake_id: parent.intake_id, source_snapshot_id: nativeId(701), parser_release_id: nativeId(801),
      source_id: "synthetic-source", status: "PARTIAL", version: 3, created_at: "2026-10-15T08:00:00Z", started_at: null,
      completed_at: null, correlation_id: nativeId(12), semantic_version: "1.0.0", package_name: marker, output_schema_version: "synthetic-output/1" } }] };
}

describe("native saved evidence inside the original source section", () => {
  it("shows the exact saved source/snapshot facts and unknown generation without claiming verification or enabling actions", () => {
    const parent = nativeEvidence(), context = nativeContext();
    render(<EvidencePanel canonical={parent} context={context} />);
    expect(screen.getByText("application/x-synthetic-first")).toBeInTheDocument();
    expect(screen.getByText("a".repeat(64))).toBeInTheDocument();
    expect(screen.getByText("已記錄物件版本").parentElement).toHaveTextContent("UNAVAILABLE");
    expect(screen.getAllByText("無法檢視")).toHaveLength(2);
    expect(screen.queryByText("VERIFIED")).toBeNull();
    expect(screen.queryByRole("button", { name: /重跑|下載|清除|核准/ })).toBeNull();
    expect(context.fetchImpl).not.toHaveBeenCalled();
  });

  it("keeps saved generation references exact beyond JavaScript's safe integer range", () => {
    const parent = nativeEvidence();
    if (parent.processing_evidence?.items[0]?.kind === "SNAPSHOT")
      parent.processing_evidence.items[0].metadata.object_generation = "9223372036854775798";
    render(<EvidencePanel canonical={parent} context={nativeContext()} />);
    expect(screen.getByText("已記錄物件版本").parentElement).toHaveTextContent("9223372036854775798");
  });

  it("uses the same scoped GET lifetime to page recorded metadata forward and back", async () => {
    const parent = nativeEvidence(), fetchImpl = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(nativeJson(nativeParserEvidencePage(parent)))
      .mockResolvedValueOnce(nativeJson(parent.processing_evidence));
    render(<EvidencePanel canonical={parent} context={nativeContext(fetchImpl)} />);
    fireEvent.click(screen.getByRole("button", { name: "較後的快照與解析紀錄" }));
    expect(await screen.findByText("synthetic-next-parser")).toBeInTheDocument();
    expect(screen.getByText("開始時間").parentElement).toHaveTextContent("UNAVAILABLE");
    expect(screen.queryByText("application/x-synthetic-first")).toBeNull();
    expect(screen.getByRole("button", { name: "較後的快照與解析紀錄" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "較早的快照與解析紀錄" }));
    expect(await screen.findByText("application/x-synthetic-first")).toBeInTheDocument();
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(fetchImpl.mock.calls.every(([, init]) => init?.method === undefined && init?.body === undefined)).toBe(true);
  });

  it.each(["HTTP", "JSON"])("ignores a previous actor's late %s metadata page", async (phase) => {
    const old = nativeEvidence(); let resolveHttp!: (value: Response) => void; let resolveBody!: (value: unknown) => void;
    const delayed = nativeJson({}); delayed.json = () => new Promise((resolve) => { resolveBody = resolve; });
    const fetchImpl = vi.fn<typeof fetch>().mockImplementation(() => phase === "HTTP"
      ? new Promise<Response>((resolve) => { resolveHttp = resolve; }) : Promise.resolve(delayed));
    const context = nativeContext(fetchImpl);
    const { rerender } = render(<EvidencePanel canonical={old} context={context} />);
    fireEvent.click(screen.getByRole("button", { name: "較後的快照與解析紀錄" }));
    await waitFor(() => expect(phase === "HTTP" ? resolveHttp : resolveBody).toBeDefined());
    const current = nativeEvidence(2, "application/x-current-parent"), currentFetch = vi.fn<typeof fetch>();
    rerender(<EvidencePanel canonical={current} context={{ ...nativeContext(currentFetch), contextKey: "current-actor-B" }} />);
    expect(screen.getByText("application/x-current-parent")).toBeInTheDocument();
    expect((fetchImpl.mock.calls[0]![1]!.signal as AbortSignal).aborted).toBe(true);
    await act(async () => { if (phase === "HTTP") resolveHttp(nativeJson(nativeParserEvidencePage(old, "PRIVATE_OLD_EVIDENCE")));
      else resolveBody(nativeParserEvidencePage(old, "PRIVATE_OLD_EVIDENCE")); });
    expect(screen.queryByText("PRIVATE_OLD_EVIDENCE")).toBeNull();
    expect(currentFetch).not.toHaveBeenCalled();
  });

  it("does not restore an abandoned cursor or page after A-B-A bindings return", async () => {
    const old = nativeEvidence(), context = nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson(nativeParserEvidencePage(old, "ABANDONED_PAGE"))));
    const { rerender } = render(<EvidencePanel canonical={old} context={context} />);
    fireEvent.click(screen.getByRole("button", { name: "較後的快照與解析紀錄" }));
    expect(await screen.findByText("ABANDONED_PAGE")).toBeInTheDocument();
    rerender(<EvidencePanel canonical={nativeEvidence(2, "application/x-B")} context={{ ...nativeContext(), contextKey: "B" }} />);
    rerender(<EvidencePanel canonical={old} context={context} />);
    expect(screen.queryByText("ABANDONED_PAGE")).toBeNull();
    expect(screen.getByText("application/x-synthetic-first")).toBeInTheDocument();
    expect(context.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it.each([403, 409, 503])("keeps a current metadata failure %s distinct from empty or verified evidence", async (status) => {
    const parent = nativeEvidence(), context = nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson({ detail: "unavailable" }, status)));
    render(<EvidencePanel canonical={parent} context={context} />);
    fireEvent.click(screen.getByRole("button", { name: "較後的快照與解析紀錄" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText("application/x-synthetic-first")).toBeNull();
    expect(screen.queryByText("目前沒有已保存的快照或解析紀錄。")).toBeNull();
  });
});

describe("snapshot freshness shows the API verdict and nothing else", () => {
  type Freshness = Extract<CanonicalIntakeEvidencePage["items"][number], { kind: "SNAPSHOT" }>["freshness"];
  const observed = "2026-10-15T08:00:00Z";
  const decided = (verdict: "FRESH" | "STALE", policy_version: string, max_age_seconds: number, stale_after: string): Freshness => ({
    verdict, reason_code: verdict === "FRESH" ? "WITHIN_MAX_AGE" : "MAX_AGE_EXCEEDED", rule_version: "native-source-freshness-v1",
    basis: "observed_at", basis_at: observed, stale_after, policy_version, max_age_seconds, source_policy_version: 4 });
  const unknown = (reason_code: Freshness["reason_code"], change: Partial<Freshness> = {}): Freshness => ({ verdict: "UNKNOWN",
    reason_code, rule_version: "native-source-freshness-v1", basis: "observed_at", basis_at: observed, stale_after: null,
    policy_version: null, max_age_seconds: null, source_policy_version: 4, ...change });
  const judged = (freshness: Freshness, n = 1, readAt = "2026-10-15T10:00:00Z") => {
    const parent = nativeEvidence(n), page = parent.processing_evidence!, item = page.items[0]!;
    if (item.kind !== "SNAPSHOT") throw new Error("Expected snapshot fixture");
    item.freshness = freshness; page.observed_at = readAt;
    return parent;
  };
  const shown = () => screen.getByTestId("snapshot-freshness");
  const detail = (canonical: CanonicalIntakeDetail, readContext: CanonicalIntakeReadContext) => <IntakeProcessingDetail
    canonical={canonical} matchCase={null} intakeId={canonical.intake_id} detailHref={`/intake/${canonical.intake_id}`}
    readContext={readContext} onClose={vi.fn()} onRefresh={vi.fn()}>{null}</IntakeProcessingDetail>;

  // The same observation read two hours later: each source's own cadence decides.
  it.each([
    [decided("STALE", "hourly-v1", 3600, "2026-10-15T09:00:00Z"), "已過期 STALE", "已超過來源政策的有效時間", ["2026-10-15T09:00:00Z", "hourly-v1"]],
    [decided("FRESH", "weekly-v2", 604800, "2026-10-22T08:00:00Z"), "未過期 FRESH", "仍在來源政策的有效時間內", ["2026-10-22T08:00:00Z", "weekly-v2"]],
    [unknown("SOURCE_FRESHNESS_POLICY_UNDEFINED"), "無法判定 UNKNOWN", "來源尚未設定新鮮度政策", []],
    [unknown("SOURCE_FRESHNESS_POLICY_INVALID"), "無法判定 UNKNOWN", "來源的新鮮度政策內容無效", []],
    [unknown("SOURCE_FRESHNESS_POLICY_UNAVAILABLE", { source_policy_version: null }), "無法判定 UNKNOWN", "無法讀取來源的新鮮度政策", []],
    [unknown("SNAPSHOT_OBSERVATION_TIME_INVALID", { basis_at: null, source_policy_version: null }), "無法判定 UNKNOWN", "快照的觀察時間無效", []],
    [unknown("SNAPSHOT_OBSERVATION_TIME_IN_FUTURE", { source_policy_version: null }), "無法判定 UNKNOWN", "快照的觀察時間晚於讀取時間", []],
  ] as const)("shows verdict, basis and policy version in the processing detail: %j", (freshness, label, reason, facts) => {
    render(detail(judged(freshness), nativeContext()));
    expect(shown()).toHaveTextContent(label);
    expect(shown()).toHaveTextContent(reason);
    for (const fact of ["2026-10-15T10:00:00Z", "native-source-freshness-v1", ...facts]) expect(shown()).toHaveTextContent(fact);
    expect(within(shown()).getByText("時間依據（觀察時間）").parentElement).toHaveTextContent(freshness.basis_at ?? "UNAVAILABLE");
    expect(within(shown()).getByText("新鮮度政策版本").parentElement).toHaveTextContent(freshness.policy_version ?? "UNAVAILABLE");
    expect(within(shown()).getByText("有效至").parentElement).toHaveTextContent(freshness.stale_after ?? "UNAVAILABLE");
  });

  it("never turns a saved verdict stale from the browser clock", () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2036-01-01T00:00:00Z") });
    try {
      render(<EvidencePanel canonical={judged(decided("FRESH", "hourly-v1", 3600, "2026-10-15T09:00:00Z"), 1, observed)} context={nativeContext()} />);
      expect(shown()).toHaveTextContent("未過期 FRESH");
      expect(within(shown()).getByText("判定時間").parentElement).toHaveTextContent(observed);
    } finally { vi.useRealTimers(); }
  });

  it("replaces the verdict on reload and on an account change without keeping the earlier one", () => {
    const context = nativeContext();
    const { rerender } = render(detail(judged(decided("FRESH", "weekly-v2", 604800, "2026-10-22T08:00:00Z")), context));
    expect(shown()).toHaveTextContent("weekly-v2");
    rerender(detail(judged(decided("STALE", "hourly-v3", 3600, "2026-10-15T09:00:00Z")), context));
    expect(shown()).toHaveTextContent("已過期 STALE");
    expect(shown()).toHaveTextContent("hourly-v3");
    expect(shown()).not.toHaveTextContent(/FRESH|weekly-v2/);
    rerender(detail(judged(unknown("SOURCE_FRESHNESS_POLICY_UNDEFINED"), 2), { ...nativeContext(), contextKey: "current-actor-B" }));
    expect(shown()).toHaveTextContent("無法判定 UNKNOWN");
    expect(shown()).not.toHaveTextContent(/STALE|hourly-v3/);
  });

  it("gives an older and a newer snapshot their own verdict and none to a parser run", async () => {
    const parent = judged(decided("STALE", "hourly-v1", 3600, "2026-10-15T09:00:00Z")), page = parent.processing_evidence!;
    const old = page.items[0]!;
    if (old.kind !== "SNAPSHOT") throw new Error("Expected snapshot fixture");
    page.items.push({ ...old, metadata: { ...old.metadata, source_snapshot_id: nativeId(799), version: 2 },
      freshness: decided("FRESH", "hourly-v1", 3600, "2026-10-15T11:00:00Z") });
    const context = nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson(nativeParserEvidencePage(parent))));
    render(<EvidencePanel canonical={parent} context={context} />);
    const verdict = (id: string) => within(screen.getByText(id).closest("article")!).getByTestId("snapshot-freshness");
    expect(verdict(nativeId(701))).toHaveTextContent("已過期 STALE");
    expect(verdict(nativeId(799))).toHaveTextContent("未過期 FRESH");
    fireEvent.click(screen.getByRole("button", { name: "較後的快照與解析紀錄" }));
    expect(screen.queryByTestId("snapshot-freshness")).toBeNull();
    expect(await screen.findByText("synthetic-next-parser")).toBeInTheDocument();
    expect(screen.queryByTestId("snapshot-freshness")).toBeNull();
  });
});

describe("existing field-lineage correction reasons follow the same visual mask", () => {
  it.each(["legacy", "fields"])("conceals %s reasons for upstream and visual masks", (layout) => {
    const field = { key: "contactPhone", label: "聯絡電話", sourceValue: "PRIVATE_FIELD_VALUE", normalizedValue: "PRIVATE_FIELD_VALUE",
      correctedValue: "PRIVATE_FIELD_VALUE", correctionReason: "PRIVATE_CORRECTION_REASON", masked: true, identity: false, lowConfidence: false };
    const supplied = { field_path: "contactPhone", classification: "RESTRICTED" as const, parsed: "PRIVATE_FIELD_VALUE",
      normalized: "PRIVATE_FIELD_VALUE", corrected: "PRIVATE_FIELD_VALUE", masked: true, correction_reason: "PRIVATE_CORRECTION_REASON" };
    const { rerender } = render(<EvidencePanel record={intake({ parsedFields: { contactPhone: field } })} section="lineage"
      {...(layout === "fields" ? { fields: [supplied] } : {})} />);
    expect(screen.getByTestId("lineage-row-contactPhone")).not.toHaveTextContent("PRIVATE");
    rerender(<EvidencePanel record={intake({ parsedFields: { contactPhone: { ...field, masked: false } } })} section="lineage" maskedView
      {...(layout === "fields" ? { fields: [{ ...supplied, masked: false }] } : {})} />);
    expect(screen.getByTestId("lineage-row-contactPhone")).not.toHaveTextContent("PRIVATE");
  });
});

function nativeFieldParent(twoRuns = false, n = 1): CanonicalIntakeDetail {
  const parent = nativeEvidence(n);
  const page = nativeParserEvidencePage(parent);
  page.previous_cursor = null;
  const selected = page.items[0]!;
  if (selected.kind !== "PARSER_RUN") throw new Error("Expected parser metadata fixture");
  selected.metadata = { ...selected.metadata, parser_run_id: nativeId(800 + n),
    source_snapshot_id: nativeId(700 + n), parser_release_id: nativeId(900 + n) };
  if (twoRuns) {
    const first = page.items[0]!;
    if (first.kind !== "PARSER_RUN") throw new Error("Expected parser metadata fixture");
    page.items.push({ ...first, metadata: { ...first.metadata, parser_run_id: nativeId(850 + n),
      source_snapshot_id: nativeId(750 + n), parser_release_id: nativeId(950 + n) } });
  }
  parent.processing_evidence = page;
  return parent;
}
function selectedNativeRun(parent: CanonicalIntakeDetail, index = 0): CanonicalIntakeParserRunMetadata {
  const item = parent.processing_evidence!.items[index]!;
  if (item.kind !== "PARSER_RUN") throw new Error("Expected selected actual metadata");
  return item.metadata;
}
function nativeFieldBody(parent: CanonicalIntakeDetail, marker: string, index = 0): CanonicalIntakeParserFields {
  const run = selectedNativeRun(parent, index);
  return { intake_id: parent.intake_id, intake_version: parent.version, source_id: run.source_id,
    parser_run_id: run.parser_run_id, parser_run_version: run.version, status: run.status,
    parser_job_id: nativeId(910 + index), parser_job_version: 4, job_status: "SUCCEEDED",
    source_snapshot_id: run.source_snapshot_id, parser_release_id: run.parser_release_id,
    observed_at: "2026-10-15T08:00:02Z", fields: (["address", "rent", "areaPing"] as const).map((field_path, i) => ({
      correction_id: nativeId(1000 + i + index * 10), field_path, classification: "INTERNAL", status: "PROPOSED", version: 2,
      proposed_by: nativeId(11), created_at: "2026-10-15T08:00:00Z", reviewed_by: null, reviewed_at: null,
      identity_affecting: true, parsed: i === 0 ? marker : i === 1 ? 15000 : 20,
      normalized: i === 0 ? null : i === 1 ? 15000 : 20, corrected: i === 0 ? marker : i === 1 ? 15000 : 20,
      confidence: null, correction_reason: "Synthetic recorded proposal reason", masked: false, mask_reason_code: null,
    })) };
}
function nativeFieldView(parent: CanonicalIntakeDetail, context: CanonicalIntakeReadContext, recovery?: React.ReactNode) {
  return <IntakeProcessingDetail canonical={parent} readContext={context} matchCase={null} intakeId={parent.intake_id}
    detailHref={`/intake/${parent.intake_id}`} recovery={recovery} onClose={vi.fn()} onRefresh={vi.fn()}>
    <section data-intake-section="identity">Original identity decisions</section>
  </IntakeProcessingDetail>;
}

describe("selected native parser fields in the original full detail", () => {
  it("refreshes observed correction status without retaining the old private rows while waiting", async () => {
    const parent = nativeFieldParent(), first = nativeFieldBody(parent, "RECORDED_IMMUTABLE_PROPOSAL");
    const second = { ...first, observed_at: "2026-10-15T08:00:03Z", fields: first.fields.map((field) => ({
      ...field, status: "REJECTED" as const, version: 3, reviewed_by: nativeId(13), reviewed_at: "2026-10-15T08:00:02Z",
    })) };
    let complete!: (value: Response) => void;
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValueOnce(nativeJson(first))
      .mockImplementationOnce(() => new Promise((resolve) => { complete = resolve; }));
    render(nativeFieldView(parent, nativeContext(fetchImpl)));
    fireEvent.click(screen.getByRole("button", { name: "檢視此解析紀錄的欄位" }));
    await waitFor(() => expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("RECORDED_IMMUTABLE_PROPOSAL"));
    fireEvent.click(screen.getByRole("button", { name: "重新讀取欄位狀態" }));
    expect(screen.getByTestId("native-parser-fields")).not.toHaveTextContent("RECORDED_IMMUTABLE_PROPOSAL");
    await waitFor(() => expect(complete).toBeTypeOf("function"));
    await act(async () => complete(nativeJson(second)));
    expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("REJECTED");
    expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("RECORDED_IMMUTABLE_PROPOSAL");
    expect(fetchImpl.mock.calls[1]![0]).toBe(fetchImpl.mock.calls[0]![0]);
  });

  it("keeps source/manual/one lineage/identity order and loads fields only after explicit selection", async () => {
    const parent = nativeFieldParent();
    parent.resolution = { listing_id: nativeId(51), listing_version: 9, lifecycle_state: "ACTIVE", current_revision_id: nativeId(52),
      property_id_at_creation: nativeId(41), effective_property_id: nativeId(42), property_version: 3,
      fields: [{ field_path: "address", classification: "INTERNAL", effective: "ACTUAL_SAVED_VALUE", masked: false }] };
    const fetchImpl = vi.fn<typeof fetch>().mockResolvedValue(nativeJson(nativeFieldBody(parent, "RECORDED_PROPOSAL")));
    render(nativeFieldView(parent, nativeContext(fetchImpl), <section data-intake-section="error">Original assisted entry form</section>));
    const root = screen.getByTestId("intake-detail-dialog");
    const sections = [...root.querySelectorAll<HTMLElement>("[data-intake-section]")].map((x) => x.dataset.intakeSection);
    const sequence = ["source", "error", "lineage", "identity"].map((x) => sections.indexOf(x));
    expect(sequence.every((value, i) => value >= 0 && (i === 0 || value > sequence[i - 1]!))).toBe(true);
    expect(root.querySelectorAll('[data-intake-section="lineage"]')).toHaveLength(1);
    expect(fetchImpl).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "檢視此解析紀錄的欄位" }));
    await waitFor(() => expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("RECORDED_PROPOSAL"));
    expect(screen.getByRole("region", { name: "已落庫物件" })).toHaveTextContent("ACTUAL_SAVED_VALUE");
    expect(screen.getByTestId("native-parser-fields")).not.toHaveTextContent("ACTUAL_SAVED_VALUE");
    expect(screen.getByTestId("native-lineage-group-location")).toBeInTheDocument();
    expect(screen.getByTestId("native-lineage-group-commercial")).toBeInTheDocument();
    expect(screen.getByTestId("native-lineage-group-property")).toBeInTheDocument();
    for (const table of within(screen.getByTestId("native-parser-fields")).getAllByRole("table")) {
      expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
        "欄位", "解析值", "標準值", "人工值／狀態",
      ]);
      for (const row of table.querySelectorAll("tbody tr")) expect(row.children).toHaveLength(4);
    }
    expect(screen.getAllByText("可信度：未提供")).toHaveLength(3);
    expect(screen.queryByText(/LOW_CONFIDENCE/)).toBeNull();
    expect(fetchImpl).toHaveBeenCalledTimes(1); expect(fetchImpl.mock.calls[0]![1]?.method).toBeUndefined();
    const url = new URL(String(fetchImpl.mock.calls[0]![0]), "https://same-origin.invalid");
    expect(url.pathname).toBe(`/api/v1/canonical-intakes/${parent.intake_id}/parser-runs/${selectedNativeRun(parent).parser_run_id}/fields`);
  });

  it.each(["unknown", "low", "masked"])("uses actual %s confidence without inventing certainty or exposing masked details", async (kind) => {
    const parent = nativeFieldParent(), body = nativeFieldBody(parent, "PRIVATE_NATIVE_PROPOSAL");
    if (kind === "low") body.fields[0]!.confidence = .25;
    if (kind === "masked") body.fields = body.fields.map((row) => ({ ...row, parsed: null, normalized: null, corrected: null,
      confidence: null, correction_reason: null, masked: true, mask_reason_code: "FIELD_MASKED" }));
    render(nativeFieldView(parent, nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson(body)))));
    fireEvent.click(screen.getByRole("button", { name: "檢視此解析紀錄的欄位" }));
    await waitFor(() => expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("讀取於"));
    expect(screen.queryByText(/LOW_CONFIDENCE/) !== null).toBe(kind === "low");
    if (kind === "masked") expect(screen.getByTestId("native-parser-fields")).not.toHaveTextContent("PRIVATE_NATIVE_PROPOSAL");
  });

  it.each(["HTTP", "JSON"])("rejects late first-A %s after selecting A→B→A", async (phase) => {
    const parent = nativeFieldParent(true); let oldHTTP!: (response: Response) => void; let oldJSON!: (body: unknown) => void;
    const response = nativeJson({}); response.json = () => new Promise((resolve) => { oldJSON = resolve; });
    const fetchImpl = vi.fn<typeof fetch>()
      .mockImplementationOnce(() => phase === "HTTP" ? new Promise((resolve) => { oldHTTP = resolve; }) : Promise.resolve(response))
      .mockResolvedValueOnce(nativeJson(nativeFieldBody(parent, "CURRENT_B", 1)))
      .mockResolvedValueOnce(nativeJson(nativeFieldBody(parent, "CURRENT_SECOND_A")));
    render(nativeFieldView(parent, nativeContext(fetchImpl)));
    const buttons = screen.getAllByRole("button", { name: "檢視此解析紀錄的欄位" });
    fireEvent.click(buttons[0]!);
    await waitFor(() => expect(phase === "HTTP" ? oldHTTP : oldJSON).toBeTypeOf("function"));
    fireEvent.click(buttons[1]!);
    await waitFor(() => expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("CURRENT_B"));
    fireEvent.click(buttons[0]!);
    await waitFor(() => expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("CURRENT_SECOND_A"));
    await act(async () => { if (phase === "HTTP") oldHTTP(nativeJson(nativeFieldBody(parent, "PRIVATE_ABANDONED_A")));
      else oldJSON(nativeFieldBody(parent, "PRIVATE_ABANDONED_A")); });
    expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("CURRENT_SECOND_A");
    expect(screen.queryByText("PRIVATE_ABANDONED_A")).toBeNull();
    expect(fetchImpl).toHaveBeenCalledTimes(3);
  });

  it.each(["parent", "reader"])("does not resurrect a selected run after the %s frame changes A→B→A", async (kind) => {
    const parent = nativeFieldParent(), context = nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson(nativeFieldBody(parent, "FIRST_PRIVATE_A"))));
    const { rerender } = render(nativeFieldView(parent, context));
    fireEvent.click(screen.getByRole("button", { name: "檢視此解析紀錄的欄位" }));
    await waitFor(() => expect(screen.getByTestId("native-parser-fields")).toHaveTextContent("FIRST_PRIVATE_A"));
    rerender(nativeFieldView(kind === "parent" ? nativeFieldParent(false, 2) : parent,
      kind === "reader" ? nativeContext() : context));
    expect(screen.queryByTestId("native-parser-fields")).toBeNull();
    rerender(nativeFieldView(parent, context));
    expect(screen.queryByTestId("native-parser-fields")).toBeNull();
    expect(context.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it("refuses an optional array field path before it reaches the mounted lineage renderer", async () => {
    const parent = nativeFieldParent(), body = nativeFieldBody(parent, "PRIVATE_INVALID_FIELDS");
    body.fields.push({ ...body.fields[0]!, correction_id: nativeId(1010), field_path: ["floor"] as unknown as "floor" });
    render(nativeFieldView(parent, nativeContext(vi.fn<typeof fetch>().mockResolvedValue(nativeJson(body)))));
    fireEvent.click(screen.getByRole("button", { name: "檢視此解析紀錄的欄位" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.getByTestId("native-parser-fields")).not.toHaveTextContent("PRIVATE_INVALID_FIELDS");
  });
});
