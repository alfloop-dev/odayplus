"""Request-scoped durable service binding for live Operator domain routes."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from contextlib import contextmanager, nullcontext
from threading import RLock
from typing import Any

from fastapi import HTTPException, Request, status

from shared.infrastructure.persistence.operator_domains import (
    DurableOperatorDomainStateRepository,
)

ServiceFactory = Callable[[dict[str, Any] | None, str], Any]
# Also receives the positional and keyword arguments of the call.
ReadServiceFactory = Callable[[dict[str, Any] | None, str, tuple[Any, ...], dict[str, Any]], Any]
ServiceExporter = Callable[[Any], dict[str, Any]]
AfterSave = Callable[[Any, str], None]

# A row lock inside a snapshot is refused once its row has changed since. The
# whole load then starts again on a new snapshot, at most this often.
_READ_ATTEMPTS = 3
_SERIALIZATION_FAILURE = "40001"


class DurableTenantServiceResolver:
    """Resolve a fresh tenant aggregate for every service method invocation.

    Methods are serialized per tenant in-process.  A successful mutation writes
    the complete aggregate, including its idempotency records, before returning
    the response.

    ``concurrent_reads`` are the exception: they run without the tenant lock, so
    a command never waits for them one by one.  Each names the factory that
    loads, from one database snapshot, every row the method answers from.
    Declare a method only if it writes nothing and its service reads none of
    those rows later.
    """

    def __init__(
        self,
        repository: DurableOperatorDomainStateRepository,
        *,
        factory: ServiceFactory,
        exporter: ServiceExporter,
        mutating_methods: Collection[str],
        concurrent_reads: Mapping[str, ReadServiceFactory] | None = None,
        after_save: AfterSave | None = None,
        transactional_mutations: bool = False,
    ) -> None:
        self._repository = repository
        self._factory = factory
        self._exporter = exporter
        self._mutating_methods = frozenset(mutating_methods)
        self._concurrent_reads = dict(concurrent_reads or {})
        overlap = self._mutating_methods & self._concurrent_reads.keys()
        if overlap:
            raise ValueError(
                "Methods cannot be both mutating and concurrent reads: "
                + ", ".join(sorted(overlap))
            )
        self._after_save = after_save
        self._transactional_mutations = transactional_mutations
        self._locks: dict[str, RLock] = {}
        self._locks_guard = RLock()

    def __call__(self, request: Request) -> Any:
        tenant_id = str(getattr(request.state, "operator_tenant_id", "") or "").strip()
        if not tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Operator Console tenant scope is required",
            )
        return _TenantServiceProxy(self, tenant_id)

    def _lock_for(self, tenant_id: str) -> RLock:
        with self._locks_guard:
            return self._locks.setdefault(tenant_id, RLock())

    def _invoke(
        self,
        partition_tenant_id: str,
        method_name: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if method_name in self._concurrent_reads:
            service = self._read_service(partition_tenant_id, method_name, args, kwargs)
            return self._invoke_service(service, partition_tenant_id, method_name, args, kwargs)
        with self._lock_for(partition_tenant_id), self._mutation_transaction(partition_tenant_id, method_name):
            state = self._load(partition_tenant_id, method_name)
            with self._unavailable(f"{method_name}.bind"):
                service = self._factory(state, partition_tenant_id)
                mutation = method_name in self._mutating_methods
                scope = (service.transaction_scope(self._repository.engine, partition_tenant_id)
                         if mutation and self._transactional_mutations else nullcontext())
            with scope:
                return self._invoke_service(service, partition_tenant_id, method_name, args, kwargs)

    def _read_service(self, tenant_id: str, method_name: str, args: tuple, kwargs: dict[str, Any]) -> Any:
        """Build a service whose rows are all from one moment of the database.

        Each row comes from its own query, and a command, a V1 command or a
        worker of any process may commit between two of them.  One snapshot for
        all of them shows such a commit whole or not at all.  The method runs
        after the snapshot is closed, so it holds no lock however slow it is.
        """
        attempt = 1
        while True:
            try:
                with self._unavailable(f"{method_name}.bind"), self._read_snapshot():
                    service = self._concurrent_reads[method_name](
                        self._load(tenant_id, method_name), tenant_id, args, kwargs)
                    if self._transactional_mutations:
                        # Rows on another engine would be outside this snapshot.
                        service.transaction_scope(self._repository.engine, tenant_id)
                    return service
            except HTTPException as exc:
                if (attempt == _READ_ATTEMPTS
                        or getattr(exc.__cause__, "sqlstate", None) != _SERIALIZATION_FAILURE):
                    raise
                attempt += 1

    @contextmanager
    def _read_snapshot(self):
        engine = self._repository.engine
        if engine is None:
            yield
            return
        with engine.transaction():
            # SQLite has one connection, which this transaction already holds.
            if getattr(engine, "dialect", None) == "postgresql":
                engine.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            yield

    def _load(self, tenant_id: str, method_name: str) -> dict[str, Any] | None:
        with self._unavailable(f"{method_name}.load"):
            return self._repository.load(tenant_id)

    @staticmethod
    @contextmanager
    def _unavailable(operation: str):
        try:
            yield
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "OPERATOR_DOMAIN_PERSISTENCE_UNAVAILABLE",
                    "operation": operation,
                    "message": f"{type(exc).__name__}: {exc}",
                },
            ) from exc

    @contextmanager
    def _mutation_transaction(self, tenant_id: str, method_name: str):
        if not self._transactional_mutations or method_name not in self._mutating_methods:
            yield
            return
        engine = self._repository.engine
        if engine is None or not callable(getattr(engine, "transaction", None)):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "OPERATOR_DOMAIN_PERSISTENCE_UNAVAILABLE",
                    "operation": f"{method_name}.transaction",
                    "message": "Operator mutation requires a transaction engine",
                },
            )
        with engine.transaction():
            if getattr(engine, "dialect", None) == "postgresql":
                engine.query_one("SELECT pg_advisory_xact_lock(hashtextextended(?, 0)) AS locked",
                                 (f"operator-domain:{self._repository.domain}:{tenant_id}",))
            elif not engine._conn.in_transaction:
                engine.execute("BEGIN IMMEDIATE")
            yield

    def _invoke_service(self, service, partition_tenant_id, method_name, args, kwargs):
        result = getattr(service, method_name)(*args, **kwargs)
        if method_name in self._mutating_methods:
            try:
                self._repository.save(
                    partition_tenant_id,
                    self._exporter(service),
                )
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={
                        "code": "OPERATOR_DOMAIN_PERSISTENCE_UNAVAILABLE",
                        "operation": f"{method_name}.save",
                        "message": f"{type(exc).__name__}: {exc}",
                    },
                ) from exc
            if self._after_save is not None:
                try:
                    self._after_save(service, partition_tenant_id)
                except HTTPException:
                    raise
                except Exception as exc:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail={
                            "code": "OPERATOR_DOMAIN_PERSISTENCE_UNAVAILABLE",
                            "operation": f"{method_name}.after_save",
                            "message": f"{type(exc).__name__}: {exc}",
                        },
                    ) from exc
        return result

class _TenantServiceProxy:
    def __init__(
        self,
        resolver: DurableTenantServiceResolver,
        tenant_id: str,
    ) -> None:
        self._resolver = resolver
        self._tenant_id = tenant_id

    def __getattr__(self, method_name: str) -> Callable[..., Any]:
        def invoke(*args: Any, **kwargs: Any) -> Any:
            return self._resolver._invoke(
                self._tenant_id,
                method_name,
                *args,
                **kwargs,
            )

        return invoke


def resolve_service(
    request: Request,
    service: Any,
    resolver: Callable[[Request], Any] | None,
) -> Any:
    return resolver(request) if resolver is not None else service


__all__ = [
    "DurableTenantServiceResolver",
    "resolve_service",
]
