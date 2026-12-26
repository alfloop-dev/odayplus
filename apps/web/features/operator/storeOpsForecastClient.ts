import type { RootCauseCategory } from "@oday-plus/domain-types";
import { isDataProvenance, type DataProvenance } from "./avm/avmDealRoomClient";
import { payloadContainsSeedData } from "./operatorDataMode";
import type { OperationalDimensionDefinition, OperationalDimensionKey } from "./types";

export type OperationalDimensionSpec = OperationalDimensionDefinition & {
  alertReasonCode: string;
  actualLabel: string;
  baselineLabel: string;
  metricValueUnit: "ratio";
};

export const OPERATIONAL_DIMENSION_SPECS: Record<OperationalDimensionKey, OperationalDimensionSpec> = {
  revenue: {
    key: "revenue",
    lightDimension: "demand",
    label: "營收",
    unit: "TWD",
    metricKind: "deviation",
    numeratorLabel: "實際營收",
    numeratorUnit: "TWD",
    denominatorLabel: "SiteScore P50 基準營收",
    denominatorUnit: "TWD",
    metricValueLabel: "相對基準差距",
    metricValueUnit: "ratio",
    formulaLabel: "(實際營收 - SiteScore P50 基準) / SiteScore P50 基準",
    window: "7d_trailing",
    operator: "<=",
    source: "forecastops.alerts",
    alertReasonCode: "sitescore_gap",
    actualLabel: "實際營收",
    baselineLabel: "SiteScore P50 基準",
  },
  unit_cost: {
    key: "unit_cost",
    lightDimension: "margin",
    label: "費用單位量",
    unit: "TWD/unit",
    metricKind: "deviation",
    numeratorLabel: "實際單位費用",
    numeratorUnit: "TWD/unit",
    denominatorLabel: "基準單位費用",
    denominatorUnit: "TWD/unit",
    metricValueLabel: "相對基準偏離",
    metricValueUnit: "ratio",
    formulaLabel: "(實際單位費用 - 基準單位費用) / 基準單位費用",
    window: "rolling_7d",
    operator: ">=",
    source: "forecastops.alerts.unit_cost",
    alertReasonCode: "unit_cost_deviation",
    actualLabel: "實際單位費用",
    baselineLabel: "基準單位費用",
  },
  cs_topic: {
    key: "cs_topic",
    lightDimension: "staffing",
    label: "客服主題",
    unit: "ratio",
    metricKind: "ratio",
    numeratorLabel: "主題客訴案件數",
    numeratorUnit: "件",
    denominatorLabel: "總服務訂單數",
    denominatorUnit: "筆",
    metricValueLabel: "客服主題客訴比率",
    metricValueUnit: "ratio",
    formulaLabel: "主題客訴案件數 / 總服務訂單數",
    window: "rolling_7d",
    operator: ">=",
    source: "forecastops.alerts.cs_topic",
    alertReasonCode: "cs_topic_spike",
    actualLabel: "客服主題客訴比率",
    baselineLabel: "總服務訂單數",
  },
  equipment_downtime: {
    key: "equipment_downtime",
    lightDimension: "operations",
    label: "設備停機",
    unit: "ratio",
    metricKind: "ratio",
    numeratorLabel: "設備停機總分鐘數",
    numeratorUnit: "分鐘",
    denominatorLabel: "應稼動總分鐘數",
    denominatorUnit: "分鐘",
    metricValueLabel: "設備停機比率",
    metricValueUnit: "ratio",
    formulaLabel: "設備停機總分鐘數 / 應稼動總分鐘數",
    window: "rolling_24h",
    operator: ">=",
    source: "forecastops.alerts.equipment_downtime",
    alertReasonCode: "equipment_downtime_excess",
    actualLabel: "設備停機比率",
    baselineLabel: "應稼動總分鐘數",
  },
};

export function operationalDimensionSpec(metric: unknown): OperationalDimensionSpec | null {
  if (typeof metric !== "string") return null;
  const normalized = metric.trim().toLowerCase();
  return Object.hasOwn(OPERATIONAL_DIMENSION_SPECS, normalized)
    ? OPERATIONAL_DIMENSION_SPECS[normalized as OperationalDimensionKey]
    : null;
}

export type ForecastBand = { horizonWeeks: 4 | 8 | 12 | 24; p10: number; p50: number; p90: number };
export type RecordedModelBinding = {
  model_service: "forecastops"; model_id: string; model_name: string; model_version: string;
  model_stage: string; dataset_snapshot_id: string; feature_schema_version: string;
  label_version: string; artifact_sha256: string; model_engine: string;
  registry_version: string | null; source_run_id: string | null; mlflow_run_id: string | null;
  model_approved_by: string | null; model_approved_at: string | null; binding_resolved_at: string | null;
};
export type RecordedQualityGuard = {
  alertId: string; forecastOutputId: string; predictionRunId: string;
  policy: { id: string; version: string; versionId: string };
  evaluatedAt: string; featureSnapshotTime: string; maxStalenessDays: number;
  stalenessDays: number | null; violated: boolean;
  onViolation: "SUPPRESS_HIGH_CONFIDENCE" | "SUPPRESS_ALERT";
  actualAlertLevel: "red" | "orange" | "yellow" | "green";
  thresholdAlertLevel: "red" | "orange" | "yellow" | "green"; alertReasonCode: string;
};
export type QualityAtRun = { state: "recorded"; reason: null; data: RecordedQualityGuard }
  | { state: "unavailable"; reason: "RECORDED_QUALITY_GUARD_UNAVAILABLE"; data: null };
export type SavedForecastAction = "inspect_machine_uptime" | "review_staffing" | "open_recovery_plan"
  | "launch_local_promotion" | "review_price_packaging" | "review_local_demand" | "create_intervention_candidate"
  | "review_unit_cost_drivers" | "triage_cs_topic_cluster" | "dispatch_equipment_maintenance";
export type AlertAtRun = { state: "recorded"; reason: null; data: {
  alertId: string; level: "red" | "orange" | "yellow" | "green"; reasonCode: string; openedAt: string;
} } | { state: "unavailable"; reason: "RECORDED_ALERT_EVIDENCE_UNAVAILABLE"; data: null };
export type RecommendationAtAlert = { state: "recorded"; reason: null; data: {
  handoffId: string; alertId: string; forecastOutputId: string; predictionRunId: string;
  policy: { id: string; version: string; versionId: string }; createdAt: string;
  handoffStatus: "proposed" | "dispatched"; actionIds: SavedForecastAction[];
} } | { state: "unavailable"; reason: "RECORDED_RECOMMENDATION_UNAVAILABLE"; data: null };
/** Stage C: versioned rules over recorded sources; no causal effect size or validated accuracy. */
export type RootCauseEvidenceRole = (typeof ROOT_CAUSE_EVIDENCE_ROLES)[number];
export type RootCauseEvidenceRef = {
  role: RootCauseEvidenceRole; sourceKind: string; sourceId: string; sourceVersion: string;
  recordedAt: string; observedStart: string; observedEnd: string;
};
export type RootCauseJudgement = {
  category: RootCauseCategory; state: "supported" | "contradicted" | "unknown"; reasonCode: string;
  rationale: string; calculation: Record<string, unknown>; evidence: RootCauseEvidenceRef[]; limitations: string[];
};
export type RootCauseUnavailableReason = "ROOT_CAUSE_CANDIDATE_UNPRODUCED" | "ROOT_CAUSE_EVIDENCE_UNAVAILABLE"
  | "ROOT_CAUSE_SOURCE_MISMATCH";
