"use client";

import { recordedMapFreshness } from "./heatZoneRecordedEvidence";

import { useMemo, type ReactNode } from "react";
import dynamic from "next/dynamic";
import type { OperatorRoleId } from "../navigation";
import type { Candidate, Listing, OperatorHeatZone } from "../types";
import type {
  NetworkFindAreasLens,
  NetworkFindAreasViewModel,
  NetworkFindAreasZoneViewModel,
} from "../networkFindAreasViewModel";
import type { HeatZoneLensScore, HeatZoneMapProps } from "./HeatZoneMap";
import {
  OPERATOR_MAP_FRESHNESS,
  operatorCandidateToMapSite,
  operatorHeatZoneToMapZone,
  operatorListingToMapListing,
} from "./heatZoneMapAdapters";
import { GeocoderSearchPanel } from "./geocoder";
import type {
  CandidateAssessment,
  GeocodeAuditEvent,
  GeocodeCandidate,
  GeocodeProvenanceRecord,
  GeocoderApiError,
  searchAddress,
} from "./geocoder";
import { canSearchAddress, canSelectGeocodeCandidate } from "./geocoder/geocoderPermissions";
import type {
  CandidateSite as MapCandidateSite,
  HeatZone as MapHeatZone,
  Listing as MapListing,
} from "./mapTypes";
import styles from "./findAreasPanel.module.css";

// The map stack (deck.gl + maplibre-gl + h3-js) is by far the heaviest thing on
// the operator surface. It is only ever rendered inside the Find Areas tab, so
// it is loaded as its own chunk instead of being charged to the first load of
// every /operator and /intake request. `ssr: false` is correct here as well:
// HeatZoneMap builds the maplibre instance in an effect against a real DOM node,
// so the server render only ever produced an empty container.
const HeatZoneMap = dynamic<HeatZoneMapProps>(
  () => import("./HeatZoneMap").then((mod) => mod.HeatZoneMap),
  {
    ssr: false,
    loading: function HeatZoneMapLoading() {
      return (
        <div aria-live="polite" className={styles.mapLoading} data-testid="heat-zone-map-loading" role="status">
          HeatZone 地圖載入中…
        </div>
      );
    },
  },
);

// Only the layers Package 10 draws on this screen: zones, listings, candidates
// and the zone labels. Confidence has its own lens, so its overlay and the risk
// outline stay off here instead of muddying the lens colours.
const FIND_AREAS_MAP_LAYERS = "h3,listings,candidates,freshness";

const ZONE_NAME_SUFFIX = /(生活圈|商圈|住宅圈|學區|副都心)$/;

export type PersistedGeocodeCandidateView = {
  candidateId: string;
  heatZoneId: string;
  address: string;
  latitude: number;
  longitude: number;
  version: number;
  provenance: GeocodeProvenanceRecord;
};

export type FindAreasPanelProps = {
  activeRoleId: OperatorRoleId;
  fixturesAllowed: boolean;
  viewModel: NetworkFindAreasViewModel;
  selectedZone: NetworkFindAreasZoneViewModel | null;
  effectiveLens: NetworkFindAreasLens;
  isSelectedTracked: boolean;
  heatZones: OperatorHeatZone[];
  listings: Listing[];
  candidates: Candidate[];
  /** Whether the active role may submit a listing URL (intake `submit`). */
  canAddListing: boolean;
  onSelectZone: (zone: NetworkFindAreasZoneViewModel) => void;
  onChangeLens: (lens: NetworkFindAreasLens) => void;
  onToggleTracked: () => void;
  onSourceListings: () => void;
  onAddListingFromUrl: () => void;
  onOpenSurvey?: (targetId: string) => void;
  onOpenListingSearch?: () => void;
  onOpenAreaPlanning?: () => void;
  geocoderSearchImpl?: typeof searchAddress;
  geocoderConfigured?: boolean;
  geocodeSubmitting?: boolean;
  geocodePersistError?: GeocoderApiError | null;
  /** Identity of the adoption already saved in this context; disables a repeat confirm. */
  geocodeAdoptedIdentity?: string | null;
  persistedGeocodeCandidates?: ReadonlyArray<PersistedGeocodeCandidateView>;
  persistedRejectionReceipt?: GeocodeProvenanceRecord | null;
  selectedCandidateId?: string | null;
  onAdoptGeocode?: (selection: {
    candidate: GeocodeCandidate;
    assessment: CandidateAssessment;
    audit: GeocodeAuditEvent;
  }) => void;
  onRejectGeocode?: (audit: GeocodeAuditEvent) => void;
  onCancelGeocodeSelection?: () => void;
  onSelectCandidate?: (candidateId: string) => void;
  onOpenCandidateWorkflow?: (candidateId: string, tab: "candidates" | "compare") => void;
  activeFindAreasView?: "map" | "market-intelligence";
  onChangeFindAreasView?: (view: "map" | "market-intelligence") => void;
  marketIntelligenceSlot?: ReactNode;
};

