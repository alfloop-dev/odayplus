"""Generic durable aggregate store backed by :class:`SqliteEngine`.

The module repositories hold rich, frozen dataclass aggregates (with nested
dataclasses, ``datetime`` fields, and ``StrEnum`` members). Rather than force a
hand-written ``from_dict`` onto every domain type, aggregates are serialized
with :mod:`pickle`, which round-trips these structures exactly. The data is our
own and written only by our own process, so the usual untrusted-pickle concern
does not apply here.

Each row also carries plain index columns (``group_key``, ``seq``,
``ordinal``, ``correlation_id``) so the durable repositories can reproduce the
in-memory lookup/versioning semantics with real SQL queries.
"""

from __future__ import annotations

import pickle
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from shared.infrastructure.persistence.engine import SqliteEngine


def _now() -> str:
    return datetime.now(UTC).isoformat()


class SqliteDocumentStore:
    """Durable key/value + grouped-version store over ``durable_documents``."""

    def __init__(self, engine: SqliteEngine) -> None:
        self._engine = engine

    @property
    def engine(self) -> SqliteEngine:
        return self._engine

    # -- writes -----------------------------------------------------------

    def put(
        self,
        collection: str,
        doc_id: str,
        obj: Any,
        *,
        group_key: str | None = None,
        seq: int | None = None,
        correlation_id: str | None = None,
    ) -> None:
        """Upsert ``obj`` under ``(collection, doc_id)``.

        Insertion order (``ordinal``) is preserved across updates: a re-put of
        an existing ``doc_id`` keeps its original ordinal, matching the
        insertion-ordered iteration of the in-memory ``dict`` repositories.
        """
        blob = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
        with self._engine.lock:
            existing = self._engine.query_one(
                "SELECT ordinal FROM durable_documents WHERE collection = ? AND doc_id = ?",
                (collection, doc_id),
            )
            ordinal = (
                int(existing["ordinal"])
                if existing is not None
                else self._engine.next_ordinal(f"documents:{collection}")
            )
            self._engine.execute(
                "INSERT INTO durable_documents("
                "  collection, doc_id, group_key, seq, ordinal, correlation_id, data, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(collection, doc_id) DO UPDATE SET "
                "  group_key = excluded.group_key, "
                "  seq = excluded.seq, "
                "  correlation_id = excluded.correlation_id, "
                "  data = excluded.data",
                (
                    collection,
                    doc_id,
                    group_key,
                    seq,
                    ordinal,
                    correlation_id,
                    blob,
                    _now(),
                ),
            )

    def put_if_absent(
        self,
        collection: str,
        doc_id: str,
        obj: Any,
        *,
        group_key: str | None = None,
        seq: int | None = None,
        correlation_id: str | None = None,
    ) -> bool:
        """Insert ``obj`` under ``(collection, doc_id)`` only if it does not exist.

        Returns True if inserted, False if already exists.
        """
        blob = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
        with self._engine.lock:
            existing = self._engine.query_one(
                "SELECT ordinal FROM durable_documents WHERE collection = ? AND doc_id = ?",
                (collection, doc_id),
            )
            if existing is not None:
                return False
            ordinal = self._engine.next_ordinal(f"documents:{collection}")
            cur = self._engine.execute(
                "INSERT INTO durable_documents("
                "  collection, doc_id, group_key, seq, ordinal, correlation_id, data, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(collection, doc_id) DO NOTHING",
                (
                    collection,
                    doc_id,
                    group_key,
                    seq,
                    ordinal,
                    correlation_id,
                    blob,
                    _now(),
                ),
            )
            return bool(getattr(cur, "rowcount", 0) > 0)

    def replace_version(self, collection: str, doc_id: str, obj: Any, *, expected_version: int) -> bool:
        """CAS the persisted aggregate's actual version; no synthetic row version."""
        with self.engine.lock, self.engine.transaction():
            row = self.engine.query_one(
                "SELECT data FROM durable_documents WHERE collection = ? AND doc_id = ?",
                (collection, doc_id),
            )
            if row is None or getattr(pickle.loads(row["data"]), "version", None) != expected_version:
                return False
            cursor = self.engine.execute(
                "UPDATE durable_documents SET data = ? WHERE collection = ? AND doc_id = ? AND data = ?",
                (pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL), collection, doc_id, row["data"]),
            )
            return cursor.rowcount == 1

    def compare_and_put(
        self,
        collection: str,
        doc_id: str,
        obj: Any,
        *,
        expected_version: int | None,
    ) -> int | None:
        """Write ``obj`` only if the stored version still equals ``expected_version``.

        The version lives in the row's ``seq`` column (a legacy row written by
        :meth:`put` has none and counts as version 0). ``expected_version=None``
        means "create only if absent". Returns the new version, or ``None`` when
        another writer got there first. The check and the write are one SQL
        statement, so the guard holds across processes, not just threads.
        """
        if expected_version is None:
            inserted = self.put_if_absent(collection, doc_id, obj, seq=1)
            return 1 if inserted else None
        blob = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
        next_version = int(expected_version) + 1
        with self._engine.lock:
            cur = self._engine.execute(
                "UPDATE durable_documents SET data = ?, seq = ? "
                "WHERE collection = ? AND doc_id = ? AND COALESCE(seq, 0) = ?",
                (blob, next_version, collection, doc_id, int(expected_version)),
            )
            if int(getattr(cur, "rowcount", 0)) != 1:
                return None
        return next_version

    def append_version(
        self,
        collection: str,
        doc_id: str,
        obj: Any,
        *,
        group_key: str,
        correlation_id: str | None = None,
    ) -> int:
        """Append a new version within ``group_key`` and return its 1-based seq."""
        with self._engine.lock:
            next_seq = self.count_in_group(collection, group_key) + 1
            self.put(
                collection,
                doc_id,
                obj,
                group_key=group_key,
                seq=next_seq,
                correlation_id=correlation_id,
            )
            return next_seq

    def replace_latest_in_group(
        self,
        collection: str,
        obj: Any,
        *,
        group_key: str,
        correlation_id: str | None = None,
    ) -> int:
        """Overwrite the highest-seq row in ``group_key`` (or append if empty)."""
        with self._engine.lock:
            row = self._engine.query_one(
                "SELECT doc_id, seq FROM durable_documents "
                "WHERE collection = ? AND group_key = ? "
                "ORDER BY seq DESC, ordinal DESC LIMIT 1",
                (collection, group_key),
            )
            if row is None:
                return self.append_version(
                    collection,
                    group_key,
                    obj,
                    group_key=group_key,
                    correlation_id=correlation_id,
                )
            self.put(
                collection,
                row["doc_id"],
                obj,
                group_key=group_key,
                seq=int(row["seq"]),
                correlation_id=correlation_id,
            )
            return int(row["seq"])

    # -- reads ------------------------------------------------------------

    def get(self, collection: str, doc_id: str) -> Any | None:
        row = self._engine.query_one(
            "SELECT data FROM durable_documents WHERE collection = ? AND doc_id = ?",
            (collection, doc_id),
        )
        return None if row is None else pickle.loads(row["data"])

    def get_versioned(self, collection: str, doc_id: str, *,
                      lock_in_transaction: bool = False) -> tuple[Any, int] | None:
        """Read a CAS version, optionally protecting an enclosing transaction.

        A protected read retains its lock until the caller's existing business
        transaction ends. Without that transaction this remains a preflight
        read; it does not create a short-lived lock and claim later atomicity.
        Ordinary CAS readers retain their existing optimistic behavior.
        """
        postgres = getattr(self._engine, "dialect", None) == "postgresql"
        # SQLite's depth belongs to the thread holding its raw connection lock.
        # PostgreSQL's lock would create a transaction, so do not enter it just
        # to decide whether this caller already owns one.
        with self._engine.lock if lock_in_transaction and not postgres else nullcontext():
            sql = "SELECT data, seq FROM durable_documents WHERE collection = ? AND doc_id = ?"
            if lock_in_transaction:
                if postgres:
                    if getattr(self._engine._local, "connection", None) is not None:
                        # KEY SHARE would still allow a non-key CAS UPDATE.
                        sql += " FOR SHARE"
                elif self._engine._tx_depth > 0 and not self._engine._conn.in_transaction:
                    # The SQLite engine defers BEGIN until its first write.
                    # Reserve that same outer transaction before the decision.
                    self._engine.execute("BEGIN IMMEDIATE")
            row = self._engine.query_one(sql, (collection, doc_id))
        if row is None:
            return None
        return pickle.loads(row["data"]), int(row["seq"] or 0)

    def _list_ordered(
        self, collection: str, *, group_key: str | None, limit: int | None
    ) -> list[Any]:
        query = "SELECT data FROM durable_documents WHERE collection = ?"
        parameters: tuple[Any, ...] = (collection,)
        oldest_first, newest_first = "ordinal", "ordinal DESC"
        if group_key is not None:
            query += " AND group_key = ?"
            parameters += (group_key,)
            oldest_first, newest_first = "seq, ordinal", "seq DESC, ordinal DESC"
        if limit is None:
            rows = self._engine.query(f"{query} ORDER BY {oldest_first}", parameters)
        else:
            if limit <= 0:
                return []
            rows = self._engine.query(
                f"{query} ORDER BY {newest_first} LIMIT ?", (*parameters, limit)
            )
            rows.reverse()
        return [pickle.loads(row["data"]) for row in rows]

    def list_all(self, collection: str, *, limit: int | None = None) -> list[Any]:
        return self._list_ordered(collection, group_key=None, limit=limit)

    def list_items(self, collection: str) -> list[tuple[str, Any]]:
        """Read persisted keys with their aggregates in the same observation."""
        rows = self._engine.query(
            "SELECT doc_id, data FROM durable_documents WHERE collection = ? ORDER BY ordinal",
            (collection,),
        )
        return [(row["doc_id"], pickle.loads(row["data"])) for row in rows]

    def list_by_group(
        self, collection: str, group_key: str, *, limit: int | None = None
    ) -> list[Any]:
        return self._list_ordered(collection, group_key=group_key, limit=limit)

    def latest_in_group(self, collection: str, group_key: str) -> Any | None:
        row = self._engine.query_one(
            "SELECT data FROM durable_documents "
            "WHERE collection = ? AND group_key = ? "
            "ORDER BY seq DESC, ordinal DESC LIMIT 1",
            (collection, group_key),
        )
        return None if row is None else pickle.loads(row["data"])

    def latest_per_group(self, collection: str) -> list[Any]:
        """Latest row of each group_key, ordered by first insertion."""
        rows = self._engine.query(
            "SELECT d.data FROM durable_documents d "
            "JOIN ("
            "  SELECT group_key, MAX(seq) AS max_seq, MIN(ordinal) AS first_ordinal "
            "  FROM durable_documents WHERE collection = ? AND group_key IS NOT NULL "
            "  GROUP BY group_key"
            ") g ON d.group_key = g.group_key AND d.seq = g.max_seq "
            "WHERE d.collection = ? "
            "ORDER BY g.first_ordinal",
            (collection, collection),
        )
        return [pickle.loads(r["data"]) for r in rows]

    def count_in_group(self, collection: str, group_key: str) -> int:
        row = self._engine.query_one(
            "SELECT COUNT(*) AS n FROM durable_documents WHERE collection = ? AND group_key = ?",
            (collection, group_key),
        )
        return 0 if row is None else int(row["n"])

    def delete_collection(self, collection: str) -> None:
        """Delete all documents in the specified collection."""
        self._engine.execute(
            "DELETE FROM durable_documents WHERE collection = ?",
            (collection,),
        )


__all__ = ["SqliteDocumentStore"]