export type RootCauseAtForecast = { state: "unavailable"; reason: RootCauseUnavailableReason;
  causeCandidate: null; evidenceStrength: null; dataConfidence: null }
  | { state: "assessed"; reason: null; assessmentId: string; methodId: string; methodVersion: string;
    parameterSha256: string; evidenceId: string; sourceSha256: string; predictionOriginTime: string;
    observationWindow: { start: string; end: string }; causalEffectEstimated: false; accuracyValidated: false;
    judgements: RootCauseJudgement[] };
export type RecordedProducerBinding = {
  producerKind: "operational_event_rule";
  engine: string;
  producerName: string;
  producerVersion: string;
  modelTrained: false;
  dataProvenance: string;
  sourceEventIds: string[];
  calculationDetails?: Record<string, unknown>;
};
/**
 * One turning-point output. A heuristic index is always uncalibrated and is
 * never a probability; a calibrated probability carries a value only when
 * calibrated. `value === null` means not observed (see `unobservedReason`),
 * never zero. `binding` names the one output version it belongs to.
 */
export type TurningPointOutput = {
  outputKind: "heuristic_index" | "calibrated_probability";
  value: number | null;
  calibrationStatus: "calibrated" | "uncalibrated";
  unobservedReason: string | null;
  method: string | null;
  eventDefinition: {
    eventId: string; eventVersion: string; horizonDays: number; direction: string;
    minChangeRatio: number; description: string;
  };
  labelMaturityWindowDays: number; labelMaturesAt: string;
  denominator: { kind: string; value: number | null; observationCount: number | null };
  calibrationLimitations: string[];
  /** Present only for a calibrated output; its labels matured at or before `asOf`. */
  calibrationEvidence: { datasetId: string; method: string; reliabilityMetric: string;
    reliabilityValue: number; labelMaturedThrough: string } | null;
  asOf: string; asOfSource: string;
  binding: {
    forecastOutputId: string; predictionRunId: string; engineName: string; modelName: string;
    modelVersion: string; trainingDatasetSnapshotId: string | null; inputDatasetFingerprint: string;
  };
};
/** The real span an event-rule value was observed over; never a forecast horizon. */
export type ObservationWindow = { window: string; start: string | null; end: string | null };
export type RecordedForecast = {
  alertId: string; forecastOutputId: string; predictionRunId: string; forecastVersion: number;
  targetMetric: OperationalDimensionKey; dimension?: OperationalDimensionDefinition;
  /** "observed_window" values carry no P10/P50/P90 horizons: `bands` is empty. */
  valueKind?: "forecast" | "observed_window"; observationWindow?: ObservationWindow | null;
  bands: ForecastBand[]; actualRevenue: number; siteScoreBaselineP50: number | null;
  siteScoreGapRatio: number; trajectoryClass: string;
  turningPointIndex: TurningPointOutput; turningPointCalibratedProbability: TurningPointOutput;
  metricValue?: number | null; metricNumerator?: number | null; metricDenominator?: number | null;
  /** `dataProvenance` is the word submitted with the source; only `sourceClassification` is the server's own. */
  sourceEventIds?: string[]; dataProvenance?: string | null; sourceClassification?: DataProvenance;
  modelTrained?: boolean;
  calculationDetails?: Record<string, unknown>;
  predictionOriginTime: string; scoredAt: string; featureVersion: string; sourceSnapshotIds: string[];
  dataQualityScore: number | null; dataStalenessDays: number | null;
  featureSnapshotTime?: string; qualityAtRun?: QualityAtRun;
  alertAtRun?: AlertAtRun; recommendationAtAlert?: RecommendationAtAlert;
  rootCause?: RootCauseAtForecast;
  modelBinding: RecordedModelBinding | null;
  producerBinding?: RecordedProducerBinding | null;
  policy: { id: string; version: string; versionId: string };
};
export type ForecastReadResult = { state: "ready"; forecast: RecordedForecast }
  | { state: "unavailable"; reason: string }
  | { state: "superseded" }
  | { state: "error"; message: string };
export type ForecastReadGuardFactory = (current: () => boolean) => () => Promise<boolean>;

const object = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const text = (value: unknown): value is string => typeof value === "string" && value.trim().length > 0;
const finite = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value);
const nullableText = (value: unknown) => value === null || text(value);
const nullableFinite = (value: unknown) => value === null || finite(value);

function awareTime(value: unknown): value is string {
  if (typeof value !== "string") return false;
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.exec(value);
  if (!match || !Number.isFinite(Date.parse(value))) return false;
  const [, year, month, day, hour, minute, second] = match.map(Number);
  return year > 0 && month > 0 && month <= 12 && day > 0
    && day <= new Date(Date.UTC(year, month, 0)).getUTCDate()
    && hour < 24 && minute < 60 && second < 60;
}

function isBand(value: unknown): value is ForecastBand {
  return object(value) && [4, 8, 12, 24].some(weeks => value.horizonWeeks === weeks)
    && finite(value.p10) && finite(value.p50) && finite(value.p90)
    && value.p10 <= value.p50 && value.p50 <= value.p90;
}

function isModelBinding(value: unknown): value is RecordedModelBinding {
  return object(value) && value.model_service === "forecastops"
    && ["model_id", "model_name", "model_version", "model_stage", "dataset_snapshot_id",
      "feature_schema_version", "label_version", "model_engine"].every(key => text(value[key]))
    && value.model_engine !== "baseline"
    && typeof value.artifact_sha256 === "string" && /^[0-9a-f]{64}$/.test(value.artifact_sha256)
    && ["registry_version", "source_run_id", "mlflow_run_id", "model_approved_by"].every(key => nullableText(value[key]))
    && ["model_approved_at", "binding_resolved_at"].every(key => value[key] === null || awareTime(value[key]));
}

function isEventProducerBinding(value: unknown): value is RecordedProducerBinding {
  return object(value)
    && value.producerKind === "operational_event_rule"
    && ["engine", "producerName", "producerVersion", "dataProvenance"].every(key => text(value[key]))
    && value.engine !== "baseline"
    && value.modelTrained === false
    && Array.isArray(value.sourceEventIds) && value.sourceEventIds.length > 0
    && value.sourceEventIds.every(text)
    && (value.calculationDetails === undefined || object(value.calculationDetails));
}

const sameTime = (left: string, right: string) => Date.parse(left) === Date.parse(right);
const turningPointBindingKeys = [
  "forecastOutputId", "predictionRunId", "engineName", "modelName", "modelVersion",
  "trainingDatasetSnapshotId", "inputDatasetFingerprint",
] as const;

