import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StoreOpsForecastSection } from "../StoreOpsForecastSection";
import {
  observedCalculation, operationalDimensionSpec, parseCurrentForecast, readCurrentForecast, ROOT_CAUSE_CATEGORIES,
  ROOT_CAUSE_EVIDENCE_ROLES, visibleForecastCsv, type ForecastBand, type ForecastReadGuardFactory, type RecordedForecast,
  type TurningPointOutput,
} from "../storeOpsForecastClient";

const STORE = "store-owned";
const ISSUE = "ISS-FC-alert-owned";
const HORIZONS: ForecastBand["horizonWeeks"][] = [4, 8, 12, 24];

// Turning-point outputs bound to the fixture's own output version, recomputed
// after a fixture changes its run, model or producer identity.
function turningPoint(
  data: RecordedForecast, outputKind: TurningPointOutput["outputKind"], value: number | null,
  unobservedReason: string | null,
): TurningPointOutput {
  const model = data.modelBinding; const producer = data.producerBinding ?? null;
  return {
    outputKind, value, calibrationStatus: "uncalibrated", unobservedReason,
    method: outputKind === "heuristic_index" ? "bounded(abs((latest - first) / max(first, 1.0)) * 0.8)" : null,
    eventDefinition: {
      eventId: "revenue_trajectory_reversal", eventVersion: "revenue-trajectory-reversal-v1", horizonDays: 28,
      direction: "against_current_trajectory", minChangeRatio: 0.1, description: "fixture event definition",
    },
    labelMaturityWindowDays: 28,
    labelMaturesAt: new Date(Date.parse(data.predictionOriginTime) + 28 * 86_400_000).toISOString(),
    denominator: outputKind === "heuristic_index"
      ? { kind: "first_observation_revenue", value: 100, observationCount: 28 }
      : { kind: "matured_label_sample_count", value: null, observationCount: null },
    calibrationLimitations: ["fixture limitation"], calibrationEvidence: null,
    asOf: data.predictionOriginTime, asOfSource: "prediction_origin_time",
    binding: {
      forecastOutputId: data.forecastOutputId, predictionRunId: data.predictionRunId,
      engineName: model?.model_engine ?? producer?.engine ?? "", modelName: model?.model_name ?? producer?.producerName ?? "",
      modelVersion: model?.model_id ?? producer?.producerVersion ?? "",
      trainingDatasetSnapshotId: model?.dataset_snapshot_id ?? null, inputDatasetFingerprint: "forecast-input-dataset-owned",
    },
  };
}

/** A calibrated probability whose labels matured by the fixture's origin. */
function calibrateTurningPoint(data: RecordedForecast): TurningPointOutput {
  const output = turningPoint(data, "calibrated_probability", 0.3, null);
  output.calibrationStatus = "calibrated"; output.calibrationLimitations = [];
  output.denominator.value = 240;
  output.calibrationEvidence = { datasetId: "dataset-tp-calibration", method: "isotonic", reliabilityMetric: "brier",
    reliabilityValue: 0.18, labelMaturedThrough: data.predictionOriginTime };
  data.turningPointCalibratedProbability = output;
  return output;
}

function bindTurningPoints<T extends RecordedForecast>(data: T, index: number | null = 0.2): T {
  data.turningPointIndex = turningPoint(data, "heuristic_index", index, index === null ? "insufficient_history_for_change" : null);
  data.turningPointCalibratedProbability = turningPoint(data, "calibrated_probability", null, "no_calibrated_turning_point_model");
  return data;
}

// Isolated wire fixture for consumer controls. No model was run or approved.
function forecast(): RecordedForecast {
  return bindTurningPoints({
    alertId: "alert-owned", forecastOutputId: "forecast-owned", predictionRunId: "run-owned",
    forecastVersion: 3, targetMetric: "revenue",
    bands: HORIZONS.map(weeks => ({
      horizonWeeks: weeks,
      p10: weeks * 10, p50: weeks * 10 + 5, p90: weeks * 10 + 10,
    })),
    actualRevenue: 0, siteScoreBaselineP50: 100, siteScoreGapRatio: -1,
    trajectoryClass: "declining",
    predictionOriginTime: "2026-10-15T00:00:00+00:00", scoredAt: "2026-10-15T00:01:00+00:00",
    featureVersion: "features-owned", sourceSnapshotIds: ["pos-owned"],
    dataQualityScore: null, dataStalenessDays: null,
    modelBinding: {
      model_service: "forecastops", model_id: "model-owned", model_name: "model-owner", model_version: "7",
      model_stage: "production", dataset_snapshot_id: "dataset-owned", feature_schema_version: "schema-owned",
      label_version: "label-owned", artifact_sha256: "a".repeat(64), model_engine: "registered-oss",
      registry_version: "registry-owned", source_run_id: "training-run-owned", mlflow_run_id: null,
      model_approved_by: null, model_approved_at: null, binding_resolved_at: "2026-10-15T00:00:00+00:00",
    },
    policy: { id: "policy-owned", version: "policy-v1", versionId: "policy-tenant-version" },
  } as unknown as RecordedForecast);
}

const SIMULATED_SOURCE = { businessData: "SIMULATED", externalData: "unknown", classificationBasis: "recorded_metadata",
  reasonCode: "FORECAST_SOURCE_DATA_PROVENANCE_NOT_RECORDED_PARTIAL", sourceSnapshotIds: ["pos-owned"] } as const;

function envelope() {
  return {
    issue: { id: ISSUE, storeId: STORE, source: "forecastOps", sourceRef: { kind: "forecastops.alert", id: "alert-owned" } },
    forecast: { status: "recorded", reason: null, issueId: ISSUE, storeId: STORE, data: forecast() },
  };
}

function deferred<T>() {
  let settle: (value: T) => void = () => { throw new Error("Deferred not initialized"); };
  let fail: (reason: unknown) => void = () => { throw new Error("Deferred not initialized"); };
  const promise = new Promise<T>((resolve, reject) => { settle = resolve; fail = reject; });
  return { promise, resolve: (value: T) => settle(value), reject: (reason: unknown) => fail(reason) };
}

function ownerLease() {
  let epoch = 0;
  const capture: ForecastReadGuardFactory = current => {
    const original = epoch;
    return async () => current() && epoch === original;
  };
  return { capture, rotate: () => { ++epoch; } };
}

function reply(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
}

