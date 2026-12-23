"use client";

import { useEffect, useId, useRef, useState } from "react";
import { DataStatusBadge, Table, type TableColumnSpec } from "@oday-plus/ui";
import { Button, StatusBadge } from "./components";
import { provenanceText } from "./avm/avmDealRoomClient";
import { operatorSecurityHeaders } from "./operatorSecurityHeaders";
import {
  downloadRecordedForecastReport, isObservedWindow, observedCalculation, operationalDimensionSpec,
  readCurrentForecast, recordedQualityAtRun,
  recordedRootCause, visibleForecastCsv,
  type ForecastBand, type ForecastReadGuardFactory, type ForecastReadResult, type ForecastReportFormat,
  type ObservedCalculation, type ObservedSourceEvent, type RecordedForecast, type RootCauseEvidenceRole,
  type RootCauseJudgement,
  type RootCauseUnavailableReason,
} from "./storeOpsForecastClient";
import styles from "./designAligned.module.css";

type Props = {
  scopeKey: string; issueId: string; storeId: string; roleId: string;
  createAuthenticatedReadGuard?: ForecastReadGuardFactory;
};
const money = new Intl.NumberFormat("zh-TW", { maximumFractionDigits: 2 });
const amount = (value: number | null) => value === null ? "未提供" : money.format(value);
const percent = (value: number) => Number.isFinite(value * 100) ? `${amount(value * 100)}%` : `${value}（比例）`;
// The heuristic index is shown as a plain number, never as a percentage, so it
// cannot read as a probability; an unobserved value shows its reason, not 0.
const turningPointText = (forecast: RecordedForecast) => {
  const index = forecast.turningPointIndex;
  const probability = forecast.turningPointCalibratedProbability;
  const indexText = index.value === null ? `未觀測（${index.unobservedReason}）`
    : `${amount(index.value)}（未校準啟發式指標，不是機率）`;
  const probabilityText = probability.value === null
    ? `未提供（${probability.calibrationStatus === "calibrated" ? "已校準" : "未校準"}；${probability.unobservedReason}）`
    : `${percent(probability.value)}（已校準機率）`;
  return `轉折啟發式指標：${indexText}；轉折校準機率：${probabilityText}；事件 ${index.eventDefinition.eventVersion}，`
    + `標籤成熟窗 ${index.labelMaturityWindowDays / 7} 週（成熟於 ${index.labelMaturesAt}）`;
};
const quantity = (value: number | null, unit: string) => value === null ? "未提供"
  : unit === "ratio" ? percent(value) : amount(value);