function isTurningPoint(
  value: unknown, kind: TurningPointOutput["outputKind"], forecast: Record<string, unknown>,
): value is TurningPointOutput {
  if (!object(value) || value.outputKind !== kind) return false;
  const calibrated = value.calibrationStatus === "calibrated";
  if (!calibrated && value.calibrationStatus !== "uncalibrated") return false;
  // A heuristic can never claim calibration; an uncalibrated output can never be a probability.
  if (kind === "heuristic_index" && calibrated) return false;
  if (kind === "calibrated_probability" && !calibrated && value.value !== null) return false;
  // Unobserved is null with a reason, never 0.
  if (value.value === null ? !text(value.unobservedReason) : value.unobservedReason !== null) return false;
  if (value.value !== null && !(finite(value.value) && value.value >= 0 && value.value <= 1)) return false;
  if (!nullableText(value.method)) return false;
  const event = value.eventDefinition;
  const denominator = value.denominator;
  const binding = value.binding;
  if (!object(event) || !["eventId", "eventVersion", "direction", "description"].every(key => text(event[key]))
    || !finite(event.minChangeRatio) || event.horizonDays !== value.labelMaturityWindowDays) return false;
  if (!finite(value.labelMaturityWindowDays) || !Number.isInteger(value.labelMaturityWindowDays)
    || value.labelMaturityWindowDays <= 0) return false;
  if (!awareTime(value.asOf) || !awareTime(value.labelMaturesAt) || !text(value.asOfSource)
    || !text(forecast.predictionOriginTime) || !sameTime(value.asOf, forecast.predictionOriginTime)
    || Date.parse(value.labelMaturesAt) - Date.parse(value.asOf) !== value.labelMaturityWindowDays * 86_400_000) return false;
  if (!object(denominator) || !text(denominator.kind) || !nullableFinite(denominator.value)
    || !nullableFinite(denominator.observationCount)) return false;
  if (!Array.isArray(value.calibrationLimitations) || !value.calibrationLimitations.every(text)
    || (!calibrated && value.calibrationLimitations.length === 0)) return false;
  // The name alone is no evidence: calibrated needs matured labels and a recorded reliability.
  const evidence = value.calibrationEvidence;
  if (!calibrated ? evidence !== null : !object(evidence)
    || !["datasetId", "method", "reliabilityMetric"].every(key => text(evidence[key]))
    || !finite(evidence.reliabilityValue) || !awareTime(evidence.labelMaturedThrough)
    || Date.parse(evidence.labelMaturedThrough) > Date.parse(value.asOf)
    || !finite(denominator.value) || denominator.value <= 0) return false;
  // Bound to this exact output version: same output, run, engine, model and data.
  return object(binding)
    && ["forecastOutputId", "predictionRunId", "engineName", "modelName", "modelVersion", "inputDatasetFingerprint"]
      .every(key => text(binding[key]))
    && nullableText(binding.trainingDatasetSnapshotId)
    && binding.forecastOutputId === forecast.forecastOutputId
    && binding.predictionRunId === forecast.predictionRunId;
}

function turningPointsBound(value: Record<string, unknown>): boolean {
  const index = value.turningPointIndex;
  const probability = value.turningPointCalibratedProbability;
  if (!isTurningPoint(index, "heuristic_index", value)
    || !isTurningPoint(probability, "calibrated_probability", value)) return false;
  if (!turningPointBindingKeys.every(key => index.binding[key] === probability.binding[key])) return false;
  const model = value.modelBinding;
  if (isModelBinding(model)) {
    return index.binding.modelVersion === model.model_id && index.binding.modelName === model.model_name
      && index.binding.engineName === model.model_engine
      && index.binding.trainingDatasetSnapshotId === model.dataset_snapshot_id;
  }
  const producer = value.producerBinding;
  return isEventProducerBinding(producer)
    && index.binding.modelVersion === producer.producerVersion
    && index.binding.modelName === producer.producerName && index.binding.engineName === producer.engine;
}

function isObservationWindow(value: unknown, window: string): value is ObservationWindow {
  return object(value) && value.window === window
    && (value.start === null || awareTime(value.start))
    && (value.end === null || awareTime(value.end))
    && (value.start === null || value.end === null
      || Date.parse(value.start as string) < Date.parse(value.end as string));
}

export const isObservedWindow = (forecast: RecordedForecast) => forecast.valueKind === "observed_window";

type ObservedEventField = { key: string; label: string; unit: string };
export type ObservedEventFieldSpec = {
  category: { key: string; label: string } | null;
  numerator: ObservedEventField; denominator: ObservedEventField;
  baseline: ObservedEventField | null; faultCode: boolean;
};
/** Raw event fields the producer sums; labels follow each dimension's own unit. */
export const OBSERVED_EVENT_FIELDS: Record<Exclude<OperationalDimensionKey, "revenue">, ObservedEventFieldSpec> = {
  unit_cost: {
    category: null,
    numerator: { key: "total_cost", label: "費用", unit: "TWD" },
    denominator: { key: "service_units", label: "服務量", unit: "單位" },
    baseline: { key: "baseline_unit_cost", label: "基準單位費用", unit: "TWD/unit" }, faultCode: false,
  },
  cs_topic: {
    category: { key: "topic", label: "客服主題" },
    numerator: { key: "topic_case_count", label: "主題客訴案件數", unit: "件" },
    denominator: { key: "total_service_orders", label: "總服務訂單數", unit: "筆" },
    baseline: null, faultCode: false,
  },
  equipment_downtime: {
    category: { key: "machine_id", label: "設備" },
    numerator: { key: "downtime_minutes", label: "停機分鐘數", unit: "分鐘" },
    denominator: { key: "scheduled_minutes", label: "應稼動分鐘數", unit: "分鐘" },
    baseline: null, faultCode: true,
  },
};
export type ObservedSourceEvent = {
  eventId: string; businessDate: string; startedAt: string | null; endedAt: string | null;
  category: string | null; numerator: number; denominator: number | null;
  baseline: number | null; faultCode: string | null;
};
export type ObservedBreakdown = {
  totalCost: number | null; serviceUnits: number | null;
  topicCounts: [string, number][]; machineIds: string[]; faultCodes: string[];
};
export type ObservedCalculation =
  | { state: "recorded"; fields: ObservedEventFieldSpec; events: ObservedSourceEvent[]; breakdown: ObservedBreakdown }
  | { state: "unavailable"; reason: "OBSERVED_SOURCE_EVENTS_UNAVAILABLE" };

const isoDate = (value: unknown): value is string => typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value);
const nullableAware = (value: unknown) => value === null || value === undefined || awareTime(value);

/**
 * The included raw events and summed breakdown retained with this output.
 * They are adopted only when they are exactly the output's own source events
 * (same identities, same order); otherwise nothing is substituted.
 */
