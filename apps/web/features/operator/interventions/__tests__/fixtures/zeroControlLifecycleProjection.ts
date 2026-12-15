import historical from "./nativeInterventionLifecycle.json";

// The original captures are immutable historical evidence: their mature L3
// records declare control=true but contain zero control stores. Project only
// their evaluation grade/claims/limitations and matching transition/audit reason
// to today's native L1 contract. This is an in-memory regression control, NOT
// a new API capture, authenticated snapshot, persisted record or live evidence.
export const zeroControlLifecycleProjection = structuredClone(historical);
function project(value: unknown): void {
  if (Array.isArray(value)) { value.forEach(project); return; }
  if (typeof value !== "object" || value === null) return;
  const row = value as Record<string, unknown>;
  if (row.evidence_level === "L3") {
    row.evidence_level = "L1";
    row.can_claim_causal = false;
    if (Array.isArray(row.limitations)) row.limitations = ["no_control_group"];
  }
  if (row.reason === "evidence L3") row.reason = "evidence L1";
  Object.values(row).forEach(project);
}
project(zeroControlLifecycleProjection);
