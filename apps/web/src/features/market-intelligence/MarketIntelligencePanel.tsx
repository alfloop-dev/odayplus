import React from "react";

import { CandidateCompare } from "./CandidateCompare";
import { MarketExplorer } from "./MarketExplorer";
import { SiteDossier } from "./SiteDossier";
import {
  parseMarketIntelligenceParams,
  shouldShowMarketIntelligence,
  type MarketIntelligenceSearchParams,
} from "./bffClient";

export { shouldShowMarketIntelligence, type MarketIntelligenceSearchParams };

export function MarketIntelligencePanel({
  searchParams,
}: {
  searchParams: MarketIntelligenceSearchParams;
}) {
  const { filters, siteId, siteIds } = parseMarketIntelligenceParams(searchParams);

  return (
    <section aria-labelledby="market-intelligence-heading" data-testid="market-intelligence-panel">
      <h1 id="market-intelligence-heading">Market Intelligence</h1>
      <MarketExplorer filters={filters} />
      {siteId ? (
        <SiteDossier siteId={siteId} />
      ) : (
        <p data-testid="site-dossier-prompt">Choose a site.</p>
      )}
      {siteIds.length ? (
        <CandidateCompare siteIds={siteIds} />
      ) : (
        <p data-testid="candidate-compare-prompt">Choose candidates.</p>
      )}
    </section>
  );
}
