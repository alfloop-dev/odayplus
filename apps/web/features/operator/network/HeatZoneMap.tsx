"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { MouseEvent } from "react";
import { GeoJsonLayer, ScatterplotLayer, TextLayer } from "@deck.gl/layers";
import DeckGL from "@deck.gl/react";
import { zoneToFeature } from "./heatZoneRecordedEvidence.ts";
import * as maplibregl from "maplibre-gl";
import type { CandidateSite, HeatZone, Listing } from "./mapTypes.ts";
import { isOperatorProductionMode } from "../operatorDataMode.ts";
import { SCHEMATIC_BASEMAP } from "./schematicBasemap.ts";
import { intakeNavigationHash } from "./intake/intakeNavigation.ts";
import {
  CANDIDATE_SELECTION_PARAM,
  NETWORK_TAB_IDS,
  buildNetworkTabHref,
  candidateWorkflowNavigationParams,
} from "./networkUrlState.ts";
import styles from "./heatZoneMap.module.css";

const MAPLIBRE_WORKER_URL =
  process.env.NEXT_PUBLIC_MAPLIBRE_WORKER_URL || "/maplibre-gl-worker.mjs";

if (typeof window !== "undefined") {
  maplibregl.setWorkerUrl(MAPLIBRE_WORKER_URL);
}

type Freshness = {
  status: string;
  updatedAt: string;
  modelVersion: string;
  featureSnapshotTime: string;
  sourceSnapshotId: string;
};

type MapBoundaryConfig = {
  tileUrl: string;
  geocoderUrl: string;
  attribution: string;
  termsUrl: string;
  tileFault: boolean;
  geocoderFault: boolean;
  correlationId: string;
  stateFixture: MapStateFixture;
};

type MapStateFixture = "normal" | "loading" | "empty" | "error" | "partial" | "no-geometry";

/** A zone's score under the lens the operator picked (Package 10 Find Areas). */
export type HeatZoneLensScore = {
  id: string;
  label: string;
  points: number | null;
};

export type HeatZoneMapProps = {
  zones: HeatZone[];
  listings: Listing[];
  candidates: CandidateSite[];
  selectedZoneId: string;
  selectedCandidateId?: string | null;
  freshness: Freshness;
  layerQuery?: string;
  productionMode?: boolean;
  dataSource?: "api" | "fixture";
  /**
   * When set, zones are tinted by the Package 10 lens bands and labelled with
   * their name and lens score instead of the absorption state.
   */
  lensScores?: readonly HeatZoneLensScore[];
  /** One-line caption shown on the map in place of the data-status line. */
  caption?: string;
};

type ZoneFeature = GeoJSON.Feature<GeoJSON.Polygon, HeatZone>;
type LayerKey = "h3" | "listings" | "candidates" | "confidence" | "freshness" | "risk";
type LayerState = Record<LayerKey, boolean>;

const layerKeys: LayerKey[] = ["h3", "listings", "candidates", "confidence", "freshness", "risk"];
const directPickRadius = {
  candidate: 80,
  listing: 56,
  zone: 90,
};
const defaultLayers: LayerState = {
  h3: true,
  listings: true,
  candidates: true,
  confidence: true,
  freshness: true,
  risk: true,
};

const stateFill: Record<HeatZone["state"], [number, number, number, number]> = {
  UNKNOWN: [113, 128, 150, 72],
  ABSTAINED: [113, 128, 150, 72],
  UNTOUCHED: [49, 130, 206, 72],
  PARTIALLY_ABSORBED: [49, 130, 206, 92],
  SATURATED: [113, 128, 150, 72],
  UNDER_REALIZED: [183, 121, 31, 118],
  STILL_EXPANDABLE: [47, 133, 90, 128],
  SUPPRESSED_LOW_CONFIDENCE: [192, 86, 33, 128],
};

const confidenceFill: Record<"high" | "medium" | "low", [number, number, number, number]> = {
  high: [47, 133, 90, 90],
  medium: [183, 121, 31, 90],
  low: [192, 86, 33, 90],
};

