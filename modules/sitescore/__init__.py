"""SiteScore module public API.

Implements SiteScore v1: candidate-site scoring, versioned report storage,
and a batch scoring worker. The human approval closed loop (decision workflow
and realization hooks) lives in ``shared.workflow.sitescore``.
"""

from modules.sitescore.application.brand_transfer import (
    BrandTransferFeatureResolver,
    BrandTransferIngestionError,
    BrandTransferIngestionReceipt,
    BrandTransferIngestionService,
)
from modules.sitescore.application.reporting import (
    SiteScoreReportService,
    run_sitescore_reports,
)
from modules.sitescore.domain.brand_transfer import (
    BRAND_TRANSFER_CONTRACT_VERSION,
    SIMULATED_VALIDATION_NOTICE,
    BrandTransferDataOrigin,
    BrandTransferEvaluation,
    BrandTransferObservation,
    BrandTransferPolicy,
    BrandTransferState,
)
from modules.sitescore.domain.scoring import (
    SITESCORE_FEATURE_VERSION,
    SITESCORE_MODEL_VERSION,
    Interval,
    SiteScoreFeatureInput,
    SiteScoreRecommendation,
    SiteScoreReport,
    score_site,
    score_sites,
)
from modules.sitescore.infrastructure.repositories import (
    InMemorySiteScoreRepository,
    SiteScoreRepository,
)
from modules.sitescore.runtime import SiteScoreRuntimeConfigurationError
from modules.sitescore.workers.scoring_worker import (
    SiteScoreBatchScoreResult,
    SiteScoreScoringWorker,
    run_sitescore_batch_score,
)

__all__ = [
    "BRAND_TRANSFER_CONTRACT_VERSION",
    "SIMULATED_VALIDATION_NOTICE",
    "SITESCORE_FEATURE_VERSION",
    "SITESCORE_MODEL_VERSION",
    "BrandTransferDataOrigin",
    "BrandTransferEvaluation",
    "BrandTransferFeatureResolver",
    "BrandTransferIngestionError",
    "BrandTransferIngestionReceipt",
    "BrandTransferIngestionService",
    "BrandTransferObservation",
    "BrandTransferPolicy",
    "BrandTransferState",
    "InMemorySiteScoreRepository",
    "Interval",
    "SiteScoreBatchScoreResult",
    "SiteScoreFeatureInput",
    "SiteScoreRecommendation",
    "SiteScoreRepository",
    "SiteScoreReport",
    "SiteScoreReportService",
    "SiteScoreRuntimeConfigurationError",
    "SiteScoreScoringWorker",
    "run_sitescore_batch_score",
    "run_sitescore_reports",
    "score_site",
    "score_sites",
]