beforeEach(() => { vi.stubEnv("NEXT_PUBLIC_ODP_PRODUCT_MODE", "production"); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

describe("Store Ops actual Forecast consumer", () => {
  it("renders the four original intervals, visible table, zero actual and real source identities", async () => {
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(reply(envelope())); vi.stubGlobal("fetch", fetcher);
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    const table = await screen.findByRole("table", { name: /四個原始預測週期/ });
    expect(within(table).getAllByRole("row")).toHaveLength(5);
    for (const weeks of [4, 8, 12, 24]) expect(within(table).getByText(`${weeks} 週`)).toBeVisible();
    expect(within(table).getByText("45")).toBeVisible();
    expect(screen.getByText(/實際營收：0；SiteScore P50 基準：100/)).toBeVisible();
    expect(screen.getByText(/資料品質：未提供；來源距預測日：未提供/)).toBeVisible();
    const turning = screen.getByTestId("forecast-turning-point");
    expect(turning).toHaveTextContent("轉折啟發式指標：0.2（未校準啟發式指標，不是機率）");
    expect(turning).toHaveTextContent("轉折校準機率：未提供（未校準；no_calibrated_turning_point_model）");
    expect(turning).not.toHaveTextContent("20%");
    expect(screen.getByRole("img", { name: /四個預測週期/ })).toBeVisible();
    fireEvent.click(screen.getByText("版本與來源"));
    expect(screen.getByText("run-owned")).toBeVisible();
    expect(screen.getByText("2026-10-15T00:00:00+00:00")).toBeVisible();
    expect(screen.getByText("pos-owned")).toBeVisible();
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][0]).toBe(`/api/v1/operator/store-ops/issues/${ISSUE}/evidence`);
    expect(fetcher.mock.calls[0][1]).toMatchObject({ method: "GET", cache: "no-store", credentials: "same-origin",
      headers: { "X-Operator-Role": "ops-lead" } });
    expect(fetcher.mock.calls[0][1]).not.toHaveProperty("body");
    expect(screen.queryByText(/28 天/)).not.toBeInTheDocument();
  });

  const malformed: [string, (value: ReturnType<typeof envelope>) => void][] = [
    ["wrong issue", value => { value.issue.id = "unrelated"; }],
    ["wrong store", value => { value.issue.storeId = "unrelated"; }],
    ["wrong envelope store", value => { value.forecast.storeId = "unrelated"; }],
    ["wrong alert", value => { value.issue.sourceRef.id = "unrelated"; }],
    ["duplicate horizon", value => { value.forecast.data.bands[3].horizonWeeks = 4; }],
    ["missing horizon", value => { value.forecast.data.bands.pop(); }],
    ["nonfinite interval", value => { value.forecast.data.bands[2].p90 = Number.POSITIVE_INFINITY; }],
    ["unordered interval", value => { value.forecast.data.bands[2].p10 = 999; }],
    ["missing run", value => { value.forecast.data.predictionRunId = ""; }],
    ["naive origin", value => { value.forecast.data.predictionOriginTime = "2026-10-15T00:00:00"; }],
    ["malformed origin", value => { value.forecast.data.predictionOriginTime = "2026-02-30T00:00:00Z"; }],
    ["baseline", value => { value.forecast.data.modelBinding!.model_engine = "baseline"; }],
    ["missing model identity", value => { value.forecast.data.modelBinding!.model_id = ""; }],
    ["missing artifact evidence", value => { value.forecast.data.modelBinding!.artifact_sha256 = "invalid"; }],
    ["missing source", value => { value.forecast.data.sourceSnapshotIds = []; }],
    ["uncalibrated turning point published as a probability", value => {
      const probability = value.forecast.data.turningPointCalibratedProbability;
      probability.value = 0.4; probability.unobservedReason = null;
    }],
    ["heuristic turning point index claiming calibration", value => {
      value.forecast.data.turningPointIndex.calibrationStatus = "calibrated";
    }],
    ["unobserved turning point index filled with zero", value => {
      const index = value.forecast.data.turningPointIndex;
      index.value = 0; index.unobservedReason = "insufficient_history_for_change";
    }],
    ["turning point index without value or reason", value => {
      value.forecast.data.turningPointIndex.value = null;
    }],
    ["turning point bound to another run", value => {
      value.forecast.data.turningPointIndex.binding.predictionRunId = "run-other";
    }],
    ["turning point bound to another model version", value => {
      value.forecast.data.turningPointCalibratedProbability.binding.modelVersion = "model-other";
      value.forecast.data.turningPointIndex.binding.modelVersion = "model-other";
    }],
    ["turning point outputs bound to different datasets", value => {
      value.forecast.data.turningPointCalibratedProbability.binding.inputDatasetFingerprint = "forecast-input-dataset-other";
    }],
    ["turning point as_of from another time", value => {
      value.forecast.data.turningPointIndex.asOf = "2026-10-14T00:00:00+00:00";
    }],
    ["calibrated turning point named without calibration evidence", value => {
      calibrateTurningPoint(value.forecast.data).calibrationEvidence = null;
    }],
    ["calibrated turning point whose labels had not matured by the origin", value => {
      const data = value.forecast.data;
      calibrateTurningPoint(data).calibrationEvidence!.labelMaturedThrough =
        new Date(Date.parse(data.predictionOriginTime) + 1000).toISOString();
    }],
    ["calibrated turning point without a matured-label denominator", value => {
      calibrateTurningPoint(value.forecast.data).denominator.value = null;
    }],
  ];
  it.each(malformed)("rejects %s without synthesizing another horizon or source", (_name, mutate) => {
    const value = envelope(); mutate(value);
    expect(parseCurrentForecast(value, ISSUE, STORE).state).toBe("error");
  });

  it("keeps explicit unavailable distinct from zero and never substitutes a fixture", async () => {
    const value = envelope();
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply({ ...value, forecast: {
      status: "unavailable", reason: "CURRENT_FORECAST_SOURCE_UNAVAILABLE", issueId: ISSUE, storeId: STORE, data: null,
    } })));
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    expect(await screen.findByText(/此事件尚無可核對的預測資料/)).toBeVisible();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /匯出/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/實際營收：0/)).not.toBeInTheDocument();
  });

  it("does not fetch without the Console authenticated read owner", async () => {
    const fetcher = vi.fn<typeof fetch>(); vi.stubGlobal("fetch", fetcher);
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" />);
    expect(await screen.findByText(/此事件尚無可核對的預測資料/)).toBeVisible();
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("does not fetch without the Console owner epoch even if a guard function is supplied", async () => {
    const fetcher = vi.fn<typeof fetch>(); vi.stubGlobal("fetch", fetcher); const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    expect(await screen.findByText(/此事件尚無可核對的預測資料/)).toBeVisible();
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("rejects response seed metadata even when the Forecast subtree looks complete", () => {
    expect(parseCurrentForecast({ ...envelope(), _meta: { dataMode: "fixture" } }, ISSUE, STORE).state).toBe("error");
  });

  it("does not adopt a response after its authenticated owner changes during HTTP", async () => {
    const response = deferred<Response>(); const owner = ownerLease();
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockReturnValue(response.promise));
    const result = readCurrentForecast({ issueId: ISSUE, storeId: STORE, headers: {},
      guard: owner.capture(() => true), signal: new AbortController().signal });
    await act(async () => { await Promise.resolve(); });
    owner.rotate(); response.resolve(reply(envelope()));
    expect(await result).toEqual({ state: "superseded" });
  });

  it("rejects A to B to A epochs while JSON is pending", async () => {
    const body = deferred<unknown>(); const response = reply({}); const owner = ownerLease();
    vi.spyOn(response, "json").mockReturnValue(body.promise);
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(response));
    const result = readCurrentForecast({ issueId: ISSUE, storeId: STORE, headers: {},
      guard: owner.capture(() => true), signal: new AbortController().signal });
    await waitFor(() => expect(response.json).toHaveBeenCalledTimes(1));
    owner.rotate(); owner.rotate(); body.resolve(envelope());
    expect(await result).toEqual({ state: "superseded" });
  });

  it("a stale JSON failure cannot replace the new current object's forecast", async () => {
    const pending = deferred<unknown>(); const stale = reply({});
    vi.spyOn(stale, "json").mockReturnValue(pending.promise);
    const newer = envelope(); newer.issue.id = "ISS-FC-alert-new"; newer.issue.sourceRef.id = "alert-new";
    newer.forecast.issueId = newer.issue.id; newer.forecast.data.alertId = "alert-new";
    newer.forecast.data.predictionRunId = "run-new"; bindTurningPoints(newer.forecast.data);
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(stale).mockResolvedValue(reply(newer));
    vi.stubGlobal("fetch", fetcher); const owner = ownerLease();
    const view = render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    await waitFor(() => expect(stale.json).toHaveBeenCalledTimes(1));
    owner.rotate();
    view.rerender(<StoreOpsForecastSection scopeKey="owner-b" issueId={newer.issue.id} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    await screen.findByRole("table");
    await act(async () => { pending.reject(new Error("Previous response JSON failure")); });
    fireEvent.click(screen.getByText("版本與來源"));
    expect(screen.getByText("run-new")).toBeVisible();
    expect(screen.queryByText("run-owned")).not.toBeInTheDocument();
    expect(screen.queryByText(/暫時無法取得/)).not.toBeInTheDocument();
  });

  it("masks the old owner's already displayed table immediately on a new Console epoch", async () => {
    const next = deferred<Response>(); const owner = ownerLease();
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(reply(envelope())).mockReturnValueOnce(next.promise);
    vi.stubGlobal("fetch", fetcher);
    const view = render(<StoreOpsForecastSection scopeKey="owner-a:1" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    await screen.findByRole("table"); owner.rotate();
    view.rerender(<StoreOpsForecastSection scopeKey="owner-b:2" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /匯出目前顯示/ })).not.toBeInTheDocument();
    const current = envelope(); current.forecast.data.predictionRunId = "run-current-owner";
    bindTurningPoints(current.forecast.data);
    await act(async () => { next.resolve(reply(current)); });
    await screen.findByRole("table"); fireEvent.click(screen.getByText("版本與來源"));
    expect(screen.getByText("run-current-owner")).toBeVisible();
    expect(screen.queryByText("run-owned")).not.toBeInTheDocument();
  });

  it.each([403, 503])("rejects a stale HTTP %s without adopting its error body", async status => {
    const response = deferred<Response>(); const owner = ownerLease();
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockReturnValue(response.promise));
    const result = readCurrentForecast({ issueId: ISSUE, storeId: STORE, headers: {},
      guard: owner.capture(() => true), signal: new AbortController().signal });
    await act(async () => { await Promise.resolve(); });
    owner.rotate(); response.resolve(reply({ detail: "previous account response" }, status));
    expect(await result).toEqual({ state: "superseded" });
  });

  it("checks the source read's own owner again before visible-data export", async () => {
    const owner = ownerLease(); const create = vi.fn(() => "blob:owned");
    vi.stubGlobal("URL", class extends URL { static createObjectURL = create; static revokeObjectURL = vi.fn(); });
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(envelope())));
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    await screen.findByRole("table"); owner.rotate();
    fireEvent.click(screen.getByRole("button", { name: /匯出目前顯示/ }));
    await waitFor(() => expect(screen.getByRole("button", { name: /匯出目前顯示/ })).toBeEnabled());
    expect(create).not.toHaveBeenCalled();
  });

  it("exports exactly the four visible rows and preserves zero while escaping formula strings", () => {
    const data = forecast(); data.sourceSnapshotIds = ["@untrusted-source"];
    const csv = visibleForecastCsv(data, "=untrusted-store");
    const rows = csv.replace(/^\uFEFF/, "").trimEnd().split("\r\n");
    expect(rows).toHaveLength(5);
    expect(rows[0]).toContain('"prediction_run_id"');
    expect(rows[1]).toContain('"\'=untrusted-store","4","40","45","50","0","100"');
    expect(rows[1]).toContain('"\'@untrusted-source"');
    expect(csv).not.toContain("artifact_uri");
    expect(csv).not.toContain("daily");
  });

  it("keeps an unobserved turning point index null with its reason in view and CSV", async () => {
    const value = envelope(); bindTurningPoints(value.forecast.data, null);
    const parsed = parseCurrentForecast(value, ISSUE, STORE);
    if (parsed.state !== "ready") throw new Error("Expected unobserved turning point to parse");
    expect(parsed.forecast.turningPointIndex.value).toBeNull();
    const cells = visibleForecastCsv(parsed.forecast, STORE).replace(/^\uFEFF/, "").trimEnd().split("\r\n")
      .map(line => line.slice(1, -1).split('","'));
    const row = Object.fromEntries(cells[0].map((key, index) => [key, cells[1][index]]));
    expect(cells[0]).not.toContain("turning_point_probability");
    expect(row.turning_point_heuristic_index).toBe("");
    expect(row.turning_point_heuristic_index_calibration_status).toBe("uncalibrated");
    expect(row.turning_point_heuristic_index_unobserved_reason).toBe("insufficient_history_for_change");
    expect(row.turning_point_calibrated_probability).toBe("");
    expect(row.turning_point_calibration_status).toBe("uncalibrated");
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(value)));
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    expect(await screen.findByTestId("forecast-turning-point")).toHaveTextContent(
      "轉折啟發式指標：未觀測（insufficient_history_for_change）");
  });

  it("labels a calibrated turning point as a probability only with matured evidence", async () => {
    const value = envelope(); calibrateTurningPoint(value.forecast.data);
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(value)));
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    const turning = await screen.findByTestId("forecast-turning-point");
    expect(turning).toHaveTextContent("轉折校準機率：30%（已校準機率）");
    expect(turning).toHaveTextContent("轉折啟發式指標：0.2（未校準啟發式指標，不是機率）");
  });

  it("nullable baseline stays unavailable and never becomes a fabricated zero", () => {
    const value = envelope(); value.forecast.data.siteScoreBaselineP50 = null;
    const result = parseCurrentForecast(value, ISSUE, STORE);
    expect(result.state).toBe("ready");
    if (result.state !== "ready") throw new Error("Expected exact recorded DTO");
    expect(result.forecast.siteScoreBaselineP50).toBeNull();
  });
});