export function HeatZoneMap({
  zones,
  listings,
  candidates,
  selectedZoneId,
  selectedCandidateId = null,
  freshness,
  layerQuery,
  productionMode: productionModeProp,
  dataSource = "fixture",
  lensScores,
  caption,
}: HeatZoneMapProps) {
  const productionMode =
    productionModeProp === true || isOperatorProductionMode();
  const mapContainerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const fittedGeometry = useRef("");
  const deckRenderVersionRef = useRef(0);
  const [viewState, setViewState] = useState({
    longitude: 121.48,
    latitude: 25.0,
    zoom: 9.1,
    pitch: 0,
    bearing: 0,
  });
  const [layers, setLayers] = useState<LayerState>(() => layerQuery ? parseLayerState(layerQuery) : readLayerStateFromUrl());
  const [runtimeError, setRuntimeError] = useState("");
  const [mapReady, setMapReady] = useState(false);
  const [evidenceZoneId, setEvidenceZoneId] = useState(selectedZoneId);
  const previousSelectedZoneId = useRef(selectedZoneId);
  const boundaryConfig = useMemo(() => readMapBoundaryConfig(productionMode), [productionMode]);
  const geocoderUrlBlocked =
    !boundaryConfig.geocoderUrl
    || boundaryConfig.geocoderUrl.startsWith("mock://")
    || boundaryConfig.geocoderUrl.toLowerCase().includes("provider-gateway");
  const liveProviderConfigured =
    Boolean(boundaryConfig.tileUrl) &&
    !geocoderUrlBlocked &&
    !boundaryConfig.tileUrl.startsWith("mock://") &&
    !boundaryConfig.tileFault &&
    !boundaryConfig.geocoderFault;
  const productionMapReady = liveProviderConfigured && dataSource === "api" && !runtimeError;
  const liveTiles = Boolean(boundaryConfig.tileUrl) && !boundaryConfig.tileUrl.startsWith("mock://") && !boundaryConfig.tileFault;
  const safeTermsUrl = safeExternalHttpUrl(boundaryConfig.termsUrl);

  const lensScoreById = useMemo(
    () => (lensScores ? new Map(lensScores.map((entry) => [entry.id, entry] as const)) : null),
    [lensScores],
  );
  const zoneFeatures = useMemo(
    () =>
      zones.flatMap((zone) => {
        const feature = zoneToFeature(zone, !productionMode && dataSource === "fixture");
        if (feature === null) return [];
        const lens = lensScoreById?.get(zone.id);
        return [lens ? { ...feature, properties: { ...feature.properties, lensTint: lensTierHex(lens.points) } } : feature];
      }),
    [dataSource, lensScoreById, productionMode, zones],
  );
  const geometryZones = useMemo(() => {
    const ids = new Set(zoneFeatures.map((feature) => feature.properties.id));
    return zones.filter((zone) => ids.has(zone.id) && zone.centroid !== null);
  }, [zoneFeatures, zones]);
  const missingGeometryCount = zones.length - geometryZones.length;
  const geometryHidden = boundaryConfig.stateFixture === "empty" || boundaryConfig.stateFixture === "no-geometry";
  const visibleZones = useMemo(() => geometryHidden ? [] : geometryZones, [geometryHidden, geometryZones]);
  const visibleZoneFeatures = useMemo(() => geometryHidden ? [] : zoneFeatures, [geometryHidden, zoneFeatures]);
  // A source refresh can replace a distant provisional zone set after the
  // map has loaded. Only a geometry change should move the viewport; lens
  // changes and selecting a different zone keep the operator's current view.
  const geometryKey = useMemo(() => JSON.stringify(visibleZones
    .map((zone) => [zone.id, zone.h3, zone.centroid] as const)
    .sort((a, b) => a[0].localeCompare(b[0]))), [visibleZones]);
  const visibleListings = useMemo(
    () => boundaryConfig.stateFixture === "partial" ? [] : listings,
    [boundaryConfig.stateFixture, listings],
  );
  const mapDataRef = useRef({
    selectedZoneId,
    visibleZoneFeatures,
    visibleZones,
    zones,
    geometryKey,
  });
  const evidenceZone = useMemo(
    () => zones.find((zone) => zone.id === evidenceZoneId) ?? zones.find((zone) => zone.id === selectedZoneId) ?? zones[0],
    [evidenceZoneId, selectedZoneId, zones],
  );
  const deckLayers = useMemo(
    () => buildDeckLayers({
      zones: visibleZones,
      zoneFeatures: visibleZoneFeatures,
      listings: visibleListings,
      candidates,
      selectedZoneId,
      selectedCandidateId,
      visible: layers,
      lensScoreById,
    }),
    [candidates, layers, lensScoreById, selectedCandidateId, selectedZoneId, visibleListings, visibleZoneFeatures, visibleZones],
  );
  mapDataRef.current = {
    selectedZoneId,
    visibleZoneFeatures,
    visibleZones,
    zones,
    geometryKey,
  };

  useEffect(() => {
    if (productionMode && !productionMapReady) return;
    if (!mapContainerRef.current || mapRef.current) return;

    maplibregl.setWorkerUrl(MAPLIBRE_WORKER_URL);
    const map = new maplibregl.Map({
      container: mapContainerRef.current,
      style: mapStyleForBoundary(boundaryConfig),
      center: [121.48, 25.0],
      zoom: 9.1,
      attributionControl: false,
      interactive: true,
      canvasContextAttributes: {
        preserveDrawingBuffer: true,
      },
      renderWorldCopies: false,
    });

    mapRef.current = map;
    const initialMapData = mapDataRef.current;
    map.on("error", (event: { error?: { message?: string } }) => {
      setRuntimeError(
        `Map tile boundary error · correlation_id ${boundaryConfig.correlationId} · ${
          event.error?.message ?? "unknown tile error"
        }`,
      );
    });
    const projectMapCoordinate = (coordinates: [number, number]) => {
      const projected = map.project(coordinates);
      return { x: projected.x, y: projected.y };
    };
    const markMapReady = () => {
      if (mapRef.current !== map) return;
      window.__odpHeatZoneMapProject = projectMapCoordinate;
      window.__odpMaplibreMap = map;
      setMapReady(true);
    };
    map.once("idle", markMapReady);
    map.resize();
    fitToZones(map, initialMapData.visibleZones.length ? initialMapData.visibleZones : initialMapData.zones);
    map.triggerRepaint();

    map.on("load", () => {
      const mapData = mapDataRef.current;
      map.addSource("odp-local-heatzones", {
        type: "geojson",
        data: {
          type: "FeatureCollection",
          features: mapData.visibleZoneFeatures,
        },
      });
      map.addLayer({
        id: "odp-local-heatzone-fill",
        type: "fill",
        source: "odp-local-heatzones",
        paint: {
          "fill-color": [
            "coalesce",
            ["get", "lensTint"],
            [
              "match",
              ["get", "state"],
              "UNDER_REALIZED",
              "#b7791f",
              "STILL_EXPANDABLE",
              "#2f855a",
              "SUPPRESSED_LOW_CONFIDENCE",
              "#c05621",
              "#3182ce",
            ],
          ],
          "fill-opacity": 0.34,
        },
      });
      map.addLayer({
        id: "odp-local-heatzone-line",
        type: "line",
        source: "odp-local-heatzones",
        paint: {
          "line-color": [
            "case",
            ["==", ["get", "id"], mapData.selectedZoneId],
            "#172554",
            "#ffffff",
          ],
          "line-width": [
            "case",
            ["==", ["get", "id"], mapData.selectedZoneId],
            4,
            1.5,
          ],
        },
      });
      fitToZones(map, mapData.visibleZones.length ? mapData.visibleZones : mapData.zones);
      fittedGeometry.current = mapData.geometryKey;
      map.resize();
    });

    const syncDeckView = () => {
      const center = map.getCenter();
      setViewState({
        longitude: center.lng,
        latitude: center.lat,
        zoom: map.getZoom(),
        pitch: map.getPitch(),
        bearing: map.getBearing(),
      });
    };
    map.on("move", syncDeckView);
    syncDeckView();

    return () => {
      map.off("move", syncDeckView);
      map.off("idle", markMapReady);
      setMapReady(false);
      if (window.__odpHeatZoneMapProject === projectMapCoordinate) {
        delete window.__odpHeatZoneMapProject;
      }
      if (window.__odpMaplibreMap === map) {
        delete window.__odpMaplibreMap;
      }
      map.remove();
      mapRef.current = null;
      fittedGeometry.current = "";
    };
  }, [
    boundaryConfig,
    productionMapReady,
    productionMode,
  ]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    let applied = false;
    const synchronize = () => {
      // Source/style loading may overlap an API snapshot or lens change. Keep
      // this render pending until the actual map can consume it; every newer
      // render removes these listeners before installing its own current data.
      if (applied || mapRef.current !== map || !map.isStyleLoaded()) return;

      const source = map.getSource("odp-local-heatzones") as maplibregl.GeoJSONSource | undefined;
      if (!source) return;
      // setData/paint can synchronously emit style events. Apply this render
      // once so a later idle does not start another data-loading cycle.
      applied = true;
      source.setData({
        type: "FeatureCollection",
        features: visibleZoneFeatures,
      });
      if (source && fittedGeometry.current !== geometryKey) {
        fitToZones(map, visibleZones);
        fittedGeometry.current = geometryKey;
      }
      if (map.getLayer("odp-local-heatzone-line")) {
        map.setPaintProperty("odp-local-heatzone-line", "line-color", [
          "case",
          ["==", ["get", "id"], selectedZoneId],
          "#172554",
          "#ffffff",
        ]);
        map.setPaintProperty("odp-local-heatzone-line", "line-width", [
          "case",
          ["==", ["get", "id"], selectedZoneId],
          4,
          1.5,
        ]);
      }
    };
    map.on("load", synchronize);
    map.on("styledata", synchronize);
    map.on("idle", synchronize);
    synchronize();
    return () => {
      map.off("load", synchronize);
      map.off("styledata", synchronize);
      map.off("idle", synchronize);
    };
  }, [boundaryConfig, productionMapReady, productionMode, geometryKey, selectedZoneId, visibleZoneFeatures, visibleZones]);

  useEffect(() => {
    setLayers(layerQuery ? parseLayerState(layerQuery) : readLayerStateFromUrl());
  }, [layerQuery]);

  useEffect(() => {
    if (previousSelectedZoneId.current === selectedZoneId) return;
    previousSelectedZoneId.current = selectedZoneId;
    setEvidenceZoneId(selectedZoneId);
  }, [selectedZoneId]);

  const updateLayer = (layer: LayerKey, checked: boolean) => {
    setLayers((current) => {
      const next = { ...current, [layer]: checked };
      writeLayerStateToUrl(next);
      return next;
    });
  };

  const handleCanvasClick = (event: MouseEvent<HTMLDivElement>) => {
    const targetElement =
      event.target instanceof Element
        ? event.target
        : event.target instanceof Node
          ? event.target.parentElement
          : null;
    if (targetElement?.closest('a, button, [data-testid="heat-zone-map-status"]')) {
      return;
    }
    const map = mapRef.current;
    if (!map) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const point = { x: event.clientX - rect.left, y: event.clientY - rect.top };
    const href = nearestPickHref(point, { zones: visibleZones, listings, candidates, layers, map });
    if (href) {
      event.stopPropagation();
      window.location.assign(href);
    }
  };
  const handleDeckAfterRender = () => {
    deckRenderVersionRef.current += 1;
    if (mapContainerRef.current) {
      mapContainerRef.current.dataset.deckLayers = encodeLayerState(layers);
      mapContainerRef.current.dataset.deckRenderVersion = String(deckRenderVersionRef.current);
    }
  };

  if (productionMode && !productionMapReady) {
    return (
      <section
        aria-live="polite"
        className={styles.statePanel}
        data-source={dataSource}
        data-testid="heat-zone-map-unavailable"
        role={runtimeError ? "alert" : "status"}
      >
        <strong>地圖暫不可用</strong>
        <span>
          {!boundaryConfig.tileUrl || boundaryConfig.tileUrl.startsWith("mock://")
            ? "Live tile provider 未設定。 "
            : ""}
          {geocoderUrlBlocked
            ? "Live geocoder 未設定。 "
            : ""}
          {dataSource !== "api" ? "HeatZone 圖層不是 API 資料。 " : ""}
          {runtimeError || ""}
        </span>
        <span>Production 不會渲染 local map、mock layer 或 fixture 點位。</span>
        {missingGeometryCount > 0 ? (
          <span data-testid="map-geometry-unavailable">
            地圖 geometry 尚未可用；列表仍可用於審查。
          </span>
        ) : null}
      </section>
    );
  }

  return (
    <section
      aria-label="Interactive HeatZone map"
      className={styles.mapShell}
      data-map-ready={mapReady ? "true" : "false"}
      data-selected-candidate={selectedCandidateId ?? ""}
      data-selected-zone={selectedZoneId}
      data-testid="heat-zone-map"
    >
      <div className={styles.mapToolbar} aria-label="Map layer controls">
        <LayerToggle checked={layers.h3} href={layerToggleHref("h3", layers, selectedZoneId)} label="H3 HeatZones" onChange={(checked) => updateLayer("h3", checked)} />
        <LayerToggle checked={layers.listings} href={layerToggleHref("listings", layers, selectedZoneId)} label="Listings" onChange={(checked) => updateLayer("listings", checked)} />
        <LayerToggle checked={layers.candidates} href={layerToggleHref("candidates", layers, selectedZoneId)} label="Candidate sites" onChange={(checked) => updateLayer("candidates", checked)} />
        <LayerToggle checked={layers.confidence} href={layerToggleHref("confidence", layers, selectedZoneId)} label="Confidence" onChange={(checked) => updateLayer("confidence", checked)} />
        <LayerToggle checked={layers.freshness} href={layerToggleHref("freshness", layers, selectedZoneId)} label="Freshness" onChange={(checked) => updateLayer("freshness", checked)} />
        <LayerToggle checked={layers.risk} href={layerToggleHref("risk", layers, selectedZoneId)} label="Risk" onChange={(checked) => updateLayer("risk", checked)} />
      </div>
      <div className={styles.boundaryBar} data-testid="map-boundary-config">
        <span>Tiles: {boundaryConfig.tileUrl ? "configured" : "local fallback"}</span>
        <span>Geocoder: {boundaryConfig.geocoderUrl ? "configured" : "local fallback"}</span>
        <span>Attribution: {boundaryConfig.attribution}</span>
        {safeTermsUrl ? <a href={safeTermsUrl}>Terms</a> : <span>Terms: local fixture</span>}
      </div>
      {missingGeometryCount > 0 ? (
        <div className={styles.boundaryAlert} data-testid="map-geometry-unavailable" role="status">
          地圖 geometry 尚未可用；列表仍可用於審查。
        </div>
      ) : null}
      {boundaryConfig.tileFault || boundaryConfig.geocoderFault || runtimeError ? (
        <div className={styles.boundaryAlert} data-testid="map-boundary-alert" role="status">
          {boundaryConfig.tileFault ? <span>Tile outage · correlation_id {boundaryConfig.correlationId}</span> : null}
          {boundaryConfig.geocoderFault ? <span>Geocoder outage · correlation_id {boundaryConfig.correlationId}</span> : null}
          {runtimeError ? <span>{runtimeError}</span> : null}
          <span>List and ranking fallback remain available.</span>
        </div>
      ) : null}
      {boundaryConfig.stateFixture !== "normal" ? (
        <div className={styles.statePanel} data-testid="map-state-panel" role="status">
          <strong>{mapStateTitle(boundaryConfig.stateFixture)}</strong>
          <span>{mapStateBody(boundaryConfig.stateFixture, boundaryConfig.correlationId)}</span>
          <span>Ranking, list fallback, and detail drawers remain authoritative.</span>
        </div>
      ) : null}
      {evidenceZone ? (
        <div className={styles.evidencePanel} data-testid="map-evidence-fallback">
          <div className={styles.evidenceTriggers} aria-label="HeatZone evidence targets">
            {zones.map((zone) => (
              <button
                aria-describedby="map-evidence-tooltip"
                aria-pressed={zone.id === evidenceZone.id}
                className={styles.evidenceTrigger}
                data-testid={`map-evidence-trigger-${zone.id}`}
                key={zone.id}
                onClick={() => setEvidenceZoneId(zone.id)}
                onFocus={() => setEvidenceZoneId(zone.id)}
                onMouseEnter={() => setEvidenceZoneId(zone.id)}
                type="button"
              >
                {zone.id}
              </button>
            ))}
          </div>
          <div
            className={styles.evidenceTooltip}
            data-testid="map-evidence-tooltip"
            id="map-evidence-tooltip"
            role="tooltip"
          >
            <strong>{evidenceZone.id} evidence</strong>
            <EvidenceDefinitionList freshness={freshness} zone={evidenceZone} />
          </div>
        </div>
      ) : null}
      <div className={styles.mapCanvas} onClickCapture={handleCanvasClick} ref={mapContainerRef} data-testid="heat-zone-map-canvas">
        <DeckGL
          controller={false}
          layers={deckLayers}
          onAfterRender={handleDeckAfterRender}
          pickingRadius={8}
          style={{ cursor: "crosshair", inset: "0", pointerEvents: "auto", position: "absolute", zIndex: "1" }}
          viewState={viewState}
        >
          <div
            aria-hidden="true"
            className={styles.deckOverlay}
            data-testid="heat-zone-deck-overlay"
          />
        </DeckGL>
        <p
          className={caption ? styles.mapCaption : styles.mapStatus}
          data-freshness={freshness.status}
          data-layers={encodeLayerState(layers)}
          data-model-version={freshness.modelVersion}
          data-snapshot-id={freshness.sourceSnapshotId}
          data-testid="heat-zone-map-status"
          data-tile-source={liveTiles ? "live" : "local-style"}
        >
          {caption ? (
            liveTiles ? (
              <>
                {`${caption} · `}
                <span data-testid="heat-zone-map-attribution">
                  {`底圖 ${boundaryConfig.attribution || "已設定圖磚"}`}
                </span>
              </>
            ) : (
              `${caption} · 示意底圖（離線）· 座標為 POC 示意`
            )
          ) : (
            `資料 ${freshness.status} · 快照 ${freshness.sourceSnapshotId || "未知"} · 模型 ${freshness.modelVersion || "未知"}`
          )}
          {liveTiles && safeTermsUrl ? (
            <>
              {" · "}
              <a
                data-testid="heat-zone-map-terms-link"
                href={safeTermsUrl}
                rel="noopener noreferrer"
                target="_blank"
              >
                圖磚條款
              </a>
            </>
          ) : null}
          {candidates.some((candidate) => candidate.coordinates === null) ? (
            <span data-testid="map-unlocated-candidates" role="status">
              <br />{candidates.filter((candidate) => candidate.coordinates === null).length} 個候選點尚無已驗證座標，未顯示地圖標記；可在候選點清單查看。
            </span>
          ) : null}
        </p>
      </div>
      <div className={styles.legend} aria-label="Map legend">
        <LegendItem swatch={styles.swatchGreen} label="expandable H3" />
        <LegendItem swatch={styles.swatchYellow} label="under-realized" />
        <LegendItem swatch={styles.swatchOrange} label="low confidence" />
        <LegendItem swatch={styles.swatchOrange} label="risk boundary" />
        <LegendItem swatch={styles.swatchBlue} label="listing point" />
        <LegendItem swatch={styles.swatchPurple} label="candidate site" />
      </div>
    </section>
  );
}

