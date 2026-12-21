"use client";

import Link from "next/link";
import React, { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Badge } from "@oday-plus/ui";
import { CAUSAL_MIN_EVIDENCE, dataStatusTone, meetsCausalThreshold } from "@oday-plus/domain-types";
import {
  BUILDER_STEPS,
  buildGrowthViewModel,
  checkGrowthConflicts,
  closeoutGate,
  conflictLevelTone,
  createGrowthDraft,
  fetchAdLiftReadbackForAction,
  fetchGrowthApiData,
  formatLift,
  GROWTH_ENTRY_CARDS,
  GROWTH_KIND_PRESETS,
  growthKindLabel,
  growthItemKind as itemKind,
  matchesGrowthStatusFilter as matchesStatusFilter,
  newIdempotencyKey,
  outcomeLabel,
  submitGrowthForApproval,
  transitionGrowthAction,
  trendLabel,
  writeGrowthOutcome,
  type CloseoutGate,
  type ConflictCheck,
  type GrowthActionKind,
  type GrowthAdLiftReadback,
  type GrowthApiData,
  type GrowthBuilderForm,
  type GrowthItem,
  type GrowthKind,
  type GrowthStatus,
  type GrowthSegment,
  type PriceOpsRecommendation,
} from "./growthViewModel.ts";
import { PriceOpsWorkbench } from "./PriceOpsWorkbench";
import { OperatorDataUnavailableGate } from "./OperatorDataUnavailableGate";
import {
  operatorFixturesAllowed,
  toUnavailableOperatorStatus,
  unreadCountLabel,
  type OperatorDataAvailability,
  type OperatorLoadFailure,
} from "./operatorDataMode";
import g from "./growth.module.css";
import { useModalDialogBehavior } from "./network/useModalDialogBehavior";

type SearchParams = Record<string, string | string[] | undefined>;

/** Package 10 Growth tabs: campaign workbench / segments / PriceOps. */
type GrowthTab = "campaign" | "segments" | "priceops";

const GROWTH_TABS: { id: GrowthTab; label: string }[] = [
  { id: "campaign", label: "活動與機會" },
  { id: "segments", label: "會員分群" },
  { id: "priceops", label: "PriceOps 定價" },
];

/** Inline data-source badge shown next to freshness when rendering from fixture. */
const DATA_SOURCE_HINT: Record<"api" | "fixture", string | null> = {
  api: null,
  fixture: "fixture",
};

function storeCountLabel(value: number | null | undefined): string {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? `${value} 店` : "門市數未提供";
}

function forecastLiftLabel(value: number | null | undefined, unread?: OperatorLoadFailure): string {
  if (unread) return unreadCountLabel(unread.kind);
  return typeof value === "number" && Number.isFinite(value) ? formatLift(value) : "未提供百分比";
}

const requiredActionLabel: Record<CloseoutGate["requiredAction"], string> = {
  CLOSE: "結案",
  ROLLBACK: "執行 Rollback",
  CONTINUE_OBSERVATION: "延長觀察",
  STRENGTHEN_EVIDENCE: "補強證據",
};

/** Eight-step Growth lifecycle used by the Package 10 detail-panel stepper. */
const LIFECYCLE_STEPS = ["機會", "草稿", "核准", "排程", "執行", "觀察", "成效", "結案"];

const STATUS_STEP: Record<string, number> = {
  SYSTEM_RECOMMENDED: 0,
  DRAFT: 1,
  PENDING_APPROVAL: 2,
  APPROVED: 2,
  SCHEDULED: 3,
  RUNNING: 4,
  EXECUTED: 4,
  OBSERVING: 5,
  OUTCOME_READY: 6,
  INEFFECTIVE: 6,
  CLOSED: 7,
};

const STATUS_LABEL: Record<string, string> = {
  DRAFT: "草稿",
  PENDING_APPROVAL: "待核准",
  APPROVED: "已核准",
  SCHEDULED: "已排程",
  RUNNING: "執行中",
  EXECUTED: "已執行",
  OBSERVING: "觀察中",
  OUTCOME_READY: "待判定成效",
  INEFFECTIVE: "無效",
  CLOSED: "已結案",
  REJECTED: "已駁回",
  SYSTEM_RECOMMENDED: "系統建議",
};

const NEXT_STEP: Record<string, string> = {
  DRAFT: "送主管核准",
  PENDING_APPROVAL: "等待核准",
  APPROVED: "排程執行",
  SCHEDULED: "開始執行",
  RUNNING: "觀察中",
  EXECUTED: "觀察中",
  OBSERVING: "觀察窗成熟後判定",
  OUTCOME_READY: "判定成效並結案",
  INEFFECTIVE: "執行 Rollback",
  CLOSED: "已結案",
};

const KIND_SHORT: Record<GrowthActionKind, string> = {
  offpeak: "離峰促銷",
  winback: "會員召回",
  priceops: "動態定價",
  coupon: "優惠券",
  adlift: "AdLift",
};

const KIND_TONE: Record<GrowthActionKind, string> = {
  offpeak: g.typeTeal,
  winback: g.typeIndigo,
  priceops: g.typePurple,
  coupon: g.typeAmber,
  adlift: g.typeGreen,
};

const TYPE_FILTERS: { id: GrowthActionKind; label: string }[] = [
  { id: "offpeak", label: "離峰促銷" },
  { id: "winback", label: "會員召回" },
  { id: "priceops", label: "動態定價" },
  { id: "coupon", label: "優惠券" },
  { id: "adlift", label: "AdLift" },
];

const STATUS_FILTERS = [
  { id: "candidate", label: "機會" },
  { id: "draft", label: "草稿" },
  { id: "pending", label: "待核准" },
  { id: "run", label: "執行中" },
  { id: "out", label: "成效" },
] as const;

function statusLabel(status: string): string {
  return STATUS_LABEL[status] ?? status;
}


/**
 * 營收成長 Growth workspace — Package 10 / R7 parity.
 *
 * A self-contained full-bleed screen (no breadcrumb / nested console header):
 * inline title, three create-entry cards, a tab bar (活動 / 會員分群 / PriceOps)
 * and, on the default 活動 tab, a three-column campaign workbench
 * (filter rail | action cards | sticky lifecycle detail). The five-step Draft
 * Builder, server conflict gate, submit-for-approval and effectiveness/closeout
 * gate all carry over unchanged.
 *
 * Accepts optional `apiData` (fetched server-side) or loads the Growth API on
 * mount. Production fails closed; local and test modes retain fixture support.
 */
