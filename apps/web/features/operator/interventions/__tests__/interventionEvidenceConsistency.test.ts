import { describe, expect, it } from "vitest";
import { mayClaimCausal, mayClaimEffect, parseIntervention, type Intervention } from "../interventionContract";
import native from "./fixtures/nativeEvidenceResolverMemoryControls.json";
import actual from "./fixtures/nativeInterventionEffect.json";

// Expected grades were computed by the actual source-extracted Python native
// resolver. Projection alterations are finite memory controls, not new saved
// cases, native authentication, SQL, a real replication claim or browser proof.
describe("native evidence grades and observable consistency", () => {
  it.each(native.positiveRows)("keeps native resolver grade $nativeExpectedLevel for $name", ({ projection, nativeExpectedLevel, nativeResolverInputs }) => {
    const row = parseIntervention(projection);
    expect(row).not.toBeNull(); expect(row?.effect?.evidence_level).toBe(nativeExpectedLevel);
    expect(mayClaimEffect(row!)).toBe(Number(nativeExpectedLevel[1]) >= 1);
    expect(mayClaimCausal(row!)).toBe(Number(nativeExpectedLevel[1]) >= 3);
    expect(projection.effect.observation_mature).toBe(nativeResolverInputs.mature);
  });
  it.each(native.negativeRows)("refuses contradictory grade: $name", ({ projection }) => {
    expect(parseIntervention(projection)).toBeNull();
    expect(mayClaimEffect(projection as Intervention)).toBe(false);
    expect(mayClaimCausal(projection as Intervention)).toBe(false);
  });
  it("reproduces the exact independent L3-to-L4 nonrandomized counterexample without changing its actual source premise", () => {
    const actualL3 = structuredClone(actual.MATURE);
    expect(actualL3.outcome.randomized).toBe(false); expect(parseIntervention(actualL3)).not.toBeNull();
    actualL3.effect.evidence_level = "L4";
    expect(parseIntervention(actualL3)).toBeNull();
    expect(mayClaimCausal(actualL3 as Intervention)).toBe(false);
  });
  it.each([false, true])("keeps mature zero-control observations at L1 even when randomized=%s", randomized => {
    const source = structuredClone({ ...actual.MATURE, effect: { ...actual.MATURE.effect, limitations: ["no_control_group"] } });
    source.outcome.control_store_count = 0; source.outcome.randomized = randomized;
    source.effect.evidence_level = "L1"; source.effect.can_claim_causal = false;
    const raw = structuredClone(source.outcome), row = parseIntervention(source);
    expect(row).not.toBeNull(); expect(row?.outcome).toEqual(raw);
    expect(row?.outcome?.has_control_group).toBe(true);
    expect(mayClaimEffect(row!)).toBe(true); expect(mayClaimCausal(row!)).toBe(false);
    expect(row?.effect?.incremental_revenue).toBe(raw.incremental_revenue);
    expect(row?.effect?.incremental_gross_margin).toBe(raw.incremental_gross_margin);
    expect(row?.effect?.iromi).toBe(raw.iromi);
  });
  it.each(native.positiveRows.filter(row => Number(row.nativeExpectedLevel[1]) >= 2))(
    "refuses zero-control $nativeExpectedLevel even with its otherwise valid pretrend/randomization/replication premise: $name",
    ({ projection }) => {
      const source = structuredClone(projection); source.outcome.control_store_count = 0;
      expect(parseIntervention(source)).toBeNull();
      expect(mayClaimEffect(source as Intervention)).toBe(false);
      expect(mayClaimCausal(source as Intervention)).toBe(false);
    },
  );
  it.each([-1, null, "1", true, 0.5, Number.MAX_SAFE_INTEGER + 1])("preserves count trust-boundary refusal for %s", control_store_count => {
    const source = structuredClone(actual.MATURE);
    const outcome = source.outcome as Record<string, unknown>; outcome.control_store_count = control_store_count;
    expect(parseIntervention(source)).toBeNull();
    expect(mayClaimCausal(source as Intervention)).toBe(false);
  });
  it("does not manufacture independent replication evidence for otherwise native-consistent L5", () => {
    const values = native.positiveRows.filter(row => row.nativeExpectedLevel === "L5"); expect(values.length).toBeGreaterThan(0);
    for (const value of values) {
      const row = parseIntervention(value.projection)!;
      expect(row.effect?.evidence_level).toBe("L5");
      expect("replicated" in row.effect!).toBe(false); expect("replicated" in row.outcome!).toBe(false);
    }
    expect(native.explicitL5Limitation).toContain("omits independent replicated input");
  });
});