function safeExternalHttpUrl(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? trimmed : "";
  } catch {
    return "";
  }
}

function readMapBoundaryConfig(productionMode: boolean): MapBoundaryConfig {
  if (typeof window === "undefined") {
    return {
      tileUrl: process.env.NEXT_PUBLIC_ODP_MAP_TILE_URL ?? "",
      geocoderUrl: process.env.NEXT_PUBLIC_ODP_GEOCODER_URL ?? "",
      attribution: process.env.NEXT_PUBLIC_ODP_MAP_ATTRIBUTION || (productionMode ? "" : "ODay Plus local fixture"),
      termsUrl: process.env.NEXT_PUBLIC_ODP_MAP_TERMS_URL ?? "",
      tileFault: false,
      geocoderFault: false,
      correlationId: "corr-map-boundary-server",
      stateFixture: "normal",
    };
  }
  if (productionMode) {
    return {
      tileUrl: process.env.NEXT_PUBLIC_ODP_MAP_TILE_URL ?? "",
      geocoderUrl: process.env.NEXT_PUBLIC_ODP_GEOCODER_URL ?? "",
      attribution: process.env.NEXT_PUBLIC_ODP_MAP_ATTRIBUTION ?? "",
      termsUrl: process.env.NEXT_PUBLIC_ODP_MAP_TERMS_URL ?? "",
      tileFault: false,
      geocoderFault: false,
      correlationId: "corr-map-boundary-production",
      stateFixture: "normal",
    };
  }
  const query = new URLSearchParams(window.location.search);
  const rawState = query.get("mapState") ?? "normal";
  return {
    tileUrl: query.get("mapTileUrl") ?? process.env.NEXT_PUBLIC_ODP_MAP_TILE_URL ?? "",
    geocoderUrl: query.get("geocoderUrl") ?? process.env.NEXT_PUBLIC_ODP_GEOCODER_URL ?? "",
    attribution: query.get("mapAttribution") ?? (process.env.NEXT_PUBLIC_ODP_MAP_ATTRIBUTION || "ODay Plus local fixture"),
    termsUrl: query.get("mapTermsUrl") ?? process.env.NEXT_PUBLIC_ODP_MAP_TERMS_URL ?? "",
    tileFault: query.get("mapFault") === "tile",
    geocoderFault: query.get("geocoderFault") === "1",
    correlationId: query.get("mapCorrelationId") ?? "corr-map-boundary-local",
    stateFixture: isMapStateFixture(rawState) ? rawState : "normal",
  };
}