export function observedCalculation(forecast: RecordedForecast): ObservedCalculation {
  const unavailable: ObservedCalculation = { state: "unavailable", reason: "OBSERVED_SOURCE_EVENTS_UNAVAILABLE" };
  if (!isObservedWindow(forecast) || forecast.targetMetric === "revenue") return unavailable;
  const fields = OBSERVED_EVENT_FIELDS[forecast.targetMetric];
  const details: unknown = forecast.calculationDetails ?? forecast.producerBinding?.calculationDetails;
  const expectedIds = forecast.sourceEventIds ?? forecast.producerBinding?.sourceEventIds ?? [];
  if (!object(details) || !Array.isArray(details.source_events)) return unavailable;
  const raw = details.source_events;
  if (raw.length === 0 || raw.length !== expectedIds.length) return unavailable;
  const events: ObservedSourceEvent[] = [];
  for (const [index, item] of raw.entries()) {
    if (!object(item) || item.event_id !== expectedIds[index] || !text(item.event_id)
      || !isoDate(item.business_date) || !nullableAware(item.started_at) || !nullableAware(item.ended_at)
      || !finite(item[fields.numerator.key]) || !nullableFinite(item[fields.denominator.key] ?? null)) return unavailable;
    const category = fields.category ? item[fields.category.key] : null;
    if (fields.category && !text(category)) return unavailable;
    const baseline = fields.baseline ? item[fields.baseline.key] ?? null : null;
    if (!nullableFinite(baseline)) return unavailable;
    const fault = fields.faultCode ? item.fault_code ?? null : null;
    if (!nullableText(fault)) return unavailable;
    events.push({
      eventId: item.event_id, businessDate: item.business_date,
      startedAt: (item.started_at as string | null | undefined) ?? null,
      endedAt: (item.ended_at as string | null | undefined) ?? null,
      category: category as string | null, numerator: item[fields.numerator.key] as number,
      denominator: (item[fields.denominator.key] as number | null | undefined) ?? null,
      baseline: baseline as number | null, faultCode: fault as string | null,
    });
  }
  const topicCounts = object(details.topic_counts)
    ? Object.entries(details.topic_counts).filter((entry): entry is [string, number] => finite(entry[1]))
    : [];
  const textList = (value: unknown) => Array.isArray(value) ? value.filter(text) : [];
  return { state: "recorded", fields, events, breakdown: {
    totalCost: finite(details.total_cost) ? details.total_cost : null,
    serviceUnits: finite(details.service_units) ? details.service_units : null,
    topicCounts, machineIds: textList(details.machine_ids), faultCodes: textList(details.fault_codes),
  } };
}

function isRecordedForecast(value: unknown): value is RecordedForecast {
  if (!object(value)) return false;
  const spec = operationalDimensionSpec(value.targetMetric);
  if (spec === null) return false;
  if (value.valueKind !== undefined && value.valueKind !== "forecast" && value.valueKind !== "observed_window") {
    return false;
  }
  const observed = value.valueKind === "observed_window";
  if (value.dimension !== undefined) {
    if (!object(value.dimension)
      || value.dimension.key !== value.targetMetric
      || value.dimension.lightDimension !== spec.lightDimension
      || value.dimension.unit !== spec.unit
      || (value.dimension.metricValueUnit !== undefined && value.dimension.metricValueUnit !== spec.metricValueUnit)) {
      return false;
    }
  }
  // A rule over operational events is an observation; only a registered model
  // produces forecast horizons. Neither may be presented as the other.
  const hasValidBinding = observed
    ? spec.key !== "revenue" && value.modelBinding === null && isEventProducerBinding(value.producerBinding)
    : isModelBinding(value.modelBinding);
  if (!hasValidBinding) return false;
  const validValues = observed
    ? Array.isArray(value.bands) && value.bands.length === 0
      && isObservationWindow(value.observationWindow, spec.window)
    : Array.isArray(value.bands) && value.bands.length === 4
      && value.bands.every((band, index) => isBand(band) && band.horizonWeeks === [4, 8, 12, 24][index])
      && (value.observationWindow === undefined || value.observationWindow === null);
  if (!validValues) return false;
  if (value.metricValue !== undefined && !nullableFinite(value.metricValue)) return false;
  if (value.metricNumerator !== undefined && !nullableFinite(value.metricNumerator)) return false;
  if (value.metricDenominator !== undefined && !nullableFinite(value.metricDenominator)) return false;
  if (value.sourceEventIds !== undefined && !(Array.isArray(value.sourceEventIds) && value.sourceEventIds.every(text))) return false;
  if (value.dataProvenance !== undefined && !nullableText(value.dataProvenance)) return false;
  if (value.sourceClassification !== undefined && !isDataProvenance(value.sourceClassification)) return false;
  if (value.modelTrained !== undefined && typeof value.modelTrained !== "boolean") return false;
  if (value.calculationDetails !== undefined && !object(value.calculationDetails)) return false;
  const policy = value.policy;
  return ["alertId", "forecastOutputId", "predictionRunId", "trajectoryClass", "featureVersion"].every(key => text(value[key]))
    && finite(value.forecastVersion) && Number.isInteger(value.forecastVersion) && value.forecastVersion > 0
    && ["actualRevenue", "siteScoreGapRatio"].every(key => finite(value[key]))
    && turningPointsBound(value)
    && nullableFinite(value.siteScoreBaselineP50) && nullableFinite(value.dataQualityScore)
    && (value.dataStalenessDays === null || finite(value.dataStalenessDays)
      && Number.isInteger(value.dataStalenessDays) && value.dataStalenessDays >= 0)
    && awareTime(value.predictionOriginTime) && awareTime(value.scoredAt)
    && Array.isArray(value.sourceSnapshotIds) && value.sourceSnapshotIds.length > 0 && value.sourceSnapshotIds.every(text)
    && object(policy)
    && ["id", "version", "versionId"].every(key => text(policy[key]));
}