/** Four actual horizon observations; no daily interpolation or invented series. */
function ForecastBandChart({ forecast }: { forecast: RecordedForecast }) {
  const spec = operationalDimensionSpec(forecast.targetMetric);
  const isRatioMetric = spec?.metricKind === "ratio";
  const observedValue = isRatioMetric
    ? (forecast.metricValue ?? forecast.siteScoreGapRatio)
    : (forecast.metricNumerator ?? forecast.actualRevenue);
  const baselineValue = isRatioMetric
    ? null
    : (forecast.metricDenominator ?? forecast.siteScoreBaselineP50);
  const actualLegend = isRatioMetric
    ? `${spec?.metricValueLabel ?? spec?.label ?? "比率"}記錄值`
    : spec ? `${spec.actualLabel}記錄值` : "實際營收記錄值";
  const baselineLegend = spec?.baselineLabel ?? "SiteScore P50 基準";
  // Reuse the original forecast chart dimensions and inherited shell tokens.
  const width = 540, height = 140, paddingX = 40, paddingY = 20;
  const values = forecast.bands.flatMap(row => [row.p10, row.p50, row.p90]);
  values.push(observedValue);
  if (baselineValue !== null) values.push(baselineValue);
  // Normalize visual coordinates first so finite extreme values do not
  // overflow max-min. This changes no displayed or exported value.
  const scale = Math.max(...values.map(Math.abs)) || 1;
  const low = Math.min(...values.map(value => value / scale));
  const high = Math.max(...values.map(value => value / scale));
  const y = (value: number) => height - paddingY - ((value / scale - low) / (high - low || 1)) * (height - paddingY * 2);
  const x = (index: number) => paddingX + index * (width - paddingX * 2) / 3;
  return <>
    <svg width="100%" height={height} viewBox={`0 0 ${width} ${height}`} role="img"
      aria-label="四個預測週期的 P10 至 P90 區間與 P50；完整數值見下方資料表">
      <line x1={paddingX} x2={width - paddingX} y1={height - paddingY} y2={height - paddingY} stroke="var(--operator-border)" />
      <line x1={paddingX} x2={width - paddingX} y1={y(observedValue)} y2={y(observedValue)} stroke="var(--tone-success)" />
      {baselineValue !== null ? <line x1={paddingX} x2={width - paddingX}
        y1={y(baselineValue)} y2={y(baselineValue)}
        stroke="var(--tone-accent)" strokeDasharray="4,4" /> : null}
      {forecast.bands.map((band, index) => <g key={band.horizonWeeks}>
        <title>{`${band.horizonWeeks} 週：P10 ${quantity(band.p10, spec?.unit ?? "TWD")}、P50 ${quantity(band.p50, spec?.unit ?? "TWD")}、P90 ${quantity(band.p90, spec?.unit ?? "TWD")}`}</title>
        <line x1={x(index)} x2={x(index)} y1={y(band.p10)} y2={y(band.p90)} stroke="var(--tone-info)" strokeWidth={3} />
        <line x1={x(index) - 5} x2={x(index) + 5} y1={y(band.p10)} y2={y(band.p10)} stroke="var(--tone-info)" />
        <line x1={x(index) - 5} x2={x(index) + 5} y1={y(band.p90)} y2={y(band.p90)} stroke="var(--tone-info)" />
        <circle cx={x(index)} cy={y(band.p50)} r={4} fill="var(--tone-info)" />
        <text x={x(index)} y={height - 4} textAnchor="middle" fill="currentColor" fontSize={10}>{band.horizonWeeks} 週</text>
      </g>)}
    </svg>
    <div className={styles.chartLegend}>
      <span className={styles.legendItem}><i style={{ background: "var(--tone-info)" }} />P10–P90 區間／P50 點</span>
      <span className={styles.legendItem}><i style={{ background: "var(--tone-success)" }} />{actualLegend}</span>
      {baselineValue !== null ? <span className={styles.legendItem}><i style={{ background: "var(--tone-accent)" }} />{baselineLegend}</span> : null}
    </div>
  </>;
}

/** The raw events this observed window summed, read from the same output as the CSV. */
function ObservedSourceEvents({ calculation }: { calculation: ObservedCalculation }) {
  if (calculation.state !== "recorded") return <p role="status" data-testid="observed-source-events-unavailable">
    原始事件明細未提供或與輸出事件無法核對；不以聚合值替代。
  </p>;
  const { fields, events, breakdown } = calculation;
  const columns: TableColumnSpec<ObservedSourceEvent>[] = [
    { id: "eventId", header: "事件", render: row => row.eventId },
    { id: "businessDate", header: "營業日", render: row => row.businessDate },
    ...(events.some(row => row.startedAt !== null) ? [
      { id: "span", header: "起迄", render: (row: ObservedSourceEvent) =>
        row.startedAt && row.endedAt ? `${row.startedAt} 至 ${row.endedAt}` : "整日" },
    ] : []),
    ...(fields.category ? [{ id: "category", header: fields.category.label,
      render: (row: ObservedSourceEvent) => row.category ?? "未提供" }] : []),
    { id: "numerator", header: fields.numerator.label,
      render: row => `${amount(row.numerator)} ${fields.numerator.unit}`, align: "end" },
    { id: "denominator", header: fields.denominator.label,
      render: row => row.denominator === null ? "未提供" : `${amount(row.denominator)} ${fields.denominator.unit}`, align: "end" },
    ...(fields.baseline ? [{ id: "baseline", header: fields.baseline.label, align: "end" as const,
      render: (row: ObservedSourceEvent) => row.baseline === null ? "未提供" : `${amount(row.baseline)} ${fields.baseline?.unit ?? ""}`.trim() }] : []),
    ...(fields.faultCode ? [{ id: "faultCode", header: "故障碼",
      render: (row: ObservedSourceEvent) => row.faultCode ?? "未提供" }] : []),
  ];
  return <div data-testid="observed-source-events">
    <dl data-testid="observed-calculation-breakdown">
      {breakdown.totalCost !== null ? <><dt>費用合計</dt><dd>{amount(breakdown.totalCost)} TWD</dd></> : null}
      {breakdown.serviceUnits !== null ? <><dt>服務量合計</dt><dd>{amount(breakdown.serviceUnits)} 單位</dd></> : null}
      {breakdown.topicCounts.length ? <><dt>客服主題分布</dt>
        <dd>{breakdown.topicCounts.map(([topic, count]) => `${topic} ${amount(count)} 件`).join("、")}</dd></> : null}
      {breakdown.machineIds.length ? <><dt>停機設備</dt><dd>{breakdown.machineIds.join("、")}</dd></> : null}
      {breakdown.faultCodes.length ? <><dt>故障碼</dt><dd>{breakdown.faultCodes.join("、")}</dd></> : null}
    </dl>
    <Table columns={columns} data={events} density="compact" getRowKey={row => row.eventId}
      summary="此觀測窗實際納入的原始事件；與匯出 CSV 的 source_event 列相同" />
  </div>;
}