function isMapStateFixture(value: string): value is MapStateFixture {
  return ["normal", "loading", "empty", "error", "partial", "no-geometry"].includes(value);
}

function mapStateTitle(state: MapStateFixture): string {
  const titles: Record<MapStateFixture, string> = {
    normal: "Map ready",
    loading: "Map loading",
    empty: "No map data",
    error: "Map error",
    partial: "Partial map layer failure",
    "no-geometry": "No geometry fallback",
  };
  return titles[state];
}

function mapStateBody(state: MapStateFixture, correlationId: string): string {
  const bodies: Record<MapStateFixture, string> = {
    normal: "Map layers are available.",
    loading: "Map layers are loading; list fallback is already usable.",
    empty: "No map layer records matched this state fixture.",
    error: `Map rendering failed; correlation_id ${correlationId}.`,
    partial: `Listings layer failed; correlation_id ${correlationId}.`,
    "no-geometry": `No geometry available for selected records; correlation_id ${correlationId}.`,
  };
  return bodies[state];
}

function LayerToggle({
  checked,
  href,
  label,
  onChange,
}: {
  checked: boolean;
  href: string;
  label: string;
  onChange: (checked: boolean) => void;
}) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const testId = `map-layer-keyboard-${label.toLowerCase().replaceAll(" ", "-")}`;

  useEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    const syncChecked = () => onChange(input.checked);
    const syncSpace = (event: KeyboardEvent) => {
      if (event.key === " " || event.key === "Spacebar") syncChecked();
    };
    input.addEventListener("change", syncChecked);
    input.addEventListener("click", syncChecked);
    input.addEventListener("keyup", syncSpace);
    return () => {
      input.removeEventListener("change", syncChecked);
      input.removeEventListener("click", syncChecked);
      input.removeEventListener("keyup", syncSpace);
    };
  }, [onChange]);

  return (
    <>
      <label>
      <input
        ref={inputRef}
        checked={checked}
        onClick={(event) => onChange(event.currentTarget.checked)}
        onChange={(event) => onChange(event.currentTarget.checked)}
        onKeyDown={(event) => {
          if (event.key !== "Enter") return;
          event.preventDefault();
          onChange(!checked);
        }}
        onKeyUp={(event) => {
          if (event.key !== " " && event.key !== "Spacebar") return;
          onChange(event.currentTarget.checked);
        }}
        type="checkbox"
      />
      {label}
      </label>
      <a
        aria-label={`Toggle ${label} layer`}
        aria-pressed={checked}
        className={styles.layerKeyboardButton}
        data-testid={testId}
        href={href}
        onClick={(event) => {
          event.preventDefault();
          onChange(!checked);
        }}
        role="button"
      >
        Enter
      </a>
    </>
  );
}