describe("visible Forecast CSV leading whitespace and controls", () => {
  it.each([
    ["LF formula", "\n=1+1"], ["space formula", "   =1+1"],
    ["mixed whitespace plus", " \t\r\n+SUM(A1)"], ["C0 minus", "\u0000-1"],
    ["escape at", "\u001b@SUM(A1)"], ["C1 formula", "\u0085=1+1"],
    ["NBSP plus", "\u00a0+1"], ["BOM minus", "\ufeff-1"],
    ["zero width format", "\u200b=1+1"], ["direction format", "\u202e@SUM(A1)"],
    ["original tab", "\tstore"], ["original CR", "\rstore"], ["LF text", "\nstore"],
  ])("quotes %s as text without stripping the original value", (_name, value) => {
    const csv = visibleForecastCsv(forecast(), value);
    const quoted = '"' + ("'" + value).replaceAll('"', '""') + '",';
    expect(csv.split("\r\n" + quoted)).toHaveLength(5);
  });

  it.each(["   store-name", "\u200bstore-name", "store=label", "source-1", "0", "123"])(
    "preserves benign metadata string %s", value => {
      const csv = visibleForecastCsv(forecast(), value);
      expect(csv.split('\r\n"' + value + '",')).toHaveLength(5);
      expect(csv).not.toContain('\r\n"\'' + value + '",');
    },
  );

  it("keeps actual negative numbers numeric and original zero unchanged", () => {
    const data = forecast(); data.bands[0] = { horizonWeeks: 4, p10: -45, p50: -30, p90: -10 };
    data.actualRevenue = 0; data.siteScoreBaselineP50 = -100;
    const csv = visibleForecastCsv(data, "store-owned");
    expect(csv).toContain('"store-owned","4","-45","-30","-10","0","-100"');
    expect(csv).not.toContain('"\'-45"');
    expect(csv).not.toContain('"\'-100"');
  });
});


function forecastWithSavedQuality(violated = true): RecordedForecast {
  const data = forecast();
  data.dataStalenessDays = 1;
  data.featureSnapshotTime = "2026-10-14T00:00:00+00:00";
  data.qualityAtRun = { state: "recorded", reason: null, data: {
    alertId: data.alertId, forecastOutputId: data.forecastOutputId, predictionRunId: data.predictionRunId,
    policy: data.policy, evaluatedAt: data.scoredAt, featureSnapshotTime: data.featureSnapshotTime,
    maxStalenessDays: violated ? 0 : 7, stalenessDays: 1, violated,
    onViolation: "SUPPRESS_HIGH_CONFIDENCE", actualAlertLevel: violated ? "orange" : "red",
    thresholdAlertLevel: "red", alertReasonCode: violated ? "data_quality_stale" : "sitescore_gap",
  } };
  return data;
}

function qualityEnvelope(violated = true) {
  const value = envelope();
  return { ...value, forecast: { ...value.forecast, data: forecastWithSavedQuality(violated) } };
}

it.each([true, false])("shows the saved execution-time guard %s with its actual limit and snapshot, not current freshness", async violated => {
  vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(qualityEnvelope(violated))));
  const owner = ownerLease();
  render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
  const quality = await screen.findByTestId("forecast-quality-at-run");
  expect(within(quality).getByText(violated ? "執行時資料品質限制已觸發" : "執行時未觸發此資料時效限制")).toBeVisible();
  expect(within(quality).getByText(new RegExp(`政策上限 ${violated ? 0 : 7} 天`))).toBeVisible();
  expect(within(quality).getAllByText("2026-10-14T00:00:00+00:00").length).toBeGreaterThan(0);
  expect(within(quality).getByText(/不表示目前資料時效或整體品質合格/)).toBeVisible();
  expect(screen.queryByText("FRESH")).not.toBeInTheDocument();
  expect(screen.queryByText("LOW_CONFIDENCE")).not.toBeInTheDocument();
  expect(screen.getByRole("table", { name: /四個原始預測週期/ })).toBeVisible();
});

const malformedQuality: [string, Record<string, unknown>][] = [
  ["wrong alert", { alertId: "other" }], ["wrong output", { forecastOutputId: "other" }],
  ["wrong run", { predictionRunId: "other" }],
  ["wrong policy", { policy: { id: "other", version: "other", versionId: "other" } }],
  ["string boolean", { violated: "false" }], ["contradictory boolean", { violated: false }],
  ["wrong staleness", { stalenessDays: 3 }], ["contradictory result", { actualAlertLevel: "red" }],
  ["naive snapshot", { featureSnapshotTime: "2026-10-14T00:00:00" }],
];
it.each(malformedQuality)("keeps %s saved-quality evidence unknown while preserving the four verified bands", async (_name, patch) => {
  const value = qualityEnvelope();
  const quality = value.forecast.data.qualityAtRun;
  if (!quality || quality.state !== "recorded") throw new Error("Explicit saved guard fixture required");
  const wire = { ...value, forecast: { ...value.forecast, data: { ...value.forecast.data,
    qualityAtRun: { ...quality, data: { ...quality.data, ...patch } },
  } } };
  vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(wire)));
  const owner = ownerLease();
  render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
  expect(await screen.findByRole("table", { name: /四個原始預測週期/ })).toBeVisible();
  expect(screen.getByTestId("forecast-quality-unknown")).toHaveTextContent("不代表未觸發或目前資料新鮮");
  expect(screen.queryByTestId("forecast-quality-at-run")).not.toBeInTheDocument();
  expect(screen.queryByText("FRESH")).not.toBeInTheDocument();
});

it("retains unknown quality for an explicit shadow binding without a saved guard or score", async () => {
  const value = envelope(); value.forecast.data.modelBinding!.model_stage = "shadow";
  vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(value)));
  const owner = ownerLease();
  render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
  expect(await screen.findByRole("table", { name: /四個原始預測週期/ })).toBeVisible();
  expect(screen.getByTestId("forecast-quality-unknown")).toBeVisible();
  expect(screen.queryByText("FRESH")).not.toBeInTheDocument();
  expect(screen.queryByText("LOW_CONFIDENCE")).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("版本與來源"));
  expect(screen.getByText("shadow")).toBeVisible();
});

