"""Memory operations use public capabilities and a private fact database."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence, Callable, Awaitable
from datetime import UTC, datetime
from dataclasses import replace
from uuid import uuid4
from plugins.content.contract import Content
from plugins.ledger.contract import Input, Message, MessageCatalog, is_user_input
from plugins.models.contract import ChatModels, Embeddings, ModelError
from plugins.turn_projection.contract import TurnProjection
from .io import run_bulk_io, run_io
from .learning import collect, extract, check, text
from .micro_batch import apply_batch_coverage, make_batch_source, plan_batches
from .retrieval import normalized, retrieve
from .schema import Draft, Source, Kind, Fact, Retraction
from . import management, source_retraction
from .api import SourceRetraction
from .rule_schema import build_procedure_rule_schema, procedure_rules_conflict
from .retrieval import cosine
from .classic import RetrievalConfig
from .query import Queries, Intent
from .store import Store, digest
from .scopes import MemoryScopes, ScopeRoutes


class Runtime:
    def __init__(self, store: Store, catalog: MessageCatalog, projection: TurnProjection,
                 content: Content, scopes: MemoryScopes, models: ChatModels, embeddings: Embeddings,
                 *, sources: tuple[str, ...], model_id: str | None = None, max_chars: int = 6000,
                 auto_learn: bool = False, mode: str = "staging",
                 strategy: str = "classic", retrieval: RetrievalConfig | None = None,
                 retrieval_model: str | None = None, hyde_enabled: bool = False, hyde_timeout: float = 3,
                 checkpoint_learning: bool = False, batch_learning: bool = True,
                 batch_turns: int = 12, idle_flush_seconds: int = 300):
        self.store = store
        self.catalog = catalog
        self.projection = projection
        self.content = content
        self.scopes = scopes
        self.models = models
        self.embeddings = embeddings
        self.sources = sources
        self.model_id = model_id
        self.max_chars = max_chars
        self.learning_lock = asyncio.Lock()
        self.recall_lock = asyncio.Lock()
        self._scan_lock = asyncio.Lock()
        self._seen_heads: dict[str, int] = {}
        self._seen_meta: dict[str, tuple[str | None, bool, str]] = {}
        self._session_turns: dict[str, tuple[Source, ...]] = {}
        self._watermark_revision: int | None = None
        self._watermark_metadata_epoch: str | None = None
        self.errors: dict[str, str] = {}
        self.last_total = 0
        self.auto_learn = auto_learn
        self.mode = mode
        self.last_scan_at: str | None = None
        self.last_source_keys: tuple[str, ...] | None = None
        self.control_lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.current_source: str | None = None
        self.checkpoint_learning = checkpoint_learning
        self.batch_learning = batch_learning and not checkpoint_learning
        self.batch_turns = batch_turns
        self.idle_flush_seconds = idle_flush_seconds
        self.buffered_turns = 0
        self.next_flush_delay: float | None = None
        self._batch_members: dict[str, tuple[Source, ...]] = {}
        self.history_ready: Callable[[], bool] = lambda: False
        self.checkpoint_sources: Callable[[Sequence[Source], Mapping[str, int]], Awaitable[tuple[Source, ...]]] | None = None
        self.queries = Queries(store, scopes, models, self.vectors, max_chars=max_chars,
                               strategy=strategy, config=retrieval or RetrievalConfig(),
                               model_id=retrieval_model, hyde_enabled=hyde_enabled, hyde_timeout=hyde_timeout)

    @property
    def history_lookup_available(self) -> bool:
        return self.history_ready()

    async def vectors(self, texts: Sequence[str], *, bulk: bool = False) -> tuple[tuple[float, ...], ...]:
        descriptor = self.embeddings.describe()
        runner = run_bulk_io if bulk else run_io
        await runner(self.store.space, descriptor.identity, descriptor.dimensions, initialize=True)
        async with self.embeddings.bind(model_id=descriptor.model_id) as model:
            if model.descriptor.identity != descriptor.identity:
                raise ValueError("Embedding provider changed while opening")
            result = await model.embed(texts)
        if len(result.vectors) != len(texts):
            raise ValueError("Embedding result count mismatch")
        return tuple(normalized(v, descriptor.dimensions) for v in result.vectors)

    def _reset_watermark(self, revision: int | None = None, meta_epoch: str | None = None) -> None:
        self._seen_heads.clear()
        self._seen_meta.clear()
        self._session_turns.clear()
        self._watermark_revision = revision
        self._watermark_metadata_epoch = meta_epoch

    async def _collect_turns_incremental(self) -> tuple[tuple[Source, ...], Mapping[str, int]]:
        rev_before, meta_epoch, heads, attrs = await run_bulk_io(lambda: (
            self.catalog.prefix_revision(), self.catalog.metadata_epoch,
            self.catalog.snapshot_heads(), self.catalog.snapshot_attributes(),
        ))
        routes = {}
        current_meta: dict[str, tuple[str | None, bool, str]] = {}
        # Scope calls own a protected provider entry and stay on the host loop.
        for session in heads:
            attr = attrs.get(session)
            if attr is not None and isinstance(self.scopes, ScopeRoutes):
                route = self.scopes.route_attributes(attr)
            else:
                route = self.scopes.route(session)
                if attr is None:
                    attr = await run_bulk_io(self.catalog.attributes, session)
            routes[session] = route
            current_meta[session] = (route.write, attr.learning == "eligible", attr.visibility)

        can_cache = rev_before is not None
        if not can_cache or rev_before != self._watermark_revision or meta_epoch != self._watermark_metadata_epoch:
            self._reset_watermark(rev_before, meta_epoch)
        for stale in set(self._seen_heads) - set(heads):
            self._seen_heads.pop(stale, None)
            self._seen_meta.pop(stale, None)
            self._session_turns.pop(stale, None)

        dirty_heads: dict[str, int] = {}
        ineligible_dirty: list[str] = []
        for session, head in heads.items():
            meta = current_meta[session]
            if can_cache and self._seen_heads.get(session) == head and self._seen_meta.get(session) == meta:
                continue
            if meta[0] is None or not meta[1]:
                ineligible_dirty.append(session)
            else:
                dirty_heads[session] = head

        class _Routes:
            def route(self, session_id: str):
                return routes[session_id]

        collected, rev_after = (await run_bulk_io(lambda: (
            collect(self.catalog, self.projection, self.content, _Routes(), self.sources, dirty_heads),
            self.catalog.prefix_revision(),
        ))) if dirty_heads else ((), rev_before)

        if can_cache and rev_after == rev_before and self.catalog.metadata_epoch == meta_epoch:
            grouped: dict[str, list[Source]] = {session: [] for session in dirty_heads}
            for item in collected:
                grouped[item.session_id].append(item)
            for session in (*dirty_heads, *ineligible_dirty):
                self._seen_heads[session] = heads[session]
                self._seen_meta[session] = current_meta[session]
                self._session_turns[session] = tuple(grouped.get(session, ()))
            merged = [item for session in heads for item in self._session_turns.get(session, ())]
        else:
            self._reset_watermark()
            eligible = {s for s, m in current_meta.items() if m[0] is not None and m[1]}
            merged = list(collected) if dirty_heads.keys() == eligible else list(
                await run_bulk_io(collect, self.catalog, self.projection, self.content, _Routes(), self.sources, heads)
            )
        merged.sort(key=lambda s: (s.timestamp, s.session_id, s.ending_id))
        return tuple(merged), heads

    async def sources_snapshot(self, *, flush_idle: bool = False) -> tuple[Source, ...]:
        async with self._scan_lock:
            return await self._sources_snapshot_locked(flush_idle=flush_idle)

    async def _sources_snapshot_locked(self, *, flush_idle: bool = False) -> tuple[Source, ...]:
        turns, heads = await self._collect_turns_incremental()
        excluded = await run_bulk_io(self.store.forgotten_evidence)
        applied = await run_bulk_io(self.store.applied_turn_users, excluded) if excluded else {}
        direct: list[Source] = []
        safe_turns: list[Source] = []

        def fragment(turn: Source, users: tuple[str, ...]) -> Source:
            rows = [row for row in json.loads(turn.text)
                    if row["role"] == "user" and row["message_id"] in users]
            if {row["message_id"] for row in rows} != set(users):
                raise ValueError("Remaining turn inputs do not match their source")
            # The assistant output may repeat retracted material. Keep its ID
            # for compaction coverage but never send that output to extraction.
            return replace(turn,
                key="turn-fragment:" + digest([turn.key, users]),
                message_ids=tuple(ref for ref in turn.message_ids if ref not in excluded),
                user_ids=users, digest=digest(["turn-fragment-v1", turn.digest, users]),
                text=json.dumps(rows, ensure_ascii=False))

        for turn in turns:
            if not set(turn.user_ids) & excluded:
                direct.append(turn)
                safe_turns.append(turn)
                continue
            remaining = tuple(ref for ref in turn.user_ids if ref not in excluded)
            if not remaining:
                continue
            safe_turns.append(fragment(turn, remaining))
            already: set[str] = set()
            for source_key, users in applied.get((turn.session_id, turn.ending_id), []):
                if source_key.startswith("turn-fragment:") and set(users) <= set(remaining):
                    previous = fragment(turn, users)
                    if previous.key != source_key:
                        raise ValueError("Applied turn fragment identity changed")
                    direct.append(previous)
                    already.update(users)
            pending = tuple(ref for ref in remaining if ref not in already)
            if pending:
                direct.append(fragment(turn, pending))
        covered_users, applied_batches, staged_batches = await run_bulk_io(self.store.learning_coverage, excluded)
        if self.batch_learning and not self.checkpoint_learning:
            open_pairs = await self.catalog.open_input_sources_async()
            open_sessions = frozenset(session_id for session_id, _ in open_pairs)
            plan = plan_batches(
                direct,
                covered_users=covered_users,
                applied_batches=applied_batches,
                staged_batches=staged_batches,
                batch_turns=self.batch_turns,
                idle_flush_seconds=self.idle_flush_seconds,
                max_batch_chars=self.max_chars * 4,
                open_sessions=open_sessions,
                flush_idle=flush_idle,
                now=datetime.now(UTC),
            )
            self.buffered_turns = plan.buffered_turns
            self.next_flush_delay = plan.next_flush_delay
            self._batch_members = plan.members
            return plan.sources
        self.buffered_turns = 0
        self.next_flush_delay = None
        self._batch_members = {}
        retained_direct = apply_batch_coverage(direct, applied_batches=applied_batches)
        checkpoint_turns = tuple(turn for turn in safe_turns if not set(turn.user_ids) & excluded)
        checkpoints = () if self.checkpoint_sources is None else await self.checkpoint_sources(checkpoint_turns, heads)
        return tuple(sorted((*retained_direct, *checkpoints), key=lambda row: (row.timestamp, row.session_id, row.key)))

    async def learn(self, source: Source) -> tuple[str, ...]:
        descriptor = self.embeddings.describe()
        await run_bulk_io(self.store.space, descriptor.identity, descriptor.dimensions, initialize=True)
        draft = await run_bulk_io(self.store.draft, source)
        if draft is None:
            items = await run_bulk_io(self.store.items, source.graph)
            # Only scoped memories enter the extraction prompt.
            cues = "\n".join(row["text"] for row in json.loads(source.text) if row["role"] == "user")
            cue_vector: tuple[float, ...] | None = None
            if items:
                if len(cues) <= self.max_chars:
                    cue_vector = (await self.vectors([cues], bulk=True))[0]
                else:
                    chunks = [cues[i:i + self.max_chars] for i in range(0, len(cues), self.max_chars)]
                    chunk_vectors = await self.vectors(chunks, bulk=True)
                    dim = len(chunk_vectors[0])
                    mean = [sum(vec[j] for vec in chunk_vectors) / len(chunk_vectors) for j in range(dim)]
                    cue_vector = normalized(mean, dim) if any(v != 0.0 for v in mean) else chunk_vectors[0]
            candidate_limit = 20 if source.key.startswith("batch:") else 12
            candidates = tuple(hit.memory for hit in retrieve(items, cues, cue_vector, datetime.fromisoformat(source.timestamp), limit=candidate_limit))
            epoch = await run_bulk_io(self.store.retry_epoch)
            draft, model = await extract(source, candidates, self.models, model_id=self.model_id, retry_epoch=epoch)
            draft = await run_bulk_io(self.store.stage, source, draft, model)
        vectors = await self.vectors([fact.summary for fact in draft.facts], bulk=True) if draft.facts else ()
        return await run_bulk_io(self.store.apply, source, draft, vectors)

    async def set_paused(self, paused: bool, *, request_id: str | None = None,
                         expected_version: int | None = None) -> dict[str, object]:
        try:
            async with self.control_lock:
                return await run_io(self.store.set_paused, paused, request_id or uuid4().hex,
                                    expected_version=expected_version)
        finally:
            # A committed resume remains effective even when its acknowledgement
            # is cancelled; the next admission reads the durable control.
            self.changed.set()

    async def retry_failed(self, *, request_id: str, expected_version: int) -> dict[str, object]:
        sources = await self.sources_snapshot(flush_idle=True)
        try:
            async with self.control_lock:
                receipt = await run_io(self.store.request_retry, request_id, expected_version,
                                       [source.key for source in sources])
                self.errors = await run_io(self.store.failures)
                return receipt
        finally:
            self.changed.set()

    async def has_retry(self) -> bool:
        return bool(await run_bulk_io(self.store.retry_sources))

    def scanned(self, sources: Sequence[Source]) -> None:
        self.last_total = len(sources)
        self.last_source_keys = tuple(source.key for source in sources)
        self.last_scan_at = datetime.now(UTC).isoformat()

    async def _admit(self, source: Source | None = None) -> bool:
        # The durable control and admission are ordered independently of the
        # long model call. A pause can return while an admitted turn settles.
        async with self.control_lock:
            control = await run_bulk_io(self.store.control)
            if control["paused"]:
                return False
            if source is not None:
                self.current_source = source.key
            return True

    async def consume(self, *, limit: int | None = None, retry: bool = False,
                      retry_only: bool = False, flush_idle: bool = False) -> dict[str, object]:
        async with self.learning_lock:
            if not await self._admit():
                return await self.status()
            if retry:
                await run_bulk_io(self.store.retry_epoch, advance=True)
            self.errors = await run_bulk_io(self.store.failures)
            sources = await self.sources_snapshot(flush_idle=flush_idle)
            self.scanned(sources)
            pending_retry = set(await run_bulk_io(self.store.retry_sources))
            for key in pending_retry - set(self.last_source_keys or ()):
                await run_bulk_io(self.store.note_failure, key, "重试轮次已不符合当前学习条件，未调用模型")
                await run_bulk_io(self.store.settle_retry, key)
            self.errors = await run_bulk_io(self.store.failures)
            learned = await run_bulk_io(self.store.learned)
            attempted = 0
            did_split = False

            async def attempt(source: Source, members: tuple[Source, ...] | None) -> bool:
                nonlocal attempted, did_split
                if limit is not None and attempted >= limit:
                    return False
                if not await self._admit(source):
                    return False
                try:
                    attempted += 1
                    await self.learn(source)
                    if source.key in pending_retry:
                        await run_bulk_io(self.store.settle_retry, source.key)
                    return True
                except asyncio.CancelledError:
                    raise
                except (ValueError, RuntimeError, TimeoutError) as error:
                    if (not ModelError.matches(error)
                            and source.key.startswith("batch:")
                            and members is not None and len(members) > 1):
                        did_split = True
                        mid = len(members) // 2
                        for half in (members[:mid], members[mid:]):
                            sub = make_batch_source(half)
                            sub_members = half if len(half) > 1 else None
                            if not await attempt(sub, sub_members):
                                return False
                        if source.key in pending_retry:
                            await run_bulk_io(self.store.settle_retry, source.key)
                        return True
                    self.errors[source.key] = str(error)
                    await run_bulk_io(self.store.note_failure, source.key, str(error))
                    if source.key in pending_retry:
                        await run_bulk_io(self.store.settle_retry, source.key)
                    return not ModelError.matches(error)
                finally:
                    self.current_source = None

            for source in sources:
                if retry_only and source.key not in pending_retry:
                    continue
                if limit is not None and attempted >= limit:
                    break
                previous = learned.get(source.key)
                if previous is not None and previous[0] != source.digest:
                    raise ValueError("Learned source prefix changed; operator verification required")
                if previous is not None and previous[1] == "applied":
                    if source.key in pending_retry:
                        await run_bulk_io(self.store.settle_retry, source.key)
                    continue
                if source.key in self.errors:
                    if source.key in pending_retry:
                        await run_bulk_io(self.store.settle_retry, source.key)
                    continue
                if not await attempt(source, self._batch_members.get(source.key)):
                    break
            if did_split:
                self.scanned(await self.sources_snapshot(flush_idle=flush_idle))
            return await self.status()

    async def audit(self) -> dict[str, object]:
        sources = await self.sources_snapshot()
        self.scanned(sources)
        by_session: dict[str, int] = {}
        for source in sources:
            by_session[source.session_id] = by_session.get(source.session_id, 0) + 1
        return {"eligible_turns": len(sources), "sessions": by_session,
                "source_digests": {source.key: source.digest for source in sources}}

    async def status(self) -> dict[str, object]:
        value = await run_io(self.store.status, self.last_source_keys)
        control = await run_io(self.store.control) if value["initialized"] else {"paused": False, "version": 0}
        return {**value, "eligible_turns": sum(key.startswith(("turn:", "turn-fragment:")) for key in self.last_source_keys or ()),
                "eligible_batches": sum(key.startswith("batch:") for key in self.last_source_keys or ()),
                "eligible_checkpoints": sum(key.startswith("checkpoint:") for key in self.last_source_keys or ()),
                "eligible_sources": self.last_total, "buffered_turns": self.buffered_turns,
                "paused": control["paused"],
                "control_version": control["version"], "auto_learn": self.auto_learn,
                "current_source": self.current_source, "mode": self.mode,
                "batch_learning": self.batch_learning, "batch_turns": self.batch_turns,
                "idle_flush_seconds": self.idle_flush_seconds,
                "checkpoint_learning": self.checkpoint_learning,
                "checkpoint_waiting": self.checkpoint_learning and self.checkpoint_sources is None,
                "strategy": self.queries.strategy, "history_lookup_available": self.history_lookup_available,
                "last_scan_at": self.last_scan_at, "failures": value.get("failures", {})}

    def route(self, session_id: str, *, write: bool = False) -> str:
        route = self.scopes.route(session_id)
        selected = route.write if write else route.read
        if selected is None:
            raise PermissionError("该会话的记忆学习或召回已关闭")
        return selected

    async def recall(self, key: str, session_id: str, query: str, *, limit: int = 8,
                     timestamp: str | None = None, intent: Intent = "context",
                     memory_kind: Kind | None = None, time_filter: str = "") -> dict[str, object]:
        return await self.queries.recall(key, session_id, query, limit=limit, timestamp=timestamp,
                                         intent=intent, memory_kind=memory_kind, time_filter=time_filter)

    async def scopes_for_inspection(self) -> dict[str, object]:
        heads = self.catalog.snapshot_heads()
        groups: dict[str, str] = {}
        for session in sorted(heads):
            if self.catalog.reader(session).deleted:
                continue
            graph = self.scopes.route(session).read
            if graph is not None:
                groups.setdefault(graph, session)
        items = []
        for graph, session in sorted(groups.items(), key=lambda pair: (pair[0] != "default", pair[0])):
            reader = self.catalog.reader(session)
            title = await run_io(lambda: reader.title)
            items.append({"session_id": session, "label": "全局共享记忆" if graph == "default" else
                          "独立范围 · " + (title or session)})
        return {"items": items}

    async def browse(self, request: management.Browse) -> dict[str, object]:
        graph = self.route(request.session_id)
        return await run_io(management.browse, self.store, graph, request)

    async def similar(self, request: management.Similar) -> dict[str, object]:
        return await run_io(management.similar, self.store, self.route(request.session_id), request)

    async def inspect(self, session_id: str, memory_id: str) -> dict[str, object]:
        return await run_io(management.inspect, self.store, self.route(session_id), memory_id)

    async def retract_sources(self, request: SourceRetraction) -> dict[str, object]:
        graph = self.route(request.session_id, write=True)
        actor = self.catalog.reader(request.session_id).get(request.user_message_id)
        if (actor is None or not isinstance(actor.body, Input) or not is_user_input(actor)
                or self.content.legacy_post_commit_effect(actor) == "suppress"):
            raise ValueError("Source retraction requires an eligible real user input")
        targets: list[str] = []
        for source in request.sources:
            if self.route(source.session_id, write=True) != graph:
                raise PermissionError("Source is outside the current memory scope")
            message = self.catalog.reader(source.session_id).get(source.message_id)
            if message is None or not isinstance(message.body, Input) or not is_user_input(message):
                raise ValueError("Source retraction requires existing user messages")
            if message.message_id == actor.message_id:
                raise ValueError("The request cannot retract its own authorization")
            targets.append(message.message_id)
        if len(set(targets)) != len(targets):
            raise ValueError("Source retraction requires distinct message IDs")
        key = "source-retraction:" + request.request_id
        fingerprint = digest(request.model_dump(mode="json"))
        try:
            async with self.learning_lock:
                saved = await run_io(self.store.receipt, key, fingerprint)
                if saved is not None:
                    return saved
                if actor.message_id in await run_io(self.store.retracted_evidence):
                    raise ValueError("A retracted message cannot authorize memory changes")
                return await run_io(source_retraction.retract, self.store, graph, key, fingerprint,
                                    targets, actor.message_id, request.reason)
        finally:
            self.changed.set()

    async def correct(self, request: management.Correction) -> dict[str, object]:
        graph = self.route(request.session_id, write=True)
        reader = self.catalog.reader(request.session_id)
        user = reader.get(request.user_message_id)
        if (user is None or not isinstance(user.body, Input) or not is_user_input(user)
                or self.content.legacy_post_commit_effect(user) == "suppress"):
            raise ValueError("Correction requires an eligible real user input")
        key = "correction:" + request.request_id
        fingerprint = digest(request.model_dump(mode="json"))
        async with self.learning_lock:
            old_receipt = await run_io(self.store.receipt, key, fingerprint)
            if old_receipt is not None:
                return old_receipt
            if user.message_id in await run_io(self.store.retracted_evidence):
                raise ValueError("A retracted message cannot authorize memory changes")
            source = Source(key, graph, request.session_id, user.message_id, user.recorded_at.isoformat(),
                            (user.message_id,), (user.message_id,), fingerprint, "")
            ids = await run_io(self.store.applied, source)
            if ids is None:
                draft = await run_io(self.store.draft, source)
                if draft is None:
                    detail = await run_io(management.inspect, self.store, graph, request.memory_id)
                    if detail["status"] != "active" or detail["fact_version"] != request.expected_fact_version:
                        raise ValueError("Memory changed; inspect the current version before correcting")
                    old = Fact.model_validate(detail["fact"])
                    updated = old.model_copy(update={
                        "summary": request.summary, "happened_at": old.happened_at if request.happened_at is None else request.happened_at,
                        "emotional_weight": old.emotional_weight if request.emotional_weight is None else request.emotional_weight,
                        "category": old.category if request.category is None else request.category,
                        "steps": old.steps if request.steps is None else request.steps,
                        "tool_requirement": old.tool_requirement if request.tool_requirement is None else request.tool_requirement,
                        "evidence_ids": (user.message_id,),
                    })
                    fact = Fact.model_validate(updated.model_dump())
                    draft = check(Draft(facts=(fact,), retract=(Retraction(
                        memory_id=request.memory_id, evidence_ids=(user.message_id,),
                        reason=request.reason, replacement_index=0),)), source,
                        await run_io(self.store.items, graph))
                    descriptor = self.embeddings.describe()
                    await run_io(self.store.space, descriptor.identity, descriptor.dimensions, initialize=True)
                    draft = await run_io(self.store.stage, source, draft, "explicit-user-correction")
                vectors = await self.vectors([value.summary for value in draft.facts])
                ids = await run_io(self.store.apply, source, draft, vectors)
            return await run_io(self.store.save_receipt, key, fingerprint, {
                "text": "已保存新版本并保留旧记忆与来源。", "memory_ids": list(ids),
                "previous_ids": [request.memory_id],
            })

    async def merge(self, request: management.Merge) -> dict[str, object]:
        graph = self.route(request.session_id, write=True)
        user = self.catalog.reader(request.session_id).get(request.user_message_id)
        if (user is None or not isinstance(user.body, Input) or not is_user_input(user)
                or self.content.legacy_post_commit_effect(user) == "suppress"):
            raise ValueError("Merge requires an eligible real user input")
        ids = tuple(dict.fromkeys(request.memory_ids))
        if len(ids) != len(request.memory_ids) or set(ids) != set(request.expected_fact_versions):
            raise ValueError("Merge requires distinct IDs and every expected version")
        key, fingerprint = "merge:" + request.request_id, digest(request.model_dump(mode="json"))
        async with self.learning_lock:
            previous = await run_io(self.store.receipt, key, fingerprint)
            if previous is not None:
                return previous
            if user.message_id in await run_io(self.store.retracted_evidence):
                raise ValueError("A retracted message cannot authorize memory changes")
            source = Source(key, graph, request.session_id, user.message_id, user.recorded_at.isoformat(),
                            (user.message_id,), (user.message_id,), fingerprint, "")
            result = await run_io(self.store.applied, source)
            if result is None:
                draft = await run_io(self.store.draft, source)
                if draft is None:
                    active = {item.id: item for item in await run_io(self.store.items, graph)}
                    if any(identity not in active for identity in ids):
                        raise ValueError("Merge target is not active in this scope")
                    memories = [active[identity] for identity in ids]
                    for identity in ids:
                        detail = await run_io(management.inspect, self.store, graph, identity)
                        if detail["fact_version"] != request.expected_fact_versions[identity]:
                            raise ValueError("Merge target changed; inspect it again")
                    facts = [item.fact for item in memories]
                    tool = facts[0].tool_requirement.strip()
                    if not tool or any(fact.kind != "procedure" or fact.tool_requirement.strip() != tool for fact in facts):
                        raise ValueError("Only procedures with the same explicit tool requirement may merge")
                    if any(cosine(memories[0].vector, item.vector) < .70 for item in memories[1:]):
                        raise ValueError("Procedure candidates are not sufficiently related")
                    schemas = [build_procedure_rule_schema(fact.summary, fact.tool_requirement, list(fact.steps)) for fact in facts]
                    if any(procedure_rules_conflict(left, right) for i, left in enumerate(schemas) for right in schemas[i + 1:]):
                        raise ValueError("Conflicting procedure rules cannot merge")
                    evidence = tuple(dict.fromkeys([*(ref for fact in facts for ref in fact.evidence_ids), user.message_id]))
                    combined = Fact(kind="procedure", summary="；".join(dict.fromkeys(fact.summary for fact in facts)),
                                    tool_requirement=tool,
                                    steps=tuple(dict.fromkeys(step for fact in facts for step in fact.steps)),
                                    emotional_weight=max(fact.emotional_weight for fact in facts),
                                    evidence_ids=evidence)
                    # Existing evidence remains attached; old rows remain as superseded versions.
                    draft = Draft(facts=(combined,), retract=tuple(Retraction(
                        memory_id=identity, evidence_ids=(user.message_id,), reason=request.reason,
                        replacement_index=0) for identity in ids))
                    descriptor = self.embeddings.describe()
                    await run_io(self.store.space, descriptor.identity, descriptor.dimensions, initialize=True)
                    draft = await run_io(self.store.stage, source, draft, "explicit-user-procedure-merge")
                vectors = await self.vectors([fact.summary for fact in draft.facts])
                result = await run_io(self.store.apply, source, draft, vectors)
            return await run_io(self.store.save_receipt, key, fingerprint, {
                "text": "已合并兼容流程，旧版本和全部出处继续保留。",
                "memory_ids": list(result), "previous_ids": list(ids),
            })

    async def prepare(self, snapshot: tuple[Message, ...], source: str) -> Mapping[str, object]:
        turns = self.projection.project(snapshot, source)
        if not turns or turns[-1].status != "open":
            return {}
        by_id = {message.message_id: message for message in snapshot}
        inputs = [by_id[key] for key in turns[-1].message_ids
                  if isinstance(by_id[key].body, Input) and is_user_input(by_id[key])]
        if not inputs or not text(inputs[-1]).strip():
            return {}
        newest = inputs[-1]
        if self.scopes.route(newest.session_id).read is None:
            return {}
        result = await self.recall("context:" + newest.message_id, newest.session_id, text(newest),
                                   timestamp=newest.recorded_at.isoformat())
        reminders = []
        if self.history_lookup_available:
            reminders.append({"name": "memory-history-guidance", "priority": 350,
                              "text": "涉及用户历史事实时先参考长期记忆；证据不足可使用 search_messages，具体数值、日期、实体和最新状态可用 fetch_messages 核对原文。区分用户陈述与助手回答；找不到充分证据时说明不确定，不假定每个问题都有答案。工具可用性仍以本轮授权为准。"})
        if result["text"]:
            reminders.append({"name": "memory:" + newest.message_id, "text": result["text"], "priority": 400})
        if result.get("degraded"):
            reminders.append({"name": "status", "text": str(result["degraded"]), "priority": 300})
        references = result["references"]
        if not isinstance(references, (list, tuple)) or any(not isinstance(key, str) for key in references):
            raise ValueError("Corrupt recall references")
        return {"reminders": tuple(reminders),
                "references": tuple({"ref": key, "resolved_ref": key} for key in references)}