export function GrowthWorkspace({
  searchParams = {},
  basePath = "/operator",
  apiData,
  activeRoleId,
}: {
  searchParams?: SearchParams;
  basePath?: string;
  /** Optional pre-fetched API data. Client loading is used when omitted. */
  apiData?: GrowthApiData;
  activeRoleId?: string | null;
}) {
  const fixturesAllowed = operatorFixturesAllowed();
  const segmentId = readParam(searchParams.segment);
  const itemId = readParam(searchParams.item);
  const priceRecId = readParam(searchParams.prec);
  const draftId = readParam(searchParams.draft);
  const builderParam = readParam(searchParams.builder);
  const prefillCampaignId = readParam(searchParams.campaignId);
  const prefillJobId = readParam(searchParams.adliftJobId);
  const prefillInterventionId = readParam(searchParams.interventionId);
  const tabParam = readParam(searchParams.gtab);
  const kindFilter = readParam(searchParams.gkind);
  const statusFilter = readParam(searchParams.gstatus);
  const activeTab: GrowthTab =
    tabParam === "segments" || tabParam === "priceops" ? tabParam : "campaign";
  const builderKind: GrowthKind | null =
    builderParam === "offpeak" || builderParam === "winback" || builderParam === "priceops"
      ? builderParam
      : null;

  const [resolvedApiData, setResolvedApiData] = useState<GrowthApiData | undefined>(apiData);
  const [growthLoadState, setGrowthLoadState] = useState<OperatorDataAvailability>(() => {
    if (!apiData) return fixturesAllowed ? "fixture" : "loading";
    if (apiData.availability) return apiData.availability;
    return apiData.fromApi ? "ready" : "fixture";
  });
  const [growthLoadError, setGrowthLoadError] = useState<string | null>(null);
  const [growthLoadFailure, setGrowthLoadFailure] = useState<OperatorLoadFailure | null>(null);
  const [growthReloadToken, setGrowthReloadToken] = useState(0);

  const retryGrowthLoad = () => setGrowthReloadToken((token) => token + 1);

  useEffect(() => {
    if (apiData) {
      setResolvedApiData(apiData);
      setGrowthLoadState(apiData.availability ?? (apiData.fromApi ? "ready" : "fixture"));
      return undefined;
    }

    let cancelled = false;
    if (!fixturesAllowed) setGrowthLoadState("loading");
    setGrowthLoadError(null);
    setGrowthLoadFailure(null);

    void fetchGrowthApiData(
      { segmentId },
      { allowFixtureFallback: fixturesAllowed, roleId: activeRoleId },
    ).then((result) => {
      if (cancelled) return;
      setResolvedApiData(result);
      setGrowthLoadState(result.availability);
      setGrowthLoadError(result.error ?? null);
      setGrowthLoadFailure(result.failure ?? null);
    });

    return () => {
      cancelled = true;
    };
  }, [activeRoleId, apiData, fixturesAllowed, growthReloadToken, segmentId]);

  if (
    !fixturesAllowed &&
    growthLoadState !== "ready"
  ) {
    return (
      <OperatorDataUnavailableGate
        detail={growthLoadError ?? apiData?.error}
        failure={growthLoadFailure ?? apiData?.failure}
        onRetry={retryGrowthLoad}
        status={toUnavailableOperatorStatus(growthLoadState)}
      />
    );
  }

  const vm = buildGrowthViewModel({ segmentId, itemId, draftId, kindFilter, statusFilter }, resolvedApiData);
  const freshnessData = resolvedApiData?.freshness ?? {
    status: "FRESH" as const,
    updatedAt: "2026-07-09 14:20",
    modelVersion: "growth-uplift-v1.4.0",
  };
  const modelVersionAvailable = typeof freshnessData.modelVersion === "string" && freshnessData.modelVersion.trim().length > 0;
  const fixtureHint = DATA_SOURCE_HINT[vm.dataSource];
  const sectionFailures = resolvedApiData?.sectionFailures ?? {};
  // A draft targets a currently visible segment; with none in scope the API
  // would refuse the write, so no create entry is offered.
  const canCreateDraft = vm.dataSource === "fixture" || vm.segments.length > 0;

  // Build an href that keeps the Growth workspace active and preserves the
  // current tab, selection, and unrelated URL state unless explicitly overridden.
  const href = (overrides: Record<string, string | undefined>): string => {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(searchParams)) {
      if (Array.isArray(value)) {
        for (const entry of value) params.append(key, entry);
      } else if (value !== undefined) {
        params.set(key, value);
      }
    }
    params.set("ws", "growth");
    const merged: Record<string, string | undefined> = {
      gtab: activeTab === "campaign" ? undefined : activeTab,
      segment: segmentId,
      item: itemId,
      gkind: kindFilter,
      gstatus: statusFilter,
      ...overrides,
    };
    for (const [key, value] of Object.entries(merged)) {
      if (value) {
        params.set(key, value);
      } else {
        params.delete(key);
      }
    }
    return `${basePath}?${params.toString()}`;
  };

  const governHref = `${basePath}?ws=govern`;

  return (
    <>
      <div
        className={g.screen}
        data-screen-label="Growth 營收成長"
        data-testid="growth-workspace"
        data-source={vm.dataSource}
      >
        <header className={g.header}>
          <div className={g.headerTitle}>營收成長</div>
          <div className={g.headerSub}>
            機會 → 草稿 → 核准 → 執行 → 觀察 → 成效，含分群、PriceOps 與衝突檢查
          </div>
          <div className={g.headerStatus}>
            <Badge
              label={freshnessData.status}
              tone={freshnessData.status === "LIVE" || freshnessData.status === "EMPTY" ? "gray" : dataStatusTone[freshnessData.status]}
              marker="◆"
              data-testid="growth-data-status"
            />
            <span>
              {freshnessData.updatedAt} · {modelVersionAvailable ? `model ${freshnessData.modelVersion}` : "模型版本未提供"}
              {fixtureHint ? ` · [${fixtureHint}]` : ""}
            </span>
          </div>
        </header>

        {canCreateDraft ? <EntryCardsSection href={href} /> : null}

        <nav className={g.tabBar} data-testid="growth-tabs" aria-label="Growth 分頁">
          {GROWTH_TABS.map((tab) => (
            <Link
              key={tab.id}
              href={href({ gtab: tab.id === "campaign" ? undefined : tab.id, item: undefined })}
              className={[g.tab, activeTab === tab.id ? g.tabActive : ""].join(" ")}
              aria-current={activeTab === tab.id ? "page" : undefined}
              data-testid={`growth-tab-${tab.id}`}
            >
              {tab.label}
            </Link>
          ))}
        </nav>

        {segmentId && !vm.selectedSegment ? (
          <div className={g.selectionUnavailable} role="status" data-testid="growth-segment-unavailable">
            指定分群未取得，請選取目前範圍可用的分群。
          </div>
        ) : null}
        {builderKind && !canCreateDraft ? (
          <div className={g.selectionUnavailable} role="status" data-testid="growth-builder-unavailable">
            目前範圍沒有可用分群，無法建立草稿。
          </div>
        ) : null}
        {draftId && !builderKind && !vm.draftRecommendation ? (
          <div className={g.selectionUnavailable} role="status" data-testid="growth-draft-unavailable">
            指定建議未取得，請從建議清單重新選取。
          </div>
        ) : null}

        {activeTab === "segments" ? (
          <SegmentSection
            fixturesAllowed={fixturesAllowed}
            modelVersionAvailable={modelVersionAvailable}
            href={href}
            segments={vm.segments}
            selected={vm.selectedSegment}
          />
        ) : activeTab === "priceops" && sectionFailures.recommendations ? (
          <section aria-label="PriceOps recommendations" data-screen-label="Growth PriceOps" data-testid="growth-section-recommendations-unavailable">
            <OperatorDataUnavailableGate failure={sectionFailures.recommendations} onRetry={retryGrowthLoad} status="error" />
          </section>
        ) : activeTab === "priceops" ? (
          <RecommendationSection
            activeRoleId={activeRoleId}
            recommendations={vm.recommendations}
            selectedRecId={priceRecId}
            segments={vm.segments}
            href={href}
          />
        ) : sectionFailures.actions ? (
          <section aria-label="Growth actions" data-testid="growth-section-actions-unavailable">
            <OperatorDataUnavailableGate failure={sectionFailures.actions} onRetry={retryGrowthLoad} status="error" />
          </section>
        ) : (
          <CampaignWorkbench
            activeRoleId={activeRoleId}
            canCreateDraft={canCreateDraft}
            items={vm.items}
            selected={vm.selectedItem}
            requestedItemId={itemId}
            segments={vm.segments}
            kindFilter={kindFilter}
            statusFilter={statusFilter}
            recommendations={vm.recommendations}
            recommendationsFailure={sectionFailures.recommendations}
            href={href}
            governHref={governHref}
          />
        )}
      </div>

      {!canCreateDraft ? null : builderKind ? (
        <GrowthBuilderModal
          activeRoleId={activeRoleId}
          key={JSON.stringify([
            vm.dataSource,
            builderKind,
            vm.selectedSegment?.id ?? null,
            vm.selectedSegment?.storeId ?? null,
            prefillCampaignId ?? null,
            prefillJobId ?? null,
            prefillInterventionId ?? null,
          ])}
          initialForm={
            vm.dataSource === "fixture"
              ? {
                  ...GROWTH_KIND_PRESETS[builderKind],
                  ...(prefillCampaignId ? { campaignId: prefillCampaignId } : {}),
                  ...(prefillJobId ? { adliftJobId: prefillJobId } : {}),
                  ...(prefillInterventionId ? { interventionId: prefillInterventionId } : {}),
                }
              : {
                  ...GROWTH_KIND_PRESETS[builderKind],
                  segmentId: vm.selectedSegment?.id ?? "",
                  store: vm.selectedSegment?.storeId ?? "",
                  ...(prefillCampaignId ? { campaignId: prefillCampaignId } : {}),
                  ...(prefillJobId ? { adliftJobId: prefillJobId } : {}),
                  ...(prefillInterventionId ? { interventionId: prefillInterventionId } : {}),
                }
          }
          closeHref={href({ builder: undefined, draft: undefined })}
        />
      ) : vm.draftRecommendation ? (
        <GrowthBuilderModal
          activeRoleId={activeRoleId}
          key={JSON.stringify(["draft", vm.dataSource, vm.draftRecommendation.id, vm.draftRecommendation.segmentId])}
          initialForm={formFromRecommendation(vm.draftRecommendation)}
          closeHref={href({ builder: undefined, draft: undefined })}
        />
      ) : null}
    </>
  );
}

/** The three create-entry cards; each opens the builder prefilled for its kind. */
function EntryCardsSection({
  href,
}: {
  href: (o: Record<string, string | undefined>) => string;
}) {
  return (
    <div
      className={g.entryGrid}
      data-screen-label="Growth 建立入口"
      data-testid="growth-entry-cards"
    >
      {GROWTH_ENTRY_CARDS.map((card) => (
        <Link
          key={card.kind}
          href={href({ builder: card.kind, draft: undefined, item: undefined })}
          className={g.entryCard}
          data-testid={`growth-entry-${card.kind}`}
          aria-label={`${card.title}（${card.en}）`}
        >
          <span className={g.entryTop}>
            <span className={g.entryDot} style={{ background: card.dot }} />
            <span className={g.entryTitle}>＋ {card.title}</span>
            <span className={g.entryEn}>{card.en}</span>
          </span>
          <span className={g.entryDesc}>{card.desc}</span>
          <span className={g.entryCta}>開啟 Draft Builder →</span>
        </Link>
      ))}
    </div>
  );
}

/** Seed a builder form from a PriceOps recommendation row. */
function formFromRecommendation(rec: PriceOpsRecommendation): GrowthBuilderForm {
  return {
    kind: "priceops",
    name: `${rec.title}（草稿）`,
    segmentId: rec.segmentId,
    objective: `以 PriceOps 建議 ${rec.id} 為基礎的 Growth Action 草稿。`,
    store: "全品牌",
    observationWindow: "平日 10:00–14:00",
    channel: "店內告示＋App 價格頁",
    targetLift: rec.expectedRevenueLift?.toFixed(1) ?? "",
    budget: "0",
    rationale: "以 PriceOps 建議為基礎；待補齊對照組與 pre-trend 檢定後送審。",
    rollbackPlan: "14 天未達標即回滾。",
    sourceRecommendationId: rec.id,
  };
}