export function useStoreOpsForecastRead({ scopeKey, issueId, storeId, roleId, createAuthenticatedReadGuard }: Props, enabled = true) {
  const contextKey = JSON.stringify([scopeKey, issueId, storeId, roleId]);
  const context = useRef(contextKey);
  const generation = useRef(0);
  if (context.current !== contextKey) { context.current = contextKey; ++generation.current; }
  const guardFactory = useRef(createAuthenticatedReadGuard);
  const sourceGuard = useRef<(() => Promise<boolean>) | undefined>(undefined);
  guardFactory.current = createAuthenticatedReadGuard;
  const [retry, setRetry] = useState(0);
  const [state, setState] = useState<{ contextKey: string; result: ForecastReadResult | null }>({ contextKey, result: null });
  const [exportError, setExportError] = useState(false);
  const [exporting, setExporting] = useState(false);

  useEffect(() => {
    if (!enabled) {
      ++generation.current; sourceGuard.current = undefined;
      setState({ contextKey, result: null }); setExportError(false); setExporting(false);
      return;
    }
    let cancelled = false;
    const controller = new AbortController();
    const epoch = ++generation.current;
    const current = () => !cancelled && !controller.signal.aborted
      && epoch === generation.current && context.current === contextKey;
    const guard = scopeKey.trim() ? guardFactory.current?.(current) : undefined;
    sourceGuard.current = guard;
    setState({ contextKey, result: null }); setExportError(false); setExporting(false);
    const invalidate = () => { cancelled = true; controller.abort(); };
    window.addEventListener("pagehide", invalidate);
    window.addEventListener("beforeunload", invalidate);
    void readCurrentForecast({ issueId, storeId, headers: operatorSecurityHeaders(roleId), guard, signal: controller.signal })
      .then(result => { if (current()) setState({ contextKey, result }); });
    return () => {
      invalidate(); window.removeEventListener("pagehide", invalidate);
      window.removeEventListener("beforeunload", invalidate);
    };
  }, [contextKey, scopeKey, issueId, storeId, roleId, retry, enabled]);

  const result = enabled && state.contextKey === contextKey ? state.result : null;
  return { contextKey, context, generation, sourceGuard, result, setRetry,
    exportError, setExportError, exporting, setExporting };
}

type ForecastRead = ReturnType<typeof useStoreOpsForecastRead>;