function LegendItem({ swatch, label }: { swatch: string; label: string }) {
  return (
    <span className={styles.legendItem}>
      <span className={`${styles.swatch} ${swatch}`} aria-hidden="true" />
      {label}
    </span>
  );
}

function EvidenceDefinitionList({ freshness, zone }: { freshness: Freshness; zone: HeatZone }) {
  return (
    <dl className={styles.evidenceGrid}>
      <div>
        <dt>Score</dt>
        <dd>{zone.score ?? "未評估"}</dd>
      </div>
      <div>
        <dt>State</dt>
        <dd>{zone.state}</dd>
      </div>
      <div>
        <dt>Confidence</dt>
        <dd>{zone.confidence != null ? zone.confidence.toFixed(2) : "未評估"}</dd>
      </div>
      <div>
        <dt>Warnings</dt>
        <dd>{zone.warnings.join(" / ") || "none"}</dd>
      </div>
      <div>
        <dt>Freshness</dt>
        <dd>
          {freshness.status} · {freshness.sourceSnapshotId || "未知"}
        </dd>
      </div>
      <div>
        <dt>Model version</dt>
        <dd>{zone.modelVersion || "未知"}</dd>
      </div>
      <div>
        <dt>評估模式</dt>
        <dd>{zone.executionMode || "未知"}</dd>
      </div>
      <div>
        <dt>Feature snapshot</dt>
        <dd>{zone.featureSnapshotTime || "未知"}</dd>
      </div>
    </dl>
  );
}