export function FindAreasPanel({
  activeRoleId,
  canAddListing,
  candidates,
  effectiveLens,
  fixturesAllowed,
  heatZones,
  isSelectedTracked,
  listings,
  onAddListingFromUrl,
  onChangeLens,
  onSelectZone,
  onSourceListings,
  onOpenSurvey,
  onOpenListingSearch,
  onOpenAreaPlanning,
  onToggleTracked,
  selectedZone,
  viewModel,
  geocoderSearchImpl,
  geocoderConfigured,
  geocodeSubmitting = false,
  geocodePersistError = null,
  geocodeAdoptedIdentity = null,
  persistedGeocodeCandidates = [],
  persistedRejectionReceipt = null,
  selectedCandidateId = null,
  onAdoptGeocode,
  onRejectGeocode,
  onCancelGeocodeSelection,
  onSelectCandidate,
  onOpenCandidateWorkflow,
  activeFindAreasView = "map",
  onChangeFindAreasView,
  marketIntelligenceSlot,
}: FindAreasPanelProps) {
  const fixtureMap = fixturesAllowed && !heatZones.some((zone) => zone.recordedMap);
  const mapZones = useMemo<MapHeatZone[]>(
    () => fixturesAllowed ? heatZones.map((zone) => operatorHeatZoneToMapZone(zone, fixtureMap))
      : heatZones.flatMap((zone) => {
        const recorded = zone.recordedMap;
        return recorded ? [recorded] : [];
      }),
    [fixturesAllowed, heatZones],
  );
  const mapFreshness = useMemo(() => fixtureMap ? OPERATOR_MAP_FRESHNESS
    : recordedMapFreshness(mapZones), [fixtureMap, mapZones]);
  const mapListings = useMemo<MapListing[]>(
    () => listings.map((l, i) => operatorListingToMapListing(l, heatZones, i, fixturesAllowed)),
    [listings, heatZones, fixturesAllowed],
  );
  const mapCandidates = useMemo<MapCandidateSite[]>(
    () => candidates.map(operatorCandidateToMapSite),
    [candidates],
  );
  const lensScores = useMemo<HeatZoneLensScore[]>(
    () =>
      viewModel.zones.map((zone) => ({
        id: zone.id,
        label: zone.label.replace(ZONE_NAME_SUFFIX, ""),
        points: zone.lensPoints,
      })),
    [viewModel.zones],
  );
  const selectedMapZoneId = selectedZone?.id ?? heatZones[0]?.id ?? "";
  const lensName = viewModel.lenses.find((lens) => lens.id === effectiveLens)?.label ?? effectiveLens;

  const activePersistedGeocode = useMemo(() => {
    if (selectedCandidateId) {
      const exact = persistedGeocodeCandidates.find((item) => item.candidateId === selectedCandidateId);
      if (exact) return exact;
    }
    if (selectedZone) {
      const inZone = persistedGeocodeCandidates.find((item) => item.heatZoneId === selectedZone.id);
      if (inZone) return inZone;
    }
    return persistedGeocodeCandidates[0] ?? null;
  }, [persistedGeocodeCandidates, selectedCandidateId, selectedZone]);

  return (
    <div className={styles.panel} data-screen-label="Network 找區域" data-testid="network-panel-find-areas" role="tabpanel">
      <div className={styles.side}>
        <section className={styles.card} aria-labelledby="find-areas-lens-title">
          <h3 className={styles.cardKicker} id="find-areas-lens-title">
            LENS · 分數越高越有利
          </h3>
          <div className={styles.lensList} data-testid="find-areas-lens-list">
            {viewModel.lenses.map((lens) => (
              <button
                aria-pressed={effectiveLens === lens.id}
                className={styles.lensButton}
                key={lens.id}
                onClick={() => onChangeLens(lens.id)}
                title={lens.description}
                type="button"
              >
                {lens.label}
              </button>
            ))}
          </div>
        </section>
        {onChangeFindAreasView ? (
          <section className={styles.card} aria-labelledby="find-areas-view-title">
            <h3 className={styles.cardKicker} id="find-areas-view-title">
              檢視
            </h3>
            <div
              aria-label="找區域檢視切換"
              className={styles.lensList}
              data-testid="network-find-areas-view-toggle"
              role="group"
            >
              <button
                aria-pressed={activeFindAreasView === "map"}
                className={styles.lensButton}
                data-testid="find-areas-view-map"
                onClick={() => onChangeFindAreasView("map")}
                type="button"
              >
                地圖／熱區
              </button>
              <button
                aria-pressed={activeFindAreasView === "market-intelligence"}
                className={styles.lensButton}
                data-testid="find-areas-view-market-intelligence"
                onClick={() => onChangeFindAreasView("market-intelligence")}
                type="button"
              >
                市場資料
              </button>
            </div>
          </section>
        ) : null}
        <section className={`${styles.card} ${styles.legend}`} aria-labelledby="find-areas-legend-title">
          <h3 className={styles.cardKicker} id="find-areas-legend-title">
            圖例
          </h3>
          <ul>
            <li>
              <i className={styles.swatchHigh} aria-hidden="true" />
              HeatZone ≥ 80
            </li>
            <li>
              <i className={styles.swatchMid} aria-hidden="true" />
              HeatZone 70–79
            </li>
            <li>
              <i className={styles.swatchWatch} aria-hidden="true" />
              HeatZone 60–69
            </li>
            <li>
              <i className={styles.swatchLow} aria-hidden="true" />
              HeatZone &lt; 60
            </li>
            <li>
              <i className={styles.dotListing} aria-hidden="true" />
              物件
            </li>
            <li>
              <i className={styles.dotCandidate} aria-hidden="true" />
              候選點
            </li>
            <li>
              <i className={styles.dotBlocked} aria-hidden="true" />
              候選點（缺資料）
            </li>
          </ul>
        </section>
      </div>

      <div className={styles.center}>
        {activeFindAreasView === "market-intelligence" && marketIntelligenceSlot ? (
          <div data-testid="find-areas-market-intelligence-slot">
            {marketIntelligenceSlot}
          </div>
        ) : (
          <div className={styles.mapFrame} data-testid="find-areas-map-frame">
            {!fixturesAllowed && heatZones.some((zone) => !zone.recordedMap || zone.recordedMap.geometry === null || zone.recordedMap.centroid === null) ? (
              <p data-testid="find-areas-map-geometry-unavailable" role="status">
                地圖 geometry 尚未可用；列表仍可用於審查。
              </p>
            ) : null}
            <HeatZoneMap
              caption={`HeatZone Lens：${lensName}`}
              candidates={mapCandidates}
              dataSource={fixtureMap ? "fixture" : "api"}
              freshness={mapFreshness}
              layerQuery={FIND_AREAS_MAP_LAYERS}
              lensScores={lensScores}
              listings={mapListings}
              productionMode={!fixturesAllowed}
              selectedCandidateId={selectedCandidateId}
              selectedZoneId={selectedMapZoneId}
              zones={mapZones}
            />
          </div>
        )}

        <section className={styles.tray} aria-labelledby="find-areas-tray-title">
          <div className={styles.trayHeading}>
            <h3 id="find-areas-tray-title">推薦找點區域</h3>
            <span>依「{lensName}」排序</span>
          </div>
          <div className={styles.trayGrid} data-testid="find-areas-tray">
            {viewModel.rankedZones.map((zone) => (
              <button
                aria-current={selectedZone?.id === zone.id ? "true" : undefined}
                aria-label={`${zone.label} ${zone.lensPoints === null ? "未評估" : `${zone.lensPoints} 分`}`}
                className={styles.trayCard}
                data-zone-id={zone.id}
                key={zone.id}
                onClick={() => onSelectZone(zone)}
                title={zone.id}
                type="button"
              >
                <span className={styles.trayCardTop}>
                  <strong>{zone.label}</strong>
                  <span className={zone.lensPoints === null ? undefined : styles.score} data-tier={zone.lensTier ?? undefined}>
                    {zone.lensPoints ?? "未評估"}
                  </span>
                </span>
                <span className={styles.trayMeta}>
                  物件 {zone.availableListingCount} · {zone.rentBand}
                </span>
                <span className={styles.traySub}>
                  候選點 {zone.candidateCount}
                </span>
              </button>
            ))}
          </div>
        </section>

        {/*
          Address search is backed by the canonical NetworkListings geocode
          search & adoption endpoints (UX-SCR-EXP-001 / W11). Receipts are
          rendered strictly from server-persisted candidate provenance or
          audited rejection receipts — never from local-only React state.
        */}
        <div className={styles.geocoder}>
          <GeocoderSearchPanel
            actorRoleId={activeRoleId}
            canSearch={canSearchAddress(activeRoleId)}
            canSelect={canSelectGeocodeCandidate(activeRoleId)}
            configuredOverride={geocoderConfigured}
            onAudit={(event) => {
              if (event.action === "search_rejected") {
                onRejectGeocode?.(event);
              }
            }}
            onCancelSelection={onCancelGeocodeSelection}
            onSelect={(selection) => {
              onAdoptGeocode?.(selection);
            }}
            persistError={geocodePersistError}
            adoptedIdentity={geocodeAdoptedIdentity}
            persistedAddress={activePersistedGeocode?.address ?? null}
            searchImpl={geocoderSearchImpl}
            submitting={geocodeSubmitting}
          />
          {activePersistedGeocode ? (
            <PersistedGeocodeReceipt
              record={activePersistedGeocode}
              onFocusMap={onSelectCandidate ? () => onSelectCandidate(activePersistedGeocode.candidateId) : undefined}
              onOpenCandidates={
                onOpenCandidateWorkflow
                  ? () => onOpenCandidateWorkflow(activePersistedGeocode.candidateId, "candidates")
                  : undefined
              }
              onOpenCompare={
                onOpenCandidateWorkflow
                  ? () => onOpenCandidateWorkflow(activePersistedGeocode.candidateId, "compare")
                  : undefined
              }
              onOpenMarketIntelligence={
                onChangeFindAreasView ? () => onChangeFindAreasView("market-intelligence") : undefined
              }
            />
          ) : persistedRejectionReceipt ? (
            <PersistedRejectionReceipt receipt={persistedRejectionReceipt} />
          ) : null}
        </div>
      </div>

      <article className={styles.detail} aria-labelledby="find-areas-detail-title" data-testid="find-areas-zone-detail">
        {selectedZone ? (
          <>
            <header>
              <div className={styles.detailTitleRow}>
                <h3 id="find-areas-detail-title">{selectedZone.label}</h3>
                {isSelectedTracked ? <span className={styles.trackedPill}>追蹤中</span> : null}
                <span
                  aria-label={`${lensName} ${selectedZone.lensPoints === null ? "未評估" : `${selectedZone.lensPoints} 分`}`}
                  className={selectedZone.lensPoints === null ? undefined : styles.bigScore}
                  data-testid="find-areas-zone-score"
                  data-tier={selectedZone.lensTier ?? "unknown"}
                >
                  {selectedZone.lensPoints ?? "未評估"}
                </span>
              </div>
              <p className={styles.detailSub} data-detail-zone-id={selectedZone.id} title={selectedZone.id}>
                HeatZone 綜合 {selectedZone.overallPoints ?? "未評估"} · Lens：{lensName}
              </p>
            </header>

            <dl className={styles.kvTable} data-testid="find-areas-zone-facts">
              {selectedZone.detailRows.map((row) => (
                <div key={row.key}>
                  <dt>{row.label}</dt>
                  <dd>{row.value}</dd>
                </div>
              ))}
            </dl>

            <section className={styles.bullets} data-tone="why" aria-labelledby="find-areas-why-title">
              <h4 id="find-areas-why-title">為什麼是這一區</h4>
              <ul>
                {selectedZone.reasons.map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            </section>

            <section className={styles.bullets} data-tone="risk" aria-labelledby="find-areas-risk-title">
              <h4 id="find-areas-risk-title">主要風險</h4>
              <ul>
                {selectedZone.risks.map((risk) => (
                  <li key={risk}>{risk}</li>
                ))}
              </ul>
            </section>

            <p className={styles.nextBox}>
              <span>下一步</span>
              {selectedZone.nextStep}
            </p>

            <div className={styles.actions} data-testid="find-areas-zone-actions">
              <button className={styles.primaryAction} onClick={onSourceListings} type="button">
                查看本區物件（{selectedZone.availableListingCount}）
              </button>
              <button
                className={styles.secondaryAction}
                disabled={!canAddListing}
                onClick={onAddListingFromUrl}
                title={canAddListing ? undefined : "目前角色沒有新增物件權限"}
                type="button"
              >
                ＋ 從網址新增物件（帶入本區）
              </button>
              <button
                aria-pressed={isSelectedTracked}
                className={styles.secondaryAction}
                onClick={onToggleTracked}
                type="button"
              >
                {isSelectedTracked ? "✓ 已追蹤（點擊移除）" : "加入追蹤"}
              </button>
              <button className={styles.secondaryAction} disabled={!onOpenSurvey}
                title={onOpenSurvey ? undefined : "熱區任務服務未接通"}
                onClick={() => onOpenSurvey?.(selectedZone.id)} type="button">指派找點任務</button>
              <button className={styles.secondaryAction} disabled={!onOpenListingSearch}
                onClick={onOpenListingSearch}
                title={onOpenListingSearch ? undefined : "目前無法建立物件搜尋條件"} type="button">
                建立物件搜尋條件
              </button>
              <button className={styles.secondaryAction} disabled={!onOpenAreaPlanning}
                onClick={onOpenAreaPlanning}
                title={onOpenAreaPlanning ? undefined : "目前無法加入季度展店計畫"} type="button">
                加入季度展店計畫
              </button>
            </div>
          </>
        ) : (
          <div className={styles.empty}>尚無 HeatZone 資料</div>
        )}
      </article>
    </div>
  );
}

function PersistedGeocodeReceipt({
  record,
  onFocusMap,
  onOpenCandidates,
  onOpenCompare,
  onOpenMarketIntelligence,
}: {
  record: PersistedGeocodeCandidateView;
  onFocusMap?: () => void;
  onOpenCandidates?: () => void;
  onOpenCompare?: () => void;
  onOpenMarketIntelligence?: () => void;
}) {
  const { provenance } = record;
  return (
    <div className={styles.geocodeReceipt} data-testid="find-areas-geocode-receipt" role="status">
      <strong>
        {provenance.manualOverride || provenance.action === "low_confidence_override"
          ? "已保存（人工覆核）"
          : "已保存"}
      </strong>
      <span>候選點 {record.candidateId} · v{record.version}</span>
      <span>{record.address || provenance.addressRaw}</span>
      <span>
        {record.latitude.toFixed(6)}, {record.longitude.toFixed(6)} ·
        精度 {provenance.precision || "未提供"} · 來源 {provenance.provider || "未提供"}
      </span>
      {provenance.flags.length > 0 ? <span>品質旗標 {provenance.flags.join("、")}</span> : null}
      {provenance.reviewReason ? <span>覆核理由 {provenance.reviewReason}</span> : null}
      <span>
        操作者 {provenance.actorRoleId} · {provenance.adoptedAt}
        {provenance.correlationId ? ` · correlation_id ${provenance.correlationId}` : ""}
      </span>
      <div>
        {onFocusMap ? (
          <button className={styles.secondaryAction} onClick={onFocusMap} type="button">
            在地圖標記
          </button>
        ) : null}
        {onOpenCandidates ? (
          <button className={styles.secondaryAction} onClick={onOpenCandidates} type="button">
            查看候選點
          </button>
        ) : null}
        {onOpenCompare ? (
          <button className={styles.secondaryAction} onClick={onOpenCompare} type="button">
            加入比較
          </button>
        ) : null}
        {onOpenMarketIntelligence ? (
          <button className={styles.secondaryAction} onClick={onOpenMarketIntelligence} type="button">
            查看市場資料
          </button>
        ) : null}
      </div>
    </div>
  );
}

function PersistedRejectionReceipt({ receipt }: { receipt: GeocodeProvenanceRecord }) {
  return (
    <div className={styles.geocodeReceipt} data-testid="find-areas-geocode-receipt" role="status">
      <strong>已記錄為無法定位</strong>
      <span>{receipt.addressRaw}</span>
      <span>未取得座標；後續流程不會有推估位置。</span>
      {receipt.reviewReason ? <span>覆核理由 {receipt.reviewReason}</span> : null}
      <span>
        操作者 {receipt.actorRoleId} · {receipt.adoptedAt}
        {receipt.correlationId ? ` · correlation_id ${receipt.correlationId}` : ""}
      </span>
    </div>
  );
}