it("shares one captured Forecast owner read between the real workspace's top evidence warning and tab", async () => {
  const { DesignStoreOpsWorkspace } = await import("../DesignAlignedWorkspaces");
  const value = qualityEnvelope();
  const issue = { ...value.issue, title: "Current owned forecast issue", storeName: "Owned store", status: "new", severity: "high",
    ownerRoleId: "opsLead", ownerName: "Owner", slaDueAt: "2026-10-16T00:00:00Z",
    createdAt: "2026-10-15T00:00:00Z", updatedAt: "2026-10-15T00:00:00Z", evidenceIds: ["forecast-evidence"], summary: "Current saved source" };
  const snapshot = { issues: [issue], stores: [{ id: STORE, name: "Owned store", city: "Owned city", district: "Owned district",
    manager: "Owner", riskScore: null, lights: { demand: null, operations: null, staffing: null, margin: null } }],
    evidence: [{ id: "forecast-evidence", issueId: ISSUE, kind: "forecastOps", sourceLabel: "Saved Forecast",
      occurredAt: "2026-10-15T00:00:00Z", polarity: "supporting", title: "Saved source", summary: "Saved evidence", confidence: null }],
    auditEvents: [] };
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async input => {
    const url = String(input);
    if (url.startsWith("/api/v1/operator/store-ops/issues?")) return reply(snapshot);
    if (url === `/api/v1/operator/store-ops/issues/${ISSUE}/evidence`) return reply(value);
    throw new Error("Unrelated fetch is not a source");
  });
  vi.stubGlobal("fetch", fetcher);
  const owner = ownerLease();
  render(<DesignStoreOpsWorkspace initialIssueId={ISSUE} forecastScopeKey="owner-a"
    createAuthenticatedReadGuard={owner.capture} onOpenWorkflow={vi.fn()} />);
  const quality = await screen.findByTestId("forecast-quality-at-run");
  const fusion = screen.getByRole("heading", { name: "證據融合" }).closest("section");
  expect(fusion).not.toBeNull();
  expect(fusion).toContainElement(quality);
  expect(quality.nextElementSibling?.className).toContain("evidenceCards");
  fireEvent.click(screen.getByRole("tab", { name: "ForecastOps" }));
  expect(await screen.findByRole("table", { name: /四個原始預測週期/ })).toBeVisible();
  expect(screen.getAllByTestId("forecast-quality-at-run")).toHaveLength(1);
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith(`/${ISSUE}/evidence`))).toHaveLength(1);
  const createObjectURL = vi.fn(() => "blob:should-not-be-created");
  vi.stubGlobal("URL", class extends URL { static createObjectURL = createObjectURL; static revokeObjectURL = vi.fn(); });
  owner.rotate();
  fireEvent.click(screen.getByRole("button", { name: "匯出目前顯示的預測 CSV" }));
  await act(async () => { await Promise.resolve(); });
  expect(createObjectURL).not.toHaveBeenCalled();
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith(`/${ISSUE}/evidence`))).toHaveLength(1);
});

it("exports only the same saved execution-time quality values and leaves missing quality blank", () => {
  const data = forecastWithSavedQuality();
  const csv = visibleForecastCsv(data, STORE);
  expect(csv).toContain('"quality_guard_state_at_run","quality_evaluated_at","quality_max_staleness_days"');
  expect(csv).toContain('"2026-10-14T00:00:00+00:00","recorded","2026-10-15T00:01:00+00:00","0","true","SUPPRESS_HIGH_CONFIDENCE"');
  expect(visibleForecastCsv(forecast(), STORE)).toContain('"unavailable","","","","","","",""');
  expect(csv).not.toContain('"FRESH"');
});


function forecastWithSavedRecommendation(): RecordedForecast {
  const data = forecastWithSavedQuality();
  data.alertAtRun = { state: "recorded", reason: null, data: {
    alertId: data.alertId, level: "orange", reasonCode: "data_quality_stale", openedAt: data.scoredAt,
  } };
  data.recommendationAtAlert = { state: "recorded", reason: null, data: {
    handoffId: "handoff-owned", alertId: data.alertId, forecastOutputId: data.forecastOutputId,
    predictionRunId: data.predictionRunId, policy: data.policy, createdAt: data.scoredAt,
    handoffStatus: "proposed", actionIds: ["launch_local_promotion", "review_price_packaging"],
  } };
  data.rootCause = { state: "unavailable", reason: "ROOT_CAUSE_CANDIDATE_UNPRODUCED",
    causeCandidate: null, evidenceStrength: null, dataConfidence: null };
  return data;
}

function recommendationEnvelope() {
  const value = envelope();
  return { ...value, forecast: { ...value.forecast, data: forecastWithSavedRecommendation() } };
}

function savedRecommendationWorkspaceSnapshot() {
  const value = envelope();
  return { issues: [{ ...value.issue, title: "Saved recommendation issue", storeName: "Owned store", status: "new", severity: "high",
    ownerRoleId: "opsLead", ownerName: "Owner", slaDueAt: "2026-10-16T00:00:00Z",
    createdAt: "2026-10-15T00:00:00Z", updatedAt: "2026-10-15T00:00:00Z", evidenceIds: ["forecast-source"], summary: "Owned saved evidence" }],
    stores: [{ id: STORE, name: "Owned store", city: "Owned city", district: "Owned district", manager: "Owner", riskScore: null,
      lights: { demand: null, operations: null, staffing: null, margin: null } }],
    evidence: [{ id: "forecast-source", issueId: ISSUE, kind: "forecastOps", sourceLabel: "ForecastOps", occurredAt: "2026-10-15T00:00:00Z",
      polarity: "supporting", title: "Owned alert", summary: "Original saved source", confidence: null }], auditEvents: [] };
}

it("reads the actual workspace's same-alert saved actions without manufacturing cause, strength or confidence", async () => {
  const { DesignStoreOpsWorkspace } = await import("../DesignAlignedWorkspaces");
  const value = recommendationEnvelope();
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async input => String(input).includes("/evidence")
    ? reply(value) : reply(savedRecommendationWorkspaceSnapshot()));
  vi.stubGlobal("fetch", fetcher); const owner = ownerLease();
  render(<DesignStoreOpsWorkspace initialIssueId={ISSUE} forecastScopeKey="owner-a" createAuthenticatedReadGuard={owner.capture} onOpenWorkflow={vi.fn()} />);
  await screen.findByRole("table", { name: /四個原始預測週期/ });
  const area = screen.getByTestId("forecast-saved-recommendation");
  expect(within(area).getByText(/launch_local_promotion/)).toBeVisible();
  expect(within(area).getByText(/review_price_packaging/)).toBeVisible();
  expect(within(area).getByText(/handoff-owned/)).toBeVisible();
  expect(within(area).getByText(/保存告警：orange／data_quality_stale/)).toBeVisible();
  expect(within(area).getByText(/自動根因候選、證據強度與資料信心尚未提供/)).toBeVisible();
  expect(within(area).getByText(/不代表因果判定、核准或已執行處置/)).toBeVisible();
  expect(screen.queryByText(/完成根因分類，必要時/)).not.toBeInTheDocument();
  expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/evidence"))).toHaveLength(1);
  for (const [, init] of fetcher.mock.calls) expect(init?.body).toBeUndefined();
});

it("keeps a missing saved handoff unavailable instead of status-based AI advice or fixture causes", async () => {
  const { DesignStoreOpsWorkspace } = await import("../DesignAlignedWorkspaces");
  vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockImplementation(async input => String(input).includes("/evidence")
    ? reply(envelope()) : reply(savedRecommendationWorkspaceSnapshot())));
  const owner = ownerLease();
  render(<DesignStoreOpsWorkspace initialIssueId={ISSUE} forecastScopeKey="owner-a" createAuthenticatedReadGuard={owner.capture} onOpenWorkflow={vi.fn()} />);
  await screen.findByRole("table", { name: /四個原始預測週期/ });
  const area = screen.getByTestId("forecast-saved-recommendation");
  expect(within(area).getByText("此告警尚無可核對的保存建議。")).toBeVisible();
  expect(within(area).getByText(/自動根因候選、證據強度與資料信心尚未提供/)).toBeVisible();
  expect(screen.queryByText(/完成根因分類，必要時/)).not.toBeInTheDocument();
  expect(within(area).queryByText(/Price|0.67|67%/)).not.toBeInTheDocument();
});