function buildDeckLayers({
  zones,
  zoneFeatures,
  listings,
  candidates,
  selectedZoneId,
  selectedCandidateId = null,
  visible,
  lensScoreById,
}: {
  zones: HeatZone[];
  zoneFeatures: ZoneFeature[];
  listings: Listing[];
  candidates: CandidateSite[];
  selectedZoneId: string;
  selectedCandidateId?: string | null;
  visible: LayerState;
  lensScoreById: Map<string, HeatZoneLensScore> | null;
}) {
  return [
    new GeoJsonLayer<ZoneFeature["properties"]>({
      id: "odp-heatzone-h3",
      data: zoneFeatures,
      visible: visible.h3,
      stroked: true,
      filled: true,
      getFillColor: (feature) => {
        const lens = lensScoreById?.get(feature.properties.id);
        return lens ? lensTierFill(lens.points) : stateFill[feature.properties.state];
      },
      updateTriggers: { getFillColor: [lensScoreById] },
      getLineColor: (feature) => feature.properties.id === selectedZoneId ? [23, 37, 84, 255] : [255, 255, 255, 220],
      getLineWidth: (feature) => feature.properties.id === selectedZoneId ? 5 : 2,
      lineWidthMinPixels: 1,
      lineWidthMaxPixels: 6,
      pickable: true,
    }),
    new GeoJsonLayer<ZoneFeature["properties"]>({
      id: "odp-heatzone-confidence",
      data: zoneFeatures,
      visible: visible.confidence,
      stroked: false,
      filled: true,
      getFillColor: (feature) => confidenceFill[confidenceBand(feature.properties.confidence)],
      pickable: false,
    }),
    new GeoJsonLayer<ZoneFeature["properties"]>({
      id: "odp-heatzone-risk",
      data: zoneFeatures,
      visible: visible.risk,
      stroked: true,
      filled: false,
      getLineColor: (feature) => riskStroke(feature.properties),
      getLineWidth: 4,
      lineWidthMinPixels: 2,
      lineWidthMaxPixels: 8,
      pickable: false,
    }),
    new ScatterplotLayer<Listing & { coordinates: [number, number] }>({
      id: "odp-listing-points",
      data: listings.filter((item): item is Listing & { coordinates: [number, number] } => item.coordinates !== null),
      visible: visible.listings,
      getPosition: (item) => item.coordinates,
      getFillColor: [43, 108, 176, 210],
      getLineColor: [255, 255, 255, 240],
      getRadius: 260,
      radiusUnits: "meters",
      lineWidthMinPixels: 1,
      stroked: true,
      filled: true,
      pickable: true,
    }),
    new ScatterplotLayer<CandidateSite & { coordinates: [number, number] }>({
      id: "odp-candidate-sites",
      data: candidates.filter((item): item is CandidateSite & { coordinates: [number, number] } => item.coordinates !== null),
      visible: visible.candidates,
      getPosition: (item) => item.coordinates,
      getFillColor: (item) => item.readiness === "ready" ? [107, 70, 193, 230] : [192, 86, 33, 230],
      getLineColor: (item) => item.id === selectedCandidateId ? [23, 37, 84, 255] : [255, 255, 255, 240],
      getRadius: (item) => item.id === selectedCandidateId ? 520 : 360,
      radiusUnits: "meters",
      lineWidthMinPixels: 1,
      updateTriggers: { getLineColor: [selectedCandidateId], getRadius: [selectedCandidateId] },
      stroked: true,
      filled: true,
      pickable: true,
    }),
    lensScoreById
      ? new TextLayer<HeatZone>({
          id: "odp-heatzone-lens-labels",
          data: zones,
          visible: visible.freshness,
          // Zone names are Chinese; "auto" builds the glyph atlas from the text.
          characterSet: "auto",
          fontFamily: "\"Noto Sans TC\", \"PingFang TC\", \"Microsoft JhengHei\", sans-serif",
          fontWeight: 700,
          getPosition: (zone) => zone.centroid!,
          getText: (zone) => {
            const lens = lensScoreById.get(zone.id);
            return lens ? `${lens.label} ${lens.points}` : zone.id;
          },
          getColor: [255, 255, 255, 255],
          getSize: 12,
          getTextAnchor: "middle",
          getAlignmentBaseline: "center",
          background: true,
          getBackgroundColor: (zone) => lensTierSolid(lensScoreById.get(zone.id)?.points ?? 0),
          backgroundPadding: [8, 4],
          pickable: false,
          updateTriggers: { getText: [lensScoreById], getBackgroundColor: [lensScoreById] },
        })
      : new TextLayer<HeatZone>({
          id: "odp-heatzone-labels",
          data: zones,
          visible: visible.freshness,
          getPosition: (zone) => zone.centroid!,
          getText: (zone) => `${zone.id}\n${zone.score} / ${zone.confidence != null ? zone.confidence.toFixed(2) : "N/A"}`,
          getColor: [23, 37, 84, 255],
          getSize: 13,
          getTextAnchor: "middle",
          getAlignmentBaseline: "center",
          background: true,
          getBackgroundColor: [255, 255, 255, 210],
          backgroundPadding: [6, 4],
          pickable: false,
        }),
  ];
}