/** 會員分群 tab — segment cards with a scan-friendly filter chip bar. */
function SegmentSection({
  fixturesAllowed,
  modelVersionAvailable,
  segments,
  selected,
  href,
}: {
  fixturesAllowed: boolean;
  modelVersionAvailable: boolean;
  segments: GrowthSegment[];
  selected: GrowthSegment | null;
  href: (o: Record<string, string | undefined>) => string;
}) {
  return (
    <section aria-label="Segments" data-screen-label="Growth 會員分群">
      <div className={g.segGrid} data-testid="growth-segment-table">
        {segments.map((segment) => (
          <article
            key={segment.id}
            className={[g.segCard, selected?.id === segment.id ? g.segCardSelected : ""].join(" ")}
            aria-selected={selected?.id === segment.id}
          >
            <div className={g.segTop}>
              <span className={g.segName}>{segment.name}</span>
              <span className={g[`trend_${segment.trend}`]}>
                {typeof segment.trend === "string" && Object.hasOwn(trendLabel, segment.trend) ? trendLabel[segment.trend] : "趨勢未提供"}
              </span>
            </div>
            <div className={g.segCount}>
              {storeCountLabel(segment.storeCount)}
            </div>
            <div className={g.segValue}>
              {segment.revenueShare ? `營收占比 ${segment.revenueShare}` : "營收占比未提供"} · {segment.definition || "分群規則未提供"}
            </div>
            <div className={g.segPlay}>建議打法：{segment.opportunity || "未提供"}</div>
            <Link
              className={g.segDraftBtn}
              href={href({ segment: segment.id, builder: "offpeak", item: undefined })}
            >
              建立活動草稿
            </Link>
          </article>
        ))}
      </div>
      <p className={g.tabNote}>
        {fixturesAllowed
          ? "分群由本機測試資料建立；由分群建立的草稿仍走核准流程。"
          : modelVersionAvailable
            ? "分群與模型版本來自 live API；由分群建立的草稿仍走核准流程。"
            : "分群資料來自 live API；尚未提供模型版本。由分群建立的草稿仍走核准流程。"}
      </p>
    </section>
  );
}