const malformedSavedRecommendation: [string, Record<string, unknown>][] = [
  ["other alert", { alertId: "other" }], ["other output", { forecastOutputId: "other" }],
  ["other run", { predictionRunId: "other" }], ["other policy", { policy: { id: "other", version: "other", versionId: "other" } }],
  ["naive time", { createdAt: "2026-10-15T00:00:00" }], ["invented action", { actionIds: ["invented-cause"] }],
  ["duplicate action", { actionIds: ["review_staffing", "review_staffing"] }],
];
it.each(malformedSavedRecommendation)("does not promote %s to saved advice", async (_name, patch) => {
  const { recordedRecommendationAtAlert } = await import("../storeOpsForecastClient");
  const value = recommendationEnvelope(); const original = value.forecast.data.recommendationAtAlert;
  if (!original || original.state !== "recorded") throw new Error("Explicit saved recommendation fixture required");
  const wire = { ...value, forecast: { ...value.forecast, data: { ...value.forecast.data,
    recommendationAtAlert: { ...original, data: { ...original.data, ...patch } },
  } } };
  const parsed = parseCurrentForecast(wire, ISSUE, STORE);
  expect(parsed.state).toBe("ready");
  if (parsed.state !== "ready") throw new Error("Verified forecast bands must remain available");
  expect(recordedRecommendationAtAlert(parsed.forecast)).toEqual({
    state: "unavailable", reason: "RECORDED_RECOMMENDATION_UNAVAILABLE", data: null,
  });
});

it("masks the saved advice immediately across current workspace owner A-B-A epochs", async () => {
  const { DesignStoreOpsWorkspace } = await import("../DesignAlignedWorkspaces");
  const pending = deferred<Response>(); let evidenceReads = 0;
  const a = recommendationEnvelope();
  const b = recommendationEnvelope();
  if (b.forecast.data.recommendationAtAlert?.state !== "recorded") throw new Error("Explicit recommendation required");
  b.forecast.data.recommendationAtAlert.data.handoffId = "handoff-owner-b";
  const nextA = recommendationEnvelope();
  if (nextA.forecast.data.recommendationAtAlert?.state !== "recorded") throw new Error("Explicit recommendation required");
  nextA.forecast.data.recommendationAtAlert.data.handoffId = "handoff-owner-a-fresh";
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async input => {
    if (!String(input).includes("/evidence")) return reply(savedRecommendationWorkspaceSnapshot());
    ++evidenceReads;
    return evidenceReads === 1 ? reply(a) : evidenceReads === 2 ? pending.promise : reply(nextA);
  });
  vi.stubGlobal("fetch", fetcher); const owner = ownerLease();
  const view = render(<DesignStoreOpsWorkspace initialIssueId={ISSUE} forecastScopeKey="owner-a:1" createAuthenticatedReadGuard={owner.capture} onOpenWorkflow={vi.fn()} />);
  await screen.findByText(/建議來源：handoff-owned/);
  owner.rotate();
  view.rerender(<DesignStoreOpsWorkspace initialIssueId={ISSUE} forecastScopeKey="owner-b:2" createAuthenticatedReadGuard={owner.capture} onOpenWorkflow={vi.fn()} />);
  expect(screen.queryByText(/建議來源：handoff-owned/)).not.toBeInTheDocument();
  await waitFor(() => expect(evidenceReads).toBe(2));
  owner.rotate();
  view.rerender(<DesignStoreOpsWorkspace initialIssueId={ISSUE} forecastScopeKey="owner-a:3" createAuthenticatedReadGuard={owner.capture} onOpenWorkflow={vi.fn()} />);
  await screen.findByText(/handoff-owner-a-fresh/);
  await act(async () => { pending.resolve(reply(b)); });
  expect(screen.queryByText(/handoff-owner-b/)).not.toBeInTheDocument();
  expect(screen.queryByText(/建議來源：handoff-owned/)).not.toBeInTheDocument();
  expect(screen.getByText(/handoff-owner-a-fresh/)).toBeVisible();
  expect(evidenceReads).toBe(3);
});

it.each(["json", "csv", "pdf"] as const)("verifies server forecast report %s hash, ETag, version query and auth guard", async (format) => {
  const { webcrypto } = await import("node:crypto");
  const { downloadRecordedForecastReport } = await import("../storeOpsForecastClient");
  vi.stubGlobal("crypto", webcrypto);
  const bytes = new TextEncoder().encode(format === "json" ? '{"schema":"forecastops.issue-report.v1"}' : "recorded-forecast-bytes");
  const digest = Buffer.from(await webcrypto.subtle.digest("SHA-256", bytes)).toString("hex");
  const canonical = "b".repeat(64);
  const media = { json: "application/json", csv: "text/csv", pdf: "application/pdf" }[format];
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(bytes, {
    headers: { "Content-Type": media, "X-Content-SHA256": digest, "ETag": `"${digest}:${canonical}"` },
  }));
  const owner = ownerLease();
  const data = forecast();
  const result = await downloadRecordedForecastReport({
    issueId: ISSUE, storeId: STORE, forecast: data, format,
    headers: { "X-Operator-Role": "ops-lead" }, guard: owner.capture(() => true), fetcher,
  });
  expect(result.sha256).toBe(digest);
  expect(result.blob.type).toBe(media);
  expect(result.filename).toBe(`forecast-${STORE}-v${data.forecastVersion}.${format}`);
  const requestedUrl = String(fetcher.mock.calls[0][0]);
  expect(requestedUrl).toContain(`/issues/${ISSUE}/forecast/report?`);
  expect(requestedUrl).toContain(`format=${format}`);
  expect(requestedUrl).toContain(`expected_output_id=${data.forecastOutputId}`);
  expect(requestedUrl).toContain(`expected_forecast_version=${data.forecastVersion}`);
});