/** Optional execution-time evidence cannot grant current freshness or invent a policy. */
export function recordedQualityAtRun(forecast: RecordedForecast): QualityAtRun {
  const unavailable: QualityAtRun = { state: "unavailable", reason: "RECORDED_QUALITY_GUARD_UNAVAILABLE", data: null };
  const quality: unknown = forecast.qualityAtRun;
  if (!object(quality) || quality.state !== "recorded" || quality.reason !== null || !object(quality.data)) return unavailable;
  const saved = quality.data;
  if (saved.alertId !== forecast.alertId || saved.forecastOutputId !== forecast.forecastOutputId
    || saved.predictionRunId !== forecast.predictionRunId || !object(saved.policy)
    || saved.policy.id !== forecast.policy.id || saved.policy.version !== forecast.policy.version
    || saved.policy.versionId !== forecast.policy.versionId || !awareTime(saved.evaluatedAt)
    || !awareTime(forecast.featureSnapshotTime) || saved.featureSnapshotTime !== forecast.featureSnapshotTime
    || !awareTime(saved.featureSnapshotTime) || !finite(saved.maxStalenessDays)
    || !Number.isInteger(saved.maxStalenessDays) || saved.maxStalenessDays < 0
    || !(saved.stalenessDays === null || finite(saved.stalenessDays)
      && Number.isInteger(saved.stalenessDays) && saved.stalenessDays >= 0)
    || saved.stalenessDays !== forecast.dataStalenessDays || typeof saved.violated !== "boolean"
    || !(saved.onViolation === "SUPPRESS_HIGH_CONFIDENCE" || saved.onViolation === "SUPPRESS_ALERT")
    || !(saved.actualAlertLevel === "red" || saved.actualAlertLevel === "orange" || saved.actualAlertLevel === "yellow" || saved.actualAlertLevel === "green")
    || !(saved.thresholdAlertLevel === "red" || saved.thresholdAlertLevel === "orange" || saved.thresholdAlertLevel === "yellow" || saved.thresholdAlertLevel === "green")
    || !text(saved.alertReasonCode)) return unavailable;
  // Reject contradictory retained evidence; do not manufacture a new decision.
  if (saved.violated !== (saved.stalenessDays === null || saved.stalenessDays > saved.maxStalenessDays)
    || Date.parse(saved.featureSnapshotTime) > Date.parse(forecast.predictionOriginTime)) return unavailable;
  const expectedLevel = saved.violated && saved.onViolation === "SUPPRESS_ALERT" ? "green"
    : saved.violated && saved.onViolation === "SUPPRESS_HIGH_CONFIDENCE" && saved.thresholdAlertLevel === "red"
      ? "orange" : saved.thresholdAlertLevel;
  const spec = operationalDimensionSpec(forecast.targetMetric);
  const normalReason = spec?.alertReasonCode ?? "sitescore_gap";
  const expectedReason = saved.violated && (saved.onViolation === "SUPPRESS_ALERT" || saved.thresholdAlertLevel === "red")
    ? "data_quality_stale" : saved.thresholdAlertLevel === "green" ? "within_expected_band" : normalReason;
  if (saved.actualAlertLevel !== expectedLevel || saved.alertReasonCode !== expectedReason) return unavailable;
  return { state: "recorded", reason: null, data: {
    alertId: forecast.alertId, forecastOutputId: forecast.forecastOutputId, predictionRunId: forecast.predictionRunId,
    policy: forecast.policy, evaluatedAt: saved.evaluatedAt, featureSnapshotTime: saved.featureSnapshotTime,
    maxStalenessDays: saved.maxStalenessDays, stalenessDays: saved.stalenessDays, violated: saved.violated,
    onViolation: saved.onViolation, actualAlertLevel: saved.actualAlertLevel,
    thresholdAlertLevel: saved.thresholdAlertLevel, alertReasonCode: saved.alertReasonCode,
  } };
}

export function recordedAlertAtRun(forecast: RecordedForecast): AlertAtRun {
  const unavailable: AlertAtRun = { state: "unavailable", reason: "RECORDED_ALERT_EVIDENCE_UNAVAILABLE", data: null };
  const wire: unknown = forecast.alertAtRun;
  if (!object(wire) || wire.state !== "recorded" || wire.reason !== null || !object(wire.data)) return unavailable;
  const data = wire.data;
  if (data.alertId !== forecast.alertId || !text(data.reasonCode) || !awareTime(data.openedAt)
    || !(data.level === "red" || data.level === "orange" || data.level === "yellow" || data.level === "green")) return unavailable;
  return { state: "recorded", reason: null, data: {
    alertId: forecast.alertId, level: data.level, reasonCode: data.reasonCode, openedAt: data.openedAt,
  } };
}

const savedActionLabels: Record<SavedForecastAction, string> = {
  inspect_machine_uptime: "檢查設備可用率", review_staffing: "檢查現場人力", open_recovery_plan: "建立恢復計畫",
  launch_local_promotion: "評估在地促銷", review_price_packaging: "檢查價格與方案",
  review_local_demand: "檢查在地需求", create_intervention_candidate: "建立干預候選",
  review_unit_cost_drivers: "檢視單位費用異常因子",
  triage_cs_topic_cluster: "分流客服主題客訴",
  dispatch_equipment_maintenance: "派工檢修異常設備",
};
export const savedForecastActionLabel = (action: SavedForecastAction) => savedActionLabels[action];
const isSavedAction = (value: unknown): value is SavedForecastAction =>
  typeof value === "string" && Object.hasOwn(savedActionLabels, value);

export function recordedRecommendationAtAlert(forecast: RecordedForecast): RecommendationAtAlert {
  const unavailable: RecommendationAtAlert = { state: "unavailable", reason: "RECORDED_RECOMMENDATION_UNAVAILABLE", data: null };
  const alert = recordedAlertAtRun(forecast);
  const wire: unknown = forecast.recommendationAtAlert;
  if (alert.state !== "recorded" || !object(wire) || wire.state !== "recorded"
    || wire.reason !== null || !object(wire.data)) return unavailable;
  const data = wire.data;
  if (!text(data.handoffId) || data.alertId !== forecast.alertId
    || data.forecastOutputId !== forecast.forecastOutputId || data.predictionRunId !== forecast.predictionRunId
    || !object(data.policy) || data.policy.id !== forecast.policy.id || data.policy.version !== forecast.policy.version
    || data.policy.versionId !== forecast.policy.versionId || !awareTime(data.createdAt)
    || !(data.handoffStatus === "proposed" || data.handoffStatus === "dispatched")
    || !Array.isArray(data.actionIds) || data.actionIds.length === 0 || !data.actionIds.every(isSavedAction)
    || new Set(data.actionIds).size !== data.actionIds.length) return unavailable;
  return { state: "recorded", reason: null, data: {
    handoffId: data.handoffId, alertId: forecast.alertId, forecastOutputId: forecast.forecastOutputId,
    predictionRunId: forecast.predictionRunId, policy: forecast.policy, createdAt: data.createdAt,
    handoffStatus: data.handoffStatus, actionIds: data.actionIds,
  } };
}

/** The judged families, in the server method's order (modules/forecastops/domain/root_cause.py). */
export const ROOT_CAUSE_CATEGORIES: readonly RootCauseCategory[] = [
  "Revenue Residual", "Store-age Ramp", "Seasonality", "Equipment Availability", "Cost Unit",
  "Customer Experience", "Price", "Ad", "Promotion", "Competitor", "External Shock",
];
/** The server's CAUSE_EVIDENCE_ROLES; a contract test keeps both lists equal. */
export const ROOT_CAUSE_EVIDENCE_ROLES = [
  "supporting", "contradicting", "source_event", "pending_execution", "excluded_unassessed", "excluded_stale",
] as const;
const sha256Hex = (value: unknown) => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);

function isRootCauseEvidence(value: unknown): value is RootCauseEvidenceRef {
  return object(value) && ROOT_CAUSE_EVIDENCE_ROLES.some(role => role === value.role)
    && ["sourceKind", "sourceId", "sourceVersion"].every(key => text(value[key]))
    && ["recordedAt", "observedStart", "observedEnd"].every(key => awareTime(value[key]))
    && Date.parse(value.observedStart as string) <= Date.parse(value.observedEnd as string);
}

function isRootCauseJudgement(value: unknown, category: RootCauseCategory): value is RootCauseJudgement {
  if (!object(value) || value.category !== category || !text(value.reasonCode) || !text(value.rationale)
    || !object(value.calculation) || !Array.isArray(value.evidence) || !value.evidence.every(isRootCauseEvidence)
    || !Array.isArray(value.limitations) || !value.limitations.every(text)) return false;
  const cited = value.evidence.some(ref => ref.role === "supporting" || ref.role === "contradicting");
  // A supported or contradicted family must cite the recorded source it read.
  return value.state === "unknown" || ((value.state === "supported" || value.state === "contradicted") && cited);
}

