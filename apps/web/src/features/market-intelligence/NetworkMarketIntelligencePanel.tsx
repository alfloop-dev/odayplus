"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { OperatorRoleId } from "../../../features/operator/navigation";
import { operatorSecurityHeaders } from "../../../features/operator/operatorSecurityHeaders";
import { OperatorDataUnavailableGate } from "../../../features/operator/OperatorDataUnavailableGate";
import type { OperatorLoadFailure } from "../../../features/operator/operatorDataMode";
import type { Candidate, OperatorHeatZone } from "../../../features/operator/types";
import {
  extractMarketIntelligenceDataVersion,
  fetchCandidateCompareBff,
  fetchMarketCoverageBff,
  fetchSiteEvidenceBff,
  type CandidateCompareResult,
  type CoverageQuery,
  type CoverageSurface,
  type MarketIntelligenceDataVersion,
  type SiteEvidenceChain,
} from "./bffClient";
import { asRecord, displayValue, stringList } from "./presentation";

export type NetworkMarketIntelligencePanelProps = {
  activeRoleId: OperatorRoleId;
  contextKey: string;
  filters: CoverageQuery;
  siteId?: string;
  siteIds: string[];
  selectedZoneId: string | null;
  selectedCandidateId: string | null;
  heatZones: OperatorHeatZone[];
  candidates: Candidate[];
  fetchImpl?: typeof fetch;
  createReadGuard?: () => () => Promise<boolean>;
  onSelectZone: (zoneIdOrH3: string) => void;
  onOpenCandidate: (candidateId: string) => void;
  onOpenCompare: (candidateIds: string[]) => void;
  onSwitchToMap: () => void;
};

type SectionState<T> = {
  status: "idle" | "loading" | "ready" | "error";
  data: T | null;
  failure: OperatorLoadFailure | null;
};

const EMPTY_SECTION = { status: "idle" as const, data: null, failure: null };

/** Nothing has been read yet, so the section must not claim an empty result. */
function isPending(section: SectionState<unknown>): boolean {
  return section.status === "idle" || section.status === "loading";
}