/** PriceOps tab — pricing recommendation table and interactive simulation workbench. */
function RecommendationSection({
  activeRoleId,
  recommendations,
  selectedRecId,
  segments,
  href,
}: {
  activeRoleId?: string | null;
  recommendations: PriceOpsRecommendation[];
  selectedRecId?: string;
  segments: GrowthSegment[];
  href: (o: Record<string, string | undefined>) => string;
}) {
  const segmentName = (id: string) => segments.find((segment) => segment.id === id)?.name ?? id;

  const selectedRec = selectedRecId
    ? recommendations.find(rec => rec.id === selectedRecId)
    : undefined;

  return (
    <section
      aria-label="PriceOps recommendations"
      data-screen-label="Growth PriceOps"
      className={g.priceSection}
    >
      <div className={g.priceScroller}>
        <table className={g.priceTable} data-testid="growth-recommendation-table">
          <thead>
            <tr>
              <th>門市／分群</th>
              <th>時窗</th>
              <th>目前價</th>
              <th>建議價</th>
              <th>預期利用率</th>
              <th>預期營收</th>
              <th>毛利風險</th>
              <th>回滾條件</th>
              <th aria-label="動作" />
            </tr>
          </thead>
          <tbody>
            {recommendations.map((rec) => {
              const blocked = rec.constraintStatus === "HARD_CONSTRAINT_FAILED";
              const isSelected = rec.id === selectedRec?.id;
              return (
                <tr key={rec.id} style={isSelected ? { background: "#f0f4ff" } : undefined}>
                  <td>
                    <strong>{rec.store ?? segmentName(rec.segmentId)}</strong>
                    <span className={g.priceLinked}>
                      {rec.linkedActionId ? `${rec.linkedActionId} · ` : ""}
                      {rec.id}
                    </span>
                  </td>
                  <td>{rec.window ?? "待建立草稿"}</td>
                  <td className={g.priceMono}>{rec.currentPrice}</td>
                  <td>
                    {rec.planId && rec.itemId ? (
                      <Link className={g.priceCandidate} href={href({ prec: rec.id })}
                        aria-label={`查看 ${rec.id} 定價情境`}>
                        {rec.candidatePrice}
                      </Link>
                    ) : <span className={g.priceCandidate}>{rec.candidatePrice}</span>}
                    <span className={g.priceConstraint} data-constraint={rec.constraintStatus}>
                      {rec.constraintStatus}
                    </span>
                  </td>
                  <td className={g.priceMono}>{rec.expectedUtilization ?? "—"}</td>
                  <td className={g.pricePositive}>{rec.expectedRevenueLift === null ? "未提供百分比" : formatLift(rec.expectedRevenueLift)}</td>
                  <td>
                    {rec.marginRisk ?? (rec.expectedMarginLift === null ? "風險未提供" : formatLift(rec.expectedMarginLift))}
                    <span className={g.priceLinked}>信心 {rec.confidence ?? "未提供"}</span>
                  </td>
                  <td className={g.priceRollback}>
                    {rec.rollbackCondition ?? "建立草稿時必填"}
                  </td>
                  <td style={{ display: "flex", gap: "6px" }}>
                    {blocked ? (
                      <span
                        className={g.priceDraftDisabled}
                        aria-disabled="true"
                        title={rec.constraintDetail}
                      >
                        建立定價草稿
                      </span>
                    ) : (
                      <Link
                        className={g.priceDraft}
                        href={href({ draft: rec.id })}
                        data-testid={`growth-draft-${rec.id}`}
                      >
                        建立定價草稿
                      </Link>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {selectedRec ? (
        <PriceOpsWorkbench key={`${selectedRec.id}:${selectedRec.planId}:${selectedRec.itemId}`}
          activeRoleId={activeRoleId} recommendation={selectedRec} segmentName={segmentName(selectedRec.segmentId)} />
      ) : selectedRecId ? <p role="status" data-testid="priceops-selection-unavailable">指定定價建議未取得，請從清單重新選取。</p> : null}

      <p className={g.tabNote}>
        PriceOps 建議維持 SYSTEM_RECOMMENDED；調價需核准且附回滾條件，硬限制未通過時不可建立草稿。
      </p>
    </section>
  );
}

/**
 * 活動 tab — the three-column campaign workbench: a filter rail (＋新增 + type /
 * status chips + rule reminder), the Growth Action card list, and a sticky
 * lifecycle detail panel for the selected action.
 */
function CampaignWorkbench({
  activeRoleId,
  canCreateDraft,
  items,
  selected,
  requestedItemId,
  segments,
  kindFilter,
  statusFilter,
  recommendations,
  recommendationsFailure,
  href,
  governHref,
}: {
  activeRoleId?: string | null;
  canCreateDraft: boolean;
  items: GrowthItem[];
  selected: GrowthItem | null;
  requestedItemId?: string;
  segments: GrowthSegment[];
  kindFilter?: string;
  statusFilter?: string;
  recommendations: PriceOpsRecommendation[];
  /** Set when the recommendation read failed; forecasts are then unread, not absent. */
  recommendationsFailure?: OperatorLoadFailure;
  href: (o: Record<string, string | undefined>) => string;
  governHref: string;
}) {
  const segmentName = (id: string) => segments.find((s) => s.id === id)?.name ?? id;
  const filtered = items.filter((item) => {
    if (kindFilter && itemKind(item) !== kindFilter) return false;
    return matchesStatusFilter(item.status, statusFilter);
  });
  const recommendationFor = (item: GrowthItem) =>
    recommendations.find((recommendation) => recommendation.id === item.sourceRecommendationId);

  return (
    <section className={g.campaign} aria-label="Growth actions">
      {/* Filter rail */}
      <aside className={g.rail}>
        {canCreateDraft ? (
          <Link className={g.railBtn} href={href({ builder: "offpeak" })} data-testid="growth-new-action">
            ＋ 新增 Growth Action
          </Link>
        ) : null}
        <div className={g.railCard}>
          <div className={g.railLabel}>類型</div>
          <div className={g.chipCol}>
            <Link
              className={[g.typeChip, !kindFilter ? g.typeChipActive : ""].join(" ")}
              href={href({ gkind: undefined })}
            >
              全部類型
            </Link>
            {TYPE_FILTERS.map((type) => {
              const count = items.filter((item) => itemKind(item) === type.id).length;
              return (
              <Link
                key={type.id}
                className={[g.typeChip, kindFilter === type.id ? g.typeChipActive : ""].join(" ")}
                href={href({ gkind: kindFilter === type.id ? undefined : type.id })}
              >
                <span>{type.label}</span>
                {count > 0 ? <span className={g.chipCount}>{count}</span> : null}
              </Link>
              );
            })}
          </div>
          <div className={[g.railLabel, g.railLabelMt].join(" ")}>狀態</div>
          <div className={g.statusChipRow}>
            <Link
              className={[g.statusChip, !statusFilter ? g.statusChipActive : ""].join(" ")}
              href={href({ gstatus: undefined })}
            >
              全部
            </Link>
            {STATUS_FILTERS.map((status) => (
              <Link
                key={status.id}
                className={[g.statusChip, statusFilter === status.id ? g.statusChipActive : ""].join(" ")}
                href={href({ gstatus: statusFilter === status.id ? undefined : status.id })}
              >
                {status.label}
              </Link>
            ))}
          </div>
        </div>
        <div className={g.railRule}>
          活動需經核准才能排程；成效判定「無效」不可直接結案，須調整重送或升級檢討。
        </div>
      </aside>

      {/* Action card list */}
      <div className={g.cardList} data-testid="growth-item-table">
        {filtered.length === 0 ? (
          <div className={g.emptyCard}>沒有符合條件的機會或活動。</div>
        ) : (
          filtered.map((item) => {
            const rowGate = closeoutGate(item);
            const segment = segments.find((candidate) => candidate.id === item.segmentId);
            const recommendation = recommendationFor(item);
            const kind = itemKind(item);
            return (
              <Link
                key={item.id}
                href={href({ item: item.id })}
                className={[g.actionCard, item.id === selected?.id ? g.actionCardSelected : ""].join(" ")}
                aria-selected={item.id === selected?.id}
                data-growth-item-id={item.id}
                data-testid={`growth-item-${item.id}`}
                title={item.id}
              >
                <div className={g.actionTop}>
                  <span className={[g.typeBadge, KIND_TONE[kind]].join(" ")}>{KIND_SHORT[kind]}</span>
                  <span className={g.statusBadge}>{statusLabel(item.status)}</span>
                  <span className={g.actionNext}>下一步：{NEXT_STEP[item.status] ?? "—"}</span>
                </div>
                <div className={g.actionTitle}>{item.name}</div>
                <div className={g.actionMeta}>
                  {item.store ?? "全品牌"} · {segmentName(item.segmentId)} · {item.observationWindow}
                </div>
                <div className={g.metricRow}>
                  <div>
                    <div className={g.metricK}>預估觸達</div>
                    <div className={g.metricV}>{segment ? storeCountLabel(segment.storeCount) : "—"}</div>
                  </div>
                  {item.adlift || item.campaignId ? (
                    <>
                      <div>
                        <div className={g.metricK}>增量營收（AdLift）</div>
                        <div className={[g.metricV, g.metricVpos].join(" ")}>
                          {item.adlift?.status === "AVAILABLE" && typeof item.adlift.incrementalRevenue === "number"
                            ? `NT$${item.adlift.incrementalRevenue.toLocaleString()}`
                            : "尚未取得 AdLift 報表"}
                        </div>
                      </div>
                      <div>
                        <div className={g.metricK}>有效對照</div>
                        <div className={g.metricV}>
                          {item.adlift?.status === "AVAILABLE" && typeof item.adlift.effectiveControlCount === "number"
                            ? `${item.adlift.effectiveControlCount} 店`
                            : "—"}
                        </div>
                      </div>
                    </>
                  ) : (
                    <>
                      <div>
                        <div className={g.metricK}>預估增額營收</div>
                        <div className={[g.metricV, g.metricVpos].join(" ")}>
                          {forecastLiftLabel(recommendation?.expectedRevenueLift, item.sourceRecommendationId ? recommendationsFailure : undefined)}
                        </div>
                      </div>
                      <div>
                        <div className={g.metricK}>毛利影響</div>
                        <div className={g.metricV}>
                          {forecastLiftLabel(recommendation?.expectedMarginLift, item.sourceRecommendationId ? recommendationsFailure : undefined)}
                        </div>
                      </div>
                    </>
                  )}
                  <div>
                    <div className={g.metricK}>預算</div>
                    <div className={g.metricV}>
                      {typeof item.budget === "number" ? `NT$${item.budget.toLocaleString()}` : "—"}
                    </div>
                  </div>
                </div>
                {item.adlift || item.campaignId ? (
                  <div className={g.sourceLine} data-testid="growth-card-adlift-ref">
                    ↳ AdLift {item.adlift?.campaignId ?? item.campaignId}
                    {item.adlift?.reportId ? ` · ${item.adlift.reportId} v${item.adlift.reportVersion ?? 1}` : ""}
                    {item.adlift?.jobId ?? item.adliftJobId ? ` · job ${item.adlift?.jobId ?? item.adliftJobId}` : ""}
                  </div>
                ) : null}
                {rowGate.outcome !== "PENDING" ? (
                  <div className={g.outcomeLine}>成效：{outcomeLabel[rowGate.outcome]}</div>
                ) : null}
                {item.sourceRecommendationId ? (
                  <div className={g.sourceLine}>↳ 來源 {item.sourceRecommendationId}</div>
                ) : null}
              </Link>
            );
          })
        )}
      </div>

      {/* Sticky lifecycle detail */}
      {selected ? (
        <GrowthActionDetail
          activeRoleId={activeRoleId}
          key={selected.id}
          item={selected}
          recommendation={recommendationFor(selected)}
          segmentName={segmentName}
          href={href}
          governHref={governHref}
        />
      ) : (
        <aside className={g.detailPanel} aria-label="Growth action unavailable" data-testid="growth-action-unavailable">
          <p className={g.selectionUnavailable} role="status">
            {requestedItemId ? "指定活動未取得，請從清單選取可用活動。" : "沒有符合目前條件的活動。"}
          </p>
        </aside>
      )}
    </section>
  );
}

function GrowthActionDetail({
  activeRoleId,
  item,
  recommendation,
  segmentName,
  href,
  governHref,
}: {
  activeRoleId?: string | null;
  item: GrowthItem;
  recommendation?: PriceOpsRecommendation;
  segmentName: (id: string) => string;
  href: (o: Record<string, string | undefined>) => string;
  governHref: string;
}) {
  const [status, setStatus] = useState<GrowthStatus>(item.status);
  const [fetchedAdLift, setFetchedAdLift] = useState<GrowthAdLiftReadback | null>(null);

  useEffect(() => {
    setStatus(item.status);
    setFetchedAdLift(null);
  }, [item.id, item.status]);

  const linkedCampaignId = item.campaignId ?? item.adlift?.campaignId ?? null;
  const linkedJobId = item.adliftJobId ?? item.adlift?.jobId ?? null;
  const linkedReportId = item.adliftReportId ?? item.adlift?.reportId ?? null;
  const linkedReportVersion = item.adliftReportVersion ?? item.adlift?.reportVersion ?? null;
  const embeddedAvailable = item.adlift?.status === "AVAILABLE";

  useEffect(() => {
    if ((!linkedCampaignId && !linkedJobId) || embeddedAvailable) {
      return undefined;
    }
    let cancelled = false;
    void fetchAdLiftReadbackForAction({
      campaignId: linkedCampaignId,
      jobId: linkedJobId,
      interventionId: item.interventionId ?? item.adlift?.interventionId ?? null,
      reportId: linkedReportId,
      reportVersion: linkedReportVersion,
      roleId: activeRoleId,
    }).then((result) => {
      if (!cancelled) setFetchedAdLift(result);
    });
    return () => {
      cancelled = true;
    };
  }, [activeRoleId, embeddedAvailable, item.adlift?.interventionId, item.id, item.interventionId, linkedCampaignId, linkedJobId, linkedReportId, linkedReportVersion]);

  const effectiveAdLift: GrowthAdLiftReadback | null = embeddedAvailable
    ? item.adlift ?? null
    : fetchedAdLift
      ? {
          ...fetchedAdLift,
          maturityStatus:
            item.adlift?.maturityStatus && item.adlift.maturityStatus !== "UNAVAILABLE"
              ? item.adlift.maturityStatus
              : fetchedAdLift.maturityStatus,
          observationMature:
            item.adlift?.observationMature !== undefined && item.adlift?.observationMature !== null
              ? item.adlift.observationMature
              : fetchedAdLift.observationMature,
          outcomeQualified:
            item.adlift?.outcomeQualified !== undefined && item.adlift?.outcomeQualified !== null
              ? item.adlift.outcomeQualified
              : fetchedAdLift.outcomeQualified,
          disqualificationReasons:
            item.adlift?.disqualificationReasons?.length
              ? item.adlift.disqualificationReasons
              : fetchedAdLift.disqualificationReasons,
          auditEventId: item.adlift?.auditEventId ?? fetchedAdLift.auditEventId,
        }
      : item.adlift ?? null;
  const hasAdLiftLink = Boolean(linkedCampaignId || linkedJobId || effectiveAdLift);
  const currentItem = { ...item, status, ...(effectiveAdLift ? { adlift: effectiveAdLift } : {}) };
  const gate = closeoutGate(currentItem);
  const stepIndex = STATUS_STEP[status] ?? 0;
  // 未評級不是最低一級：ADR-0004 D3 要求「沒有評估」與「評估後很弱」分開呈現，
  // 兩者的補救動作不同（前者要先做評估，後者要補強設計）。
  const evidenceRisk =
    item.evidenceLevel === null
      ? "證據未評級，需先完成證據評估"
      : meetsCausalThreshold(item.evidenceLevel)
        ? `證據等級 ${item.evidenceLevel}`
        : `證據等級 ${item.evidenceLevel}（低於因果門檻 ${CAUSAL_MIN_EVIDENCE}，需補強對照組）`;

  return (
    <aside className={g.detailPanel} data-testid="growth-item-detail" aria-label={`${item.name} 詳情`}>
      <div>
        <div className={g.detailIdRow} data-growth-item-id={item.id} title={item.id}>
          <span className={g.statusBadge}>{statusLabel(status)}</span>
        </div>
        <div className={g.detailTitle}>{item.name}</div>
      </div>

      {/* 8-step lifecycle stepper */}
      <div className={g.stepper} data-testid="growth-lifecycle-stepper">
        <div className={g.stepTrack} />
        <div
          className={g.stepFill}
          style={{ width: `${(stepIndex / (LIFECYCLE_STEPS.length - 1)) * 100}%` }}
        />
        <div className={g.stepGrid}>
          {LIFECYCLE_STEPS.map((label, i) => {
            const done = i < stepIndex;
            const current = i === stepIndex;
            return (
              <div key={label} className={g.stepNode}>
                <span
                  className={[
                    g.stepDot,
                    done ? g.stepDotDone : "",
                    current ? g.stepDotCurrent : "",
                  ].join(" ")}
                >
                  {done ? "✓" : i + 1}
                </span>
                <span className={[g.stepLabel, current ? g.stepLabelCurrent : ""].join(" ")}>
                  {label}
                </span>
              </div>
            );
          })}
        </div>
      </div>

      {recommendation ? (
        <div className={g.aiRecommendation}>
          <span className={g.aiLabel}>AI 建議</span>
          <p>{item.rationale}</p>
        </div>
      ) : null}

      <div className={g.detailStack} data-testid="growth-lift-comparison">
        <div className={g.detailRow}>
          <span className={g.detailRowK}>客群</span>
          <span className={g.detailRowV}>{segmentName(item.segmentId)}</span>
        </div>
        <div className={g.detailRow}>
          <span className={g.detailRowK}>目標增量</span>
          <span className={g.detailRowV}>{formatLift(item.targetLift)}</span>
        </div>
        <div className={g.detailRow}>
          <span className={g.detailRowK}>預算</span>
          <span className={g.detailRowV}>
            {typeof item.budget === "number" ? `NT$${item.budget.toLocaleString()}` : "—"}
          </span>
        </div>
        <div className={g.detailRow}>
          <span className={g.detailRowK}>風險</span>
          <span className={g.detailRowV}>{evidenceRisk}</span>
        </div>
        <div className={g.detailRow}>
          <span className={g.detailRowK}>衝突檢查</span>
          <span className={g.detailRowV}>
            {status === "DRAFT" ? "送審前由伺服器檢查" : "已進入核准生命週期"}
          </span>
        </div>
        <div className={g.detailRow}>
          <span className={g.detailRowK}>排程</span>
          <span className={g.detailRowV}>{item.observationWindow}</span>
        </div>
        <div className={g.detailRow}>
          <span className={g.detailRowK}>成效量測</span>
          <span className={g.detailRowV}>
            {effectiveAdLift?.status === "AVAILABLE" ? (
              (effectiveAdLift.effectiveControlCount ?? 0) <= 0 || effectiveAdLift.causalClaimAllowed === false
                ? `不可宣稱有效因果效果（${typeof effectiveAdLift.incrementalRevenue === "number" ? `觀測增量 NT$${effectiveAdLift.incrementalRevenue.toLocaleString()}` : "無有效對照"}）`
                : `增量營收 NT$${(effectiveAdLift.incrementalRevenue ?? 0).toLocaleString()} / 毛利 NT$${(effectiveAdLift.incrementalGrossMargin ?? 0).toLocaleString()}`
            ) : hasAdLiftLink ? (
              "尚未取得 AdLift 報表"
            ) : item.observedLift === null ? (
              "觀察窗成熟後判定"
            ) : (
              formatLift(item.observedLift)
            )}
          </span>
        </div>
      </div>

      {hasAdLiftLink ? (
        <AdLiftReportPanel
          adlift={effectiveAdLift}
          fallbackCampaignId={linkedCampaignId}
          fallbackJobId={linkedJobId}
          fallbackInterventionId={item.interventionId ?? null}
        />
      ) : null}

      {item.sourceRecommendationId ? (
        <div className={g.sourceDetail}>↳ PriceOps 來源 {item.sourceRecommendationId}</div>
      ) : null}

      {status === "DRAFT" || status === "PENDING_APPROVAL" ? (
        <ApprovalFlowPanel
          activeRoleId={activeRoleId}
          item={currentItem}
          governHref={governHref}
          onStatusChange={setStatus}
        />
      ) : null}
      {["APPROVED", "SCHEDULED", "RUNNING", "EXECUTED", "OBSERVING"].includes(status) ? (
        <LifecycleTransitionPanel
          activeRoleId={activeRoleId}
          item={currentItem}
          onStatusChange={setStatus}
        />
      ) : null}
      {["OUTCOME_READY", "INEFFECTIVE", "CLOSED"].includes(status) ? (
        <CloseoutPanel activeRoleId={activeRoleId} key={currentItem.id} item={currentItem} gate={gate} href={href} />
      ) : null}

      <div data-testid="growth-item-audit">
        <div className={g.auditHeading}>AUDIT</div>
        <div className={g.detailAudit}>
          <span className={g.detailAuditT}>decision</span>
          <span>{item.audit.decisionId}</span>
        </div>
        <div className={g.detailAudit}>
          <span className={g.detailAuditT}>model</span>
          <span>{item.audit.modelVersion}</span>
        </div>
        <div className={g.detailAudit}>
          <span className={g.detailAuditT}>policy</span>
          <span>{item.audit.policyVersion}</span>
        </div>
        <div className={g.detailAudit}>
          <span className={g.detailAuditT}>snapshot</span>
          <span>{item.audit.featureSnapshotTime}</span>
        </div>
      </div>
    </aside>
  );
}

function AdLiftReportPanel({
  adlift,
  fallbackCampaignId,
  fallbackJobId,
  fallbackInterventionId,
}: {
  adlift: GrowthAdLiftReadback | null;
  fallbackCampaignId: string | null;
  fallbackJobId: string | null;
  fallbackInterventionId: string | null;
}) {
  const campaignId = adlift?.campaignId ?? fallbackCampaignId;
  const jobId = adlift?.jobId ?? fallbackJobId;
  const interventionId = adlift?.interventionId ?? fallbackInterventionId;
  const available = adlift?.status === "AVAILABLE";
  const effectiveControls = adlift?.effectiveControlCount ?? 0;
  const uncertaintyReasons = adlift?.uncertaintyReasons ?? [];
  const excludedOrDegraded = (adlift?.controlCandidates ?? []).filter(
    (c) => c.status === "excluded" || c.status === "degraded_matched",
  );
  const maturityText =
    adlift?.maturityStatus === "MATURE"
      ? "已成熟"
      : adlift?.maturityStatus === "IMMATURE"
        ? "觀察中（未成熟）"
        : "未記錄";
  const evidenceText = adlift?.evidenceLevel ?? "INSUFFICIENT_EVIDENCE";
  const credibilityText =
    available && effectiveControls > 0 && adlift?.causalClaimAllowed === true && uncertaintyReasons.length === 0
      ? `${evidenceText} · 可宣稱因果效果`
      : `${evidenceText} · 不可宣稱因果效果`;

  return (
    <section data-testid="growth-adlift-report-panel" aria-label="AdLift 持久化報表與因果檢核">
      <div className={g.auditHeading}>ADLIFT REPORT &amp; CAUSAL CHECK</div>
      {!available ? (
        <div className={g.outcomeWarning} role="status" data-testid="growth-adlift-unavailable">
          {adlift?.mismatchReasons?.length ? (
            <p>
              AdLift 綁定識別或版本不一致（{adlift.mismatchReasons.join(" / ")}），已拒絕拼湊或宣稱有效。
            </p>
          ) : (
            <p>尚未取得已保存的 AdLift 報表／工作收據（campaign {campaignId ?? "—"} / job {jobId ?? "—"}），不使用示範效果代替實際結果。</p>
          )}
        </div>
      ) : (
        <>
          <div className={g.detailStack}>
            <div className={g.detailRow}>
              <span className={g.detailRowK}>Campaign / Report</span>
              <span className={g.detailRowV}>
                {campaignId ?? "—"} · {adlift.reportId ?? "—"} (v{adlift.reportVersion ?? 1})
              </span>
            </div>
            <div className={g.detailRow}>
              <span className={g.detailRowK}>Job / Intervention</span>
              <span className={g.detailRowV}>
                {jobId ?? "—"} ({adlift.jobStatus ?? "—"}) / {interventionId ?? "—"}
              </span>
            </div>
            <div className={g.detailRow} data-testid="growth-adlift-maturity">
              <span className={g.detailRowK}>觀察成熟度</span>
              <span className={g.detailRowV}>{maturityText}</span>
            </div>
            <div className={g.detailRow} data-testid="growth-adlift-credibility">
              <span className={g.detailRowK}>因果可信度</span>
              <span className={g.detailRowV}>{credibilityText}</span>
            </div>
            <div className={g.detailRow}>
              <span className={g.detailRowK}>有效對照數</span>
              <span className={g.detailRowV}>
                {effectiveControls} 店（{(adlift.controlStoreIds ?? []).join(", ") || "無"}）
              </span>
            </div>
            <div className={g.detailRow}>
              <span className={g.detailRowK}>前趨勢 / Placebo</span>
              <span className={g.detailRowV}>
                {adlift.preTrendStatus ?? "—"} / {adlift.placeboStatus ?? "—"}
              </span>
            </div>
            {adlift.matchingBalance ? (
              <div className={g.detailRow}>
                <span className={g.detailRowK}>配對前後平衡</span>
                <span className={g.detailRowV}>
                  {adlift.matchingBalance.pre_revenue_gap_before ?? "—"} → {adlift.matchingBalance.pre_revenue_gap_after ?? "—"}
                </span>
              </div>
            ) : null}
            <div className={g.detailRow}>
              <span className={g.detailRowK}>增量營收 / 毛利</span>
              <span className={g.detailRowV}>
                NT${(adlift.incrementalRevenue ?? 0).toLocaleString()} / NT${(adlift.incrementalGrossMargin ?? 0).toLocaleString()}
              </span>
            </div>
            <div className={g.detailRow}>
              <span className={g.detailRowK}>iROMI / 建議</span>
              <span className={g.detailRowV}>
                {adlift.iromi ?? "—"} / {adlift.recommendation ?? "—"}
              </span>
            </div>
          </div>

          {effectiveControls <= 0 ? (
            <div className={g.outcomeWarning} role="status">
              <p>缺有效對照，不得宣稱有效因果效果。</p>
            </div>
          ) : null}
          {uncertaintyReasons.length > 0 ? (
            <div className={g.outcomeWarning} role="status">
              <p>未知事件不確定性：{uncertaintyReasons.join(", ")}</p>
            </div>
          ) : null}
          {excludedOrDegraded.length > 0 ? (
            <div className={g.detailStack} data-testid="growth-adlift-candidates">
              {excludedOrDegraded.map((c) => (
                <div className={g.detailRow} key={c.store_id}>
                  <span className={g.detailRowK}>
                    {c.store_id}（{c.status === "excluded" ? "排除" : "降級"}）
                  </span>
                  <span className={g.detailRowV}>{(c.reasons ?? []).join(", ") || "—"}</span>
                </div>
              ))}
            </div>
          ) : null}
        </>
      )}
      <p className={g.actionNote} data-testid="growth-adlift-simulation-notice">
        模擬資料（{adlift?.dataSource ?? "SIMULATED"}）· 未啟用自動 Bandit／RL · 不宣稱真實營運收益提升
      </p>
    </section>
  );
}

/**
 * Submit-for-approval + decide flow for DRAFT / PENDING_APPROVAL actions.
 * Submitting creates a Govern approval item; approving advances the Growth
 * state to APPROVED, rejecting returns it to DRAFT.
 */
function ApprovalFlowPanel({
  activeRoleId,
  item,
  governHref,
  onStatusChange,
}: {
  activeRoleId?: string | null;
  item: GrowthItem;
  governHref: string;
  onStatusChange: (status: GrowthStatus) => void;
}) {
  const [approvalId, setApprovalId] = useState<string | null>(item.approvalId ?? null);
  const growthStatus = item.status;
  const submitKey = useRef(newIdempotencyKey());
  const busyRef = useRef(false);
  const mountedRef = useRef(true);
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);
  const [busy, setBusy] = useState(false);
  const [apiError, setApiError] = useState<string | null>(null);

  const audit = (action: string, extra: Record<string, unknown>) => {
    console.log(
      `[Console Audit] ${JSON.stringify({ action, itemId: item.id, ...extra, timestamp: new Date().toISOString() })}`,
    );
  };

  const handleSubmit = async () => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setApiError(null);
    const result = await submitGrowthForApproval({ actionId: item.id, idempotencyKey: submitKey.current, roleId: activeRoleId });
    if (!mountedRef.current) return;
    busyRef.current = false;
    setBusy(false);
    if (!result) {
      setApiError("尚未確認送審結果，請重試以核對此草稿。");
      return;
    }
    setApprovalId(result.approval.id);
    onStatusChange(result.status as GrowthStatus);
    audit("SUBMIT_FOR_APPROVAL", { approvalId: result.approval.id, status: result.status });
  };

  return (
    <section className={g.actionPanel} data-testid="growth-approval-panel" data-growth-status={growthStatus}>
      {apiError ? (
        <div className={g.inlineError} role="alert" data-testid="growth-approval-error">
          <p>{apiError}</p>
        </div>
      ) : null}
      {approvalId || growthStatus === "PENDING_APPROVAL" ? (
        <>
          <div className={g.approvalReceipt} data-testid="growth-approval-created">
            <span className={g.mono}>{approvalId ?? "Govern approval"}</span>
            <span className={g.pendingBadge}>待核准</span>
            <Link href={governHref}>查看 →</Link>
          </div>
          <button type="button" className={g.primaryAction} disabled>
            等待核准
          </button>
          <p className={g.actionNote}>核准由營運主管／稽核於治理稽核處理，不在 Growth 內直接決策。</p>
        </>
      ) : (
        <>
          <button
            type="button"
            className={g.primaryAction}
            onClick={handleSubmit}
            disabled={busy || item.status !== "DRAFT"}
            data-testid="growth-submit-approval"
          >
            {busy ? "送審中…" : "送主管核准"}
          </button>
          <p className={g.actionNote}>送出後建立 Govern 核准項；伺服器成功回覆前不更新狀態。</p>
        </>
      )}
    </section>
  );
}

function LifecycleTransitionPanel({
  activeRoleId,
  item,
  onStatusChange,
}: {
  activeRoleId?: string | null;
  item: GrowthItem;
  onStatusChange: (status: GrowthStatus) => void;
}) {
  const transition = ({
    APPROVED: { target: "SCHEDULED", label: "排程上線" },
    SCHEDULED: { target: "RUNNING", label: "開始執行" },
    RUNNING: { target: "OBSERVING", label: "啟動觀察" },
    EXECUTED: { target: "OBSERVING", label: "啟動觀察" },
  } as Partial<Record<GrowthStatus, { target: GrowthStatus; label: string }>>)[item.status];
  const intentRef = useRef<{ signature: string; key: string } | null>(null);
  const busyRef = useRef(false);
  const mountedRef = useRef(true);
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);
  const [busy, setBusy] = useState(false);
  const [apiError, setApiError] = useState<string | null>(null);

  const handleTransition = async () => {
    if (!transition || busyRef.current) return;
    busyRef.current = true;
    const signature = JSON.stringify({ actionId: item.id, targetStatus: transition.target });
    if (intentRef.current?.signature !== signature) intentRef.current = { signature, key: newIdempotencyKey() };
    setBusy(true);
    setApiError(null);
    const result = await transitionGrowthAction({
      actionId: item.id,
      targetStatus: transition.target,
      idempotencyKey: intentRef.current.key,
      roleId: activeRoleId,
    });
    if (!mountedRef.current) return;
    busyRef.current = false;
    setBusy(false);
    if (!result) {
      setApiError("尚未確認生命週期更新結果，請重試以核對。");
      return;
    }
    onStatusChange(result.status);
  };

  return (
    <section className={g.actionPanel} data-testid="growth-transition-panel">
      {apiError ? <div className={g.inlineError} role="alert">{apiError}</div> : null}
      <button
        type="button"
        className={g.primaryAction}
        disabled={!transition || busy}
        onClick={handleTransition}
        data-testid="growth-transition-action"
      >
        {busy ? "更新中…" : transition?.label ?? "觀察中"}
      </button>
      <p className={g.actionNote}>
        {transition
          ? "狀態由伺服器生命週期閘門確認，成功後才更新畫面。"
          : "觀察窗進行中，期滿後由成效資料進入判定。"}
      </p>
    </section>
  );
}

function CloseoutPanel({
  activeRoleId,
  item,
  gate,
  href,
}: {
  activeRoleId?: string | null;
  item: GrowthItem;
  gate: CloseoutGate;
  href: (o: Record<string, string | undefined>) => string;
}) {
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isApproved, setIsApproved] = useState(false);
  const [apiError, setApiError] = useState<string | null>(null);
  const [isOpen, setIsOpen] = useState(false);
  const [rationale, setRationale] = useState("");
  const intent = useRef<{ signature: string; key: string } | null>(null);
  const blockClass = gate.canClose ? g.outcomeSuccess : g.outcomeWarning;

  const handleApprove = async () => {
    if (!gate.canClose || isSubmitting || isApproved || !rationale.trim()) return;
    setIsSubmitting(true);
    setApiError(null);

    const request = {
      actionId: item.id,
      outcome: gate.outcome,
      requiredAction: gate.requiredAction,
      observedLift: item.observedLift,
      evidenceLevel: item.evidenceLevel,
      rationale: rationale.trim(),
    };
    const signature = JSON.stringify(request);
    if (intent.current?.signature !== signature) {
      intent.current = { signature, key: newIdempotencyKey() };
    }
    try {
      const result = await writeGrowthOutcome({ ...request, idempotencyKey: intent.current.key, roleId: activeRoleId });
      if (result === null) {
        setApiError("暫時無法確認提交結果，請保留理由並重試相同判斷。");
        return;
      }
      if (result.actionId !== item.id || result.outcome !== gate.outcome) {
        setApiError("提交回應與目前活動判斷不符，請重新整理後確認。");
        return;
      }
      // Diagnostic only; the API remains the durable decision authority.
      console.log(`[Console Audit] ${JSON.stringify({
        action: "APPROVE_CLOSEOUT", itemId: item.id, decisionId: item.audit.decisionId,
        outcome: gate.outcome, requiredAction: gate.requiredAction,
        apiResult: { correlationId: result.correlationId }, timestamp: new Date().toISOString(),
      })}`);
      setIsApproved(true);
    } catch {
      setApiError("暫時無法確認提交結果，請保留理由並重試相同判斷。");
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <section
      className={g.actionPanel}
      data-testid="growth-closeout-panel"
    >
      {isApproved ? (
        <div className={g.outcomeSuccess} data-testid="growth-closeout-success">
          <p>成效判斷已提交，請重新整理活動確認最新狀態。</p>
          {apiError ? <p className={g.actionNote}>{apiError}</p> : null}
        </div>
      ) : (
        <div className={blockClass} data-testid="growth-closeout-gate" data-can-close={gate.canClose}>
          <p>{gate.reason}</p>
        </div>
      )}
      <div className={g.closeoutActions}>
        <button
          type="button"
          className={g.primaryAction}
          disabled={isSubmitting}
          onClick={() => setIsOpen(true)}
          data-testid="growth-outcome-open"
        >
          {isApproved ? "檢視已提交判斷" : "判斷成效"}
        </button>
        {gate.requiredAction !== "CLOSE" && !isApproved ? (
          <span className={g.secondaryAction} data-testid="growth-required-action">
            需先：{requiredActionLabel[gate.requiredAction]}
          </span>
        ) : null}
      </div>
      <p className={g.actionNote}>
        提交結案等待後端 decision_id，不做 optimistic update；無效活動不可直接結案（decision {item.audit.decisionId}）。
      </p>
      <p className={g.actionNote}>
        <Link className={g.inlineLink} href={href({ item: item.id })}>
          重新整理判定
        </Link>
      </p>
      {isOpen ? (
        <GrowthOutcomeDialog
          item={item} gate={gate} rationale={rationale} setRationale={setRationale}
          isSubmitting={isSubmitting} isSubmitted={isApproved} error={apiError}
          onSubmit={handleApprove} onClose={() => { if (!isSubmitting) setIsOpen(false); }}
        />
      ) : null}
    </section>
  );
}

function GrowthOutcomeDialog({
  item, gate, rationale, setRationale, isSubmitting, isSubmitted, error, onSubmit, onClose,
}: {
  item: GrowthItem; gate: CloseoutGate; rationale: string; setRationale: (value: string) => void;
  isSubmitting: boolean; isSubmitted: boolean; error: string | null;
  onSubmit: () => Promise<void>; onClose: () => void;
}) {
  const panelRef = useModalDialogBehavior({ onClose, dismissible: !isSubmitting });
  return (
    <div className={`${g.modalBackdrop} ${g.outcomeBackdrop}`} data-screen-label="Dialog Growth Outcome"
      data-testid="growth-outcome-modal" onMouseDown={(event) => { if (event.target === event.currentTarget && !isSubmitting) onClose(); }}>
      <div className={g.outcomeDialog} ref={panelRef} role="dialog" aria-modal="true" aria-labelledby="growth-outcome-title">
        <header className={g.outcomeDialogHeader} data-growth-item-id={item.id} title={item.id}>
          <h2 id="growth-outcome-title">活動成效判斷</h2>
          <button type="button" className={g.closeButton} aria-label="關閉活動成效判斷" onClick={onClose} disabled={isSubmitting}>×</button>
        </header>
        <div className={g.outcomeDialogBody}>
          <table className={g.outcomeMetrics} aria-label="活動成效指標">
            <thead><tr><th>指標</th><th>目標</th><th>實際</th><th>檢核</th></tr></thead>
            <tbody>
              <tr><th scope="row">營收增量</th><td>{formatLift(item.targetLift)}</td><td>{formatLift(item.observedLift)}</td><td>{item.observedLift === null ? "待觀測" : item.observedLift >= item.targetLift ? "達標" : "未達標"}</td></tr>
              <tr><th scope="row">證據等級</th><td>{CAUSAL_MIN_EVIDENCE}</td><td>{item.evidenceLevel ?? "未提供"}</td><td>{item.evidenceLevel && meetsCausalThreshold(item.evidenceLevel) ? "達標" : "不足"}</td></tr>
            </tbody>
          </table>
          <div className={gate.canClose ? g.outcomeSuccess : g.outcomeWarning}>
            <strong>{outcomeLabel[gate.outcome]}</strong><p>{gate.reason}</p>
            {!gate.canClose ? <p>需先：{requiredActionLabel[gate.requiredAction]}</p> : null}
          </div>
          <label className={g.outcomeReason} htmlFor="growth-outcome-rationale">
            判斷理由（寫入 Decision Log）
            <textarea id="growth-outcome-rationale" rows={2} data-autofocus value={rationale}
              onChange={(event) => setRationale(event.currentTarget.value)} readOnly={isSubmitting || isSubmitted}
              required aria-describedby="growth-outcome-reason-help" />
          </label>
          <p id="growth-outcome-reason-help" className={g.actionNote}>請說明本次判斷依據；成效與證據不足時仍不可直接結案。</p>
          {error ? <p className={g.outcomeWarning} role="alert">{error}</p> : null}
          {isSubmitted ? <p className={g.outcomeSuccess} role="status">成效判斷已提交。</p> : null}
        </div>
        <footer className={g.outcomeDialogActions}>
          <button type="button" className={g.secondaryAction} onClick={onClose} disabled={isSubmitting}>{isSubmitted ? "關閉" : "取消"}</button>
          <button type="button" className={g.primaryAction} data-testid="growth-close-button" onClick={onSubmit}
            disabled={!gate.canClose || !rationale.trim() || isSubmitting || isSubmitted}>
            {isSubmitting ? "提交中…" : isSubmitted ? "已送出" : "確認判斷並結案"}
          </button>
        </footer>
      </div>
    </div>
  );
}

const CHANNEL_OPTIONS = ["LINE 推播", "App 首頁", "店內告示", "店內告示＋App 價格頁"];

/**
 * Five-step Draft Builder (Package 10): 基本設定 → 客群／時段 → 預估效益 →
 * 風險／衝突 → 送核准.  Step 4 runs the server conflict gate; a blocked
 * (fail) gate disables submit and surfaces the server's actionable reasons.
 * Step 5 either creates a DRAFT or creates-and-submits it for approval, which
 * creates a Govern item and advances the Growth state.
 */
function GrowthBuilderModal({
  activeRoleId,
  initialForm,
  closeHref,
}: {
  activeRoleId?: string | null;
  initialForm: GrowthBuilderForm;
  closeHref: string;
}) {
  const router = useRouter();
  const fixturesAllowed = operatorFixturesAllowed();
  const [form, setForm] = useState<GrowthBuilderForm>(initialForm);
  const [step, setStep] = useState(1);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const busyRef = useRef(false);
  // A create/submit ACK that settles after this dialog unmounted (the operator
  // moved to another scope, dialog or workspace) must not update or navigate
  // the newer view; while mounted it returns to the dialog's current URL.
  const mountedRef = useRef(true);
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false; }; }, []);
  const closeHrefRef = useRef(closeHref);
  closeHrefRef.current = closeHref;
  const intentRef = useRef<{ signature: string; createKey: string; submitKey: string } | null>(null);
  const [createdDraft, setCreatedDraft] = useState<Awaited<ReturnType<typeof createGrowthDraft>>>(null);
  const [apiError, setApiError] = useState<string | null>(null);
  const [conflicts, setConflicts] = useState<ConflictCheck[] | null>(null);
  const [blocked, setBlocked] = useState(false);
  const [checking, setChecking] = useState(false);
  const close = () => { if (!busyRef.current) router.push(closeHrefRef.current); };
  const panelRef = useModalDialogBehavior({ onClose: close, dismissible: !isSubmitting });

  useEffect(() => {
    const panel = panelRef.current;
    const target = isSubmitting
      ? panel?.querySelector<HTMLElement>('[data-testid="growth-builder-submit-status"]')
      : panel?.querySelector<HTMLElement>(`[data-testid="growth-builder-step-${step}"] input, [data-testid="growth-builder-step-${step}"] select, [data-testid="growth-builder-step-${step}"] textarea`)
        ?? panel?.querySelector<HTMLElement>(`[data-testid="growth-builder-step-${step}"]`);
    target?.focus();
  }, [step, isSubmitting, panelRef]);

  const set = (patch: Partial<GrowthBuilderForm>) =>
    setForm((prev) => ({ ...prev, ...patch }));

  const runConflictCheck = async () => {
    setChecking(true);
    const result = await checkGrowthConflicts({
      kind: form.kind,
      store: form.store,
      observationWindow: form.observationWindow,
      channel: form.channel,
      budget: parseInt(form.budget, 10) || 0,
      roleId: activeRoleId,
    });
    setChecking(false);
    if (result) {
      setConflicts(result.checks);
      setBlocked(result.blocked);
    } else {
      setConflicts(null);
      setBlocked(!fixturesAllowed);
    }
  };

  const goNext = async () => {
    if (step === 1 && !form.name.trim()) {
      setApiError("請填寫活動名稱");
      return;
    }
    setApiError(null);
    if (step === 3) {
      await runConflictCheck();
    }
    setStep((s) => Math.min(5, s + 1));
  };

  const goPrev = () => {
    setApiError(null);
    setStep((s) => Math.max(1, s - 1));
  };

  const handleCreate = async (sendForApproval: boolean) => {
    if (busyRef.current || (sendForApproval && !createdDraft && (blocked || (!fixturesAllowed && conflicts === null)))) return;
    if (createdDraft && !sendForApproval) { close(); return; }
    busyRef.current = true;
    setIsSubmitting(true);
    setApiError(null);
    const payload = {
      name: form.name, segmentId: form.segmentId, sourceRecommendationId: form.sourceRecommendationId,
      ...(form.campaignId?.trim() ? { campaignId: form.campaignId.trim() } : {}),
      ...(form.adliftJobId?.trim() ? { adliftJobId: form.adliftJobId.trim() } : {}),
      ...(form.interventionId?.trim() ? { interventionId: form.interventionId.trim() } : {}),
      ...(form.adliftReportId?.trim() ? { adliftReportId: form.adliftReportId.trim() } : {}),
      ...(typeof form.adliftReportVersion === "number" ? { adliftReportVersion: form.adliftReportVersion } : {}),
      objective: form.objective, targetLift: parseFloat(form.targetLift) || 0, kind: form.kind,
      store: form.store, channel: form.channel, budget: parseInt(form.budget, 10) || 0,
      observationWindow: form.observationWindow, rationale: form.rationale, rollbackPlan: form.rollbackPlan,
    };
    const signature = JSON.stringify(payload);
    if (!intentRef.current || (!createdDraft && intentRef.current.signature !== signature)) {
      intentRef.current = { signature, createKey: newIdempotencyKey(), submitKey: newIdempotencyKey() };
    }
    const created = createdDraft ?? await createGrowthDraft({ ...payload, idempotencyKey: intentRef.current.createKey, roleId: activeRoleId });
    if (!created) {
      if (!mountedRef.current) return;
      setApiError("尚未確認草稿建立結果。輸入已保留，請重試相同內容以核對結果。");
      busyRef.current = false;
      setIsSubmitting(false);
      return;
    }
    if (mountedRef.current) setCreatedDraft(created);
    if (sendForApproval) {
      // The operator already authorized create-and-submit; leaving the dialog
      // neither cancels the submit nor rolls back the acknowledged create.
      const submitted = await submitGrowthForApproval({ actionId: created.id, idempotencyKey: intentRef.current.submitKey, roleId: activeRoleId });
      if (!mountedRef.current) return;
      if (!submitted) {
        setApiError(`草稿 ${created.id} 已建立，但送審尚未確認。可重試送核准，或保留此草稿稍後處理。`);
        busyRef.current = false;
        setIsSubmitting(false);
        return;
      }
    }
    if (!mountedRef.current) return;
    busyRef.current = false;
    setIsSubmitting(false);
    router.push(closeHrefRef.current);
  };

  return (
    <div
      className={`${g.modalBackdrop} ${g.builderBackdrop}`}
      data-screen-label="Dialog Growth Draft Builder"
      data-testid="growth-draft-modal"
    >
      <button type="button" onClick={close} disabled={isSubmitting}
        className={g.modalDismiss} aria-label="關閉建立草稿視窗" tabIndex={-1} />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="growth-draft-title"
        className={g.builderModal}
        data-step={step}
        ref={panelRef}
      >
        <div className={g.builderHeader}>
          <div>
            <h2 id="growth-draft-title">建立 Growth Action 草稿</h2>
            <p>類型：{growthKindLabel[form.kind]}</p>
          </div>
          <button
            type="button"
            onClick={close}
            disabled={isSubmitting}
            className={g.closeButton}
            aria-label="關閉"
            title="關閉"
            data-testid="growth-draft-close"
          >
            ×
          </button>
        </div>

        <ol className={g.builderSteps} data-testid="growth-builder-steps">
          {BUILDER_STEPS.map((label, i) => (
            <li
              key={label}
              className={[
                step === i + 1 ? g.builderStepCurrent : "",
                step > i + 1 ? g.builderStepDone : "",
              ].join(" ")}
            >
              <span>{step > i + 1 ? "✓" : i + 1}</span>
              <b>{label}</b>
            </li>
          ))}
        </ol>

        {apiError ? (
          <div className={g.formAlert} role="alert" data-testid="growth-draft-api-error">
            <p>{apiError}</p>
          </div>
        ) : null}

        <form className={g.builderForm} onSubmit={(event) => event.preventDefault()}>
          {step === 1 ? (
            <div data-testid="growth-builder-step-1">
              <label>
                活動名稱
                <input data-autofocus value={form.name} onChange={(e) => set({ name: e.target.value })} name="name" />
              </label>
              <label>
                門市
                <input value={form.store} onChange={(e) => set({ store: e.target.value })} name="store" />
              </label>
              <label>
                目標
                <input value={form.objective} onChange={(e) => set({ objective: e.target.value })} name="objective" />
              </label>
            </div>
          ) : null}

          {step === 2 ? (
            <div data-testid="growth-builder-step-2">
              <label>
                客群
                <input value={form.segmentId} onChange={(e) => set({ segmentId: e.target.value })} name="segmentId" />
              </label>
              <label>
                時窗
                <input
                  value={form.observationWindow}
                  onChange={(e) => set({ observationWindow: e.target.value })}
                  name="observationWindow"
                />
              </label>
              <label>
                通路
                <select value={form.channel} onChange={(e) => set({ channel: e.target.value })} name="channel">
                  {CHANNEL_OPTIONS.map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                AdLift Campaign ID（選填）
                <input
                  value={form.campaignId ?? ""}
                  onChange={(e) => set({ campaignId: e.target.value })}
                  name="campaignId"
                  placeholder="例如 camp-spring-1"
                />
              </label>
              <label>
                AdLift Job ID（選填）
                <input
                  value={form.adliftJobId ?? ""}
                  onChange={(e) => set({ adliftJobId: e.target.value })}
                  name="adliftJobId"
                  placeholder="例如 job-adlift-1"
                />
              </label>
              <label>
                Intervention ID（選填）
                <input
                  value={form.interventionId ?? ""}
                  onChange={(e) => set({ interventionId: e.target.value })}
                  name="interventionId"
                  placeholder="例如 int-adlift-1"
                />
              </label>
            </div>
          ) : null}

          {step === 3 ? (
            <div data-testid="growth-builder-step-3">
              <label>
                目標增量（P50，%）
                <input
                  value={form.targetLift}
                  onChange={(e) => set({ targetLift: e.target.value })}
                  inputMode="decimal"
                  name="targetLift"
                />
              </label>
              <label>
                預算（NT$）
                <input
                  value={form.budget}
                  onChange={(e) => set({ budget: e.target.value })}
                  inputMode="numeric"
                  name="budget"
                />
              </label>
              <label>
                回滾條件
                <textarea value={form.rollbackPlan} onChange={(e) => set({ rollbackPlan: e.target.value })} name="rollbackPlan" />
              </label>
            </div>
          ) : null}

          {step === 4 ? (
            <div data-testid="growth-builder-step-4" tabIndex={-1}>
              <p className={g.sectionHint}>
                伺服器衝突閘門檢查（重疊／PriceOps／預算／打擾／核准）；任一項為 fail 即不可送審。
              </p>
              {checking ? <p className={g.actionNote}>檢查中…</p> : null}
              <div
                data-testid="growth-conflict-panel"
                data-blocked={blocked}
                className={blocked ? g.conflictPanelBlocked : g.conflictPanel}
              >
                {conflicts === null ? (
                  <p className={g.actionNote}>
                    {fixturesAllowed
                      ? "尚未取得伺服器衝突結果；本機模式可先保存草稿。"
                      : "無法取得伺服器衝突結果；Production 已 fail closed，只能保存草稿，不能送審。"}
                  </p>
                ) : (
                  conflicts.map((c) => (
                    <div key={c.id} className={g.conflictRow} data-testid={`growth-conflict-${c.id}`}>
                      <Badge
                        label={c.label}
                        tone={conflictLevelTone[c.level]}
                        marker={c.level === "ok" ? "✓" : c.level === "fail" ? "✕" : "!"}
                      />
                      <span>{c.note}</span>
                    </div>
                  ))
                )}
              </div>
              {blocked ? (
                <p className={g.formAlert} data-testid="growth-conflict-blocked">
                  {conflicts === null
                    ? "衝突閘門不可用，Production 已停止送審。"
                    : "存在硬衝突，無法送審；請回上一步調整時段／門市後重新檢查。"}
                </p>
              ) : null}
            </div>
          ) : null}

          {step === 5 ? (
            <div data-testid="growth-builder-step-5" tabIndex={-1}>
              <div className={g.summaryHeading}>DRAFT SUMMARY</div>
              <dl className={g.builderSummary}>
                <dt>活動名稱</dt>
                <dd>{form.name}</dd>
                <dt>類型</dt>
                <dd>{growthKindLabel[form.kind]}</dd>
                <dt>門市</dt>
                <dd>{form.store}</dd>
                <dt>時窗</dt>
                <dd>{form.observationWindow}</dd>
                <dt>通路</dt>
                <dd>{form.channel}</dd>
                <dt>目標增量</dt>
                <dd>{form.targetLift}%</dd>
                <dt>預算</dt>
                <dd>NT${form.budget}</dd>
                {form.campaignId?.trim() || form.adliftJobId?.trim() || form.interventionId?.trim() ? (
                  <>
                    <dt>AdLift 綁定</dt>
                    <dd>
                      {form.campaignId?.trim() || "—"} / {form.adliftJobId?.trim() || "—"} / {form.interventionId?.trim() || "—"}
                    </dd>
                  </>
                ) : null}
              </dl>
              <p className={g.summaryNote}>
                建立後 status = <strong>Draft</strong>。「建立並送核准」會建立 Govern 核准請求；
                核准通過後才能排程上線，PriceOps 必須附回滾條件。
              </p>
            </div>
          ) : null}

          <div className={g.builderFooter}>
            {step > 1 ? (
              <button type="button" className={g.secondaryAction} onClick={goPrev} disabled={isSubmitting || checking || !!createdDraft} data-testid="growth-builder-prev">
                ← 上一步
              </button>
            ) : (
              <button type="button" onClick={close} className={g.secondaryAction}>
                取消
              </button>
            )}
            {step < 5 ? (
              <button type="button" className={g.primaryAction} onClick={goNext} disabled={checking} data-testid="growth-builder-next">
                下一步 →
              </button>
            ) : (
              <>
                <button
                  type="button"
                  className={g.secondaryAction}
                  onClick={() => handleCreate(false)}
                  disabled={isSubmitting}
                  data-testid="growth-draft-submit"
                >
                  {createdDraft ? "保留草稿" : isSubmitting ? "建立中…" : "建立草稿"}
                </button>
                <button
                  type="button"
                  className={g.primaryAction}
                  onClick={() => handleCreate(true)}
                  disabled={isSubmitting || (!createdDraft && (blocked || (!fixturesAllowed && conflicts === null)))}
                  data-testid="growth-draft-submit-approval"
                >
                  {isSubmitting ? "送審中…" : createdDraft ? "重試送核准" : "建立並送核准"}
                </button>
              </>
            )}
          </div>
        </form>
        {isSubmitting ? <p className={g.builderNote} role="status" tabIndex={0} data-testid="growth-builder-submit-status">{createdDraft ? "正在送出核准請求，請等待伺服器回應。" : "正在提交草稿，請等待伺服器回應。"}</p> : null}
        <p className={g.builderNote}>
          建立草稿僅產生 DRAFT，不自動執行；送審核准（建立 Govern 核准項）後才進入生命週期。
        </p>
      </div>
    </div>
  );
}

function readParam(value: string | string[] | undefined): string | undefined {
  return Array.isArray(value) ? value[0] : value;
}

// ODP-OC-R5-002: Static screen labels mapping for CI verification
// data-screen-label="Dialog Growth Draft Builder"
// data-screen-label="Dialog Growth Outcome"
// data-screen-label="Growth PriceOps"
// data-screen-label="Growth 建立入口"
// data-screen-label="Growth 會員分群"