function readLayerStateFromUrl(): LayerState {
  if (typeof window === "undefined") return defaultLayers;
  const query = new URLSearchParams(window.location.search);
  return parseLayerState(query.get("layers"));
}

function parseLayerState(encoded: string | null | undefined): LayerState {
  if (!encoded) return defaultLayers;
  const enabled = new Set(encoded.split(",").filter(Boolean));
  return Object.fromEntries(layerKeys.map((key) => [key, enabled.has(key)])) as LayerState;
}

function writeLayerStateToUrl(layers: LayerState) {
  if (typeof window === "undefined") return;
  const url = new URL(window.location.href);
  const encoded = encodeLayerState(layers);
  if (encoded === encodeLayerState(defaultLayers)) {
    url.searchParams.delete("layers");
  } else {
    url.searchParams.set("layers", encoded);
  }
  window.history.replaceState(window.history.state, "", url);
}

function layerToggleHref(layer: LayerKey, layers: LayerState, selectedZoneId: string): string {
  const url = new URL("http://oday.local/w/expansion/heatzone");
  const next = { ...layers, [layer]: !layers[layer] };
  const encoded = encodeLayerState(next);
  url.searchParams.set("selected", selectedZoneId);
  url.searchParams.set("drawer", "zone");
  if (encoded === encodeLayerState(defaultLayers)) {
    url.searchParams.delete("layers");
  } else {
    url.searchParams.set("layers", encoded);
  }
  return `${url.pathname}${url.search}${url.hash}`;
}

function encodeLayerState(layers: LayerState): string {
  return layerKeys.filter((key) => layers[key]).join(",");
}

function riskStroke(zone: HeatZone): [number, number, number, number] {
  if (zone.state === "SUPPRESSED_LOW_CONFIDENCE" || zone.confidence === null || zone.confidence < 0.7) return [192, 86, 33, 245];
  if (zone.state === "UNDER_REALIZED") return [183, 121, 31, 230];
  if (zone.state === "SATURATED") return [113, 128, 150, 210];
  return [47, 133, 90, 210];
}

function pickHref(layerId: string, object: unknown, layers: LayerState): string {
  if (layerId === "odp-heatzone-h3") {
    const zone = (object as ZoneFeature).properties;
    if (!zone?.id) return "";
    const query = new URLSearchParams({ selected: zone.id, drawer: "zone" });
    const encodedLayers = encodeLayerState(layers);
    if (encodedLayers !== encodeLayerState(defaultLayers)) query.set("layers", encodedLayers);
    return `/w/expansion/heatzone?${query.toString()}`;
  }
  if (layerId === "odp-listing-points") {
    const listing = object as Listing;
    if (!listing.id) return "";
    return `/w/expansion/listings?selected=${encodeURIComponent(listing.id)}&drawer=listing`;
  }
  if (layerId === "odp-candidate-sites") {
    const candidate = object as CandidateSite;
    if (!candidate.id) return "";
    // The marker carries the persisted candidate ID; select it in the native
    // Candidates tab the same way the workspace tab caller does. The URL only
    // expresses selection; the workspace read path still authorizes it.
    const candidatesTab = NETWORK_TAB_IDS.indexOf("candidates");
    const params = candidateWorkflowNavigationParams(
      candidatesTab,
      new URLSearchParams(window.location.search),
      null,
      { [CANDIDATE_SELECTION_PARAM]: candidate.id },
    );
    params.set("ws", "network");
    return buildNetworkTabHref("/operator", candidatesTab, params, intakeNavigationHash(window.location.hash));
  }
  return "";
}