describe("W28 four operational dimensions in Forecast client, view, and CSV", () => {
  it("accepts revenue with registered modelBinding and preserves legacy CSV columns", async () => {
    const data = forecast();
    data.dataStalenessDays = 1;
    data.featureSnapshotTime = "2026-10-14T00:00:00+00:00";
    data.qualityAtRun = { state: "recorded", reason: null, data: {
      alertId: data.alertId, forecastOutputId: data.forecastOutputId, predictionRunId: data.predictionRunId,
      policy: data.policy, evaluatedAt: data.scoredAt, featureSnapshotTime: data.featureSnapshotTime,
      maxStalenessDays: 2, stalenessDays: 1, violated: false,
      onViolation: "SUPPRESS_HIGH_CONFIDENCE", actualAlertLevel: "red",
      thresholdAlertLevel: "red", alertReasonCode: "sitescore_gap",
    } };
    const value = { ...envelope(), forecast: { ...envelope().forecast, data } };
    const parsed = parseCurrentForecast(value, ISSUE, STORE);
    expect(parsed.state).toBe("ready");
    if (parsed.state !== "ready") throw new Error("Expected revenue payload to parse");
    const csv = visibleForecastCsv(parsed.forecast, STORE);
    expect(csv).toContain('"actual_revenue","sitescore_baseline_p50"');
    expect(csv).toContain('"target_metric","dimension_label","light_dimension","forecast_unit","denominator_label","observation_window","metric_value_unit"');
    expect(csv).toContain('"revenue","營收","demand","TWD"');
    const cells = csv.replace(/^\uFEFF/, "").trimEnd().split("\r\n").map(line => line.slice(1, -1).split('\",\"'));
    const row = Object.fromEntries(cells[0].map((key, index) => [key, cells[1][index]]));
    expect(row.forecast_unit).toBe("TWD");
    expect(row.sitescore_gap_ratio).toBe("-1");
    expect(row.metric_value_unit).toBe("ratio");
  });

  it.each([
    ["unit_cost", "margin", "費用單位量", "TWD/unit", "unit_cost_deviation", "review_unit_cost_drivers", 15, 10, 0.5, /實際單位費用：15 TWD\/unit；基準單位費用：10 TWD\/unit/, /相對基準偏離：50%/],
    ["cs_topic", "staffing", "客服主題", "ratio", "cs_topic_spike", "triage_cs_topic_cluster", 25, 100, 0.25, /客服主題客訴比率：25%（主題客訴案件數：25 件 ／ 總服務訂單數：100 筆）/, /計算方式：主題客訴案件數 \/ 總服務訂單數；來源型態：SIMULATED（未訓練模型）/],
    ["equipment_downtime", "operations", "設備停機", "ratio", "equipment_downtime_excess", "dispatch_equipment_maintenance", 250, 1000, 0.25, /設備停機比率：25%（設備停機總分鐘數：250 分鐘 ／ 應稼動總分鐘數：1,000 分鐘）/, /計算方式：設備停機總分鐘數 \/ 應稼動總分鐘數；來源型態：SIMULATED（未訓練模型）/],
  ] as const)("renders %s as one observed window (not a forecast) with exact ratio/numerator/denominator and CSV", async (metric, light, label, unit, reasonCode, actionId, num, den, val, primaryCopy, secondaryCopy) => {
    const data = forecast();
    data.targetMetric = metric;
    data.actualRevenue = num;
    data.siteScoreBaselineP50 = den;
    data.siteScoreGapRatio = val;
    data.metricNumerator = num;
    data.metricDenominator = den;
    data.metricValue = val;
    const window = metric === "equipment_downtime" ? "rolling_24h" : "rolling_7d";
    const windowStart = metric === "equipment_downtime" ? "2026-10-13T05:00:00+00:00" : "2026-10-08T00:00:00+00:00";
    const windowEnd = metric === "equipment_downtime" ? "2026-10-14T05:00:00+00:00" : "2026-10-15T00:00:00+00:00";
    data.valueKind = "observed_window";
    data.observationWindow = { window, start: windowStart, end: windowEnd };
    data.bands = [];
    data.sourceEventIds = [`sim-${metric}-1`];
    data.dataProvenance = "SIMULATED";
    data.sourceClassification = { ...SIMULATED_SOURCE, sourceSnapshotIds: ["pos-owned"] };
    data.modelTrained = false;
    data.modelBinding = null;
    data.producerBinding = {
      producerKind: "operational_event_rule",
      engine: "operational_event_producer",
      producerName: `operational_dimension_${metric}`,
      producerVersion: `operational-event-producer-${metric}-v1`,
      modelTrained: false,
      dataProvenance: "SIMULATED",
      sourceEventIds: [`sim-${metric}-1`],
    };
    bindTurningPoints(data, null);
    data.dimension = {
      key: metric, lightDimension: light, label, unit,
      metricKind: metric === "unit_cost" ? "deviation" : "ratio", metricValueUnit: "ratio",
      denominatorLabel: "test-denom", window: metric === "equipment_downtime" ? "rolling_24h" : "rolling_7d",
      operator: ">=", source: `forecastops.alerts.${metric}`,
    };
    data.dataStalenessDays = 1;
    data.featureSnapshotTime = "2026-10-14T00:00:00+00:00";
    data.qualityAtRun = { state: "recorded", reason: null, data: {
      alertId: data.alertId, forecastOutputId: data.forecastOutputId, predictionRunId: data.predictionRunId,
      policy: data.policy, evaluatedAt: data.scoredAt, featureSnapshotTime: data.featureSnapshotTime,
      maxStalenessDays: metric === "equipment_downtime" ? 1 : 2, stalenessDays: 1, violated: false,
      onViolation: "SUPPRESS_HIGH_CONFIDENCE", actualAlertLevel: "red",
      thresholdAlertLevel: "red", alertReasonCode: reasonCode,
    } };
    data.alertAtRun = { state: "recorded", reason: null, data: {
      alertId: data.alertId, level: "red", reasonCode, openedAt: data.scoredAt,
    } };
    data.recommendationAtAlert = { state: "recorded", reason: null, data: {
      handoffId: "handoff-4d", alertId: data.alertId, forecastOutputId: data.forecastOutputId,
      predictionRunId: data.predictionRunId, policy: data.policy, createdAt: data.scoredAt,
      handoffStatus: "proposed", actionIds: [actionId],
    } };
    const value = { ...envelope(), forecast: { ...envelope().forecast, data } };
    const parsed = parseCurrentForecast(value, ISSUE, STORE);
    expect(parsed.state).toBe("ready");
    if (parsed.state !== "ready") throw new Error("Expected dimension payload to parse");

    const csv = visibleForecastCsv(parsed.forecast, STORE);
    expect(csv).not.toContain('"actual_revenue"');
    expect(csv).not.toContain('"sitescore_baseline_p50"');
    expect(csv).not.toContain('"sitescore_gap_ratio"');
    expect(csv).toContain('"metric_value","metric_numerator","metric_denominator"');
    expect(csv).toContain('"source_event_ids","data_provenance_business","data_provenance_external","data_provenance_basis","data_provenance_reason","data_provenance_recorded","model_trained"');
    expect(csv).toContain(`"${val}","${num}","${den}"`);
    expect(csv).toContain(`"sim-${metric}-1","SIMULATED","unknown","recorded_metadata","${SIMULATED_SOURCE.reasonCode}","SIMULATED","false"`);
    const cells = csv.replace(/^\uFEFF/, "").trimEnd().split("\r\n").map(line => line.slice(1, -1).split('\",\"'));
    expect(cells).toHaveLength(2);
    expect(cells[0]).not.toContain("horizon_weeks");
    expect(cells[0]).not.toContain("p50");
    expect(cells[0]).not.toContain("forecast_unit");
    const row = Object.fromEntries(cells[0].map((key, index) => [key, cells[1][index]]));
    expect(row.value_kind).toBe("observed_window");
    expect(row.metric_value).toBe(String(val));
    expect(row.metric_value_unit).toBe("ratio");
    expect(row.observed_unit).toBe(unit);
    expect(row.numerator_unit).toBe(operationalDimensionSpec(metric)?.numeratorUnit);
    expect(row.denominator_unit).toBe(operationalDimensionSpec(metric)?.denominatorUnit);
    expect(row.observation_window).toBe(window);
    expect(row.window_start).toBe(windowStart);
    expect(row.window_end).toBe(windowEnd);

    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(value)));
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    expect(await screen.findByTestId("forecast-quality-at-run")).toBeVisible();
    expect(screen.getByText(new RegExp(`營運維度：${label}（${metric}）`))).toBeVisible();
    expect(screen.getByText(primaryCopy)).toBeVisible();
    expect(screen.getByText(secondaryCopy)).toBeVisible();
    expect(screen.getByText(/CSV 保留原始比率（0.25 = 25%）/)).toBeVisible();
    expect(screen.getByRole("heading", { name: `門市${label}指標觀測（非預測）` })).toBeVisible();
    expect(screen.getByTestId("forecast-observation-window")).toHaveTextContent(
      `觀測窗 ${window}：${windowStart} 至 ${windowEnd}`);
    const table = screen.getByRole("table");
    const observationRows = within(table).getAllByRole("row").slice(1);
    expect(observationRows).toHaveLength(1);
    const spec = operationalDimensionSpec(metric)!;
    expect(within(observationRows[0]).getAllByRole("cell").map(cell => cell.textContent)).toEqual([
      windowStart, windowEnd,
      `${num.toLocaleString("zh-TW")} ${spec.numeratorUnit}`,
      `${den.toLocaleString("zh-TW")} ${spec.denominatorUnit}`,
      `${val * 100}%`,
    ]);
    expect(screen.queryByRole("img", { name: /預測週期/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/P10/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "匯出目前顯示的觀測 CSV" })).toBeVisible();
    for (const format of ["JSON", "CSV", "PDF"]) {
      expect(screen.getByRole("button", { name: `下載已驗證報告 ${format}` })).toBeEnabled();
    }
    if (metric !== "unit_cost") {
      expect(screen.queryByText(/相對基準差距/)).not.toBeInTheDocument();
    }
    fireEvent.click(screen.getByText("版本與來源"));
    expect(screen.getByText(`sim-${metric}-1`)).toBeVisible();
  });

  it.each(["revenue", "unit_cost", "cs_topic", "equipment_downtime"] as const)(
    "rejects a dimensionally wrong metric value unit for %s", metric => {
      const value = envelope();
      const spec = operationalDimensionSpec(metric)!;
      value.forecast.data.targetMetric = metric;
      value.forecast.data.dimension = { ...spec };
      (value.forecast.data.dimension as Record<string, unknown>).metricValueUnit = spec.unit === "ratio" ? "minutes" : spec.unit;
      expect(parseCurrentForecast(value, ISSUE, STORE).state).toBe("error");
    },
  );

  it("still rejects revenue when modelBinding is null even with producerBinding", () => {
    const data = forecast();
    data.modelBinding = null;
    data.producerBinding = {
      producerKind: "operational_event_rule",
      engine: "operational_event_producer",
      producerName: "operational_dimension_revenue",
      producerVersion: "v1",
      modelTrained: false,
      dataProvenance: "SIMULATED",
      sourceEventIds: ["sim-rev-1"],
    };
    const value = { ...envelope(), forecast: { ...envelope().forecast, data } };
    expect(parseCurrentForecast(value, ISSUE, STORE).state).toBe("error");
  });

  it.each([
    ["an event-rule value presented as forecast horizons", (data: ReturnType<typeof forecast>) => {
      data.valueKind = "forecast"; data.observationWindow = null;
    }],
    ["an observed window that still carries P10/P50/P90 bands", (data: ReturnType<typeof forecast>) => {
      data.bands = HORIZONS.map(horizonWeeks => ({ horizonWeeks, p10: 0.25, p50: 0.25, p90: 0.25 }));
    }],
    ["an observed window whose end precedes its start", (data: ReturnType<typeof forecast>) => {
      data.observationWindow = { window: "rolling_24h", start: "2026-10-14T05:00:00+00:00", end: "2026-10-13T05:00:00+00:00" };
    }],
    ["an observed window labelled with another dimension's window", (data: ReturnType<typeof forecast>) => {
      data.observationWindow = { window: "rolling_7d", start: null, end: null };
    }],
  ] as const)("rejects %s", (_name, patch) => {
    const data = forecast();
    data.targetMetric = "equipment_downtime";
    data.modelBinding = null;
    data.producerBinding = {
      producerKind: "operational_event_rule", engine: "operational_event_producer",
      producerName: "operational_dimension_equipment_downtime",
      producerVersion: "operational-event-producer-equipment_downtime-v1",
      modelTrained: false, dataProvenance: "SIMULATED", sourceEventIds: ["sim-eq-1"],
    };
    data.valueKind = "observed_window";
    data.observationWindow = { window: "rolling_24h", start: "2026-10-13T05:00:00+00:00", end: "2026-10-14T05:00:00+00:00" };
    data.bands = [];
    bindTurningPoints(data, null);
    const valid = { ...envelope(), forecast: { ...envelope().forecast, data: { ...data } } };
    expect(parseCurrentForecast(valid, ISSUE, STORE).state).toBe("ready");
    patch(data);
    const value = { ...envelope(), forecast: { ...envelope().forecast, data } };
    expect(parseCurrentForecast(value, ISSUE, STORE).state).toBe("error");
  });

  it("still rejects an unsupported targetMetric", () => {
    const value = envelope();
    (value.forecast.data as Record<string, unknown>).targetMetric = "unsupported_metric";
    expect(parseCurrentForecast(value, ISSUE, STORE).state).toBe("error");
  });
});

