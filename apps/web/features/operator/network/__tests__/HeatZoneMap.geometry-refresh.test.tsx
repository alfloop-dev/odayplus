import "@testing-library/jest-dom/vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cellToBoundary } from "h3-js";
import { HeatZoneMap } from "../HeatZoneMap";
import type { CandidateSite, HeatZone } from "../mapTypes";

const maps = vi.hoisted(() => ({ instances: [] as any[], layers: [] as any[] }));
vi.mock("@deck.gl/react", () => ({ default: ({ layers }: { layers: any[] }) => { maps.layers = layers; return null; } }));
vi.mock("@deck.gl/layers", () => ({
  GeoJsonLayer: class { constructor(public props: any) {} },
  ScatterplotLayer: class { constructor(public props: any) {} },
  TextLayer: class { constructor(public props: any) {} },
}));
vi.mock("maplibre-gl", () => ({
  setWorkerUrl: vi.fn(),
  LngLatBounds: class {
    points: number[][] = [];
    extend(point: number[]) { this.points.push(point); return this; }
    isEmpty() { return this.points.length === 0; }
  },
  Map: class {
    listeners = new Map<string, Set<() => void>>();
    sources = new Map<string, { data: unknown; setData: ReturnType<typeof vi.fn> }>();
    loaded = false;
    fitBounds = vi.fn(); resize = vi.fn(); triggerRepaint = vi.fn(); remove = vi.fn();
    setPaintProperty = vi.fn();
    constructor() { maps.instances.push(this); }
    on(name: string, callback: () => void) {
      if (!this.listeners.has(name)) this.listeners.set(name, new Set());
      this.listeners.get(name)!.add(callback);
    }
    once(name: string, callback: () => void) {
      const wrapped = () => { this.off(name, wrapped); callback(); }; this.on(name, wrapped);
    }
    off(name: string, callback: () => void) { this.listeners.get(name)?.delete(callback); }
    emit(name: string) {
      if (name === "load") this.loaded = true;
      for (const callback of [...this.listeners.get(name) ?? []]) callback();
    }
    addSource(name: string, source: { data: unknown }) { this.sources.set(name, { data: source.data, setData: vi.fn() }); }
    addLayer() {}
    getLayer() { return this.loaded; }
    getSource(name: string) { return this.sources.get(name); }
    isStyleLoaded() { return this.loaded; }
    getCenter() { return { lng: 0, lat: 0 }; }
    getZoom() { return 9; } getPitch() { return 0; } getBearing() { return 0; }
  },
}));