/** Show a Stage C judgement only of this exact Forecast; never infer one. */
export function recordedRootCause(forecast: RecordedForecast): RootCauseAtForecast {
  const unavailable = (reason: RootCauseUnavailableReason): RootCauseAtForecast => ({
    state: "unavailable", reason, causeCandidate: null, evidenceStrength: null, dataConfidence: null });
  const wire: unknown = forecast.rootCause;
  if (!object(wire)) return unavailable("ROOT_CAUSE_CANDIDATE_UNPRODUCED");
  if (wire.state === "unavailable") {
    return wire.reason === "ROOT_CAUSE_EVIDENCE_UNAVAILABLE" || wire.reason === "ROOT_CAUSE_SOURCE_MISMATCH"
      ? unavailable(wire.reason) : unavailable("ROOT_CAUSE_CANDIDATE_UNPRODUCED");
  }
  const window = wire.observationWindow;
  if (wire.state !== "assessed" || wire.reason !== null
    || !["assessmentId", "methodId", "methodVersion", "evidenceId"].every(key => text(wire[key]))
    || !sha256Hex(wire.parameterSha256) || !sha256Hex(wire.sourceSha256)
    || !awareTime(wire.predictionOriginTime)
    || Date.parse(wire.predictionOriginTime) !== Date.parse(forecast.predictionOriginTime)
    || !object(window) || !awareTime(window.start) || !awareTime(window.end)
    || Date.parse(window.start) > Date.parse(window.end)
    || wire.causalEffectEstimated !== false || wire.accuracyValidated !== false
    || !Array.isArray(wire.judgements) || wire.judgements.length !== ROOT_CAUSE_CATEGORIES.length
    || !wire.judgements.every((row, index) => isRootCauseJudgement(row, ROOT_CAUSE_CATEGORIES[index]))) {
    return unavailable("ROOT_CAUSE_SOURCE_MISMATCH");
  }
  return wire as RootCauseAtForecast;
}

export function parseCurrentForecast(
  value: unknown, issueId: string, storeId: string,
): ForecastReadResult {
  if (!object(value) || payloadContainsSeedData(value) || !object(value.issue)
    || value.issue.id !== issueId || value.issue.storeId !== storeId || !object(value.forecast)
    || value.forecast.issueId !== issueId || value.forecast.storeId !== storeId) {
    return { state: "error", message: "預測回應與目前事件、門市或來源無法核對。" };
  }
  const envelope = value.forecast;
  if (envelope.status === "unavailable" && envelope.data === null && text(envelope.reason)) {
    return { state: "unavailable", reason: envelope.reason };
  }
  if (envelope.status !== "recorded" || envelope.reason !== null || !isRecordedForecast(envelope.data)
    || value.issue.source !== "forecastOps" || !object(value.issue.sourceRef)
    || value.issue.sourceRef.kind !== "forecastops.alert" || value.issue.sourceRef.id !== envelope.data.alertId
    || issueId !== `ISS-FC-${envelope.data.alertId}`) {
    return { state: "error", message: "預測資料缺少完整週期、執行來源或目前事件關聯。" };
  }
  return { state: "ready", forecast: envelope.data };
}

export async function readCurrentForecast({
  issueId, storeId, headers, guard, signal,
}: {
  issueId: string; storeId: string; headers: Record<string, string>;
  guard?: () => Promise<boolean>; signal: AbortSignal;
}): Promise<ForecastReadResult> {
  if (!guard) return { state: "unavailable", reason: "CURRENT_AUTHENTICATED_READ_REQUIRED" };
  const current = async () => {
    try { return !signal.aborted && await guard() && !signal.aborted; }
    catch { return false; }
  };
  const superseded = (): ForecastReadResult => ({ state: "superseded" });
  try {
    if (!await current()) return superseded();
    const response = await fetch(`/api/v1/operator/store-ops/issues/${encodeURIComponent(issueId)}/evidence`, {
      method: "GET", cache: "no-store", credentials: "same-origin", headers, signal,
    });
    if (!await current()) return superseded();
    const payload: unknown = await response.json();
    if (!await current()) return superseded();
    if (!response.ok) return { state: "error", message: "目前無法讀取這個事件的預測，請確認權限或重試。" };
    return parseCurrentForecast(payload, issueId, storeId);
  } catch {
    if (!await current()) return superseded();
    return { state: "error", message: "預測資料暫時無法取得，請稍後重試。" };
  }
}

function csvCell(value: string | number | null): string {
  const raw = value === null ? "" : String(value);
  const safe = typeof value === "string" && /^(?:[\t\r\n]|[\s\p{Cc}\p{Cf}]*[=+\-@])/u.test(raw) ? "'" + raw : raw;
  return '"' + safe.replaceAll('"', '""') + '"';
}

/** Same column names and values as the server's report CSV, so the two files cannot disagree. */
const provenanceColumns = [
  "data_provenance_business", "data_provenance_external", "data_provenance_basis", "data_provenance_reason",
  "data_provenance_recorded",
] as const;
function provenanceCells(forecast: RecordedForecast): (string | null)[] {
  const source = forecast.sourceClassification;
  return [source?.businessData ?? null, source?.externalData ?? null, source?.classificationBasis ?? null,
    source?.reasonCode ?? null, forecast.dataProvenance ?? forecast.producerBinding?.dataProvenance ?? null];
}