describe("W28 observed window raw source events (detail view and CSV share one read)", () => {
  const sourceEvents = [
    { event_id: "eq-a", business_date: "2026-10-13", machine_id: "M-1", downtime_minutes: 200,
      scheduled_minutes: 600, started_at: "2026-10-13T06:00:00+00:00", ended_at: "2026-10-13T09:20:00+00:00",
      fault_code: "E-502" },
    { event_id: "eq-b", business_date: "2026-10-14", machine_id: "M-2", downtime_minutes: 50,
      scheduled_minutes: 400, started_at: null, ended_at: null, fault_code: null },
  ];
  function observedDowntime(details: Record<string, unknown>, ids = ["eq-a", "eq-b"]) {
    const data = forecast();
    data.targetMetric = "equipment_downtime";
    data.dimension = { ...operationalDimensionSpec("equipment_downtime")! };
    data.modelBinding = null;
    data.modelTrained = false;
    data.dataProvenance = "SIMULATED";
    data.sourceClassification = { ...SIMULATED_SOURCE, sourceSnapshotIds: ["pos-owned"] };
    data.metricNumerator = 250; data.metricDenominator = 1000; data.metricValue = 0.25;
    data.producerBinding = {
      producerKind: "operational_event_rule", engine: "operational_event_producer",
      producerName: "operational_dimension_equipment_downtime",
      producerVersion: "operational-event-producer-equipment_downtime-v1",
      modelTrained: false, dataProvenance: "SIMULATED", sourceEventIds: ids,
    };
    data.sourceEventIds = ids;
    data.valueKind = "observed_window";
    data.observationWindow = { window: "rolling_24h", start: "2026-10-13T05:00:00+00:00", end: "2026-10-14T05:00:00+00:00" };
    data.bands = [];
    data.calculationDetails = details;
    bindTurningPoints(data, null);
    return { ...envelope(), forecast: { ...envelope().forecast, data } };
  }
  const recordedDetails = {
    value_kind: "observed_window", source_events: sourceEvents,
    machine_ids: ["M-1", "M-2"], fault_codes: ["E-502"],
  };

  it.each([
    ["unknown", "unrecorded", "來源型態：unknown；來源自述 REAL，未經伺服器核對（未訓練模型）"],
    ["SIMULATED", "declared_simulated_namespace", "來源型態：SIMULATED；來源自述 REAL，未經伺服器核對（未訓練模型）"],
  ] as const)("shows a submitted REAL as an unverified claim beside the report's %s classification", async (business, basis, copy) => {
    const value = observedDowntime(recordedDetails);
    const data = value.forecast.data;
    data.dataProvenance = "REAL"; data.producerBinding!.dataProvenance = "REAL";
    data.sourceClassification = { businessData: business, externalData: "unknown", classificationBasis: basis,
      reasonCode: "SOURCE_DATA_PROVENANCE_CLAIM_UNVERIFIED", sourceSnapshotIds: ["pos-owned"] };
    const parsed = parseCurrentForecast(value, ISSUE, STORE);
    if (parsed.state !== "ready") throw new Error("Expected observed payload to parse");
    const cells = visibleForecastCsv(parsed.forecast, STORE).replace(/^\uFEFF/, "").trimEnd().split("\r\n")
      .map(line => line.slice(1, -1).split('","'));
    const row = Object.fromEntries(cells[0].map((key, index) => [key, cells[1][index]]));
    expect(row).toMatchObject({ data_provenance_business: business, data_provenance_external: "unknown",
      data_provenance_basis: basis, data_provenance_reason: "SOURCE_DATA_PROVENANCE_CLAIM_UNVERIFIED",
      data_provenance_recorded: "REAL" });

    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(value)));
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    expect(await screen.findByText(text => text.includes(copy))).toBeVisible();
    expect(screen.queryByText(/來源型態：REAL/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("版本與來源"));
    expect(screen.getByTestId("forecast-source-classification")).toHaveTextContent(
      `business=${business}、external=unknown（依據 ${basis}；原因 SOURCE_DATA_PROVENANCE_CLAIM_UNVERIFIED）`);
  });

  it("rejects a source classification that is unknown without a reason", () => {
    const value = observedDowntime(recordedDetails);
    value.forecast.data.sourceClassification = { businessData: "unknown", externalData: "unknown",
      classificationBasis: "unrecorded", reasonCode: null, sourceSnapshotIds: [] };
    expect(parseCurrentForecast(value, ISSUE, STORE).state).toBe("error");
  });

  it("shows each included raw event and exports the same rows after the window row", async () => {
    const value = observedDowntime(recordedDetails);
    const parsed = parseCurrentForecast(value, ISSUE, STORE);
    if (parsed.state !== "ready") throw new Error("Expected observed payload to parse");
    const calculation = observedCalculation(parsed.forecast);
    expect(calculation.state).toBe("recorded");

    const csv = visibleForecastCsv(parsed.forecast, STORE);
    const cells = csv.replace(/^\uFEFF/, "").trimEnd().split("\r\n").map(line => line.slice(1, -1).split('","'));
    const rows = cells.slice(1).map(line => Object.fromEntries(cells[0].map((key, index) => [key, line[index]])));
    expect(rows.map(row => row.row_kind)).toEqual(["observed_window", "source_event", "source_event"]);
    expect(rows[0].machine_ids).toBe("M-1;M-2");
    expect(rows[0].fault_codes).toBe("E-502");
    expect(rows[0].source_events_state).toBe("recorded");
    expect(rows.slice(1).map(row => [row.event_id, row.event_category, row.event_numerator, row.event_denominator,
      row.event_numerator_unit, row.event_fault_code])).toEqual([
      ["eq-a", "M-1", "200", "600", "分鐘", "E-502"],
      ["eq-b", "M-2", "50", "400", "分鐘", ""],
    ]);
    expect(rows[1].event_started_at).toBe("2026-10-13T06:00:00+00:00");
    expect(rows.every(row => row.forecast_output_id === parsed.forecast.forecastOutputId)).toBe(true);

    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(value)));
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    const detail = await screen.findByTestId("observed-source-events");
    expect(within(detail).getByTestId("observed-calculation-breakdown")).toHaveTextContent("停機設備M-1、M-2");
    const eventRows = within(within(detail).getByRole("table")).getAllByRole("row").slice(1);
    expect(eventRows.map(row => within(row).getAllByRole("cell")[0].textContent)).toEqual(["eq-a", "eq-b"]);
    expect(within(eventRows[0]).getByText("2026-10-13T06:00:00+00:00 至 2026-10-13T09:20:00+00:00")).toBeVisible();
    expect(within(eventRows[1]).getByText("整日")).toBeVisible();
  });

  it.each([
    ["events that are not the output's own source events", { ...recordedDetails, source_events: [sourceEvents[1], sourceEvents[0]] }],
    ["no retained events", { value_kind: "observed_window" }],
    ["an event missing its machine", { ...recordedDetails, source_events: [{ ...sourceEvents[0], machine_id: "" }, sourceEvents[1]] }],
  ] as const)("substitutes nothing for %s", async (_name, details) => {
    const value = observedDowntime(details as Record<string, unknown>);
    const parsed = parseCurrentForecast(value, ISSUE, STORE);
    if (parsed.state !== "ready") throw new Error("Expected observed payload to parse");
    expect(observedCalculation(parsed.forecast).state).toBe("unavailable");
    const csv = visibleForecastCsv(parsed.forecast, STORE);
    expect(csv).not.toContain('"source_event"');
    expect(csv).toContain('"observed_window"');
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(value)));
    const owner = ownerLease();
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead" createAuthenticatedReadGuard={owner.capture} />);
    expect(await screen.findByTestId("observed-source-events-unavailable")).toBeVisible();
    expect(screen.queryByTestId("observed-source-events")).not.toBeInTheDocument();
  });
});