function zone(id: string, centroid: [number, number]): HeatZone {
  return { id, district: id, centroid, h3: "", h3Resolution: 9, score: 80,
    confidence: 0.8, state: "STILL_EXPANDABLE", rank: 1, listings: 0,
    warnings: [], reasons: [], modelVersion: "unit-recorded", featureVersion: "unit-recorded",
    featureSnapshotTime: "", predictionOriginTime: "", lastScoredAt: "", sourceSnapshotIds: [],
    unmetDemandScore: 0.8, formatFitScore: 0.8, cannibalizationRisk: 0.1,
    rentFeasibility: 0.8, listingAvailability: 0.8, poiCount: 0, competitorCount: 0,
    competitorCapacity: 0, medianListingRent: 0, existingStoreCount: 0, dataQualityScore: 0.8 };
}
const freshness = { status: "FRESH", updatedAt: "", modelVersion: "unit-recorded", featureSnapshotTime: "", sourceSnapshotId: "unit-recorded" };
function candidate(id: string, coordinates: [number, number] | null): CandidateSite {
  return { id, address: id, status: "scored", heatZoneId: "HZ-01", coordinates, heatZoneScore: 80,
    rentArea: "", geocode: "", feasibility: "OK", listingSource: "", siteScore: "80 / GO",
    readiness: coordinates === null ? "blocked" : "ready" };
}
describe("map viewport follows a real geometry replacement", () => {
  beforeEach(() => {
    maps.instances = [];
    maps.layers = [];
    vi.stubEnv("NEXT_PUBLIC_PRODUCTION_MODE", "false");
    vi.stubEnv("NEXT_PUBLIC_ODP_PRODUCT_MODE", "poc");
    window.history.replaceState(null, "", "/operator?ws=network");
  });
  afterEach(() => { cleanup(); vi.unstubAllEnvs(); });
  it("fits replacement zones after the already-loaded map receives their GeoJSON", () => {
    const initial = [zone("earlier-zone", [0, 0])];
    const replacement = [zone("HZ-01", [121.5668, 25.033]), zone("HZ-02", [121.4575, 25.01])];
    const props = { listings: [], candidates: [], freshness, productionMode: false };
    const view = render(<HeatZoneMap {...props} zones={initial} selectedZoneId="earlier-zone" />);
    const map = maps.instances[0];
    act(() => map.emit("load"));
    map.fitBounds.mockClear();
    view.rerender(<HeatZoneMap {...props} zones={replacement} selectedZoneId="HZ-01" />);
    const actualData = map.getSource("odp-local-heatzones").setData.mock.lastCall[0];
    expect(actualData.features.map((feature: any) => feature.properties.id)).toEqual(["HZ-01", "HZ-02"]);
    expect(map.fitBounds).toHaveBeenCalledTimes(1);
    expect(map.fitBounds.mock.lastCall[0].points).toEqual(replacement.map((item) => item.centroid));
    expect(map.fitBounds.mock.lastCall[1]).toEqual({ padding: 80, maxZoom: 11, duration: 0 });
    map.fitBounds.mockClear();
    view.rerender(<HeatZoneMap {...props} zones={[...replacement]} selectedZoneId="HZ-02"
      lensScores={[{ id: "HZ-01", label: "new lens", points: 60 }]} />);
    expect(map.fitBounds).not.toHaveBeenCalled();
  });

  it.each(["styledata", "idle"])("applies the latest snapshot after a loading style becomes ready on %s", event => {
    const initial = [zone("earlier-zone", [0, 0])];
    const replacement = [zone("HZ-01", [121.5668, 25.033]), zone("HZ-02", [121.4575, 25.01])];
    const props = { listings: [], candidates: [], freshness, productionMode: false };
    const view = render(<HeatZoneMap {...props} zones={initial} selectedZoneId="earlier-zone" />);
    const map = maps.instances[0];act(() => map.emit("load"));
    const source = map.getSource("odp-local-heatzones");source.setData.mockClear();map.fitBounds.mockClear();
    map.loaded = false;
    view.rerender(<HeatZoneMap {...props} zones={replacement} selectedZoneId="HZ-01" />);
    // Another render while loading must replace the pending closure, including
    // its selected outline and lens; the preceding render must never apply.
    view.rerender(<HeatZoneMap {...props} zones={replacement} selectedZoneId="HZ-02"
      lensScores={[{ id: "HZ-02", label: "latest lens", points: 90 }]} />);
    expect(source.setData).not.toHaveBeenCalled();
    map.loaded = true;act(() => map.emit(event));
    expect(source.setData).toHaveBeenCalledTimes(1);
    expect(source.setData.mock.lastCall[0].features.map((feature: any) => feature.properties.id)).toEqual(["HZ-01", "HZ-02"]);
    expect(source.setData.mock.lastCall[0].features.find((feature: any) => feature.properties.id === "HZ-02").properties.lensTint).toBeTruthy();
    expect(map.setPaintProperty.mock.lastCall[2][1]).toEqual(["==", ["get", "id"], "HZ-02"]);
    expect(map.fitBounds).toHaveBeenCalledTimes(1);
    act(() => { map.emit("styledata"); map.emit("idle"); });
    expect(source.setData).toHaveBeenCalledTimes(1);
    view.unmount();act(() => map.emit(event));expect(source.setData).toHaveBeenCalledTimes(1);
  });

  it("uses the latest props when source creation follows several pre-load renders", () => {
    const props = { listings: [], candidates: [], freshness, productionMode: false };
    const view = render(<HeatZoneMap {...props} zones={[zone("provisional", [0, 0])]} selectedZoneId="provisional" />);
    const map = maps.instances[0];
    view.rerender(<HeatZoneMap {...props} zones={[zone("HZ-01", [121.5, 25])]} selectedZoneId="HZ-01" />);
    view.rerender(<HeatZoneMap {...props} zones={[zone("HZ-02", [121.6, 25])]} selectedZoneId="HZ-02" />);
    act(() => map.emit("load"));
    expect(map.getSource("odp-local-heatzones").data.features.map((feature: any) => feature.properties.id)).toEqual(["HZ-02"]);
    expect(map.getSource("odp-local-heatzones").setData.mock.lastCall[0].features.map((feature: any) => feature.properties.id)).toEqual(["HZ-02"]);
  });

  it("routes an actual canvas pick to the exact native candidate at its current geometry", () => {
    const persistedId = "8f0c2c1e-1b7a-4a59-9a37-2f3c8b0d1e55";
    const assign = vi.spyOn(window.location, "assign").mockImplementation(() => {});
    try {
      // Stale Intake locator, zone, review and candidate state from the prior view.
      window.history.replaceState(null, "", "/operator?ws=network&tab=areas&layers=h3%2Ccandidates%2Cconfidence"
        + "&selected=IN-stale&dialog=intake-detail&intakeKind=submission&section=evidence&zone=HZ-01"
        + "&review=RV-stale&candidate=CS-stale#intake/IN-stale");
      const props = { listings: [], freshness, productionMode: false, selectedZoneId: "far-zone",
        zones: [zone("far-zone", [121, 24])] };
      const initial = [candidate(persistedId, [121.56, 25.03]), candidate("CS-neighbor", [121.6, 25.03]),
        candidate("CS-unlocated", null)];
      const view = render(<HeatZoneMap {...props} candidates={initial} />);
      const map = maps.instances[0];
      map.project = vi.fn(([lng, lat]: [number, number]) => ({ x: (lng - 121.5) * 4000, y: (25.1 - lat) * 4000 }));
      act(() => map.emit("load"));
      const markerIds = () => maps.layers.find((layer) => layer.props.id === "odp-candidate-sites").props.data
        .map((item: CandidateSite) => item.id);
      expect(markerIds()).toEqual([persistedId, "CS-neighbor"]);
      const canvas = screen.getByTestId("heat-zone-map-canvas");

      fireEvent.click(canvas, { clientX: 250, clientY: 285 });
      expect(assign).toHaveBeenCalledTimes(1);
      const href = assign.mock.lastCall![0] as string;
      expect(href).toBe(`/operator?ws=network&tab=candidates&layers=h3%2Ccandidates%2Cconfidence&candidate=${persistedId}`);
      const url = new URL(href, "http://oday.local");
      expect(url.searchParams.getAll("candidate")).toEqual([persistedId]);
      for (const stale of ["selected", "drawer", "dialog", "intakeKind", "section", "zone", "review"]) {
        expect(url.searchParams.has(stale)).toBe(false);
      }
      expect(href).not.toContain("/w/");

      // A non-Intake hash and the existing view filters survive selection.
      window.history.replaceState(null, "", "/operator?ws=network&tab=areas#find-areas-tray");
      fireEvent.click(canvas, { clientX: 398, clientY: 282 });
      expect(assign.mock.lastCall![0]).toBe("/operator?ws=network&tab=candidates&candidate=CS-neighbor#find-areas-tray");

      // The refreshed recorded point replaces the old one; the old pixel and an
      // empty pixel select nothing rather than the nearest other row.
      view.rerender(<HeatZoneMap {...props} candidates={[candidate(persistedId, [121.53, 25.06]), initial[1], initial[2]]} />);
      assign.mockClear();
      fireEvent.click(canvas, { clientX: 250, clientY: 285 });
      fireEvent.click(canvas, { clientX: 900, clientY: 900 });
      expect(assign).not.toHaveBeenCalled();
      fireEvent.click(canvas, { clientX: 122, clientY: 158 });
      expect(assign).toHaveBeenCalledTimes(1);
      expect(new URL(assign.mock.lastCall![0] as string, "http://oday.local").searchParams.getAll("candidate")).toEqual([persistedId]);
    } finally {
      assign.mockRestore();
    }
  });

  it.each(["", "h3-synthetic-zone"])("keeps production zones with unavailable geometry off every polygon, label and pick target (%s)", (h3) => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "https://tiles.example.invalid/{z}/{x}/{y}.png");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "https://geocoder.example.invalid/search");
    const missing = { ...zone("actual-row-without-geometry", [121.5, 25]), h3 };
    render(<HeatZoneMap zones={[missing]} listings={[]} candidates={[]} selectedZoneId={missing.id}
      freshness={{ ...freshness, status: "MISSING", modelVersion: "", sourceSnapshotId: "" }}
      productionMode dataSource="api" />);
    const map = maps.instances[0];
    act(() => map.emit("load"));
    expect(map.getSource("odp-local-heatzones").data.features).toEqual([]);
    expect(maps.layers.find((layer) => layer.props.id === "odp-heatzone-labels").props.data).toEqual([]);
    expect(screen.getByTestId("map-geometry-unavailable")).toHaveTextContent("地圖 geometry 尚未可用；列表仍可用於審查。");
    // The mock deliberately has no project(): a missing zone must never be a
    // centroid-based canvas pick target merely because its row has a location.
    fireEvent.click(screen.getByTestId("heat-zone-map-canvas"));
  });

  it("preserves the actual valid H3 boundary beside a missing production geometry", () => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "https://tiles.example.invalid/{z}/{x}/{y}.png");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "https://geocoder.example.invalid/search");
    const valid = { ...zone("recorded-cell", [-122.4, 37.7]), h3: "8928308280fffff" };
    const missing = zone("missing-cell", [121.5, 25]);
    render(<HeatZoneMap zones={[valid, missing]} listings={[]} candidates={[]} selectedZoneId={valid.id}
      freshness={freshness} productionMode dataSource="api" />);
    act(() => maps.instances[0].emit("load"));
    const features = maps.instances[0].getSource("odp-local-heatzones").data.features;
    const ring = cellToBoundary(valid.h3, true);
    expect(features.map((feature: any) => feature.properties.id)).toEqual([valid.id]);
    expect(features[0].geometry.coordinates).toEqual([ring]);
    expect(ring[0]).toEqual(ring[ring.length - 1]);
    expect(maps.layers.find((layer) => layer.props.id === "odp-heatzone-labels").props.data).toEqual([valid]);
    expect(screen.getByTestId("map-geometry-unavailable")).toBeInTheDocument();
  });

  it("does not use fixture rectangles for an API source outside production either", () => {
    const missing = zone("api-row", [121.5, 25]);
    render(<HeatZoneMap zones={[missing]} listings={[]} candidates={[]} selectedZoneId={missing.id}
      freshness={freshness} productionMode={false} dataSource="api" />);
    act(() => maps.instances[0].emit("load"));
    expect(maps.instances[0].getSource("odp-local-heatzones").data.features).toEqual([]);
    expect(screen.getByTestId("map-geometry-unavailable")).toBeInTheDocument();
  });

  it("preserves a canonical explicit-null geometry even beside a real H3 reference", () => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "https://tiles.example.invalid/{z}/{x}/{y}.png");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "https://geocoder.example.invalid/search");
    const native = { ...zone("native-null", [-122.4, 37.7]), h3: "8928308280fffff", geometry: null };
    render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode dataSource="api" />);
    act(() => maps.instances[0].emit("load"));
    expect(maps.instances[0].getSource("odp-local-heatzones").data.features).toEqual([]);
    expect(screen.getByTestId("map-geometry-unavailable")).toBeInTheDocument();
  });

  it("uses an actual supplied polygon without replacing it with an H3-derived or centroid rectangle", () => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "https://tiles.example.invalid/{z}/{x}/{y}.png");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "https://geocoder.example.invalid/search");
    const geometry: GeoJSON.Polygon = { type: "Polygon", coordinates: [[[121.5, 25], [121.51, 25], [121.5, 25.01], [121.5, 25]]] };
    const native = { ...zone("native-polygon", [121.5, 25]), h3: "8928308280fffff", geometry };
    render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode dataSource="api" />);
    act(() => maps.instances[0].emit("load"));
    expect(maps.instances[0].getSource("odp-local-heatzones").data.features[0].geometry).toEqual(geometry);
    expect(screen.queryByTestId("map-geometry-unavailable")).toBeNull();
  });

  it("still explains native null geometry when the production provider is unavailable", () => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "");
    const native = { ...zone("native-null-provider-unavailable", [-122.4, 37.7]), h3: "8928308280fffff", geometry: null };
    render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode dataSource="api" />);
    expect(screen.getByTestId("heat-zone-map-unavailable")).toBeInTheDocument();
    expect(screen.getByTestId("map-geometry-unavailable")).toHaveTextContent("地圖 geometry 尚未可用；列表仍可用於審查。");
    expect(screen.queryByTestId("heat-zone-map-canvas")).toBeNull();
    expect(maps.instances).toHaveLength(0);
  });

  it("renders a visible terms link in live mode only for valid http(s) URLs", () => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "https://tiles.example.invalid/{z}/{x}/{y}.png");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "https://geocoder.example.invalid/search");
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_ATTRIBUTION", "Synthetic Map Attribution");
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TERMS_URL", "https://tiles.example.invalid/terms");
    const geometry: GeoJSON.Polygon = { type: "Polygon", coordinates: [[[121.5, 25], [121.51, 25], [121.5, 25.01], [121.5, 25]]] };
    const native = { ...zone("native-terms", [121.5, 25]), h3: "8928308280fffff", geometry };
    const { unmount } = render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode dataSource="api" caption="HeatZone Lens：需求熱度" />);
    const link = screen.getByTestId("heat-zone-map-terms-link");
    expect(link).toBeVisible();
    expect(link).toHaveAttribute("href", "https://tiles.example.invalid/terms");
    unmount();

    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TERMS_URL", "javascript:alert(1)");
    const bad = render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode dataSource="api" caption="HeatZone Lens：需求熱度" />);
    expect(screen.queryByTestId("heat-zone-map-terms-link")).toBeNull();
    bad.unmount();

    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "");
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TERMS_URL", "https://tiles.example.invalid/terms");
    render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode={false} dataSource="fixture" caption="HeatZone Lens：需求熱度" />);
    expect(screen.queryByTestId("heat-zone-map-terms-link")).toBeNull();
  });

  it("does not navigate away when clicking the terms link near a zone or candidate, while preserving canvas picks", () => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "https://tiles.example.invalid/{z}/{x}/{y}.png");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "https://geocoder.example.invalid/search");
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_ATTRIBUTION", "© MapTiler © OpenStreetMap contributors");
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TERMS_URL", "https://tiles.example.invalid/terms");
    const geometry: GeoJSON.Polygon = { type: "Polygon", coordinates: [[[121.5, 25], [121.51, 25], [121.5, 25.01], [121.5, 25]]] };
    const native = { ...zone("native-terms", [121.5, 25]), h3: "8928308280fffff", geometry };
    const assign = vi.spyOn(window.location, "assign").mockImplementation(() => {});
    try {
      const zoneView = render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
        freshness={freshness} productionMode dataSource="api" caption="HeatZone Lens：需求熱度" />);
      const zoneMap = maps.instances[0];
      zoneMap.project = vi.fn(() => ({ x: 350, y: 80 }));
      act(() => zoneMap.emit("load"));
      const canvas = screen.getByTestId("heat-zone-map-canvas");
      vi.spyOn(canvas, "getBoundingClientRect").mockReturnValue({
        left: 0, top: 0, right: 600, bottom: 400, width: 600, height: 400, x: 0, y: 0, toJSON: () => ({}),
      });
      expect(screen.getByTestId("heat-zone-map-attribution")).toHaveTextContent("© MapTiler © OpenStreetMap contributors");

      const zoneTermsLink = screen.getByTestId("heat-zone-map-terms-link");
      zoneTermsLink.addEventListener("click", (event) => event.preventDefault());
      fireEvent.click(zoneTermsLink, { clientX: 350, clientY: 18 });
      expect(assign).not.toHaveBeenCalled();

      fireEvent.click(canvas, { clientX: 350, clientY: 80 });
      expect(assign).toHaveBeenCalledTimes(1);
      expect(assign).toHaveBeenCalledWith("/w/expansion/heatzone?selected=native-terms&drawer=zone");
      zoneView.unmount();

      assign.mockClear();
      maps.instances = [];
      const nearCandidate = candidate("cand-near", [121.5, 25]);
      const candidateView = render(<HeatZoneMap zones={[native]} listings={[]} candidates={[nearCandidate]} selectedZoneId={native.id}
        freshness={freshness} productionMode dataSource="api" caption="HeatZone Lens：需求熱度" />);
      const candMap = maps.instances[0];
      candMap.project = vi.fn(() => ({ x: 350, y: 80 }));
      act(() => candMap.emit("load"));
      const candCanvas = screen.getByTestId("heat-zone-map-canvas");
      vi.spyOn(candCanvas, "getBoundingClientRect").mockReturnValue({
        left: 0, top: 0, right: 600, bottom: 400, width: 600, height: 400, x: 0, y: 0, toJSON: () => ({}),
      });

      const candTermsLink = screen.getByTestId("heat-zone-map-terms-link");
      candTermsLink.addEventListener("click", (event) => event.preventDefault());
      fireEvent.click(candTermsLink, { clientX: 350, clientY: 18 });
      expect(assign).not.toHaveBeenCalled();

      fireEvent.click(candCanvas, { clientX: 350, clientY: 80 });
      expect(assign).toHaveBeenCalledTimes(1);
      expect(assign).toHaveBeenCalledWith("/operator?ws=network&candidate=cand-near&tab=candidates");
      candidateView.unmount();
    } finally {
      assign.mockRestore();
    }
  });

  it("preserves local fixture attribution for empty env in non-production while keeping production empty", () => {
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "");
    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_ATTRIBUTION", "");
    const geometry: GeoJSON.Polygon = { type: "Polygon", coordinates: [[[121.5, 25], [121.51, 25], [121.5, 25.01], [121.5, 25]]] };
    const native = { ...zone("attr-zone", [121.5, 25]), h3: "8928308280fffff", geometry };
    const fixtureView = render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode={false} dataSource="fixture" caption="HeatZone Lens：需求熱度" />);
    expect(screen.getByTestId("map-boundary-config")).toHaveTextContent("Attribution: ODay Plus local fixture");
    expect(screen.queryByTestId("heat-zone-map-attribution")).toBeNull();
    fixtureView.unmount();

    vi.stubEnv("NEXT_PUBLIC_ODP_MAP_TILE_URL", "https://tiles.example.invalid/{z}/{x}/{y}.png");
    vi.stubEnv("NEXT_PUBLIC_ODP_GEOCODER_URL", "https://geocoder.example.invalid/search");
    render(<HeatZoneMap zones={[native]} listings={[]} candidates={[]} selectedZoneId={native.id}
      freshness={freshness} productionMode dataSource="api" caption="HeatZone Lens：需求熱度" />);
    expect(screen.getByTestId("map-boundary-config")).not.toHaveTextContent("ODay Plus local fixture");
    expect(screen.getByTestId("heat-zone-map-attribution")).toHaveTextContent("底圖 已設定圖磚");
    expect(screen.getByTestId("heat-zone-map-attribution")).not.toHaveTextContent("ODay Plus local fixture");
  });

});
