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
ServiceExporter = Callable[[Any], dict[str, Any]]
AfterSave = Callable[[Any, str], None]

# How many times a concurrent read loads its rows, the first time included, and
# finds that a command of the same tenant committed meanwhile, before it excludes
# commands for one last load.
_READ_LOADS = 3


class DurableTenantServiceResolver:
    """Resolve a fresh tenant aggregate for every service method invocation.

    Methods are serialized per tenant in-process.  A successful mutation writes
    the complete aggregate, including its idempotency records, before returning
    the response.

    ``concurrent_reads`` are the exception: they run without the tenant lock, so
    a command never waits for them one by one.  Each names the factory that
    loads the rows it answers from.  Declare a method only if it writes nothing
    and reads no more of those rows later; ``_read_service`` keeps them from
    mixing two commands.
    """

    def __init__(
        self,
        repository: DurableOperatorDomainStateRepository,
        *,
        factory: ServiceFactory,
        exporter: ServiceExporter,
        mutating_methods: Collection[str],
        concurrent_reads: Mapping[str, ServiceFactory] | None = None,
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
            service = self._read_service(partition_tenant_id, method_name)
            return self._invoke_service(service, partition_tenant_id, method_name, args, kwargs)
        with self._lock_for(partition_tenant_id), self._mutation_transaction(partition_tenant_id, method_name):
            service, scope = self._bind(
                partition_tenant_id, method_name, self._load(partition_tenant_id, method_name),
            )
            with scope:
                return self._invoke_service(service, partition_tenant_id, method_name, args, kwargs)

    def _read_service(self, tenant_id: str, method_name: str) -> Any:
        """Build a service whose rows all precede, or all follow, each command.

        The rows come from several queries, and a command may commit between
        two of them.  Every command saves the aggregate in the transaction of
        its other writes, so an aggregate that is unchanged after the last
        query proves that none did.  If commands keep committing, the last load
        runs under the exclusion a command itself takes.  The method runs after
        that lock is released, however slow it is.
        """
        state = self._load(tenant_id, method_name)
        for _ in range(_READ_LOADS):
            service, _ = self._bind(tenant_id, method_name, state)
            loaded, state = state, self._load(tenant_id, method_name)
            if state == loaded:
                return service
        with self._lock_for(tenant_id), self._tenant_transaction(tenant_id, method_name):
            service, _ = self._bind(tenant_id, method_name, self._load(tenant_id, method_name))
            return service

    def _load(self, tenant_id: str, method_name: str) -> dict[str, Any] | None:
        try:
            return self._repository.load(tenant_id)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "OPERATOR_DOMAIN_PERSISTENCE_UNAVAILABLE",
                    "operation": f"{method_name}.load",
                    "message": f"{type(exc).__name__}: {exc}",
                },
            ) from exc

    def _bind(self, tenant_id: str, method_name: str, state: dict[str, Any] | None) -> tuple[Any, Any]:
        """Return the fresh service and the scope its method must run in."""
        try:
            service = self._concurrent_reads.get(method_name, self._factory)(state, tenant_id)
            scope = (service.transaction_scope(self._repository.engine, tenant_id)
                     if method_name in self._mutating_methods and self._transactional_mutations
                     else nullcontext())
            return service, scope
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "OPERATOR_DOMAIN_PERSISTENCE_UNAVAILABLE",
                    "operation": f"{method_name}.bind",
                    "message": f"{type(exc).__name__}: {exc}",
                },
            ) from exc

    @contextmanager
    def _mutation_transaction(self, tenant_id: str, method_name: str):
        with (self._tenant_transaction(tenant_id, method_name)
              if method_name in self._mutating_methods else nullcontext()):
            yield

    @contextmanager
    def _tenant_transaction(self, tenant_id: str, method_name: str):
        """Exclude every command of this tenant, in any process, until it ends."""
        if not self._transactional_mutations:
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
