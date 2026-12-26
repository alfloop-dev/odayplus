import "@testing-library/jest-dom/vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiBinding } from "../../../../src/lib/api/binding";
import { NetworkFindAreasWorkspace } from "../../NetworkFindAreasWorkspace";
import type { Candidate, OperatorHeatZone } from "../../types";
import { NetworkMarketIntelligencePanel } from "../../../../src/features/market-intelligence/NetworkMarketIntelligencePanel";
import {
  CANONICAL_GEOCODE_ADOPT_PATH,
  CANONICAL_GEOCODE_SEARCH_PATH,
} from "../geocoder";

vi.mock("../HeatZoneMap", () => ({
  HeatZoneMap: (props: { selectedCandidateId?: string | null; selectedZoneId?: string }) => (
    <div
      data-selected-candidate={props.selectedCandidateId ?? ""}
      data-selected-zone={props.selectedZoneId ?? ""}
      data-testid="heat-zone-map-stub"
    />
  ),
}));

const navigation = vi.hoisted(() => ({
  pathname: "/operator",
  push: vi.fn((href: string) => {
    const parsed = new URL(href, "http://local");
    navigation.pathname = parsed.pathname;
    navigation.search = parsed.search.replace(/^\?/, "");
  }),
  search: "ws=network&tab=find",
}));

vi.mock("next/navigation", () => ({
  usePathname: () => navigation.pathname,
  useRouter: () => ({ push: navigation.push }),
  useSearchParams: () => new URLSearchParams(navigation.search),
}));

function unavailableBinding<T>(): ApiBinding<T> {
  return {
    error: "snapshot unavailable",
    fetchedAt: "2026-07-25T00:00:00.000Z",
    items: [],
    source: "unavailable",
    state: "error",
  };
}

const unavailableCandidates = unavailableBinding<Candidate>();
const unavailableHeatZones = unavailableBinding<OperatorHeatZone>();

const BASE_ZONE: OperatorHeatZone = {
  id: "HZ-01",
  label: "新莊頭前生活圈",
  rank: 1,
  centroid: [121.45, 25.036],
  demandGap: 0.85,
  competitionIndex: 0.3,
  cannibalizationRisk: "low",
  rentBand: "NT$50k-80k/month",
  confidence: 0.9,
  recommendedLens: "demand",
  reasons: ["Demand gap"],
  risks: ["Rent negotiation"],
  nextStep: "Inspect candidate",
};

function makeSnapshot(candidates: Record<string, unknown>[] = [], tenantId = "tenant-a") {
  return {
    source: "api",
    heatZones: [{ ...BASE_ZONE }],
    listingSources: [{ id: "geocode.primary_api", name: "Primary Geocoder", status: "connected", complianceNote: "" }],
    listings: candidates.map((c) => ({
      id: String(c.listingId ?? "L-GEO-1"),
      tenantId,
      sourceId: "geocode.primary_api",
      heatZoneId: "HZ-01",
      address: String(c.address ?? ""),
      status: "candidate",
      rentPerMonth: 0,
      areaPing: 0,
      geocodeConfidence: Number(c.geocodeConfidence ?? 0.96),
      latitude: Number(c.latitude ?? 25.036),
      longitude: Number(c.longitude ?? 121.45),
      hardRuleFailures: null,
      candidateId: String(c.id),
    })),
    candidates,
    siteReviews: [],
  };
}

function renderFindAreas(
  activeRoleId?: "expansion-manager" | "pm-audit" | "ops-lead",
  fetchImpl?: typeof fetch,
) {
  return render(
    <NetworkFindAreasWorkspace
      activeRoleId={activeRoleId}
      fetchImpl={fetchImpl}
      liveCandidates={unavailableCandidates}
      liveHeatZones={unavailableHeatZones}
    />,
  );
}