/** Only the four displayed rows and their displayed source identities. */
export function visibleForecastCsv(forecast: RecordedForecast, storeId: string): string {
  const quality = recordedQualityAtRun(forecast);
  const saved = quality.state === "recorded" ? quality.data : null;
  const spec = operationalDimensionSpec(forecast.targetMetric);
  const model = forecast.modelBinding;
  const producer = forecast.producerBinding ?? null;
  const featureSnapshotTime = forecast.featureSnapshotTime && awareTime(forecast.featureSnapshotTime)
    ? forecast.featureSnapshotTime : null;
  if (isObservedWindow(forecast)) {
    // One observed window row (no horizon or P10/P50/P90), followed by one
    // row per raw source event the window summed, from the same output.
    const window = forecast.observationWindow ?? null;
    const calculation = observedCalculation(forecast);
    const header = [
      "store_id", "value_kind", "target_metric", "dimension_label", "light_dimension",
      "observation_window", "window_start", "window_end",
      "metric_value", "metric_numerator", "metric_denominator", "metric_value_unit",
      "numerator_label", "numerator_unit", "denominator_label", "denominator_unit", "observed_unit",
      "forecast_output_id", "prediction_run_id", "feature_version", "policy_version_id",
      "prediction_origin_time", "scored_at", "source_snapshot_ids", "source_event_ids",
      ...provenanceColumns, "model_trained", "data_quality_score", "data_staleness_days",
      "producer_kind", "producer_name", "producer_version", "producer_engine",
      "feature_snapshot_time", "quality_guard_state_at_run", "quality_evaluated_at", "quality_max_staleness_days",
      "quality_violated_at_run", "quality_on_violation", "actual_alert_level_at_run",
      "threshold_alert_level_at_run", "alert_reason_code",
      "row_kind", "source_events_state", "total_cost", "service_units", "topic_counts", "machine_ids", "fault_codes",
      "event_id", "event_business_date", "event_started_at", "event_ended_at",
      "event_category_label", "event_category", "event_numerator_label", "event_numerator", "event_numerator_unit",
      "event_denominator_label", "event_denominator", "event_denominator_unit",
      "event_baseline_label", "event_baseline", "event_baseline_unit", "event_fault_code",
    ] as const;
    type Column = typeof header[number];
    const toRow = (record: Partial<Record<Column, string | number | null>>) => header.map(key => record[key] ?? null);
    const identity: Partial<Record<Column, string | number | null>> = {
      store_id: storeId, value_kind: "observed_window", target_metric: forecast.targetMetric,
      dimension_label: spec?.label ?? null, light_dimension: spec?.lightDimension ?? null,
      observation_window: window?.window ?? spec?.window ?? null,
      window_start: window?.start ?? null, window_end: window?.end ?? null,
      forecast_output_id: forecast.forecastOutputId, prediction_run_id: forecast.predictionRunId,
      source_events_state: calculation.state,
    };
    const breakdown = calculation.state === "recorded" ? calculation.breakdown : null;
    const summary = toRow({
      ...identity,
      metric_value: forecast.metricValue ?? null, metric_numerator: forecast.metricNumerator ?? null,
      metric_denominator: forecast.metricDenominator ?? null, metric_value_unit: spec?.metricValueUnit ?? null,
      numerator_label: spec?.numeratorLabel ?? null, numerator_unit: spec?.numeratorUnit ?? null,
      denominator_label: spec?.denominatorLabel ?? null, denominator_unit: spec?.denominatorUnit ?? null,
      observed_unit: spec?.unit ?? null,
      feature_version: forecast.featureVersion, policy_version_id: forecast.policy.versionId,
      prediction_origin_time: forecast.predictionOriginTime, scored_at: forecast.scoredAt,
      source_snapshot_ids: forecast.sourceSnapshotIds.join(";"),
      source_event_ids: (forecast.sourceEventIds ?? producer?.sourceEventIds ?? []).join(";"),
      ...Object.fromEntries(provenanceCells(forecast).map((value, index) => [provenanceColumns[index], value])),
      model_trained: "false",
      data_quality_score: forecast.dataQualityScore, data_staleness_days: forecast.dataStalenessDays,
      producer_kind: producer?.producerKind ?? null, producer_name: producer?.producerName ?? null,
      producer_version: producer?.producerVersion ?? null, producer_engine: producer?.engine ?? null,
      feature_snapshot_time: featureSnapshotTime,
      quality_guard_state_at_run: quality.state, quality_evaluated_at: saved?.evaluatedAt ?? null,
      quality_max_staleness_days: saved?.maxStalenessDays ?? null,
      quality_violated_at_run: saved ? String(saved.violated) : null, quality_on_violation: saved?.onViolation ?? null,
      actual_alert_level_at_run: saved?.actualAlertLevel ?? null,
      threshold_alert_level_at_run: saved?.thresholdAlertLevel ?? null, alert_reason_code: saved?.alertReasonCode ?? null,
      row_kind: "observed_window",
      total_cost: breakdown?.totalCost ?? null, service_units: breakdown?.serviceUnits ?? null,
      topic_counts: breakdown ? breakdown.topicCounts.map(([topic, count]) => `${topic}:${count}`).join(";") : null,
      machine_ids: breakdown ? breakdown.machineIds.join(";") : null,
      fault_codes: breakdown ? breakdown.faultCodes.join(";") : null,
    });
    const eventRows = calculation.state === "recorded" ? calculation.events.map(event => toRow({
      ...identity, row_kind: "source_event",
      event_id: event.eventId, event_business_date: event.businessDate,
      event_started_at: event.startedAt, event_ended_at: event.endedAt,
      event_category_label: calculation.fields.category?.label ?? null, event_category: event.category,
      event_numerator_label: calculation.fields.numerator.label, event_numerator: event.numerator,
      event_numerator_unit: calculation.fields.numerator.unit,
      event_denominator_label: calculation.fields.denominator.label, event_denominator: event.denominator,
      event_denominator_unit: calculation.fields.denominator.unit,
      event_baseline_label: calculation.fields.baseline?.label ?? null, event_baseline: event.baseline,
      event_baseline_unit: calculation.fields.baseline?.unit ?? null, event_fault_code: event.faultCode,
    })) : [];
    const rows: (string | number | null)[][] = [[...header], summary, ...eventRows];
    return "\uFEFF" + rows.map(row => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
  }
  if (forecast.targetMetric !== "revenue") {
    const metricValue = forecast.metricValue ?? forecast.siteScoreGapRatio;
    const metricNumerator = forecast.metricNumerator ?? forecast.actualRevenue;
    const metricDenominator = forecast.metricDenominator ?? forecast.siteScoreBaselineP50;
    const sourceEventIds = forecast.sourceEventIds ?? producer?.sourceEventIds ?? [];
    const modelTrained = forecast.modelTrained ?? (model !== null);
    const rows: (string | number | null)[][] = [[
      "store_id", "horizon_weeks", "p10", "p50", "p90",
      "metric_value", "metric_numerator", "metric_denominator",
      "numerator_label", "numerator_unit", "denominator_label", "denominator_unit",
      "metric_value_unit", "forecast_unit", "target_metric", "dimension_label", "light_dimension", "observation_window",
      "forecast_output_id", "prediction_run_id", "feature_version", "policy_version_id",
      "prediction_origin_time", "scored_at", "source_snapshot_ids", "source_event_ids",
      ...provenanceColumns, "model_trained", "data_quality_score", "data_staleness_days",
      "producer_kind", "producer_name", "producer_version",
      "model_id", "model_name", "model_version", "model_stage", "model_engine",
      "artifact_sha256", "dataset_snapshot_id", "feature_schema_version", "label_version", "registry_version",
      "feature_snapshot_time", "quality_guard_state_at_run", "quality_evaluated_at", "quality_max_staleness_days",
      "quality_violated_at_run", "quality_on_violation", "actual_alert_level_at_run",
      "threshold_alert_level_at_run", "alert_reason_code",
    ], ...forecast.bands.map(band => [
      storeId, band.horizonWeeks, band.p10, band.p50, band.p90,
      metricValue, metricNumerator, metricDenominator,
      spec?.numeratorLabel ?? null, spec?.numeratorUnit ?? null,
      spec?.denominatorLabel ?? null, spec?.denominatorUnit ?? null,
      spec?.metricValueUnit ?? null, spec?.unit ?? null, forecast.targetMetric, spec?.label ?? null,
      spec?.lightDimension ?? null, spec?.window ?? null,
      forecast.forecastOutputId, forecast.predictionRunId, forecast.featureVersion, forecast.policy.versionId,
      forecast.predictionOriginTime, forecast.scoredAt,
      forecast.sourceSnapshotIds.join(";"), sourceEventIds.join(";"),
      ...provenanceCells(forecast), String(modelTrained), forecast.dataQualityScore, forecast.dataStalenessDays,
      producer?.producerKind ?? null, producer?.producerName ?? null, producer?.producerVersion ?? null,
      model?.model_id ?? null, model?.model_name ?? null, model?.model_version ?? null,
      model?.model_stage ?? null, model?.model_engine ?? producer?.engine ?? null,
      model?.artifact_sha256 ?? null, model?.dataset_snapshot_id ?? null,
      model?.feature_schema_version ?? null, model?.label_version ?? null, model?.registry_version ?? null,
      featureSnapshotTime,
      quality.state, saved?.evaluatedAt ?? null, saved?.maxStalenessDays ?? null,
      saved ? String(saved.violated) : null, saved?.onViolation ?? null, saved?.actualAlertLevel ?? null,
      saved?.thresholdAlertLevel ?? null, saved?.alertReasonCode ?? null,
    ])];
    return "\uFEFF" + rows.map(row => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
  }
  const turningIndex = forecast.turningPointIndex;
  const turningProbability = forecast.turningPointCalibratedProbability;
  const rows: (string | number | null)[][] = [[
    "store_id", "horizon_weeks", "p10", "p50", "p90", "actual_revenue", "sitescore_baseline_p50",
    "forecast_output_id", "prediction_run_id", "model_id", "model_version", "feature_version",
    "policy_version_id", "prediction_origin_time", "scored_at", "source_snapshot_ids",
    "trajectory_class", "sitescore_gap_ratio",
    "turning_point_heuristic_index", "turning_point_heuristic_index_calibration_status",
    "turning_point_heuristic_index_unobserved_reason", "turning_point_calibrated_probability",
    "turning_point_calibration_status", "turning_point_calibrated_probability_unobserved_reason",
    "turning_point_event_version", "turning_point_label_matures_at",
    "data_quality_score", "data_staleness_days",
    "model_name", "model_stage", "model_engine", "artifact_sha256", "dataset_snapshot_id", "feature_schema_version", "label_version", "registry_version",
    "feature_snapshot_time", "quality_guard_state_at_run", "quality_evaluated_at", "quality_max_staleness_days",
    "quality_violated_at_run", "quality_on_violation", "actual_alert_level_at_run", "threshold_alert_level_at_run", "alert_reason_code",
    "target_metric", "dimension_label", "light_dimension", "forecast_unit", "denominator_label", "observation_window",
    "metric_value_unit", ...provenanceColumns,
  ], ...forecast.bands.map(band => [
    storeId, band.horizonWeeks, band.p10, band.p50, band.p90, forecast.actualRevenue, forecast.siteScoreBaselineP50,
    forecast.forecastOutputId, forecast.predictionRunId, model?.model_id ?? null, model?.model_version ?? null,
    forecast.featureVersion, forecast.policy.versionId, forecast.predictionOriginTime, forecast.scoredAt,
    forecast.sourceSnapshotIds.join(";"),
    forecast.trajectoryClass, forecast.siteScoreGapRatio,
    turningIndex.value, turningIndex.calibrationStatus, turningIndex.unobservedReason,
    turningProbability.value, turningProbability.calibrationStatus, turningProbability.unobservedReason,
    turningIndex.eventDefinition.eventVersion, turningIndex.labelMaturesAt,
    forecast.dataQualityScore, forecast.dataStalenessDays,
    model?.model_name ?? null, model?.model_stage ?? null, model?.model_engine ?? null,
    model?.artifact_sha256 ?? null, model?.dataset_snapshot_id ?? null, model?.feature_schema_version ?? null,
    model?.label_version ?? null, model?.registry_version ?? null,
    featureSnapshotTime,
    quality.state, saved?.evaluatedAt ?? null, saved?.maxStalenessDays ?? null,
    saved ? String(saved.violated) : null, saved?.onViolation ?? null, saved?.actualAlertLevel ?? null,
    saved?.thresholdAlertLevel ?? null, saved?.alertReasonCode ?? null,
    forecast.targetMetric, spec?.label ?? null, spec?.lightDimension ?? null,
    spec?.unit ?? null, spec?.denominatorLabel ?? null, spec?.window ?? null,
    spec?.metricValueUnit ?? null, ...provenanceCells(forecast),
  ])];
  return "\uFEFF" + rows.map(row => row.map(csvCell).join(",")).join("\r\n") + "\r\n";
}

export type ForecastReportFormat = "json" | "csv" | "pdf";

export async function downloadRecordedForecastReport({
  issueId, storeId, forecast, format, headers, guard, fetcher = fetch,
}: {
  issueId: string; storeId: string; forecast: RecordedForecast; format: ForecastReportFormat;
  headers: Record<string, string>; guard?: () => Promise<boolean>; fetcher?: typeof fetch;
}): Promise<{ blob: Blob; filename: string; sha256: string }> {
  if (!guard || !["json", "csv", "pdf"].includes(format)) {
    throw new Error("目前登入者未取得已驗證的預測報告匯出權限。");
  }
  const current = async () => {
    try { return await guard(); }
    catch { return false; }
  };
  if (!await current()) throw new Error("登入身分或授權範圍已變更，請重新核對來源。");
  const query = new URLSearchParams({
    format,
    expected_output_id: forecast.forecastOutputId,
    expected_forecast_version: String(forecast.forecastVersion),
  });
  const response = await fetcher(
    `/api/v1/operator/store-ops/issues/${encodeURIComponent(issueId)}/forecast/report?${query.toString()}`,
    { method: "GET", cache: "no-store", credentials: "same-origin", headers },
  );
  if (!await current()) throw new Error("登入身分或授權範圍已變更，請重新核對來源。");
  if (!response.ok) throw new Error(`預測報告下載未完成（HTTP ${response.status}）。`);
  const bytes = await response.arrayBuffer();
  if (!await current()) throw new Error("登入身分或授權範圍已變更，請重新核對來源。");
  const sha256 = Array.from(
    new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
    v => v.toString(16).padStart(2, "0"),
  ).join("");
  if (!await current()) throw new Error("登入身分或授權範圍已變更，請重新核對來源。");
  const expectedMedia = { json: "application/json", csv: "text/csv", pdf: "application/pdf" }[format];
  const etag = response.headers.get("ETag") ?? "";
  if (bytes.byteLength < 1
    || response.headers.get("X-Content-SHA256") !== sha256
    || !new RegExp(`^"${sha256}:[a-f0-9]{64}"$`).test(etag)
    || response.headers.get("Content-Type")?.split(";")[0] !== expectedMedia) {
    throw new Error("預測報告雜湊或格式無法核對。");
  }
  const safeStore = storeId.replace(/[^a-zA-Z0-9_.-]/g, "_");
  return {
    blob: new Blob([bytes], { type: expectedMedia }),
    filename: `forecast-${safeStore}-v${forecast.forecastVersion}.${format}`,
    sha256,
  };
}