export function NetworkMarketIntelligencePanel({
  activeRoleId,
  contextKey,
  filters,
  siteId,
  siteIds,
  selectedZoneId,
  selectedCandidateId,
  heatZones,
  candidates,
  fetchImpl = fetch,
  createReadGuard,
  onSelectZone,
  onOpenCandidate,
  onOpenCompare,
  onSwitchToMap,
}: NetworkMarketIntelligencePanelProps) {
  const effectiveSiteId = siteId || selectedCandidateId || undefined;
  const effectiveSiteIds = useMemo(() => {
    const combined = siteIds.length > 0 ? siteIds : effectiveSiteId ? [effectiveSiteId] : [];
    return Array.from(new Set(combined));
  }, [effectiveSiteId, siteIds]);

  const effectiveFilters = useMemo<CoverageQuery>(() => {
    if (filters.h3_index) return filters;
    const matchedZone = heatZones.find((zone) => zone.id === selectedZoneId);
    const zoneH3 = matchedZone?.recordedMap?.h3;
    return zoneH3 ? { ...filters, h3_index: zoneH3 } : filters;
  }, [filters, heatZones, selectedZoneId]);

  const filtersKey = useMemo(() => JSON.stringify(effectiveFilters), [effectiveFilters]);
  const siteIdsKey = effectiveSiteIds.join(",");
  const scopeToken = `${contextKey}|${filtersKey}|${effectiveSiteId ?? ""}|${siteIdsKey}`;
  const activeScopeRef = useRef(scopeToken);
  activeScopeRef.current = scopeToken;

  const [renderedContextKey, setRenderedContextKey] = useState(contextKey);
  const [coverageState, setCoverageState] = useState<SectionState<CoverageSurface>>(EMPTY_SECTION);
  const [evidenceState, setEvidenceState] = useState<SectionState<SiteEvidenceChain>>(EMPTY_SECTION);
  const [compareState, setCompareState] = useState<SectionState<CandidateCompareResult>>(EMPTY_SECTION);

  // Clear stale tenant/account data synchronously on context switch before any async read.
  const contextChanged = renderedContextKey !== contextKey;
  useEffect(() => {
    if (renderedContextKey !== contextKey) {
      setRenderedContextKey(contextKey);
      setCoverageState({ status: "loading", data: null, failure: null });
      setEvidenceState(EMPTY_SECTION);
      setCompareState(EMPTY_SECTION);
    }
  }, [contextKey, renderedContextKey]);

  const effectiveFiltersRef = useRef(effectiveFilters);
  effectiveFiltersRef.current = effectiveFilters;
  const effectiveSiteIdsRef = useRef(effectiveSiteIds);
  effectiveSiteIdsRef.current = effectiveSiteIds;
  const readGuardRef = useRef(createReadGuard);
  readGuardRef.current = createReadGuard;

  useEffect(() => {
    let alive = true;
    const capturedScope = scopeToken;
    const parentGuard = readGuardRef.current?.();
    const sessionGuard = async () =>
      alive && activeScopeRef.current === capturedScope && (!parentGuard || (await parentGuard()));
    const headers = operatorSecurityHeaders(activeRoleId);
    const currentFilters = effectiveFiltersRef.current;
    const currentSiteIds = effectiveSiteIdsRef.current;

    setCoverageState({ status: "loading", data: null, failure: null });
    void fetchMarketCoverageBff(currentFilters, {
      headers,
      fetchImpl,
      sessionGuard,
    }).then((result) => {
      if (!alive || activeScopeRef.current !== capturedScope) return;
      if (result.ok) {
        setCoverageState({ status: "ready", data: result.value, failure: null });
      } else if ("failure" in result) {
        setCoverageState({ status: "error", data: null, failure: result.failure });
      }
    });

    if (effectiveSiteId) {
      setEvidenceState({ status: "loading", data: null, failure: null });
      void fetchSiteEvidenceBff(effectiveSiteId, {
        headers,
        fetchImpl,
        sessionGuard,
      }).then((result) => {
        if (!alive || activeScopeRef.current !== capturedScope) return;
        if (result.ok) {
          setEvidenceState({ status: "ready", data: result.value, failure: null });
        } else if ("failure" in result) {
          setEvidenceState({ status: "error", data: null, failure: result.failure });
        }
      });
    } else {
      setEvidenceState(EMPTY_SECTION);
    }

    if (currentSiteIds.length > 0) {
      setCompareState({ status: "loading", data: null, failure: null });
      void fetchCandidateCompareBff(currentSiteIds, {
        headers,
        fetchImpl,
        sessionGuard,
      }).then((result) => {
        if (!alive || activeScopeRef.current !== capturedScope) return;
        if (result.ok) {
          setCompareState({ status: "ready", data: result.value, failure: null });
        } else if ("failure" in result) {
          setCompareState({ status: "error", data: null, failure: result.failure });
        }
      });
    } else {
      setCompareState(EMPTY_SECTION);
    }

    return () => {
      alive = false;
    };
  }, [activeRoleId, effectiveSiteId, fetchImpl, scopeToken]);

  const activeCoverage = contextChanged ? null : coverageState.data;
  const activeEvidence = contextChanged ? null : evidenceState.data;
  const activeCompare = contextChanged ? null : compareState.data;

  const dataVersion: MarketIntelligenceDataVersion = useMemo(
    () => extractMarketIntelligenceDataVersion(activeCoverage, activeEvidence),
    [activeCoverage, activeEvidence],
  );

  const coverageFailure = contextChanged ? null : coverageState.failure;
  const evidenceFailure = contextChanged ? null : evidenceState.failure;
  const compareFailure = contextChanged ? null : compareState.failure;

  const knownCandidateIds = useMemo(() => new Set(candidates.map((c) => c.id)), [candidates]);

  return (
    <section
      aria-labelledby="market-intelligence-heading"
      data-context-key={contextKey}
      data-testid="market-intelligence-panel"
    >
      <header>
        <h2 id="market-intelligence-heading">Market Intelligence</h2>
        <p data-testid="market-intelligence-data-version">
          發布版本：{dataVersion.versionLabel ?? dataVersion.surfaceId ?? "未提供"} · 就緒狀態：
          {dataVersion.readiness ?? "未知"}
          {dataVersion.periodGrain ? ` · 週期：${dataVersion.periodGrain}` : ""}
          {dataVersion.observedAt ? ` · 觀測：${dataVersion.observedAt}` : ""}
        </p>
        <div>
          <button onClick={onSwitchToMap} type="button">
            回到熱區地圖
          </button>
          {effectiveSiteId ? (
            <button
              data-testid="mi-open-candidate"
              onClick={() => onOpenCandidate(effectiveSiteId)}
              type="button"
            >
              前往候選點 {effectiveSiteId}
              {knownCandidateIds.has(effectiveSiteId) ? "" : "（待核對）"}
            </button>
          ) : null}
          {effectiveSiteIds.length > 0 ? (
            <button
              data-testid="mi-open-compare"
              onClick={() => onOpenCompare(effectiveSiteIds)}
              type="button"
            >
              前往比較（{effectiveSiteIds.length}）
            </button>
          ) : null}
        </div>
      </header>

      {isPending(coverageState) || contextChanged ? (
        <div data-testid="market-explorer-loading" role="status">
          市場覆蓋資料載入中…
        </div>
      ) : coverageFailure ? (
        <div data-testid="market-explorer-error" role="alert">
          <OperatorDataUnavailableGate
            detail="無法讀取 Market Intelligence 市場覆蓋資料；請確認資料平台連線與權限。"
            failure={coverageFailure}
            headingLevel={3}
            status="error"
          />
        </div>
      ) : !activeCoverage || activeCoverage.cells.length === 0 ? (
        <div data-testid="market-explorer-empty" role="status">
          No cells found
        </div>
      ) : (
        <section data-testid="market-explorer">
          <h3>Market Explorer</h3>
          <p>
            Surface readiness:{" "}
            <strong data-testid="surface-readiness">{displayValue(activeCoverage.readiness)}</strong>
          </p>
          <ul data-testid="coverage">
            {activeCoverage.cells.map((rawCell, index) => {
              const cell = asRecord(rawCell);
              const identity = cell.h3_index ?? cell.cell_id;
              const key = displayValue(identity) === "Missing" ? `cell-${index}` : String(identity);
              return (
                <li data-testid={`cell-${key}`} key={key}>
                  <span data-testid={`cell-identity-${key}`}>{displayValue(identity)}</span>{" "}
                  <span data-testid={`readiness-${key}`}>{displayValue(cell.readiness)}</span>{" "}
                  <span data-testid={`coverage-state-${key}`}>{displayValue(cell.state)}</span>{" "}
                  <span data-testid={`observed-count-${key}`}>{displayValue(cell.observed_count)}</span>{" "}
                  {displayValue(identity) !== "Missing" ? (
                    <button
                      data-testid={`mi-select-zone-${key}`}
                      onClick={() => onSelectZone(key)}
                      type="button"
                    >
                      查看熱區
                    </button>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {!effectiveSiteId ? (
        <p data-testid="site-dossier-prompt">Choose a site.</p>
      ) : isPending(evidenceState) || contextChanged ? (
        <div data-testid="site-dossier-loading" role="status">
          候選點佐證載入中…
        </div>
      ) : evidenceFailure ? (
        <div data-testid="site-dossier-error" role="alert">
          <OperatorDataUnavailableGate
            detail={`無法讀取候選點 ${effectiveSiteId} 的市場佐證。`}
            failure={evidenceFailure}
            headingLevel={3}
            status="error"
          />
        </div>
      ) : !activeEvidence ? (
        <div data-testid="site-dossier-empty" role="status">
          No evidence
        </div>
      ) : (
        <section data-testid="site-dossier">
          <h3>Site Dossier {effectiveSiteId}</h3>
          <div data-testid="evidence">
            <span data-testid="overall-confidence">{displayValue(activeEvidence.overall_confidence_pct)}</span>{" "}
            <span data-testid="period-grain">{displayValue(activeEvidence.period_grain)}</span>
          </div>
          <ul data-testid="evidence-domains">
            {Object.entries(activeEvidence.domains).map(([domain, item]) => (
              <li key={domain}>
                <strong>{domain}</strong>{" "}
                <span>{displayValue(item.status)}</span>{" "}
                <span>{displayValue(item.freshness_state)}</span>{" "}
                <span>{displayValue(item.confidence_pct)}</span>
              </li>
            ))}
          </ul>
        </section>
      )}

      {effectiveSiteIds.length === 0 ? (
        <p data-testid="candidate-compare-prompt">Choose candidates.</p>
      ) : isPending(compareState) || contextChanged ? (
        <div data-testid="candidate-compare-loading" role="status">
          候選點比較載入中…
        </div>
      ) : compareFailure ? (
        <div data-testid="candidate-compare-error" role="alert">
          <OperatorDataUnavailableGate
            detail="無法讀取候選點市場比較資料。"
            failure={compareFailure}
            headingLevel={3}
            status="error"
          />
        </div>
      ) : !activeCompare ? (
        <div data-testid="candidate-compare-empty" role="status">
          No comparison
        </div>
      ) : (
        <section data-testid="candidate-compare">
          <h3>Candidate Compare</h3>
          <ul data-testid="compare-results">
            {effectiveSiteIds.map((id) => {
              const readiness = asRecord(activeCompare.readiness_breakdown);
              const missingDomains = asRecord(activeCompare.missing_domains_by_candidate);
              const compareCandidates = activeCompare.candidates.map(asRecord);
              const candidate = compareCandidates.find(
                (item) => item.site_id === id || item.cell_id === id,
              );
              const missing = stringList(missingDomains[id]);
              return (
                <li data-testid={`cand-${id}`} key={id}>
                  <strong>{id}</strong>{" "}
                  <span data-testid={`readiness-${id}`}>{displayValue(readiness[id])}</span>{" "}
                  <span data-testid={`uncertainty-${id}`}>{displayValue(candidate?.uncertainty_pct)}</span>{" "}
                  <span data-testid={`missing-domains-${id}`}>
                    {missing === null ? "Missing" : missing.length ? missing.join(", ") : "None"}
                  </span>
                </li>
              );
            })}
          </ul>
        </section>
      )}
    </section>
  );
}