describe("Find Areas geocoder wiring (W11 / UX-SCR-EXP-001)", () => {
  beforeEach(() => {
    navigation.pathname = "/operator";
    navigation.search = "ws=network&tab=find";
    navigation.push.mockClear();
    window.localStorage.clear();
    window.history.replaceState(null, "", "/operator?ws=network&tab=find");
    vi.stubGlobal("fetch", vi.fn().mockReturnValue(new Promise<Response>(() => undefined)));
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
  });

  it("mounts the governed geocoder search on the Find Areas tab", () => {
    renderFindAreas("expansion-manager");

    expect(screen.getByTestId("geocoder-search-panel")).toBeInTheDocument();
    expect(screen.getByTestId("geocoder-query-input")).toBeInTheDocument();
  });

  it("grants search but withholds selection from the read-only audit role", () => {
    renderFindAreas("pm-audit");

    expect(screen.getByTestId("geocoder-query-input")).toBeInTheDocument();
    expect(screen.getByTestId("geocoder-readonly")).toBeInTheDocument();
  });

  it("denies the surface entirely to a role with no listing grant", () => {
    renderFindAreas("ops-lead");

    expect(screen.getByTestId("geocoder-denied")).toBeInTheDocument();
    expect(screen.queryByTestId("geocoder-query-input")).toBeNull();
  });

  it("shows no geocode receipt until an action has been taken", () => {
    renderFindAreas("expansion-manager");

    expect(screen.queryByTestId("find-areas-geocode-receipt")).toBeNull();
  });

  it("persists adopted coordinates via canonical BFF and restores them across remount/refresh", async () => {
    let persistedCandidates: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes(CANONICAL_GEOCODE_SEARCH_PATH)) {
        return Response.json({
          results: [
            {
              latitude: 25.036,
              longitude: 121.45,
              confidence: 0.96,
              precision: "rooftop",
              provider_id: "geocode.primary_api",
              provider_request_id: "req-persist-1",
              formatted_address: "新北市新莊區興德路100號",
              city: "新北市",
              district: "新莊區",
            },
          ],
          request_id: "req-persist-1",
          observed_at: "2026-12-21T00:00:00Z",
        });
      }
      if (url.includes(CANONICAL_GEOCODE_ADOPT_PATH)) {
        const body = JSON.parse(String(init?.body));
        const headers = new Headers(init?.headers);
        expect(headers.get("Idempotency-Key")).toMatch(/^geocode-adopt-/);
        const provenance = {
          action: body.action,
          addressRaw: body.addressRaw,
          formattedAddress: body.selected.formattedAddress,
          provider: body.selected.provider,
          providerRequestId: body.selected.providerRequestId,
          precision: body.selected.precision,
          confidence: body.selected.confidence,
          observedAt: "2026-12-21T00:00:00Z",
          adoptedAt: "2026-12-21T00:01:00Z",
          adoptedBy: "user-1",
          actorRoleId: "expansion-manager",
          flags: [],
          requirement: "auto_selectable",
          reviewReason: null,
          reviewAcknowledged: false,
          riskSummary: body.riskSummary,
          correlationId: headers.get("X-Correlation-Id") ?? "corr-1",
          version: 1,
          manualOverride: false,
        };
        persistedCandidates = [
          {
            id: "CS-GEO-001",
            listingId: "L-GEO-001",
            heatZoneId: "HZ-01",
            title: "新北市新莊區興德路100號",
            address: "新北市新莊區興德路100號",
            status: "missingdata",
            score: null,
            recommendation: null,
            modelVersion: null,
            datasetSnapshotId: null,
            missingData: ["HARD_RULE_UNMEASURED"],
            latitude: 25.036,
            longitude: 121.45,
            geocodeConfidence: 0.96,
            geocodePrecision: "rooftop",
            geocodeVersion: 1,
            geocodeProvenance: provenance,
          },
        ];
        return Response.json({
          status: "adopted",
          created: true,
          candidate: persistedCandidates[0],
          listing: { id: "L-GEO-001" },
          geocodeReceipt: provenance,
          version: 1,
          auditEvent: { id: "AUD-1" },
          correlationId: provenance.correlationId,
          replayed: false,
        });
      }
      if (url.includes("/api/v1/operator/network-listings")) {
        return Response.json(makeSnapshot(persistedCandidates));
      }
      return Response.json({}, { status: 404 });
    });

    const first = renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    fireEvent.change(screen.getByTestId("geocoder-query-input"), {
      target: { value: "新北市新莊區興德路100號" },
    });
    fireEvent.click(screen.getByTestId("geocoder-search-button"));
    await waitFor(() => expect(screen.getByTestId("geocoder-select-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("geocoder-select-0"));
    fireEvent.click(screen.getByTestId("geocoder-confirm"));

    await waitFor(() => {
      const receipt = screen.getByTestId("find-areas-geocode-receipt");
      expect(receipt).toHaveTextContent("CS-GEO-001");
      expect(receipt).toHaveTextContent("25.036000, 121.450000");
      expect(receipt).toHaveTextContent("geocode.primary_api");
    });

    // Simulate reload / re-login: fresh mount reads from server snapshot only.
    first.unmount();
    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => {
      const receipt = screen.getByTestId("find-areas-geocode-receipt");
      expect(receipt).toHaveTextContent("CS-GEO-001");
      expect(receipt).toHaveTextContent("25.036000, 121.450000");
      expect(receipt).toHaveTextContent("geocode.primary_api");
      expect(receipt).toHaveTextContent("v1");
    });
  });

  it("reuses the same Idempotency-Key when retrying a failed adoption and never shows a fake receipt", async () => {
    const adoptKeys: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes(CANONICAL_GEOCODE_SEARCH_PATH)) {
        return Response.json({
          results: [
            {
              latitude: 25.036,
              longitude: 121.45,
              confidence: 0.96,
              precision: "rooftop",
              provider_id: "geocode.primary_api",
              provider_request_id: "req-retry-1",
              formatted_address: "新北市新莊區興德路100號",
              city: "新北市",
              district: "新莊區",
            },
          ],
          request_id: "req-retry-1",
          observed_at: "2026-12-21T00:00:00Z",
        });
      }
      if (url.includes(CANONICAL_GEOCODE_ADOPT_PATH)) {
        const headers = new Headers(init?.headers);
        adoptKeys.push(headers.get("Idempotency-Key") ?? "");
        return Response.json({ detail: "source unavailable" }, { status: 503 });
      }
      if (url.includes("/api/v1/operator/network-listings")) {
        return Response.json(makeSnapshot([]));
      }
      return Response.json({}, { status: 404 });
    });

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    fireEvent.change(screen.getByTestId("geocoder-query-input"), {
      target: { value: "新北市新莊區興德路100號" },
    });
    fireEvent.click(screen.getByTestId("geocoder-search-button"));
    await waitFor(() => expect(screen.getByTestId("geocoder-select-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("geocoder-select-0"));
    fireEvent.click(screen.getByTestId("geocoder-confirm"));
    await waitFor(() => expect(screen.getByTestId("geocoder-persist-error")).toBeInTheDocument());
    expect(screen.queryByTestId("find-areas-geocode-receipt")).toBeNull();

    // Retry the exact same selection.
    fireEvent.click(screen.getByTestId("geocoder-confirm"));
    await waitFor(() => expect(adoptKeys).toHaveLength(2));
    expect(adoptKeys[0]).toBeTruthy();
    expect(adoptKeys[1]).toBe(adoptKeys[0]);
  });

  it("re-sends a byte-identical adoption body after a lost response, without per-attempt timestamps", async () => {
    const adoptBodies: string[] = [];
    const adoptKeys: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes(CANONICAL_GEOCODE_SEARCH_PATH)) {
        return Response.json({
          results: [{
            latitude: 25.036, longitude: 121.45, confidence: 0.96, precision: "rooftop",
            provider_id: "geocode.primary_api", provider_request_id: "req-lost-1",
            formatted_address: "新北市新莊區興德路100號",
          }],
          request_id: "req-lost-1",
          observed_at: "2026-12-21T00:00:00Z",
        });
      }
      if (url.includes(CANONICAL_GEOCODE_ADOPT_PATH)) {
        adoptBodies.push(String(init?.body));
        adoptKeys.push(new Headers(init?.headers).get("Idempotency-Key") ?? "");
        // The server saved it, but the response never reached the browser.
        throw new TypeError("Failed to fetch");
      }
      if (url.includes("/api/v1/operator/network-listings")) return Response.json(makeSnapshot([]));
      return Response.json({}, { status: 404 });
    });

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    fireEvent.change(screen.getByTestId("geocoder-query-input"), { target: { value: "新北市新莊區興德路100號" } });
    fireEvent.click(screen.getByTestId("geocoder-search-button"));
    await waitFor(() => expect(screen.getByTestId("geocoder-select-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("geocoder-select-0"));
    fireEvent.click(screen.getByTestId("geocoder-confirm"));
    await waitFor(() => expect(screen.getByTestId("geocoder-persist-error")).toBeInTheDocument());
    await new Promise((resolve) => setTimeout(resolve, 5));
    fireEvent.click(screen.getByTestId("geocoder-confirm"));
    await waitFor(() => expect(adoptBodies).toHaveLength(2));

    expect(adoptKeys[1]).toBe(adoptKeys[0]);
    expect(adoptBodies[1]).toBe(adoptBodies[0]);
    expect(JSON.parse(adoptBodies[0]).selected).not.toHaveProperty("observedAt");
  });

  it("disables a repeated confirmation once the adoption is saved", async () => {
    let persistedCandidates: Record<string, unknown>[] = [];
    let adoptCalls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes(CANONICAL_GEOCODE_SEARCH_PATH)) {
        return Response.json({
          results: [{
            latitude: 25.036, longitude: 121.45, confidence: 0.96, precision: "rooftop",
            provider_id: "geocode.primary_api", provider_request_id: "req-once-1",
            formatted_address: "新北市新莊區興德路100號",
          }],
          request_id: "req-once-1",
          observed_at: "2026-12-21T00:00:00Z",
        });
      }
      if (url.includes(CANONICAL_GEOCODE_ADOPT_PATH)) {
        adoptCalls += 1;
        const body = JSON.parse(String(init?.body));
        const provenance = {
          action: body.action, addressRaw: body.addressRaw,
          formattedAddress: body.selected.formattedAddress, provider: body.selected.provider,
          providerRequestId: body.selected.providerRequestId, precision: body.selected.precision,
          confidence: body.selected.confidence, observedAt: "2026-12-21T00:00:00Z",
          adoptedAt: "2026-12-21T00:01:00Z", adoptedBy: "user-1", actorRoleId: "expansion-manager",
          flags: [], requirement: "auto_selectable", reviewReason: null, reviewAcknowledged: false,
          riskSummary: body.riskSummary, correlationId: "corr-once", version: 1, manualOverride: false,
        };
        persistedCandidates = [{
          id: `CS-GEO-00${adoptCalls}`, listingId: `L-GEO-00${adoptCalls}`, heatZoneId: "HZ-01",
          title: "新北市新莊區興德路100號", address: "新北市新莊區興德路100號", status: "missingdata",
          score: null, recommendation: null, modelVersion: null, datasetSnapshotId: null,
          missingData: ["HARD_RULE_UNMEASURED"], latitude: 25.036, longitude: 121.45,
          geocodeConfidence: 0.96, geocodePrecision: "rooftop", geocodeVersion: 1,
          geocodeProvenance: provenance,
        }];
        return Response.json({
          status: "adopted", created: true, candidate: persistedCandidates[0],
          listing: { id: `L-GEO-00${adoptCalls}` }, geocodeReceipt: provenance, version: 1,
          auditEvent: { id: "AUD-1" }, correlationId: "corr-once", replayed: false,
        });
      }
      if (url.includes("/api/v1/operator/network-listings")) return Response.json(makeSnapshot(persistedCandidates));
      return Response.json({}, { status: 404 });
    });

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    fireEvent.change(screen.getByTestId("geocoder-query-input"), { target: { value: "新北市新莊區興德路100號" } });
    fireEvent.click(screen.getByTestId("geocoder-search-button"));
    await waitFor(() => expect(screen.getByTestId("geocoder-select-0")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("geocoder-select-0"));
    fireEvent.click(screen.getByTestId("geocoder-confirm"));
    await waitFor(() => expect(screen.getByTestId("find-areas-geocode-receipt")).toHaveTextContent("CS-GEO-001"));

    const again = screen.queryByTestId("geocoder-confirm");
    if (again) {
      expect(again).toBeDisabled();
      fireEvent.click(again);
    }
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(adoptCalls).toBe(1);
    expect(screen.getByTestId("find-areas-geocode-receipt")).toHaveTextContent("CS-GEO-001");
  });

  it("blocks duplicate billable lookup for unchanged normalized address (#1418) and allows modified address", async () => {
    const searchCalls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes(CANONICAL_GEOCODE_SEARCH_PATH)) {
        const body = JSON.parse(String(init?.body));
        searchCalls.push(body.address);
        return Response.json({
          results: [
            {
              latitude: 25.036,
              longitude: 121.45,
              confidence: 0.96,
              precision: "rooftop",
              provider_id: "geocode.primary_api",
              provider_request_id: `req-${searchCalls.length}`,
              formatted_address: body.address,
            },
          ],
          request_id: `req-${searchCalls.length}`,
          observed_at: "2026-12-21T00:00:00Z",
        });
      }
      if (url.includes("/api/v1/operator/network-listings")) {
        return Response.json(makeSnapshot([]));
      }
      return Response.json({}, { status: 404 });
    });

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    fireEvent.change(screen.getByTestId("geocoder-query-input"), {
      target: { value: "臺北市信義區松仁路96號" },
    });
    fireEvent.click(screen.getByTestId("geocoder-search-button"));
    await waitFor(() => expect(searchCalls).toHaveLength(1));

    // Same address normalized (臺→台 + floor suffix): must NOT invoke billable lookup again.
    fireEvent.change(screen.getByTestId("geocoder-query-input"), {
      target: { value: "台北市信義區松仁路96號1F" },
    });
    fireEvent.click(screen.getByTestId("geocoder-search-button"));
    await waitFor(() => expect(screen.getByTestId("geocoder-local-error")).toHaveTextContent("#1418"));
    expect(searchCalls).toHaveLength(1);

    // Genuinely modified address: MUST invoke lookup.
    fireEvent.change(screen.getByTestId("geocoder-query-input"), {
      target: { value: "台北市信義區松仁路100號" },
    });
    fireEvent.click(screen.getByTestId("geocoder-search-button"));
    await waitFor(() => expect(searchCalls).toHaveLength(2));
  });

  it("clears previous tenant geocoded receipt and Market Intelligence data on tenant switch", async () => {
    window.localStorage.setItem("oday.operator.tenant", "tenant-a");
    navigation.search = "ws=network&tab=areas&panel=market-intelligence&site_id=CS-A&site_ids=CS-A";

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const activeTenant = window.localStorage.getItem("oday.operator.tenant") ?? "tenant-a";
      if (url.includes("/api/v1/market-intelligence/coverage")) {
        return Response.json({
          surface_id: `surface-${activeTenant}`,
          readiness: activeTenant === "tenant-a" ? "ready" : "partial",
          cells: [{ cell_id: `cell-${activeTenant}`, h3_index: `h3-${activeTenant}`, readiness: "ready", state: "STILL_EXPANDABLE", observed_count: 3 }],
        });
      }
      if (url.includes("/api/v1/market-intelligence/evidence/")) {
        return Response.json({
          site_id: "CS-A",
          overall_confidence_pct: activeTenant === "tenant-a" ? 88 : 12,
          period_grain: "MONTHLY",
          domains: {},
        });
      }
      if (url.includes("/api/v1/market-intelligence/compare")) {
        return Response.json({
          candidates: [{ site_id: "CS-A", uncertainty_pct: activeTenant === "tenant-a" ? 10 : 75 }],
          readiness_breakdown: { "CS-A": activeTenant === "tenant-a" ? "ready" : "blocked" },
          missing_domains_by_candidate: { "CS-A": [] },
        });
      }
      if (url.includes("/api/v1/operator/network-listings")) {
        return Response.json(
          makeSnapshot(
            activeTenant === "tenant-a"
              ? [{
                  id: "CS-A",
                  listingId: "L-A",
                  heatZoneId: "HZ-01",
                  title: "Tenant A site",
                  address: "台北市信義區松仁路96號",
                  status: "missingdata",
                  score: null,
                  recommendation: null,
                  modelVersion: null,
                  datasetSnapshotId: null,
                  missingData: [],
                  latitude: 25.033,
                  longitude: 121.566,
                  geocodeConfidence: 0.95,
                  geocodePrecision: "rooftop",
                  geocodeVersion: 1,
                  geocodeProvenance: {
                    action: "candidate_selected",
                    addressRaw: "台北市信義區松仁路96號",
                    formattedAddress: "台北市信義區松仁路96號",
                    provider: "geocode.primary_api",
                    providerRequestId: "req-a",
                    precision: "rooftop",
                    confidence: 0.95,
                    observedAt: "2026-12-21T00:00:00Z",
                    adoptedAt: "2026-12-21T00:00:00Z",
                    adoptedBy: "user-a",
                    actorRoleId: "expansion-manager",
                    flags: [],
                    requirement: "auto_selectable",
                    reviewReason: null,
                    reviewAcknowledged: false,
                    riskSummary: "audited",
                    correlationId: "corr-a",
                    version: 1,
                    manualOverride: false,
                  },
                }]
              : [],
            activeTenant,
          ),
        );
      }
      return Response.json({}, { status: 404 });
    });

    const view = renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => {
      expect(screen.getAllByTestId("market-intelligence-panel")).toHaveLength(1);
      expect(screen.getByTestId("market-intelligence-data-version")).toHaveTextContent("surface-tenant-a");
      expect(screen.getByTestId("find-areas-geocode-receipt")).toHaveTextContent("CS-A");
    });

    // Switch tenant and rerender.
    window.localStorage.setItem("oday.operator.tenant", "tenant-b");
    view.rerender(
      <NetworkFindAreasWorkspace
        activeRoleId="pm-audit"
        fetchImpl={fetchMock as unknown as typeof fetch}
        liveCandidates={unavailableCandidates}
        liveHeatZones={unavailableHeatZones}
      />,
    );
    await waitFor(() => {
      expect(screen.getByTestId("market-intelligence-data-version")).toHaveTextContent("surface-tenant-b");
      expect(screen.queryByTestId("find-areas-geocode-receipt")).toBeNull();
    });
  });

  it("mounts exactly one Market Intelligence panel inside Network workspace for deep links and preserves context across navigation", async () => {
    navigation.search = "ws=network&tab=areas&panel=market-intelligence&surface_id=sf-1&h3_index=8929a1d4d67ffff&site_id=CS-1001&site_ids=CS-1001,CS-1002";
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/v1/market-intelligence/coverage")) {
        expect(url).toContain("surface_id=sf-1");
        expect(url).toContain("h3_index=8929a1d4d67ffff");
        return Response.json({
          surface_id: "sf-1",
          readiness: "ready",
          cells: [{ cell_id: "cell-1", h3_index: "8929a1d4d67ffff", readiness: "ready", state: "STILL_EXPANDABLE", observed_count: 5 }],
        });
      }
      if (url.includes("/api/v1/market-intelligence/evidence/CS-1001")) {
        return Response.json({
          site_id: "CS-1001",
          overall_confidence_pct: 91,
          period_grain: "MONTHLY",
          domains: {},
        });
      }
      if (url.includes("/api/v1/market-intelligence/compare")) {
        return Response.json({
          candidates: [
            { site_id: "CS-1001", uncertainty_pct: 9 },
            { site_id: "CS-1002", uncertainty_pct: 22 },
          ],
          readiness_breakdown: { "CS-1001": "ready", "CS-1002": "partial" },
          missing_domains_by_candidate: { "CS-1001": [], "CS-1002": ["traffic"] },
        });
      }
      if (url.includes("/api/v1/operator/network-listings")) {
        return Response.json(makeSnapshot([]));
      }
      return Response.json({}, { status: 404 });
    });

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);

    await waitFor(() => {
      expect(screen.getAllByTestId("market-intelligence-panel")).toHaveLength(1);
      expect(screen.getByTestId("market-intelligence-data-version")).toHaveTextContent("sf-1");
      expect(screen.getByTestId("overall-confidence")).toHaveTextContent("91");
      expect(screen.getByTestId("cand-CS-1002")).toHaveTextContent("traffic");
    });

    // Navigate from Market Intelligence → HeatZone map while preserving context.
    fireEvent.click(screen.getByTestId("mi-select-zone-8929a1d4d67ffff"));
    expect(navigation.push).toHaveBeenCalled();
    const lastHref = navigation.push.mock.calls.at(-1)?.[0] as string;
    expect(lastHref).toContain("tab=areas");
    expect(lastHref).toContain("h3_index=8929a1d4d67ffff");
    expect(lastHref).toContain("surface_id=sf-1");
    expect(lastHref).not.toContain("panel=market-intelligence");
  });

  it("opens Compare from Market Intelligence through the canonical compare selection, on entry, refresh and deep link", async () => {
    navigation.search = "ws=network&tab=areas&panel=market-intelligence&site_id=CS-1001&site_ids=CS-1001,CS-1002";
    const titles: Record<string, string> = { "CS-1001": "信義松仁", "CS-1002": "板橋文化", "CS-1004": "大安和平" };
    let compareSet = ["CS-1001", "CS-1002", "CS-1004"];
    const comparePosts: string[][] = [];
    const scoring = () => ({
      source: "api",
      candidates: Object.keys(titles).map((id) => ({
        id, listingId: `L-${id}`, heatZoneId: "HZ-01", title: titles[id], zoneLabel: "Area", address: titles[id],
        modelVersion: "", datasetSnapshotId: "", stage: "scored", scored: true, score: 80, recommendation: "GO",
        inCompare: compareSet.includes(id),
        gate: { state: "ready", passed: true, missing: [], otherMissing: [], checks: [], okCount: 1, totalCount: 1, blockNote: "" },
      })),
      scorecards: [],
      compare: {
        columns: compareSet.map((id, index) => ({
          id, title: titles[id], priority: `P${index + 1}`, recommendation: "GO", score: 80, isBest: index === 0,
        })),
        metrics: [],
        recommendation: null,
        empty: compareSet.length === 0,
      },
      compareSet,
      commandPermissions: { execute: true },
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/operator/network-scoring/compare")) {
        const body = JSON.parse(String(init?.body));
        comparePosts.push(body.candidateIds);
        compareSet = body.candidateIds;
        return Response.json({ compareSet, compare: scoring().compare });
      }
      if (url.includes("/api/v1/operator/network-scoring")) return Response.json(scoring());
      if (url.includes("/api/v1/market-intelligence/compare")) {
        return Response.json({
          candidates: [{ site_id: "CS-1001" }, { site_id: "CS-1002" }],
          readiness_breakdown: {},
          missing_domains_by_candidate: {},
        });
      }
      if (url.includes("/api/v1/market-intelligence/")) return Response.json({}, { status: 404 });
      if (url.includes("/api/v1/operator/network-listings")) return Response.json(makeSnapshot([]));
      return Response.json({}, { status: 404 });
    });

    const market = renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => expect(screen.getByTestId("mi-open-compare")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("mi-open-compare"));
    const compareHref = new URL(navigation.push.mock.calls.at(-1)?.[0] as string, "http://local");
    expect(compareHref.searchParams.get("site_ids")).toBe("CS-1001,CS-1002");
    market.unmount();

    // Entering Compare (and any later refresh of the same URL) applies the
    // Market selection through the existing compare flow, then shows it.
    const compare = renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => expect(comparePosts).toEqual([["CS-1001", "CS-1002"]]));
    await waitFor(() => {
      const table = screen.getByTestId("network-compare-table");
      expect(table).toHaveTextContent("CS-1001");
      expect(table).toHaveTextContent("CS-1002");
      expect(table).not.toHaveTextContent("CS-1004");
    });
    compare.unmount();

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => {
      const table = screen.getByTestId("network-compare-table");
      expect(table).toHaveTextContent("CS-1001");
      expect(table).toHaveTextContent("CS-1002");
    });
    expect(comparePosts).toHaveLength(1);
  });

  it.each([
    { account: "Role.EXECUTIVE, no sitescore EXECUTE", commandPermissions: { execute: false }, posts: 0 },
    { account: "unverified permission", commandPermissions: undefined, posts: 0 },
    { account: "sitescore EXECUTE", commandPermissions: { execute: true }, posts: 1 },
  ])("applies a Compare deep link only for an account that may execute: $account", async ({ commandPermissions, posts }) => {
    // The same console persona for all three: a persona is not a grant.
    navigation.search = "ws=network&tab=compare&site_ids=CS-1001,CS-1002";
    let compareSet = ["CS-1004"];
    const comparePosts: string[][] = [];
    const scoring = () => ({
      source: "api",
      candidates: ["CS-1001", "CS-1002", "CS-1004"].map((id) => ({
        id, listingId: `L-${id}`, heatZoneId: "HZ-01", title: id, zoneLabel: "Area", address: id,
        modelVersion: "", datasetSnapshotId: "", stage: "scored", scored: true, score: 80, recommendation: "GO",
        inCompare: compareSet.includes(id),
        gate: { state: "ready", passed: true, missing: [], otherMissing: [], checks: [], okCount: 1, totalCount: 1, blockNote: "" },
      })),
      scorecards: [],
      compare: {
        columns: compareSet.map((id, index) => ({
          id, title: id, priority: `P${index + 1}`, recommendation: "GO", score: 80, isBest: index === 0,
        })),
        metrics: [],
        recommendation: null,
        empty: false,
      },
      compareSet,
      commandPermissions,
    });
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/v1/operator/network-scoring/compare")) {
        compareSet = JSON.parse(String(init?.body)).candidateIds;
        comparePosts.push(compareSet);
        return Response.json({ compareSet });
      }
      if (url.includes("/api/v1/operator/network-scoring")) return Response.json(scoring());
      return Response.json({}, { status: 404 });
    });
    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);

    const shown = posts ? "CS-1001" : "CS-1004";
    await waitFor(() => expect(screen.getByTestId("network-compare-table")).toHaveTextContent(shown));
    if (posts) {
      expect(screen.queryByTestId("network-compare-read-only")).not.toBeInTheDocument();
    } else {
      expect(screen.getByTestId("network-compare-read-only")).toHaveTextContent("CS-1001、CS-1002");
    }
    expect(comparePosts).toHaveLength(posts);
    // The link's context survives: nothing navigated away from it.
    expect(navigation.search).toContain("site_ids=CS-1001,CS-1002");
    expect(navigation.push).not.toHaveBeenCalled();
  });

  it("switches views from the lens rail so the map stays flush with both side rails", () => {
    renderFindAreas("expansion-manager");

    const toggle = screen.getByTestId("network-find-areas-view-toggle");
    const lensRail = screen.getByTestId("find-areas-lens-list").parentElement?.parentElement;
    expect(lensRail).toContainElement(toggle);
    // Package 10 geometry: nothing may sit above the map inside its column.
    const mapFrame = screen.getByTestId("find-areas-map-frame");
    expect(mapFrame.previousElementSibling).toBeNull();

    fireEvent.click(screen.getByTestId("find-areas-view-market-intelligence"));
    expect(navigation.push.mock.calls.at(-1)?.[0]).toContain("panel=market-intelligence");
  });

  it("settles a cold Market Intelligence deep link when mount effects are replayed", async () => {
    navigation.search = "ws=network&tab=areas&panel=market-intelligence&site_id=site-1&site_ids=site-1,site-2";
    const fetchImpl = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/v1/market-intelligence/compare")) {
        return new Response(JSON.stringify({
          candidates: [],
          missing_domains_by_candidate: {},
          readiness_breakdown: {},
        }), { status: 200, headers: { "content-type": "application/json" } });
      }
      if (url.includes("/api/v1/market-intelligence/")) return new Response("{}", { status: 404 });
      return new Response(JSON.stringify(makeSnapshot()), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    render(
      <StrictMode>
        <NetworkFindAreasWorkspace
          activeRoleId="expansion-manager"
          fetchImpl={fetchImpl as unknown as typeof fetch}
          liveCandidates={unavailableCandidates}
          liveHeatZones={unavailableHeatZones}
        />
      </StrictMode>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("market-explorer-empty")).toBeInTheDocument();
      expect(screen.getByTestId("site-dossier-empty")).toBeInTheDocument();
      expect(screen.getByTestId("candidate-compare")).toBeInTheDocument();
    });
  });

  it("does not claim empty Market Intelligence results before anything has been read", () => {
    // Server markup is the frame before any effect has started a read.
    const markup = renderToStaticMarkup(
      <NetworkMarketIntelligencePanel
        activeRoleId="expansion-manager"
        candidates={[]}
        contextKey="ctx"
        filters={{}}
        heatZones={[]}
        onOpenCandidate={() => undefined}
        onOpenCompare={() => undefined}
        onSelectZone={() => undefined}
        onSwitchToMap={() => undefined}
        selectedCandidateId={null}
        selectedZoneId={null}
        siteId="site-1"
        siteIds={["site-1"]}
      />,
    );
    for (const section of ["market-explorer", "site-dossier", "candidate-compare"]) {
      expect(markup).toContain(`data-testid="${section}-loading"`);
      expect(markup).not.toContain(`data-testid="${section}-empty"`);
    }
  });

  it("surfaces Market Intelligence 503 unavailable errors honestly instead of fake empty success", async () => {
    navigation.search = "ws=network&tab=areas&panel=market-intelligence";
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/v1/market-intelligence/coverage")) {
        return Response.json({ detail: { code: "MI_UNAVAILABLE" } }, { status: 503 });
      }
      if (url.includes("/api/v1/operator/network-listings")) {
        return Response.json(makeSnapshot([]));
      }
      return Response.json({}, { status: 503 });
    });

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => {
      expect(screen.getByTestId("market-explorer-error")).toBeInTheDocument();
      expect(screen.queryByTestId("market-explorer-empty")).toBeNull();
    });
  });

  it("keeps a single page h1 and renders h3 on all three Market Intelligence error gates", async () => {
    navigation.search = "ws=network&tab=areas&panel=market-intelligence&site_id=CS-1001&site_ids=CS-1001,CS-1002";
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/market-intelligence/")) {
        return Response.json({ detail: { code: "MI_UNAVAILABLE" } }, { status: 503 });
      }
      if (url.includes("/api/v1/operator/network-listings")) {
        return Response.json(makeSnapshot([]));
      }
      return Response.json({}, { status: 503 });
    });

    renderFindAreas("expansion-manager", fetchMock as unknown as typeof fetch);
    await waitFor(() => {
      expect(screen.getByTestId("market-explorer-error")).toBeInTheDocument();
      expect(screen.getByTestId("site-dossier-error")).toBeInTheDocument();
      expect(screen.getByTestId("candidate-compare-error")).toBeInTheDocument();
    });
    expect(screen.getAllByRole("heading", { level: 1 }).map((h) => h.textContent)).toEqual(["展店與店網"]);
    for (const id of ["market-explorer-error", "site-dossier-error", "candidate-compare-error"]) {
      const gate = screen.getByTestId(id).querySelector('[data-testid="operator-data-unavailable"]');
      expect(gate?.querySelector("h1"), id).toBeNull();
      expect(gate?.querySelector("h3"), id).toBeInTheDocument();
    }
  });
});
