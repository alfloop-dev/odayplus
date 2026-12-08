/**
 * ODP-NET002-LEASE-IMPLEMENTATION-001 (review R10): a NetPlan solve whose lease
 * hard constraints ran on SIMULATED pilot data must say so on the console --
 * on the system recommendation, on every alternative, and on the selected plan
 * -- and the read-only builder options must mark simulated lease evaluations.
 * The payload shapes below are the ones `NetworkRebalanceService.solve_netplan`
 * and `NetPlanBuilderService` emit (see tests/solver/test_lease_admissibility.py).
 */
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { NetPlanActionOptionsView } from "../NetPlanScenarioBuilder";
import { RebalancePanel } from "../RebalancePanel";
import { NETPLAN_CONSTRAINT_CLASSES } from "../constraintDisclosure";
import type { RebalanceQueueRow } from "../../networkFindAreasViewModel";
import type { ConstraintClass, NetPlanLeaseDataProvenance, NetPlanScenarioDetail } from "../../types";

afterEach(cleanup);

const MODELLED: ConstraintClass[] = ["CAPITAL", "LEASE"];
const UNMODELLED = NETPLAN_CONSTRAINT_CLASSES.filter((c) => !MODELLED.includes(c)) as ConstraintClass[];
const SIMULATED_COPY = "租約限制僅以模擬資料驗證（SIMULATED）；非真實資料或 live 驗證";

const SIMULATED: NetPlanLeaseDataProvenance = {
  simulatedDataOnly: true,
  dataProvenance: "SIMULATED_ONLY",
  validationNotice: "Validated on SIMULATED pilot lease data only; not real-data or live validation.",
  evidenceSnapshotIds: ["SNAP-SIM-STORE-20261201-01"],
};

function scenario(id: string, overrides: Partial<NetPlanScenarioDetail> = {}): NetPlanScenarioDetail {
  return {
    id,
    name: id,
    roi: "ROI 10%",
    score: 50,
    inv: "NT$1.0M",
    payback: "12 個月",
    risk: "中",
    time: "90 天",
    modelVersion: "netplan-v3",
    snapshotId: "FS-1",
    modelledConstraintClasses: MODELLED,
    modelled_constraint_classes: MODELLED,
    unmodelledConstraintClasses: UNMODELLED,
    unmodelled_constraint_classes: UNMODELLED,
    ...overrides,
  };
}

function renderPanel(scenarios: NetPlanScenarioDetail[], selectedScenarioId?: string) {
  const row: RebalanceQueueRow = {
    id: "STR-TPE-001",
    storeId: "STR-TPE-001",
    storeName: "STR-TPE-001",
    status: "netplanreview",
    statusLabel: "NetPlan Review",
    summary: "lease-constrained NetPlan",
    tone: "watch",
    selectedScenarioId,
    netPlanScenarios: scenarios,
  };
  return render(
    <RebalancePanel
      onCompleteAvm={vi.fn()}
      onRequestAvm={vi.fn()}
      onSelectScenario={vi.fn()}
      onSolveNetPlan={vi.fn()}
      onSubmitReview={vi.fn()}
      rows={[row]}
    />,
  );
}

describe("NetPlan lease SIMULATED data disclosure", () => {
  it("marks the system recommendation and every alternative as simulated-only", () => {
    renderPanel(
      [
        scenario("scn", { isSystemRecommendation: true, leaseDataProvenance: SIMULATED }),
        scenario("scn:alternative:1", { leaseDataProvenance: SIMULATED }),
        scenario("scn:alternative:2", { leaseDataProvenance: SIMULATED }),
      ],
      "scn:alternative:1",
    );
    for (const id of ["scn", "scn:alternative:1", "scn:alternative:2"]) {
      expect(screen.getByTestId(`scenario-lease-simulated-${id}`)).toHaveTextContent(SIMULATED_COPY);
    }
    expect(screen.getByTestId("rebalance-selection-lease-simulated")).toHaveTextContent(SIMULATED_COPY);
  });

  it("shows no simulated badge for non-simulated or non-lease plans", () => {
    renderPanel(
      [
        scenario("real", {
          leaseDataProvenance: { ...SIMULATED, simulatedDataOnly: false, dataProvenance: "AUTHORITATIVE" },
        }),
        scenario("no-lease", { leaseDataProvenance: null }),
        scenario("legacy"),
      ],
      "real",
    );
    expect(screen.queryByTestId("scenario-lease-simulated-real")).toBeNull();
    expect(screen.queryByTestId("scenario-lease-simulated-no-lease")).toBeNull();
    expect(screen.queryByTestId("scenario-lease-simulated-legacy")).toBeNull();
    expect(screen.queryByTestId("rebalance-selection-lease-simulated")).toBeNull();
  });

  it("marks simulated lease evaluations on the read-only builder options", () => {
    render(
      <NetPlanActionOptionsView
        optionsByEntity={{
          "STR-TPE-001": [
            {
              entity_id: "STR-TPE-001", action: "EXIT", expected_gross_margin: 0, budget_cost: 390000,
              risk_score: 0.2, capacity_delta: -1, source_snapshot_ids: ["SNAP-SIM-STORE-20261201-01"], notes: [],
              lease_admissibility: { status: "PENALTY_REQUIRED", is_simulated: true, reason: "Measured exit cost" },
            },
            {
              entity_id: "STR-TPE-001", action: "KEEP", expected_gross_margin: 1, budget_cost: 0,
              risk_score: 0.1, capacity_delta: 0, source_snapshot_ids: ["snap"], notes: [],
            },
          ],
        }}
      />,
    );
    const exit = screen.getByTestId("option-lease-STR-TPE-001-EXIT");
    expect(exit).toHaveTextContent("租約：PENALTY_REQUIRED");
    expect(exit).toHaveTextContent("模擬資料 SIMULATED，非真實資料或 live 驗證");
    expect(screen.queryByTestId("option-lease-STR-TPE-001-KEEP")).toBeNull();
  });
});
