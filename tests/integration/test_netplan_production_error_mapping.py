"""Production NetPlan errors reach the caller as what they are.

Dev live run 2026-12-09 (correlation cb738a44-bc2a-41df-9fc3-34e8468416ee) got
an opaque ``500 NetPlan execution failed`` from POST solve. The production
executor raised one ``RuntimeError`` subclass for caller input it refuses and
for solver runtime it cannot load, and the route mapped every ``RuntimeError``
to 500. These tests go through the real router, NetPlanService, durable
repository and the real ``NetPlanProductionExecutor``. The request owner is a
minimal double: authentication and tenant partitioning are covered by
``test_native_avm_netplan_request_owner.py`` and are not what this exercises.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from dataclasses import replace
from importlib.metadata import PackageNotFoundError
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from apps.api.app.routes.netplan import create_netplan_router
from models.shared_ml.oss_capabilities import OssCapabilityStatus
from modules.netplan.application import NetPlanProductionExecutor, production
from shared.infrastructure.persistence.document_store import SqliteDocumentStore
from shared.infrastructure.persistence.engine import SqliteEngine
from shared.infrastructure.persistence.repositories import DurableNetPlanRepository
from solver.netplan import robust

TENANT = "netplan-error-mapping-tenant"


def _robust_backend_worker(fault: str, **kwargs):
    """Inject before status/error conversion, inside the real isolated child."""
    import builtins
    import os

    import cvxpy as cp
    from cvxpy.reductions.solvers.conic_solvers.highs_conif import HIGHS

    from solver.netplan import robust as child_robust

    original_solve = cp.Problem.solve
    original_via_data = HIGHS.solve_via_data
    original_import = builtins.__import__

    def solve(problem, **solve_kwargs):
        if fault == "user_limit":
            # Run the actual backend with no solve time, not a prebuilt result.
            solve_kwargs["time_limit"] = 0.0
        elif fault == "infeasible_or_unbounded":
            problem._status = "infeasible_or_unbounded"
            return None
        elif fault == "unexpected":
            raise RuntimeError("unexpected backend state")
        return original_solve(problem, **solve_kwargs)

    def delayed_import(name, *args, **import_kwargs):
        if name == "highspy":
            raise ImportError("highspy unavailable during solve_via_data")
        return original_import(name, *args, **import_kwargs)

    def solve_via_data(backend, *args, **solve_kwargs):
        # Discovery and compilation have succeeded. Only the real backend's
        # delayed import fails, not installed_solvers()'s discovery import.
        builtins.__import__ = delayed_import
        try:
            return original_via_data(backend, *args, **solve_kwargs)
        finally:
            builtins.__import__ = original_import

    assert "HIGHS" in cp.installed_solvers()
    cp.Problem.solve = solve
    if fault == "late_import":
        HIGHS.solve_via_data = solve_via_data
    try:
        kwargs["preferred_solver"] = "HIGHS"
        result = child_robust._solve_robust_network_plan_impl(**kwargs)
        return os.getpid(), result
    finally:
        cp.Problem.solve = original_solve
        HIGHS.solve_via_data = original_via_data
        builtins.__import__ = original_import


class _RequestOwnerDouble:
    """Admit every request and bind the one durable repository."""

    def __init__(self, repository: DurableNetPlanRepository) -> None:
        self.repository = repository

    def permission(self, _action: Any):
        def allow() -> None:
            return None

        return allow

    @contextmanager
    def operation(self, _request: Request, _action: Any, _body: Any = None):
        yield SimpleNamespace(repository=self.repository, outcome_registry=lambda: None)


@pytest.fixture
def api(tmp_path, monkeypatch, request):
    for key in ("ODP_REQUIRE_LIVE_DATA", "ODP_DEPLOY_ENV", "ODAY_ENV", "ODP_ENV", "APP_ENV"):
        monkeypatch.delenv(key, raising=False)
    engine = SqliteEngine(tmp_path / "netplan-error-mapping.sqlite")
    try:
        repository = DurableNetPlanRepository(SqliteDocumentStore(engine))
        app = FastAPI()

        @app.middleware("http")
        async def correlation(request: Request, call_next):
            request.state.correlation_id = request.headers.get("X-Correlation-Id", "corr-unset")
            return await call_next(request)

        app.include_router(
            create_netplan_router(
                repository=repository,
                runtime_mode=getattr(request, "param", "production"),
                production_executor=NetPlanProductionExecutor(),
                request_owner=_RequestOwnerDouble(repository),
            )
        )
        with TestClient(app, raise_server_exceptions=False) as client:
            yield SimpleNamespace(client=client, repository=repository)
    finally:
        engine.close()


def _store(store_id: str, *, lineage: tuple[str, ...] = ("snap-2026-12",)) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "store_id": store_id,
        "baseline_gross_margin": 100_000,
        "improve_gross_margin_uplift": 20_000,
        "improve_cost": 10_000,
        "move_cost": 30_000,
    }
    if lineage:
        payload["source_snapshot_ids"] = list(lineage)
    return payload


def _create(
    api, *, stores: list[dict[str, Any]], constraints: dict[str, Any] | None = None,
    planning_horizon: str = "2026-Q4",
):
    return api.client.post(
        "/netplan/scenarios",
        headers={"X-Correlation-Id": "corr-create"},
        json={
            "tenant_id": TENANT,
            "scenario_name": "error mapping",
            "planning_horizon": planning_horizon,
            "constraints": constraints or {"max_budget": 1_000_000},
            "existing_stores": stores,
        },
    )


def _solve(api, scenario_id: str):
    return api.client.post(
        f"/netplan/scenarios/{scenario_id}/solve",
        headers={"X-Correlation-Id": "corr-solve"},
        json={"actor": "planner", "alternative_limit": 1},
    )


def _assert_unsolved(api, scenario_id: str) -> None:
    assert api.repository.get_solve(scenario_id) is None
    saved = api.repository.get_scenario(scenario_id)
    assert saved.status.value == "draft"
    assert saved.status_history == ()


class TestMissingLineageIsRefusedAtCreate:
    @pytest.mark.parametrize("lineage", [None, [""], ["  "], [None], "snapshot", ["valid", None]])
    @pytest.mark.parametrize("entity_kind", ["existing_stores", "candidate_sites"])
    @pytest.mark.parametrize("operation", ["create", "update"])
    def test_invalid_raw_lineage_is_422_without_writing(
        self, api, lineage, entity_kind, operation,
    ) -> None:
        entity = (
            _store("store-a") if entity_kind == "existing_stores"
            else {"candidate_site_id": "site-a", "expected_gross_margin": 100_000}
        )
        entity["source_snapshot_ids"] = lineage
        if operation == "create":
            response = api.client.post("/netplan/scenarios", json={
                "tenant_id": TENANT,
                "scenario_name": "invalid raw lineage",
                "planning_horizon": "2026Q4",
                "constraints": {"max_budget": 1_000_000},
                entity_kind: [entity],
            })
            assert response.status_code == 422, response.text
            assert "source snapshot lineage" in response.json()["detail"]
            assert api.repository.list_scenarios() == []
        else:
            created = _create(api, stores=[_store("store-a")])
            assert created.status_code == 201, created.text
            scenario_id = created.json()["scenario_id"]
            before = api.repository.get_scenario(scenario_id).to_dict()
            response = api.client.put(
                f"/netplan/scenarios/{scenario_id}", json={entity_kind: [entity]},
            )
            assert response.status_code == 422, response.text
            assert "source snapshot lineage" in response.json()["detail"]
            assert api.repository.get_scenario(scenario_id).to_dict() == before
            _assert_unsolved(api, scenario_id)

    @pytest.mark.parametrize("api", ["development"], indirect=True)
    def test_non_production_create_still_accepts_missing_lineage(self, api) -> None:
        response = _create(api, stores=[_store("store-a", lineage=())])
        assert response.status_code == 201, response.text
        assert len(api.repository.list_scenarios()) == 1

    def test_scenario_without_any_lineage_is_422_and_not_persisted(self, api) -> None:
        response = _create(api, stores=[_store("store-a", lineage=())])

        assert response.status_code == 422, response.text
        assert "source snapshot lineage" in response.json()["detail"]
        assert api.repository.list_scenarios() == []

    def test_scenario_with_one_unlineaged_store_is_422_naming_it(self, api) -> None:
        response = _create(
            api, stores=[_store("store-a"), _store("store-b", lineage=())]
        )

        assert response.status_code == 422, response.text
        assert "missing source lineage" in response.json()["detail"]
        assert "store-b" in response.json()["detail"]
        assert api.repository.list_scenarios() == []

    def test_update_that_drops_lineage_is_422_and_keeps_the_saved_scenario(self, api) -> None:
        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]

        response = api.client.put(
            f"/netplan/scenarios/{scenario_id}",
            headers={"X-Correlation-Id": "corr-update"},
            json={"existing_stores": [_store("store-a", lineage=())]},
        )

        assert response.status_code == 422, response.text
        assert "source snapshot lineage" in response.json()["detail"]
        saved = api.repository.get_scenario(scenario_id)
        assert all(
            option.source_snapshot_ids
            for options in saved.options_by_entity.values()
            for option in options
        )


class TestSolveMapsInputRejectionAndUnavailability:
    def test_lineaged_scenario_solves(self, api) -> None:
        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text

        response = _solve(api, created.json()["scenario_id"])

        assert response.status_code == 200, response.text
        assert response.json()["execution_metadata"]["mode"] == "production_oss"

    def test_cap_without_declared_resource_is_422_with_the_reason(self, api) -> None:
        # Store inputs carry no construction_days, so a construction cap cannot
        # be honoured: the production model refuses rather than treating the
        # undeclared cost as zero.
        created = _create(
            api,
            stores=[_store("store-a")],
            constraints={"max_budget": 1_000_000, "max_construction_days": 30},
        )
        assert created.status_code == 201, created.text

        response = _solve(api, created.json()["scenario_id"])

        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert "max_construction_days" in detail
        assert "construction_days" in detail
        assert "store-a" in detail
        assert "execution failed" not in detail

    def test_missing_or_tools_runtime_is_503_with_a_stable_code(self, api, monkeypatch) -> None:
        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text
        # A ``None`` entry makes ``from ortools.sat.python import cp_model``
        # raise ImportError, as on a host without the OR-Tools wheel.
        monkeypatch.setitem(sys.modules, "ortools.sat.python", None)

        response = _solve(api, created.json()["scenario_id"])

        assert response.status_code == 503, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "NETPLAN_SOLVER_UNAVAILABLE"
        assert "OR-Tools CP-SAT runtime is unavailable" in detail["message"]
        assert detail["correlation_id"] == "corr-solve"
        assert api.repository.get_solve(created.json()["scenario_id"]) is None

    @pytest.mark.parametrize("lineage", [(), ("",), ("  ",)])
    def test_legacy_scenario_without_lineage_is_422_at_solve(self, api, lineage) -> None:
        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        scenario = api.repository.get_scenario(scenario_id)
        api.repository.save_scenario(replace(
            scenario,
            options_by_entity={
                entity: tuple(replace(option, source_snapshot_ids=lineage) for option in options)
                for entity, options in scenario.options_by_entity.items()
            },
        ))

        response = _solve(api, scenario_id)

        assert response.status_code == 422, response.text
        assert "source snapshot lineage" in response.json()["detail"]
        assert api.repository.get_solve(scenario_id) is None

    @pytest.mark.parametrize("runtime", ["cvxpy", "mip", "pymoo-import", "pymoo-capability"])
    def test_other_missing_solver_runtimes_are_503(self, api, monkeypatch, runtime) -> None:
        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        if runtime in {"cvxpy", "mip"}:
            # The robust solver normally spawns a fresh process; parent
            # monkeypatches do not reach it. Exercise its real unavailable
            # result contract without importing either C++ solver in-process.
            monkeypatch.setattr(
                "modules.netplan.application.production.solve_robust_network_plan",
                robust._solve_robust_network_plan_impl,
            )
            monkeypatch.setattr(
                robust, "_load_cvxpy",
                lambda: None if runtime == "cvxpy" else SimpleNamespace(installed_solvers=lambda: []),
            )
        elif runtime == "pymoo-import":
            monkeypatch.setattr("solver.evolutionary.pareto.require_oss_capability", lambda *_args: None)
            monkeypatch.setitem(sys.modules, "pymoo.algorithms.moo.nsga2", None)
        else:
            # Exercise the existing capability guard, not an artificial
            # ImportError: missing pymoo normally fails before its import.
            monkeypatch.setattr(
                "models.shared_ml.oss_capabilities.inspect_oss_capability",
                lambda capability: OssCapabilityStatus(capability, False, {"pymoo": None}),
            )

        response = _solve(api, scenario_id)

        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "NETPLAN_SOLVER_UNAVAILABLE"
        assert response.json()["detail"]["correlation_id"] == "corr-solve"
        assert api.repository.get_solve(scenario_id) is None

    @pytest.mark.parametrize("status_name", ["UNKNOWN", "MODEL_INVALID"])
    def test_cp_sat_unknown_or_invalid_is_503_not_infeasible(
        self, api, monkeypatch, caplog, status_name,
    ) -> None:
        from ortools.sat.python import cp_model

        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        monkeypatch.setattr(cp_model.CpSolver, "solve", lambda *_a, **_k: getattr(cp_model, status_name))
        response = _solve(api, scenario_id)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "NETPLAN_SOLVER_UNAVAILABLE"
        assert response.json()["detail"]["correlation_id"] == "corr-solve"
        _assert_unsolved(api, scenario_id)
        assert "corr-solve" in caplog.text
        assert "NetPlan solver runtime unavailable" in caplog.text

    @pytest.mark.parametrize("engine", ["primary", "frontier", "robust"])
    def test_unsupported_solver_result_is_503(self, api, monkeypatch, engine) -> None:
        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        if engine == "primary":
            monkeypatch.setattr(
                production, "_solve_ortools_cp_sat",
                lambda *_a, **_k: SimpleNamespace(solver_status="UNKNOWN"),
            )
        elif engine == "robust":
            monkeypatch.setattr(
                production, "_run_robust_contract",
                lambda *_a, **_k: SimpleNamespace(solver_status="UNKNOWN"),
            )
        else:
            monkeypatch.setattr(
                production, "solve_portfolio_frontier",
                lambda **_k: SimpleNamespace(status="UNKNOWN"),
            )
        response = _solve(api, scenario_id)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "NETPLAN_SOLVER_UNAVAILABLE"
        assert "unsupported status" in response.json()["detail"]["message"]
        expected_engine = {"primary": "OR-Tools", "frontier": "pymoo", "robust": "CVXPY"}[engine]
        assert expected_engine in response.json()["detail"]["message"]
        _assert_unsolved(api, scenario_id)

    @pytest.mark.parametrize(
        ("fault", "http_status", "robust_status", "diagnostic_code", "message"),
        [
            ("user_limit", 503, robust.STATUS_SOLVER_UNAVAILABLE,
             "UNSUPPORTED_SOLVER_STATUS", "user_limit"),
            ("infeasible_or_unbounded", 503, robust.STATUS_SOLVER_UNAVAILABLE,
             "UNSUPPORTED_SOLVER_STATUS", "infeasible_or_unbounded"),
            ("late_import", 503, robust.STATUS_SOLVER_UNAVAILABLE,
             "SOLVER_UNAVAILABLE", "highspy unavailable during solve_via_data"),
            ("unexpected", 500, robust.STATUS_FAILED,
             "SOLVER_EXECUTION_FAILED", "unexpected backend state"),
            ("healthy", 200, robust.STATUS_OPTIMAL, None, None),
        ],
    )
    def test_robust_backend_classification_survives_isolation(
        self, api, monkeypatch, caplog, fault, http_status, robust_status, diagnostic_code, message,
    ) -> None:
        import os

        created = _create(api, stores=[_store(f"store-{index}") for index in range(4)])
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        original_isolation = robust.run_in_process_isolation
        results = []

        def isolated_backend(func, **kwargs):
            assert func is robust._solve_robust_network_plan_impl
            pid, result = original_isolation(_robust_backend_worker, fault, **kwargs)
            assert pid != os.getpid()
            results.append(result)
            return result

        monkeypatch.setattr(robust, "run_in_process_isolation", isolated_backend)
        response = _solve(api, scenario_id)
        assert response.status_code == http_status, response.text
        assert len(results) == 1
        result = results[0]
        assert result.solver_name == ("CVXPY_HIGHS" if http_status == 200 else "HIGHS")
        assert result.solver_status == robust_status
        if http_status == 200:
            assert not result.diagnostics
            assert response.json()["execution_metadata"]["engines"]["robust"]["status"] == robust_status
            assert api.repository.get_solve(scenario_id) is not None
        else:
            assert [item.code for item in result.diagnostics] == [diagnostic_code]
            assert message in result.diagnostics[0].message
            assert "corr-solve" in caplog.text
            _assert_unsolved(api, scenario_id)
            if http_status == 503:
                detail = response.json()["detail"]
                assert detail["code"] == "NETPLAN_SOLVER_UNAVAILABLE"
                assert detail["correlation_id"] == "corr-solve"
                assert message in detail["message"]
                assert "NetPlan solver runtime unavailable" in caplog.text
            else:
                assert response.json()["detail"] == "NetPlan execution failed; correlation_id=corr-solve"
                assert "Unexpected runtime error" in caplog.text

    def test_confirmed_infeasible_is_still_saved(self, api) -> None:
        created = _create(
            api, stores=[_store("store-a")],
            constraints={"max_budget": 1_000_000, "min_expected_gross_margin": 1_000_000},
        )
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        response = _solve(api, scenario_id)
        assert response.status_code == 200, response.text
        assert response.json()["result"]["solver_status"] == "infeasible"
        assert response.json()["execution_metadata"]["engines"]["robust"]["status"] == robust.STATUS_INFEASIBLE
        assert api.repository.get_solve(scenario_id) is not None
        assert api.repository.get_scenario(scenario_id).status.value == "infeasible"

    def test_frontier_input_rejection_is_422_with_reason(self, api) -> None:
        created = _create(
            api, stores=[_store("store-a")], constraints={"max_budget": 0},
        )
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        response = _solve(api, scenario_id)
        assert response.status_code == 422, response.text
        assert "max_budget must be positive" in response.json()["detail"]
        _assert_unsolved(api, scenario_id)

    @pytest.mark.parametrize("enforce_lease", [False, True])
    def test_missing_pymoo_metadata_is_503_even_when_frontier_is_skipped(
        self, api, monkeypatch, caplog, enforce_lease,
    ) -> None:
        created = _create(
            api, stores=[_store("store-a")], planning_horizon="2026Q4",
            constraints={"max_budget": 1_000_000, "enforce_lease_admissibility": enforce_lease},
        )
        assert created.status_code == 201, created.text
        scenario_id = created.json()["scenario_id"]
        original_version = production.version

        def missing_version(library):
            if library == "pymoo":
                raise PackageNotFoundError(library)
            return original_version(library)

        monkeypatch.setattr(production, "version", missing_version)
        if enforce_lease:
            def unexpected_frontier(**_kwargs):
                pytest.fail("lease-infeasible scenario must skip the frontier")
            monkeypatch.setattr(production, "solve_portfolio_frontier", unexpected_frontier)
        response = _solve(api, scenario_id)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "NETPLAN_SOLVER_UNAVAILABLE"
        assert response.json()["detail"]["correlation_id"] == "corr-solve"
        assert "metadata is unavailable" in response.json()["detail"]["message"]
        assert "corr-solve" in caplog.text
        assert "NetPlan solver runtime unavailable" in caplog.text
        _assert_unsolved(api, scenario_id)

    def test_unexpected_executor_failure_stays_500_with_correlation(self, api, monkeypatch) -> None:
        created = _create(api, stores=[_store("store-a")])
        assert created.status_code == 201, created.text

        def explode(*_args: Any, **_kwargs: Any):
            raise RuntimeError("unexpected model state")

        monkeypatch.setattr(
            "modules.netplan.application.production._solve_ortools_cp_sat", explode
        )

        response = _solve(api, created.json()["scenario_id"])

        assert response.status_code == 500, response.text
        assert response.json()["detail"] == "NetPlan execution failed; correlation_id=corr-solve"