export function StoreOpsForecastQuality({ read }: { read: ForecastRead }) {
  const forecast = read.result?.state === "ready" ? read.result.forecast : null;
  const quality = forecast ? recordedQualityAtRun(forecast) : null;
  if (!quality || quality.state !== "recorded") return <p role="status" data-testid="forecast-quality-unknown">
    執行時品質限制資料未提供；不代表未觸發或目前資料新鮮。
  </p>;
  const saved = quality.data;
  return <div className={styles.evidenceDetail} data-testid="forecast-quality-at-run" role={saved.violated ? "alert" : "status"}>
    <StatusBadge tone={saved.violated ? "warning" : "neutral"}>
      {saved.violated ? "執行時資料品質限制已觸發" : "執行時未觸發此資料時效限制"}
    </StatusBadge>
    <p>{saved.violated
      ? saved.stalenessDays === null ? "該次來源時效未提供，已套用保存的品質限制。"
        : `該次來源距預測日 ${saved.stalenessDays} 天；政策上限 ${saved.maxStalenessDays} 天。`
      : `該次來源距預測日 ${saved.stalenessDays ?? "未提供"} 天；政策上限 ${saved.maxStalenessDays} 天。`}
      此為執行時紀錄，不表示目前資料時效或整體品質合格。</p>
    {saved.violated ? <DataStatusBadge status={saved.stalenessDays === null ? "MISSING" : "STALE"}
      snapshotTime={saved.featureSnapshotTime} sources={forecast?.sourceSnapshotIds ?? []}
      qualityChecks={[`執行時政策 ${saved.policy.versionId}`, saved.onViolation]}
      knownLimitations={["僅呈現保存的時效限制，不推定目前品質或其他品質檢核"]} /> : null}
    <dl>
      <dt>執行時特徵快照</dt><dd>{saved.featureSnapshotTime}</dd>
      <dt>告警評估時間</dt><dd>{saved.evaluatedAt}</dd>
      <dt>保存政策</dt><dd>{saved.policy.id}／{saved.policy.version}／{saved.policy.versionId}</dd>
      <dt>保存判定</dt><dd>{saved.onViolation}；{saved.thresholdAlertLevel} → {saved.actualAlertLevel}；{saved.alertReasonCode}</dd>
    </dl>
  </div>;
}

const rootCauseUnavailable: Record<RootCauseUnavailableReason, string> = {
  ROOT_CAUSE_CANDIDATE_UNPRODUCED: "尚未產生根因判定；不代表沒有原因。",
  ROOT_CAUSE_EVIDENCE_UNAVAILABLE: "根因證據來源目前無法讀取或不在授權範圍；各原因維持未知。",
  ROOT_CAUSE_SOURCE_MISMATCH: "根因判定與目前顯示的預測來源無法核對，因此不顯示。",
};
const judgementState: Record<RootCauseJudgement["state"], { label: string; tone: "warning" | "neutral" }> = {
  supported: { label: "有支持證據", tone: "warning" },
  contradicted: { label: "有反例證據", tone: "neutral" },
  unknown: { label: "未知（證據不足或衝突）", tone: "neutral" },
};
const evidenceRole: Record<RootCauseEvidenceRole, string> = {
  supporting: "支持", contradicting: "反例", source_event: "原始事件",
  pending_execution: "規劃中（未記錄執行）",
  excluded_unassessed: "排除（未評估）", excluded_stale: "排除（過期）",
};

/** Stage C rules over recorded sources; each family shows its basis and limits. */
export function StoreOpsForecastRootCause({ forecast }: { forecast: RecordedForecast }) {
  const root = recordedRootCause(forecast);
  if (root.state !== "assessed") return <section data-testid="forecast-root-cause-unavailable" aria-label="根因判定">
    <h5>根因判定</h5>
    <p role="status">{rootCauseUnavailable[root.reason]}</p>
  </section>;
  return <section data-testid="forecast-root-cause-assessed" aria-label="根因判定">
    <h5>根因判定（規則判定，非因果估計）</h5>
    <p role="status">依已記錄的預測、營運維度與事件來源逐項判定；未估計因果效果，也未驗證準確度。相似趨勢或相關性不視為原因。</p>
    <dl>
      <dt>判定方法／版本</dt><dd>{root.methodId}／{root.methodVersion}</dd>
      <dt>觀測窗</dt><dd>{root.observationWindow.start} 至 {root.observationWindow.end}</dd>
      <dt>預測起點</dt><dd>{root.predictionOriginTime}</dd>
      <dt>證據／來源雜湊</dt><dd>{root.evidenceId}／{root.sourceSha256}</dd>
    </dl>
    <ul>
      {root.judgements.map(row => <li key={row.category} data-testid={`root-cause-${row.category}`}>
        <StatusBadge tone={judgementState[row.state].tone}>{row.category}：{judgementState[row.state].label}</StatusBadge>
        <p>{row.rationale}（{row.reasonCode}）</p>
        {row.evidence.length > 0 ? <ul aria-label={`${row.category} 依據`}>
          {row.evidence.map(ref => <li key={`${ref.role}:${ref.sourceKind}:${ref.sourceId}:${ref.sourceVersion}`}>
            {evidenceRole[ref.role]}：{ref.sourceKind} {ref.sourceId}（版本 {ref.sourceVersion}）；記錄於 {ref.recordedAt}；觀測 {ref.observedStart} 至 {ref.observedEnd}
          </li>)}
        </ul> : <p>未引用任何已記錄來源。</p>}
        {row.limitations.length > 0 ? <p>限制：{row.limitations.join("；")}</p> : null}
        {Object.keys(row.calculation).length > 0 ? <details>
          <summary>計算</summary>
          <dl>{Object.entries(row.calculation).map(([key, value]) => <div key={key}>
            <dt>{key}</dt><dd>{value === null ? "未提供" : String(value)}</dd>
          </div>)}</dl>
        </details> : null}
      </li>)}
    </ul>
  </section>;
}