function nearestPickHref(
  point: { x: number; y: number },
  context: {
    zones: HeatZone[];
    listings: Listing[];
    candidates: CandidateSite[];
    layers: LayerState;
    map: maplibregl.Map;
  },
): string {
  const { zones, listings, candidates, layers, map } = context;
  const candidate = layers.candidates
    ? nearestProjected(candidates, point, map, (item) => item.coordinates, directPickRadius.candidate)
    : undefined;
  if (candidate) return pickHref("odp-candidate-sites", candidate, layers);

  const listing = layers.listings
    ? nearestProjected(listings, point, map, (item) => item.coordinates, directPickRadius.listing)
    : undefined;
  if (listing) return pickHref("odp-listing-points", listing, layers);

  const zone = layers.h3
    ? nearestProjected(zones, point, map, (item) => item.centroid!, directPickRadius.zone)
    : undefined;
  if (zone) {
    return pickHref(
      "odp-heatzone-h3",
      { type: "Feature", properties: zone },
      layers,
    );
  }
  return "";
}

function nearestProjected<T>(
  items: T[],
  point: { x: number; y: number },
  map: maplibregl.Map,
  getCoordinates: (item: T) => [number, number] | null,
  maxDistance: number,
): T | undefined {
  let nearest: { item: T; distance: number } | undefined;
  for (const item of items) {
    const coordinates = getCoordinates(item);
    if (coordinates === null) continue;
    const projected = map.project(coordinates);
    const distance = Math.hypot(projected.x - point.x, projected.y - point.y);
    if (distance <= maxDistance && (!nearest || distance < nearest.distance)) {
      nearest = { item, distance };
    }
  }
  return nearest?.item;
}

declare global {
  interface Window {
    __odpHeatZoneMapProject?: (coordinates: [number, number]) => { x: number; y: number };
    __odpMaplibreMap?: maplibregl.Map;
  }
}



function confidenceBand(confidence: number | null): "high" | "medium" | "low" {
  if (confidence === null) return "low";
  if (confidence >= 0.8) return "high";
  if (confidence >= 0.7) return "medium";
  return "low";
}

function fitToZones(map: maplibregl.Map, zones: HeatZone[]) {
  const bounds = new maplibregl.LngLatBounds();
  zones.forEach((zone) => { if (zone.centroid !== null) bounds.extend(zone.centroid); });
  if (!bounds.isEmpty()) {
    map.fitBounds(bounds, { padding: 80, maxZoom: 11, duration: 0 });
  }
}

function mapStyleForBoundary(config: MapBoundaryConfig): maplibregl.StyleSpecification {
  if (!config.tileUrl || config.tileFault || config.tileUrl.startsWith("mock://")) return localMapStyle;
  return {
    version: 8,
    name: "ODay Plus live tile boundary",
    sources: {
      "odp-live-tiles": {
        type: "raster",
        tiles: [config.tileUrl],
        tileSize: 256,
        attribution: config.attribution,
      },
    },
    layers: [
      {
        id: "odp-live-tile-background",
        type: "background",
        paint: { "background-color": "#eef4f7" },
      },
      {
        id: "odp-live-tile-layer",
        type: "raster",
        source: "odp-live-tiles",
        paint: { "raster-opacity": 0.72 },
      },
    ],
  };
}

// Package 10 HeatZone bands. Solid colours carry white label text, so the
// 60–69 band uses the darker amber that keeps 4.5:1 contrast.
const LENS_TIER_SOLID: Array<[number, [number, number, number]]> = [
  [80, [14, 124, 140]],
  [70, [46, 58, 151]],
  [60, [150, 97, 11]],
  [0, [180, 35, 24]],
];

function lensTierRgb(points: number | null): [number, number, number] {
  if (points === null) return [113, 128, 150];
  return (LENS_TIER_SOLID.find(([floor]) => points >= floor) ?? LENS_TIER_SOLID[LENS_TIER_SOLID.length - 1])[1];
}

function lensTierHex(points: number | null): string {
  return `#${lensTierRgb(points).map((channel) => channel.toString(16).padStart(2, "0")).join("")}`;
}

function lensTierFill(points: number | null): [number, number, number, number] {
  return [...lensTierRgb(points), 92];
}

function lensTierSolid(points: number | null): [number, number, number, number] {
  return [...lensTierRgb(points), 240];
}

// Used whenever no live tile URL is configured: a flat land colour plus the
// bundled schematic rivers and trunk roads (see ./schematicBasemap.ts). Every
// source is inline, so this style makes no network request.
const localMapStyle: maplibregl.StyleSpecification = {
  version: 8,
  name: "ODay Plus local fallback",
  sources: {
    "odp-schematic-basemap": { type: "geojson", data: SCHEMATIC_BASEMAP },
  },
  layers: [
    {
      id: "odp-local-background",
      type: "background",
      paint: { "background-color": "#e9eff3" },
    },
    {
      id: "odp-schematic-river",
      type: "line",
      source: "odp-schematic-basemap",
      filter: ["==", ["get", "kind"], "river"],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#b9d2e6", "line-width": ["interpolate", ["linear"], ["zoom"], 9, 3, 13, 10] },
    },
    {
      id: "odp-schematic-highway-casing",
      type: "line",
      source: "odp-schematic-basemap",
      filter: ["==", ["get", "kind"], "highway"],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: { "line-color": "#d3dae5", "line-width": ["interpolate", ["linear"], ["zoom"], 9, 3.5, 13, 9] },
    },
    {
      id: "odp-schematic-road",
      type: "line",
      source: "odp-schematic-basemap",
      filter: ["!=", ["get", "kind"], "river"],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": "#ffffff",
        "line-width": [
          "interpolate",
          ["linear"],
          ["zoom"],
          9,
          ["case", ["==", ["get", "kind"], "highway"], 2, 1.2],
          13,
          ["case", ["==", ["get", "kind"], "highway"], 6, 3.5],
        ],
      },
    },
  ],
};
