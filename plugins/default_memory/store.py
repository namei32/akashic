"""Private SQLite facts, immutable drafts and transactional replay receipts."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
import re
import threading
import weakref
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from collections.abc import Iterator, Mapping, Sequence
from .schema import Draft, Fact, Memory, Source
from .retrieval import normalized, validate_vector

_SCHEMA = """
CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE memory_items (
 id TEXT PRIMARY KEY, graph TEXT NOT NULL, kind TEXT NOT NULL,
 content_hash TEXT NOT NULL, fact TEXT NOT NULL, embedding TEXT NOT NULL,
 reinforcement INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('active','superseded')),
 source_key TEXT NOT NULL
);
CREATE INDEX memory_graph ON memory_items(graph,status);
CREATE TABLE learning (
 source_key TEXT PRIMARY KEY, digest TEXT NOT NULL, source TEXT NOT NULL,
 draft TEXT NOT NULL, model TEXT NOT NULL, state TEXT NOT NULL,
 result TEXT
);
CREATE TABLE origins (
 source_key TEXT NOT NULL, item_index INTEGER NOT NULL, memory_id TEXT NOT NULL,
 evidence_ids TEXT NOT NULL, PRIMARY KEY(source_key,item_index)
);
CREATE INDEX origins_memory ON origins(memory_id);
CREATE TABLE changes (
 event_key TEXT PRIMARY KEY, memory_id TEXT NOT NULL, action TEXT NOT NULL,
 reason TEXT NOT NULL, evidence TEXT NOT NULL
);
CREATE TABLE receipts (key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, value TEXT NOT NULL);
"""


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()


def _encode_vector(vector: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _decode_vector(raw: object) -> tuple[float, ...]:
    if isinstance(raw, (bytes, bytearray, memoryview)):
        data = raw if isinstance(raw, bytes) else bytes(raw)
        if len(data) % 4 != 0:
            raise ValueError("Invalid stored binary memory embedding")
        return struct.unpack(f"<{len(data) // 4}f", data)
    if isinstance(raw, str):
        return tuple(json.loads(raw))
    raise ValueError("Invalid stored memory embedding")


def _data_version(db: sqlite3.Connection) -> int:
    return int(db.execute("PRAGMA data_version").fetchone()[0])


@dataclass
class _PoolState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    writer_lock: threading.Lock = field(default_factory=threading.Lock)
    ro_pool: list[sqlite3.Connection] = field(default_factory=list)
    ro_versions: dict[int, tuple[int, int | None]] = field(default_factory=dict)
    writer_conn: sqlite3.Connection | None = None


def _close_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def _rollback_ok(conn: sqlite3.Connection, healthy: bool) -> bool:
    if not healthy or not conn.in_transaction:
        return healthy
    try:
        conn.rollback()
        return True
    except BaseException:
        return False


def _close_pool_state(pool: _PoolState) -> None:
    with pool.writer_lock, pool.lock:
        writer, pool.writer_conn = pool.writer_conn, None
        conns = list(pool.ro_pool)
        pool.ro_pool.clear()
        pool.ro_versions.clear()
    _close_quietly(writer)
    for conn in conns:
        _close_quietly(conn)


class Store:
    """No handle to sessions.db, attachments, Markdown or Akasha graphs."""

    def __init__(self, path: Path):
        self.path = path
        self._pool = _PoolState()
        self._write_epoch = 0
        self._writer_dv: int | None = None
        self._cache_uses_writer = False
        self._items_cache: dict[str, tuple[int, tuple[Memory, ...]]] = {}
        self._finalizer = weakref.finalize(self, _close_pool_state, self._pool)

    @staticmethod
    def configure_connection(db: sqlite3.Connection, *, create: bool = False, write: bool = False) -> None:
        db.row_factory = sqlite3.Row
        for pragma in ("busy_timeout=30000", "cache_size=-16384", "mmap_size=134217728", "temp_store=MEMORY"):
            db.execute("PRAGMA " + pragma)
        if create:
            db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL" if (create or write) else "PRAGMA query_only=ON")

    def close(self) -> None:
        _close_pool_state(self._pool)
        with self._pool.writer_lock, self._pool.lock:
            self._writer_dv = None
            self._cache_uses_writer = False
            self._write_epoch += 1
            self._items_cache.clear()

    def _invalidate_cache(self) -> None:
        with self._pool.lock:
            self._write_epoch += 1
            self._items_cache.clear()

    def _open_conn(self, mode: str, *, create: bool = False, write: bool = False) -> sqlite3.Connection:
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={mode}", uri=True, timeout=30, check_same_thread=False)
        try:
            self.configure_connection(db, create=create, write=write)
            return db
        except BaseException:
            db.close()
            raise

    @contextmanager
    def _borrow_ro(self) -> Iterator[sqlite3.Connection]:
        with self._pool.lock:
            conn = self._pool.ro_pool.pop() if self._pool.ro_pool else None
        if conn is None:
            conn = self._open_conn("ro")
            dv = _data_version(conn)
            with self._pool.lock:
                self._pool.ro_versions[id(conn)] = (dv, None)
        healthy = True
        try:
            yield conn
        except sqlite3.DatabaseError:
            healthy = False
            raise
        finally:
            healthy = _rollback_ok(conn, healthy)
            with self._pool.lock:
                returned = healthy and len(self._pool.ro_pool) < 4
                if returned:
                    self._pool.ro_pool.append(conn)
                else:
                    self._pool.ro_versions.pop(id(conn), None)
            if not returned:
                _close_quietly(conn)

    @contextmanager
    def _write_connection(self, *, invalidate_items: bool = True) -> Iterator[sqlite3.Connection]:
        with self._pool.writer_lock:
            db = self._pool.writer_conn
            if db is None:
                db = self._open_conn("rw", write=True)
                self._writer_dv = _data_version(db)
                self._pool.writer_conn = db
                self._invalidate_cache()
            healthy = True
            try:
                yield db
            except sqlite3.DatabaseError:
                healthy = False
                raise
            finally:
                if not _rollback_ok(db, healthy):
                    self._pool.writer_conn = None
                    self._writer_dv = None
                    _close_quietly(db)
                    self._invalidate_cache()
                elif invalidate_items:
                    self._invalidate_cache()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection(create=True) as db:
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not names:
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                db.execute("INSERT INTO metadata VALUES ('schema','1')")
                db.commit()
            version = db.execute("SELECT value FROM metadata WHERE key='schema'").fetchone()
            if version is None or version[0] not in {"1", "2", "3", "4"}:
                raise ValueError("Unsupported Default Memory schema")
            if version[0] == "1":
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE evidence_links (memory_id TEXT NOT NULL,message_id TEXT NOT NULL,PRIMARY KEY(memory_id,message_id))")
                db.execute("CREATE TABLE replacements (source_key TEXT NOT NULL,previous_id TEXT NOT NULL,current_id TEXT NOT NULL,reason TEXT NOT NULL,evidence TEXT NOT NULL,PRIMARY KEY(source_key,previous_id,current_id))")
                for origin in db.execute("SELECT memory_id,evidence_ids FROM origins").fetchall():
                    refs = json.loads(origin["evidence_ids"])
                    if not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs):
                        raise ValueError("Invalid historical origin; migration not committed")
                    db.executemany("INSERT OR IGNORE INTO evidence_links VALUES (?,?)", [(origin["memory_id"], ref) for ref in refs])
                db.execute("UPDATE metadata SET value='2' WHERE key='schema'")
                db.commit()
            # Partial event dates are valid in schema 3 but rejected by older
            # readers. Advance before any new fact can be written.
            if version[0] in {"1", "2"}:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE metadata SET value='3' WHERE key='schema'")
                db.commit()
            # Source retractions must never be silently ignored by old readers.
            if version[0] in {"1", "2", "3"}:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE source_retractions (graph TEXT NOT NULL, message_id TEXT NOT NULL, "
                           "event_key TEXT NOT NULL, actor_message_id TEXT NOT NULL, reason TEXT NOT NULL, "
                           "PRIMARY KEY(graph,message_id))")
                db.execute("UPDATE metadata SET value='4' WHERE key='schema'")
                db.commit()
            indexes = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            if "origins_memory" not in indexes:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE INDEX IF NOT EXISTS origins_memory ON origins(memory_id)")
                db.commit()

    @contextmanager
    def connection(self, *, create: bool = False, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not create and not write:
            with self._borrow_ro() as db:
                yield db
            return
        if not create:
            with self._write_connection(invalidate_items=True) as db:
                yield db
            return
        db = self._open_conn("rwc", create=True, write=True)
        try:
            yield db
        finally:
            _close_quietly(db)
            self._invalidate_cache()

    def space(self, identity: str, dimension: int, *, initialize: bool = False) -> None:
        encoded = encode([identity, dimension])
        with self.connection() as db:
            row = db.execute("SELECT value FROM metadata WHERE key='embedding_space'").fetchone()
        if row is not None:
            if row[0] != encoded:
                raise ValueError("Default Memory embedding space changed; explicit migration required")
            return
        if not initialize:
            return
        with self._write_connection(invalidate_items=True) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO metadata VALUES ('embedding_space',?)", (encoded,))
            row = db.execute("SELECT value FROM metadata WHERE key='embedding_space'").fetchone()
            if row is not None and row[0] != encoded:
                raise ValueError("Default Memory embedding space changed; explicit migration required")
            db.commit()

    def dimension(self) -> int | None:
        with self.connection() as db:
            row = db.execute("SELECT value FROM metadata WHERE key='embedding_space'").fetchone()
            return None if row is None else int(json.loads(row[0])[1])

    @staticmethod
    def decode(row: sqlite3.Row) -> Memory:
        return Memory(row["id"], row["graph"], Fact.model_validate_json(row["fact"]),
                      _decode_vector(row["embedding"]), row["reinforcement"],
                      row["created_at"], row["updated_at"], row["status"], row["source_key"])

    @staticmethod
    def _references(raw: str) -> tuple[str, ...]:
        value = json.loads(raw)
        if not isinstance(value, list) or not value or any(not isinstance(ref, str) or not ref for ref in value):
            raise ValueError("Invalid stored source evidence")
        return tuple(value)

    @staticmethod
    def _source_users(raw: str) -> tuple[str, ...]:
        value = json.loads(raw)
        if not isinstance(value, dict) or not isinstance(value.get("user_ids"), list):
            raise ValueError("Invalid stored learning source")
        users = value["user_ids"]
        if not users or any(not isinstance(ref, str) or not ref for ref in users):
            raise ValueError("Invalid stored learning source users")
        return tuple(users)

    @staticmethod
    def _retracted(db: sqlite3.Connection, graph: str) -> set[str]:
        return {row[0] for row in db.execute(
            "SELECT message_id FROM source_retractions WHERE graph=?", (graph,))}

    def initiative_retracted(self, db: sqlite3.Connection, graph: str) -> set[str]:
        return self._retracted(db, graph)

    def initiative_project(self, db: sqlite3.Connection, row: sqlite3.Row, removed: set[str]) -> Memory:
        return self.project(db, row, removed)

    def retracted_evidence(self) -> frozenset[str]:
        with self.connection() as db:
            return frozenset(row[0] for row in db.execute("SELECT message_id FROM source_retractions"))

    def _project_with_origins(
        self, item: Memory, removed: set[str], origins: Sequence[tuple[object, object]],
    ) -> Memory:
        if item.status != "active" or not removed:
            return item
        for evidence_raw, source_raw in origins:
            if source_raw is None:
                raise ValueError("Memory origin has no learning source")
            refs = self._references(cast(str, evidence_raw))
            context = self._source_users(cast(str, source_raw))
            if not (set(refs) | set(context)) & removed:
                return replace(item, fact=item.fact.model_copy(update={"evidence_ids": refs}))
        raise ValueError("Active memory has no surviving source evidence")

    def project(self, db: sqlite3.Connection, row: sqlite3.Row,
                retracted: set[str] | None = None) -> Memory:
        """Read active facts with surviving evidence, retaining canonical rows."""
        item = self.decode(row)
        removed = self._retracted(db, item.graph) if retracted is None else retracted
        if item.status != "active" or not removed:
            return item
        origins = db.execute(
            "SELECT o.evidence_ids,l.source FROM origins o LEFT JOIN learning l ON l.source_key=o.source_key "
            "WHERE o.memory_id=? ORDER BY o.rowid", (item.id,),
        ).fetchall()
        return self._project_with_origins(item, removed, [(o[0], o[1]) for o in origins])

    def _check_writer_dv(self) -> tuple[bool, int | None]:
        if not self._pool.writer_lock.acquire(blocking=False):
            return False, None
        try:
            db = self._pool.writer_conn
            if db is None or db.in_transaction:
                return False, None
            dv = _data_version(db)
            if dv != self._writer_dv:
                self._writer_dv = dv
                self._invalidate_cache()
            return True, dv
        finally:
            self._pool.writer_lock.release()

    def _read_items_on(self, db: sqlite3.Connection, graph: str) -> tuple[Memory, ...]:
        db.execute("BEGIN")
        rows = db.execute("SELECT * FROM memory_items WHERE graph=? AND status='active' ORDER BY id", (graph,)).fetchall()
        removed = self._retracted(db, graph)
        dim_row = db.execute("SELECT value FROM metadata WHERE key='embedding_space'").fetchone()
        dimension = None if dim_row is None else int(json.loads(dim_row[0])[1])
        origins_by_id: dict[str, list[tuple[object, object]]] = {}
        if removed and rows:
            for mem_id, ev_raw, src_raw in db.execute(
                "SELECT o.memory_id,o.evidence_ids,l.source FROM origins o "
                "INNER JOIN memory_items m ON m.id=o.memory_id "
                "LEFT JOIN learning l ON l.source_key=o.source_key "
                "WHERE m.graph=? AND m.status='active' ORDER BY o.rowid",
                (graph,),
            ):
                origins_by_id.setdefault(cast(str, mem_id), []).append((ev_raw, src_raw))
        pairs = [
            (
                self._project_with_origins(self.decode(row), removed, origins_by_id.get(row["id"], ())),
                isinstance(row["embedding"], (bytes, bytearray, memoryview)),
            )
            for row in rows
        ]
        db.rollback()
        if pairs and dimension is None:
            raise ValueError("Stored memories have no embedding space")
        for item, is_blob in pairs:
            validate_vector(item.vector, dimension or 0, trusted_floats=is_blob)
        return tuple(item for item, _ in pairs)

    def items(self, graph: str) -> tuple[Memory, ...]:
        has_writer, writer_dv = self._check_writer_dv()
        if has_writer:
            with self._pool.lock:
                epoch = self._write_epoch
                cached = self._items_cache.get(graph) if self._cache_uses_writer else None
                if cached is not None and cached[0] == epoch:
                    return cached[1]
            with self._borrow_ro() as db:
                found = self._read_items_on(db, graph)
            ok_after, dv_after = self._check_writer_dv()
            if ok_after and dv_after == writer_dv:
                with self._pool.lock:
                    if self._write_epoch == epoch:
                        if not self._cache_uses_writer:
                            self._items_cache.clear()
                            self._cache_uses_writer = True
                        self._items_cache[graph] = (epoch, found)
            return found
        with self._borrow_ro() as db:
            dv, cid, writer_busy = _data_version(db), id(db), self._pool.writer_conn is not None
            with self._pool.lock:
                prev_dv, verified = self._pool.ro_versions.get(cid, (dv, None))
                if dv != prev_dv:
                    self._write_epoch += 1
                    self._items_cache.clear()
                    verified = self._write_epoch
                    self._pool.ro_versions[cid] = (dv, verified)
                cached = (self._items_cache.get(graph)
                          if not writer_busy and not self._cache_uses_writer and verified == self._write_epoch else None)
                if cached is not None and cached[0] == self._write_epoch:
                    return cached[1]
                epoch = self._write_epoch
            found = self._read_items_on(db, graph)
            if not writer_busy and _data_version(db) == dv:
                with self._pool.lock:
                    if not self._cache_uses_writer and self._write_epoch == epoch:
                        if verified is None:
                            self._write_epoch += 1
                            self._items_cache.clear()
                        self._pool.ro_versions[cid] = (dv, self._write_epoch)
                        self._items_cache[graph] = (self._write_epoch, found)
            return found

    def learned(self) -> dict[str, tuple[str, str]]:
        if not self.path.exists():
            return {}
        with self.connection() as db:
            return {r[0]: (r[1], r[2]) for r in db.execute("SELECT source_key,digest,state FROM learning")}

    def applied_turn_users(self, excluded: frozenset[str]) -> dict[tuple[str, str], list[tuple[str, tuple[str, ...]]]]:
        """Retain only completed turn extractions that did not see excluded inputs."""
        found: dict[tuple[str, str], list[tuple[str, tuple[str, ...]]]] = {}
        with self.connection() as db:
            for source_key, raw in db.execute(
                "SELECT source_key,source FROM learning WHERE state='applied' "
                "AND (source_key LIKE 'turn:%' OR source_key LIKE 'turn-fragment:%')"):
                source = json.loads(raw)
                if (not isinstance(source, dict) or not isinstance(source.get("session_id"), str)
                        or not isinstance(source.get("ending_id"), str)):
                    raise ValueError("Invalid applied turn source")
                users = self._source_users(raw)
                if set(users) & excluded:
                    continue
                key = (source["session_id"], source["ending_id"])
                found.setdefault(key, []).append((source_key, users))
        return found

    def learning_coverage(self, excluded: frozenset[str]) -> tuple[frozenset[str], tuple[Source, ...], tuple[Source, ...]]:
        """Return untainted applied user IDs plus applied/staged micro-batch source stubs."""
        if not self.path.exists():
            return frozenset(), (), ()
        covered: set[str] = set()
        applied_batches: list[Source] = []
        staged_batches: list[Source] = []
        with self.connection() as db:
            for source_key, source_digest, raw, state in db.execute(
                "SELECT source_key,digest,source,state FROM learning WHERE state IN ('applied','draft') "
                "AND (source_key LIKE 'turn:%' OR source_key LIKE 'turn-fragment:%' "
                "OR source_key LIKE 'batch:%' OR source_key LIKE 'checkpoint:%')"):
                users = self._source_users(raw)
                if set(users) & excluded:
                    continue
                if state == "applied":
                    covered.update(users)
                if source_key.startswith("batch:"):
                    data = json.loads(raw)
                    stub = Source(
                        source_key, data["graph"], data["session_id"], data["ending_id"],
                        data["timestamp"], tuple(data["message_ids"]), users, source_digest, "",
                    )
                    if state == "applied":
                        applied_batches.append(stub)
                    else:
                        staged_batches.append(stub)
        return frozenset(covered), tuple(applied_batches), tuple(staged_batches)

    def forgotten_evidence(self) -> frozenset[str]:
        with self.connection() as db:
            db.execute("BEGIN")
            removed: dict[str, set[str]] = {}
            for graph, message_id in db.execute("SELECT graph,message_id FROM source_retractions"):
                removed.setdefault(graph, set()).add(message_id)
            result = {ref for values in removed.values() for ref in values}
            rows = db.execute(
                "SELECT m.graph,c.evidence,e.message_id FROM changes c "
                "JOIN memory_items m ON m.id=c.memory_id "
                "JOIN evidence_links e ON e.memory_id=m.id WHERE c.action='forget'")
            for graph, raw, message_id in rows:
                if not set(self._references(raw)) <= removed.get(graph, set()):
                    result.add(message_id)
            return frozenset(result)

    def applied(self, source: Source) -> tuple[str, ...] | None:
        with self.connection() as db:
            row = db.execute("SELECT digest,state,result FROM learning WHERE source_key=?", (source.key,)).fetchone()
        if row is None:
            return None
        if row["digest"] != source.digest:
            raise ValueError("Source changed after memory admission")
        return tuple(json.loads(row["result"])) if row["state"] == "applied" else None

    def draft(self, source: Source) -> Draft | None:
        with self.connection() as db:
            row = db.execute("SELECT digest,draft FROM learning WHERE source_key=?", (source.key,)).fetchone()
        if row is None:
            return None
        if row[0] != source.digest:
            raise ValueError("Source changed after memory extraction")
        return Draft.model_validate_json(row[1])

    def stage(self, source: Source, draft: Draft, model: str) -> Draft:
        with self._write_connection(invalidate_items=False) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT digest,draft FROM learning WHERE source_key=?", (source.key,)).fetchone()
            if row is not None:
                if row[0] != source.digest:
                    raise ValueError("Source changed after memory extraction")
                return Draft.model_validate_json(row[1])
            db.execute("INSERT INTO learning VALUES (?,?,?,?,?,'draft',NULL)",
                       (source.key, source.digest, encode({**asdict(source), "text": ""}), draft.model_dump_json(), model))
            db.commit()
        return draft

    def apply(self, source: Source, draft: Draft, vectors: Sequence[Sequence[float]]) -> tuple[str, ...]:
        """Facts, provenance, retractions and completion commit together."""
        dimension = self.dimension()
        if dimension is None:
            raise ValueError("Embedding space must be fixed before learning")
        if len(vectors) != len(draft.facts):
            raise ValueError("Fact embedding count mismatch")
        vectors = tuple(normalized(v, dimension) for v in vectors)
        with self.connection(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT * FROM learning WHERE source_key=?", (source.key,)).fetchone()
            if saved is None or saved["digest"] != source.digest or Draft.model_validate_json(saved["draft"]) != draft:
                raise ValueError("Learning must apply the durable draft from its exact source")
            if saved["state"] == "applied":
                return tuple(json.loads(saved["result"]))
            for index, action in enumerate(draft.retract):
                row = db.execute("SELECT * FROM memory_items WHERE id=? AND graph=?",
                                 (action.memory_id, source.graph)).fetchone()
                if row is None or row["source_key"] == source.key or row["status"] != "active":
                    raise ValueError("Invalid retraction target")
                db.execute("UPDATE memory_items SET status='superseded' WHERE id=?", (action.memory_id,))
                db.execute("INSERT INTO changes VALUES (?,?,?,?,?)",
                           (source.key + ":retract:" + str(index), action.memory_id, "supersede",
                            action.reason, encode(action.evidence_ids)))
            result: list[str] = []
            for index, (fact, vector) in enumerate(zip(draft.facts, vectors, strict=True)):
                content_hash = digest([fact.kind, fact.summary, fact.happened_at] if fact.happened_at else [fact.kind, fact.summary])
                existing = db.execute(
                    "SELECT * FROM memory_items WHERE graph=? AND kind=? AND content_hash=? AND status='active' ORDER BY id LIMIT 1",
                    (source.graph, fact.kind, content_hash)).fetchone()
                if existing is None and fact.kind == "event":
                    # Similarity alone cannot establish identity: 124 and 132 points
                    # must remain different facts. Only equivalent wording may reuse.
                    signature = re.sub(r"[^\w]", "", fact.summary.casefold())
                    for row in db.execute("SELECT * FROM memory_items WHERE graph=? AND kind='event' AND status='active' ORDER BY id", (source.graph,)):
                        old = self.decode(row)
                        age = (datetime.fromisoformat(source.timestamp) - datetime.fromisoformat(old.updated_at)).total_seconds()
                        same_text = signature == re.sub(r"[^\w]", "", old.fact.summary.casefold())
                        if same_text and fact.happened_at == old.fact.happened_at and 0 <= age <= 7 * 86400:
                            existing = row
                            break
                if existing is not None:
                    identity = existing["id"]
                    known = {r[0] for r in db.execute("SELECT message_id FROM evidence_links WHERE memory_id=?", (identity,))}
                    if not set(fact.evidence_ids) <= known:
                        db.execute("UPDATE memory_items SET reinforcement=reinforcement+1,updated_at=max(updated_at,?) WHERE id=?",
                                   (source.timestamp, identity))
                else:
                    identity = "dm_" + digest([source.key, index])[:24]
                    db.execute("INSERT INTO memory_items VALUES (?,?,?,?,?,?,1,?,?,'active',?)",
                               (identity, source.graph, fact.kind, content_hash, fact.model_dump_json(),
                                _encode_vector(vector), source.timestamp, source.timestamp, source.key))
                db.execute("INSERT INTO origins VALUES (?,?,?,?)",
                           (source.key, index, identity, encode(fact.evidence_ids)))
                db.executemany("INSERT OR IGNORE INTO evidence_links VALUES (?,?)",
                               [(identity, ref) for ref in fact.evidence_ids])
                result.append(identity)
            for action in draft.retract:
                if action.replacement_index is not None:
                    if action.replacement_index >= len(result):
                        raise ValueError("Replacement points outside this draft")
                    db.execute("INSERT INTO replacements VALUES (?,?,?,?,?)",
                               (source.key, action.memory_id, result[action.replacement_index],
                                action.reason, encode(action.evidence_ids)))
            db.execute("UPDATE learning SET state='applied',result=? WHERE source_key=?",
                       (encode(result), source.key))
            self._metadata(db, "last_learned_at", datetime.now(UTC).isoformat())
            db.commit()
            return tuple(result)

    def receipt(self, key: str, fingerprint: str | None = None) -> dict[str, object] | None:
        if not self.path.exists():
            return None
        with self.connection() as db:
            row = db.execute("SELECT fingerprint,value FROM receipts WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        if fingerprint is not None and row[0] != fingerprint:
            raise ValueError("Receipt key reused for different arguments")
        value = json.loads(row[1])
        if not isinstance(value, dict):
            raise ValueError("Corrupt memory receipt")
        return value

    def save_receipt(self, key: str, fingerprint: str, value: Mapping[str, object]) -> dict[str, object]:
        with self._write_connection(invalidate_items=False) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT fingerprint,value FROM receipts WHERE key=?", (key,)).fetchone()
            if row is not None:
                if row[0] != fingerprint:
                    raise ValueError("Receipt key reused for different arguments")
                return json.loads(row[1])
            db.execute("INSERT INTO receipts VALUES (?,?,?)", (key, fingerprint, encode(dict(value))))
            db.commit()
        return dict(value)

    def forget(self, key: str, fingerprint: str, graph: str, ids: Sequence[str], reason: str,
               evidence: Sequence[str]) -> dict[str, object]:
        with self.connection(write=True) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT fingerprint,value FROM receipts WHERE key=?", (key,)).fetchone()
            if saved:
                if saved[0] != fingerprint:
                    raise ValueError("Conflicting forget replay")
                return json.loads(saved[1])
            for index, identity in enumerate(ids):
                row = db.execute("SELECT graph FROM memory_items WHERE id=?", (identity,)).fetchone()
                if row is None or row[0] != graph:
                    raise ValueError("Memory target does not belong to this scope")
                db.execute("UPDATE memory_items SET status='superseded' WHERE id=?", (identity,))
                db.execute("INSERT INTO changes VALUES (?,?,?,?,?)",
                           (key + ":" + str(index), identity, "forget", reason, encode(evidence)))
            result: dict[str, object] = {"text": "已将指定记忆标为失效；原始对话仍保留。", "memory_ids": list(ids)}
            db.execute("INSERT INTO receipts VALUES (?,?,?)", (key, fingerprint, encode(result)))
            db.commit()
            return result

    @staticmethod
    def _control(db: sqlite3.Connection) -> dict[str, object]:
        row = db.execute("SELECT value FROM metadata WHERE key='learning_control'").fetchone()
        if row is None:
            return {"paused": False, "version": 0}
        value = json.loads(row[0])
        if (not isinstance(value, dict) or set(value) != {"paused", "version"}
                or type(value["paused"]) is not bool or type(value["version"]) is not int
                or value["version"] < 0):
            raise ValueError("Default Memory learning control is corrupt")
        return value

    def control(self) -> dict[str, object]:
        with self.connection() as db:
            return self._control(db)

    def set_paused(self, paused: bool, request_id: str, *,
                   expected_version: int | None = None) -> dict[str, object]:
        """One durable control change; delayed retries cannot undo newer intent."""
        if type(paused) is not bool or not request_id or len(request_id) > 160:
            raise ValueError("Invalid learning control request")
        if expected_version is not None and (type(expected_version) is not int or expected_version < 0):
            raise ValueError("Invalid learning control version")
        key = "control:" + request_id
        fingerprint = digest([paused, expected_version])
        with self._write_connection(invalidate_items=False) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT fingerprint,value FROM receipts WHERE key=?", (key,)).fetchone()
            if saved is not None:
                if saved[0] != fingerprint:
                    raise ValueError("Learning control request ID reused for different arguments")
                return json.loads(saved[1])
            current = self._control(db)
            if expected_version is not None and current["version"] != expected_version:
                raise ValueError("学习状态已改变，请刷新后再操作")
            # Even a repeated intent supersedes older, not-yet-delivered commands.
            version = cast(int, current["version"]) + 1
            result: dict[str, object] = {"paused": paused, "version": version}
            db.execute("INSERT INTO metadata VALUES ('learning_control',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (encode(result),))
            receipt = {**result, "request_id": request_id}
            db.execute("INSERT INTO receipts VALUES (?,?,?)", (key, fingerprint, encode(receipt)))
            db.commit()
            return receipt

    @staticmethod
    def _metadata(db: sqlite3.Connection, key: str, value: object) -> None:
        db.execute("INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, encode(value)))

    @staticmethod
    def _retry_sources(db: sqlite3.Connection) -> tuple[str, ...]:
        row = db.execute("SELECT value FROM metadata WHERE key='retry_sources'").fetchone()
        value = [] if row is None else json.loads(row[0])
        if not isinstance(value, list) or any(not isinstance(key, str) for key in value):
            raise ValueError("Corrupt retry queue")
        return tuple(value)

    def retry_sources(self) -> tuple[str, ...]:
        with self.connection() as db:
            return self._retry_sources(db)

    def request_retry(self, request_id: str, expected_version: int, eligible: Sequence[str]) -> dict[str, object]:
        if not request_id or len(request_id) > 128 or type(expected_version) is not int or expected_version < 0:
            raise ValueError("Invalid retry request")
        key, fingerprint = "control:" + request_id, digest(["retry", expected_version])
        with self._write_connection(invalidate_items=False) as db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT fingerprint,value FROM receipts WHERE key=?", (key,)).fetchone()
            if saved is not None:
                if saved[0] != fingerprint:
                    raise ValueError("Retry request ID reused for different arguments")
                return json.loads(saved[1])
            control = self._control(db)
            if control["version"] != expected_version:
                raise ValueError("学习状态已改变，请刷新后再操作")
            if control["paused"]:
                raise ValueError("学习仍在暂停，请先恢复后再重试失败项")
            row = db.execute("SELECT value FROM metadata WHERE key='failures'").fetchone()
            failures = {} if row is None else json.loads(row[0])
            targets = sorted(set(failures).intersection(eligible))
            if targets:
                epoch = db.execute("SELECT value FROM metadata WHERE key='retry_epoch'").fetchone()
                self._metadata(db, "retry_epoch", (0 if epoch is None else int(epoch[0])) + 1)
                self._metadata(db, "retry_sources", sorted(set(self._retry_sources(db)).union(targets)))
                self._metadata(db, "failures", {k: v for k, v in failures.items() if k not in targets})
            version = expected_version + 1
            self._metadata(db, "learning_control", {"paused": False, "version": version})
            receipt = {"request_id": request_id, "version": version, "requested": len(targets),
                       "ineligible": len(failures) - len(targets), "source_keys": targets}
            db.execute("INSERT INTO receipts VALUES (?,?,?)", (key, fingerprint, encode(receipt)))
            db.commit()
            return receipt

    def settle_retry(self, key: str) -> None:
        with self._write_connection(invalidate_items=False) as db:
            db.execute("BEGIN IMMEDIATE")
            pending = self._retry_sources(db)
            if key in pending:
                self._metadata(db, "retry_sources", [source for source in pending if source != key])
            db.commit()

    def failures(self) -> dict[str, str]:
        with self.connection() as db:
            row = db.execute("SELECT value FROM metadata WHERE key='failures'").fetchone()
            return {} if row is None else json.loads(row[0])

    def note_failure(self, key: str, reason: str) -> None:
        with self._write_connection(invalidate_items=False) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM metadata WHERE key='failures'").fetchone()
            failures = {} if row is None else json.loads(row[0])
            failures[key] = reason
            db.execute("INSERT INTO metadata VALUES ('failures',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (encode(failures),))
            db.commit()

    def retry_epoch(self, *, advance: bool = False) -> int:
        cm = self._write_connection(invalidate_items=False) if advance else self.connection()
        with cm as db:
            if advance:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM metadata WHERE key='retry_epoch'").fetchone()
            epoch = 0 if row is None else int(row[0])
            if advance:
                epoch += 1
                db.execute("INSERT INTO metadata VALUES ('retry_epoch',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(epoch),))
                db.execute("INSERT INTO metadata VALUES ('failures','{}') ON CONFLICT(key) DO UPDATE SET value='{}'")
                db.commit()
            return epoch

    def status(self, source_keys: Sequence[str] | None = None) -> dict[str, object]:
        if not self.path.exists():
            return {"initialized": False}
        with self.connection() as db:
            row = db.execute("SELECT value FROM metadata WHERE key='last_learned_at'").fetchone()
            failure_row = db.execute("SELECT value FROM metadata WHERE key='failures'").fetchone()
            failures = {} if failure_row is None else json.loads(failure_row[0])
            progress = None
            if source_keys is not None:
                applied = {row[0] for row in db.execute(
                    "SELECT source_key FROM learning WHERE state='applied' AND source_key IN (SELECT value FROM json_each(?))",
                    (encode(list(source_keys)),))}
                failed = set(failures).intersection(source_keys) - applied
                progress = {"eligible": len(source_keys), "applied": len(applied), "failed": len(failed),
                            "pending": len(source_keys) - len(applied) - len(failed)}
            return {
                "initialized": True,
                "learning": dict(db.execute("SELECT state,count(*) FROM learning GROUP BY state")),
                "source_counts": dict(db.execute("SELECT CASE WHEN source_key LIKE 'turn:%' OR source_key LIKE 'turn-fragment:%' THEN 'turn' WHEN source_key LIKE 'batch:%' THEN 'batch' WHEN source_key LIKE 'checkpoint:%' THEN 'checkpoint' ELSE 'explicit' END,count(*) FROM learning WHERE state='applied' GROUP BY 1")),
                "memories": dict(db.execute("SELECT status,count(*) FROM memory_items GROUP BY status")),
                "kinds": dict(db.execute("SELECT kind,count(*) FROM memory_items WHERE status='active' GROUP BY kind")),
                "receipts": db.execute("SELECT count(*) FROM receipts").fetchone()[0],
                "last_learned_at": None if row is None else json.loads(row[0]),
                "retry_pending": len(self._retry_sources(db)), "progress": progress, "failures": failures,
            }