describe("Stage C root-cause judgements on the recorded Forecast", () => {
  const ref = (role: string, sourceId: string) => ({
    role, sourceKind: "recorded_operational_event", sourceId, sourceVersion: `${sourceId}-snap`,
    recordedAt: "2026-10-14T13:00:00+00:00", observedStart: "2026-10-14T08:00:00+00:00",
    observedEnd: "2026-10-14T12:10:00+00:00",
  });
  type WireJudgement = {
    category: string; state: string; reasonCode: string; rationale: string;
    calculation: Record<string, unknown>; evidence: ReturnType<typeof ref>[]; limitations: string[];
  };
  function assessed() {
    return {
      state: "assessed", reason: null, assessmentId: "assessment-owned",
      methodId: "forecast-root-cause-traceable-evidence", methodVersion: "stage-c-v1",
      parameterSha256: "b".repeat(64), evidenceId: "evidence-owned", sourceSha256: "c".repeat(64),
      predictionOriginTime: "2026-10-15T00:00:00+00:00",
      observationWindow: { start: "2026-09-17T00:00:00+00:00", end: "2026-10-15T00:00:00+00:00" },
      causalEffectEstimated: false, accuracyValidated: false,
      judgements: ROOT_CAUSE_CATEGORIES.map((category): WireJudgement => category === "Equipment Availability" ? {
        category, state: "supported", reasonCode: "RECORDED_DIMENSION_ABNORMAL",
        rationale: "Recorded downtime window exceeded its band", calculation: { metric_value: 0.25 },
        evidence: [ref("supporting", "alert-downtime"), ref("source_event", "sim-eq")],
        limitations: ["No causal effect size is estimated"],
      } : category === "Promotion" ? {
        category, state: "contradicted", reasonCode: "NO_EXECUTED_INTERVENTION_IN_WINDOW",
        rationale: "Recorded promotion executed outside the window", calculation: {},
        evidence: [ref("contradicting", "intervention-owned")], limitations: [],
      } : {
        category, state: "unknown", reasonCode: "NO_ADMITTED_SOURCE", rationale: "No recorded source",
        calculation: {}, evidence: [], limitations: ["Missing data stays unknown"],
      }),
    };
  }
  function withRootCause(rootCause: unknown) {
    const value = envelope();
    return { ...value, forecast: { ...value.forecast, data: { ...forecast(), rootCause } as RecordedForecast } };
  }
  async function renderWith(rootCause: unknown) {
    vi.stubGlobal("fetch", vi.fn<typeof fetch>().mockResolvedValue(reply(withRootCause(rootCause))));
    render(<StoreOpsForecastSection scopeKey="owner-a" issueId={ISSUE} storeId={STORE} roleId="ops-lead"
      createAuthenticatedReadGuard={ownerLease().capture} />);
    await screen.findByRole("table", { name: /四個原始預測週期/ });
  }

  it("shows each family's state, cited source id/version/time, calculation and limits", async () => {
    await renderWith(assessed());
    const area = screen.getByTestId("forecast-root-cause-assessed");
    expect(within(area).getByText(/未估計因果效果，也未驗證準確度/)).toBeVisible();
    expect(within(area).getByText("forecast-root-cause-traceable-evidence／stage-c-v1")).toBeVisible();
    const equipment = within(area).getByTestId("root-cause-Equipment Availability");
    expect(within(equipment).getByText("Equipment Availability：有支持證據")).toBeVisible();
    expect(within(equipment).getByText(/支持：recorded_operational_event alert-downtime（版本 alert-downtime-snap）；記錄於 2026-10-14T13:00:00\+00:00/)).toBeVisible();
    expect(within(equipment).getByText(/原始事件：recorded_operational_event sim-eq（版本 sim-eq-snap）.*觀測 2026-10-14T08:00:00\+00:00 至 2026-10-14T12:10:00\+00:00/)).toBeVisible();
    expect(within(equipment).getByText("限制：No causal effect size is estimated")).toBeVisible();
    fireEvent.click(within(equipment).getByText("計算"));
    expect(within(equipment).getByText("metric_value")).toBeVisible();
    expect(within(equipment).getByText("0.25")).toBeVisible();
    const promotion = within(area).getByTestId("root-cause-Promotion");
    expect(within(promotion).getByText("Promotion：有反例證據")).toBeVisible();
    expect(within(promotion).getByText(/反例：recorded_operational_event intervention-owned/)).toBeVisible();
    const seasonality = within(area).getByTestId("root-cause-Seasonality");
    expect(within(seasonality).getByText("Seasonality：未知（證據不足或衝突）")).toBeVisible();
    expect(within(seasonality).getByText("未引用任何已記錄來源。")).toBeVisible();
    expect(within(area).getAllByRole("listitem").filter(item => item.dataset.testid?.startsWith("root-cause-")))
      .toHaveLength(11);
  });

  it("keeps the assessment shown when a planned promotion has no recorded execution", async () => {
    const value = assessed();
    value.judgements[ROOT_CAUSE_CATEGORIES.indexOf("Promotion")] = {
      category: "Promotion", state: "unknown", reasonCode: "EXECUTION_UNRECORDED",
      rationale: "A Promotion action was planned in the window but no execution was recorded by the origin.",
      calculation: {}, evidence: [ref("pending_execution", "intervention-planned")],
      limitations: ["No causal effect size is estimated"],
    };
    await renderWith(value);
    const area = screen.getByTestId("forecast-root-cause-assessed");
    const promotion = within(area).getByTestId("root-cause-Promotion");
    expect(within(promotion).getByText("Promotion：未知（證據不足或衝突）")).toBeVisible();
    expect(within(promotion).getByText(/EXECUTION_UNRECORDED/)).toBeVisible();
    expect(within(promotion).getByText(/規劃中（未記錄執行）：recorded_operational_event intervention-planned（版本 intervention-planned-snap）/)).toBeVisible();
    expect(within(area).getByText("Equipment Availability：有支持證據")).toBeVisible();
    expect(screen.queryByTestId("forecast-root-cause-unavailable")).not.toBeInTheDocument();
  });

  it.each(ROOT_CAUSE_EVIDENCE_ROLES)("accepts a cited %s source without hiding the assessment", async role => {
    const value = assessed();
    value.judgements[0].evidence = [ref(role, "source-owned")];
    await renderWith(value);
    expect(screen.getByTestId("forecast-root-cause-assessed")).toBeVisible();
  });

  it.each([
    [undefined, "尚未產生根因判定；不代表沒有原因。"],
    [{ state: "unavailable", reason: "ROOT_CAUSE_CANDIDATE_UNPRODUCED", causeCandidate: null, evidenceStrength: null, dataConfidence: null },
      "尚未產生根因判定；不代表沒有原因。"],
    [{ state: "unavailable", reason: "ROOT_CAUSE_EVIDENCE_UNAVAILABLE", causeCandidate: null, evidenceStrength: null, dataConfidence: null },
      "根因證據來源目前無法讀取或不在授權範圍；各原因維持未知。"],
    [{ state: "unavailable", reason: "ROOT_CAUSE_SOURCE_MISMATCH", causeCandidate: null, evidenceStrength: null, dataConfidence: null },
      "根因判定與目前顯示的預測來源無法核對，因此不顯示。"],
  ])("keeps an unavailable judgement explicit (%#)", async (rootCause, text) => {
    await renderWith(rootCause);
    expect(within(screen.getByTestId("forecast-root-cause-unavailable")).getByText(text)).toBeVisible();
    expect(screen.queryByTestId("forecast-root-cause-assessed")).not.toBeInTheDocument();
  });

  const contradictions: [string, (value: ReturnType<typeof assessed>) => void][] = [
    ["another forecast origin", value => { value.predictionOriginTime = "2026-10-14T00:00:00+00:00"; }],
    ["a missing family", value => { value.judgements.pop(); }],
    ["reordered families", value => { value.judgements.reverse(); }],
    ["an uncited supported family", value => { value.judgements[3].evidence = [ref("source_event", "sim-eq")]; }],
    ["a claimed causal effect", value => { (value as { causalEffectEstimated: boolean }).causalEffectEstimated = true; }],
    ["a claimed validated accuracy", value => { (value as { accuracyValidated: boolean }).accuracyValidated = true; }],
    ["a malformed source hash", value => { value.sourceSha256 = "not-a-hash"; }],
    ["a naive recorded time", value => { value.judgements[3].evidence[0].recordedAt = "2026-10-14T13:00:00"; }],
    ["an unknown evidence role", value => { value.judgements[3].evidence.push(ref("guessed", "sim-eq")); }],
    ["an unknown state", value => { value.judgements[0].state = "likely"; }],
  ];
  it.each(contradictions)("does not show a judgement with %s", async (_name, mutate) => {
    const value = assessed(); mutate(value);
    await renderWith(value);
    expect(within(screen.getByTestId("forecast-root-cause-unavailable"))
      .getByText("根因判定與目前顯示的預測來源無法核對，因此不顯示。")).toBeVisible();
    expect(screen.queryByText(/有支持證據/)).not.toBeInTheDocument();
  });
});