export function StoreOpsForecastSection(props: Props) {
  const read = useStoreOpsForecastRead(props);
  return <StoreOpsForecastView read={read} storeId={props.storeId} />;
}

export function StoreOpsForecastView({ read, storeId, showQuality = true }: { read: ForecastRead; storeId: string; showQuality?: boolean }) {
  const title = useId();
  const { contextKey, context, generation, sourceGuard, result, setRetry,
    exportError, setExportError, exporting, setExporting } = read;
  const forecast = result?.state === "ready" ? result.forecast : null;
  const spec = forecast ? operationalDimensionSpec(forecast.targetMetric) : null;
  const observed = forecast !== null && isObservedWindow(forecast);
  const observationWindow = observed ? forecast?.observationWindow ?? null : null;
  const heading = spec && spec.key !== "revenue"
    ? (observed ? `門市${spec.label}指標觀測（非預測）` : `門市${spec.label}預測 · 4／8／12／24 週`)
    : "門市營收預測 · 4／8／12／24 週";
  const unit = spec?.unit ?? "TWD";
  const tableSummary = spec && spec.key !== "revenue"
    ? `四個原始週期的 P10／P50／P90（${unit === "ratio" ? "%" : unit}），非每日序列`
    : "四個原始預測週期的 P10／P50／P90（TWD），非每日營收序列";
  const numerator = forecast ? (forecast.metricNumerator ?? forecast.actualRevenue) : 0;
  const denominator = forecast ? (forecast.metricDenominator ?? forecast.siteScoreBaselineP50) : null;
  const metricVal = forecast ? (forecast.metricValue ?? forecast.siteScoreGapRatio) : 0;
  const claimed = forecast?.dataProvenance ?? forecast?.producerBinding?.dataProvenance ?? null;
  const classified = forecast?.sourceClassification?.businessData ?? "未提供";
  // The server's classification leads; a differing submitted word is only a claim.
  const dataProvenance = claimed === null || claimed === classified
    ? classified : `${classified}；來源自述 ${claimed}，未經伺服器核對`;
  const sourceEventIds = forecast?.sourceEventIds ?? forecast?.producerBinding?.sourceEventIds ?? [];
  const observationColumns: TableColumnSpec<{ id: string }>[] = [
    { id: "windowStart", header: "觀測窗起", render: () => observationWindow?.start ?? "未提供" },
    { id: "windowEnd", header: "觀測窗迄", render: () => observationWindow?.end ?? "未提供" },
    { id: "numerator", header: spec?.numeratorLabel ?? "分子",
      render: () => `${amount(forecast?.metricNumerator ?? null)} ${spec?.numeratorUnit ?? ""}`.trim(), align: "end" },
    { id: "denominator", header: spec?.denominatorLabel ?? "分母",
      render: () => `${amount(forecast?.metricDenominator ?? null)} ${spec?.denominatorUnit ?? ""}`.trim(), align: "end" },
    { id: "metricValue", header: spec?.metricValueLabel ?? "比較值",
      render: () => forecast?.metricValue === null || forecast?.metricValue === undefined
        ? "未提供" : percent(forecast.metricValue), align: "end" },
  ];
  const columns: TableColumnSpec<ForecastBand>[] = [
    { id: "horizon", header: "預測週期", render: row => `${row.horizonWeeks} 週` },
    { id: "p10", header: "P10", render: row => quantity(row.p10, unit), align: "end" },
    { id: "p50", header: "P50", render: row => quantity(row.p50, unit), align: "end" },
    { id: "p90", header: "P90", render: row => quantity(row.p90, unit), align: "end" },
  ];
  const exportVisible = async () => {
    if (!forecast || exporting || context.current !== contextKey) return;
    const epoch = generation.current;
    const current = () => epoch === generation.current && context.current === contextKey;
    const guard = sourceGuard.current;
    setExportError(false);
    setExporting(true);
    let url: string | null = null;
    try {
      if (!guard || !await guard() || !current()) return;
      const blob = new Blob([visibleForecastCsv(forecast, storeId)], { type: "text/csv;charset=utf-8" });
      url = URL.createObjectURL(blob);
      const link = document.createElement("a"); link.href = url;
      link.download = `forecast-${storeId.replace(/[^a-zA-Z0-9_.-]/g, "_")}-v${forecast.forecastVersion}.csv`;
      link.click();
    } catch { if (current()) setExportError(true); }
    finally {
      if (url !== null) URL.revokeObjectURL(url);
      if (current()) setExporting(false);
    }
  };

  const exportVerified = async (format: ForecastReportFormat) => {
    if (!forecast || exporting || context.current !== contextKey) return;
    const epoch = generation.current;
    const current = () => epoch === generation.current && context.current === contextKey;
    const guard = sourceGuard.current;
    setExportError(false);
    setExporting(true);
    let url: string | null = null;
    try {
      const report = await downloadRecordedForecastReport({
        issueId: `ISS-FC-${forecast.alertId}`,
        storeId,
        forecast,
        format,
        headers: operatorSecurityHeaders(JSON.parse(contextKey)[3] as string),
        guard: guard ? async () => current() && await guard() : undefined,
      });
      if (!current()) return;
      url = URL.createObjectURL(report.blob);
      const link = document.createElement("a"); link.href = url; link.download = report.filename; link.click();
    } catch { if (current()) setExportError(true); }
    finally {
      if (url !== null) URL.revokeObjectURL(url);
      if (current()) setExporting(false);
    }
  };

  return <div className={styles.forecastChartSection} role="tabpanel" id="store-evidence-panel"
    aria-labelledby="store-evidence-tab-forecastOps" tabIndex={0} data-testid={forecast ? "store-forecast-recorded" : "store-forecast-unavailable"}>
    <h4 id={title}>{heading}</h4>
    {showQuality ? <StoreOpsForecastQuality read={read} /> : null}
    {!result || result.state === "superseded" ? <p role="status">正在核對目前事件的預測來源。</p>
      : !forecast ? <>
        <p role="status">{result.state === "error" ? result.message : "此事件尚無可核對的預測資料；原事件工作流程仍可使用。"}</p>
        <Button size="sm" onClick={() => setRetry(value => value + 1)}>重新讀取預測</Button>
      </> : <>
        {spec?.metricKind === "ratio" ? <>
          <p>{spec.metricValueLabel}：{percent(metricVal)}（{spec.numeratorLabel}：{amount(numerator)} {spec.numeratorUnit} ／ {spec.denominatorLabel}：{amount(denominator)} {spec.denominatorUnit}）。</p>
          <p>計算方式：{spec.formulaLabel}；來源型態：{dataProvenance}{forecast.modelBinding === null ? "（未訓練模型）" : ""}。</p>
        </> : spec?.key === "unit_cost" ? <>
          <p>實際單位費用：{amount(numerator)} {unit}；基準單位費用：{amount(denominator)} {unit}。</p>
          <p>相對基準偏離：{percent(metricVal)}；計算方式：{spec.formulaLabel}{forecast.modelBinding !== null ? `；軌跡：${forecast.trajectoryClass}；${turningPointText(forecast)}` : `；來源型態：${dataProvenance}（未訓練模型）`}。</p>
        </> : <>
          <p>實際營收：{amount(forecast.actualRevenue)}；SiteScore P50 基準：{amount(forecast.siteScoreBaselineP50)}（{unit}）。</p>
          <p>軌跡：{forecast.trajectoryClass}；相對基準差距：{percent(forecast.siteScoreGapRatio)}；<span data-testid="forecast-turning-point">{turningPointText(forecast)}</span>。</p>
        </>}
        {spec ? <>
          <p role="status">營運維度：{spec.label}（{spec.key}）；觀測量單位：{spec.unit}；比較值單位：{spec.metricValueUnit}；觀測窗：{spec.window}；分母：{spec.denominatorLabel}。</p>
          {observed ? <p data-testid="forecast-observation-window">此為已發生事件的觀測值，不是預測；觀測窗 {spec.window}：{observationWindow?.start ?? "未提供"} 至 {observationWindow?.end ?? "未提供"}。</p> : null}
          <p>比率於畫面以百分比呈現，CSV 保留原始比率（0.25 = 25%）；金額與單位費用不轉為百分比。</p>
        </> : null}
        <p role="status">資料品質：{forecast.dataQualityScore ?? "未提供"}；來源距預測日：{forecast.dataStalenessDays === null ? "未提供" : `${forecast.dataStalenessDays} 天`}。</p>
        {observed ? <>
          <Table columns={observationColumns} data={[{ id: "observation" }]} density="compact"
            getRowKey={row => row.id} summary={`單一觀測窗的${spec?.metricValueLabel ?? "指標"}，非預測週期`} />
          <ObservedSourceEvents calculation={observedCalculation(forecast)} />
        </> : <>
            <ForecastBandChart forecast={forecast} />
            <Table columns={columns} data={forecast.bands} density="compact" getRowKey={row => String(row.horizonWeeks)}
              summary={tableSummary} />
          </>}
        <Button size="sm" disabled={exporting} onClick={() => void exportVisible()}>
          {observed ? "匯出目前顯示的觀測 CSV" : "匯出目前顯示的預測 CSV"}
        </Button>
        {(["json", "csv", "pdf"] as const).map(format => (
          <Button key={format} size="sm" disabled={exporting} onClick={() => void exportVerified(format)}>
            下載已驗證報告 {format.toUpperCase()}
          </Button>
        ))}
        {exportError ? <p role="alert">匯出未完成，請重試。</p> : null}
        <StoreOpsForecastRootCause forecast={forecast} />
        <details>
          <summary>版本與來源</summary>
          <dl>
            {spec ? <>
              <dt>營運維度／單位／觀測窗</dt><dd>{spec.label}（{spec.key}）／{spec.unit}／{spec.window}</dd>
              <dt>分母定義</dt><dd>{spec.denominatorLabel}</dd>
              <dt>比較值單位</dt><dd>{spec.metricValueUnit}</dd>
            </> : null}
            <dt>預測執行</dt><dd>{forecast.predictionRunId}</dd>
            <dt>輸出／版本</dt><dd>{forecast.forecastOutputId}／{forecast.forecastVersion}</dd>
            <dt>預測起點</dt><dd>{forecast.predictionOriginTime}</dd><dt>評分時間</dt><dd>{forecast.scoredAt}</dd>
            {forecast.modelBinding !== null ? <>
              <dt>模型</dt><dd>{forecast.modelBinding.model_name}／{forecast.modelBinding.model_version}／{forecast.modelBinding.model_id}</dd>
              <dt>執行引擎／登錄版本</dt><dd>{forecast.modelBinding.model_engine}／{forecast.modelBinding.registry_version ?? "未提供"}</dd>
              <dt>執行時模型階段</dt><dd>{forecast.modelBinding.model_stage}</dd>
              <dt>模型檔 SHA256</dt><dd>{forecast.modelBinding.artifact_sha256}</dd>
              <dt>資料集／特徵 schema／標籤版本</dt><dd>{forecast.modelBinding.dataset_snapshot_id}／{forecast.modelBinding.feature_schema_version}／{forecast.modelBinding.label_version}</dd>
            </> : forecast.producerBinding ? <>
              <dt>計算來源</dt><dd>{forecast.producerBinding.producerKind}（{forecast.producerBinding.engine}）</dd>
              <dt>產生器／版本</dt><dd>{forecast.producerBinding.producerName}／{forecast.producerBinding.producerVersion}</dd>
              <dt>來源自述（未核對）</dt><dd>{claimed ?? "未提供"}</dd>
              <dt>模型訓練狀態</dt><dd>未訓練模型（規則計算）</dd>
              <dt>原始事件</dt><dd>{sourceEventIds.join("、")}</dd>
            </> : null}
            <dt>特徵版本</dt><dd>{forecast.featureVersion}</dd>
            <dt>告警政策</dt><dd>{forecast.policy.id}／{forecast.policy.version}／{forecast.policy.versionId}</dd>
            <dt>資料來源分類（與報告相同）</dt>
            <dd data-testid="forecast-source-classification">
              {forecast.sourceClassification ? provenanceText(forecast.sourceClassification) : "未提供"}
            </dd>
            <dt>來源快照</dt><dd>{forecast.sourceSnapshotIds.join("、")}</dd>
          </dl>
        </details>
      </>}
  </div>;
}
