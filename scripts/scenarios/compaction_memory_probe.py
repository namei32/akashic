#!/usr/bin/env python3
"""真实入口验证 compaction v4（边界+空洞+防非破坏篡改）与 default_memory（0171 默认关 HyDE+持久化召回）。"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
import json
from pathlib import Path
import sys
import tempfile
from typing import cast

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


class _ForbidChatModels:
    """断言 default_memory 默认配置 recall(intent='answer') 不触发聊天模型调用（0171）。"""

    def execution(
        self,
        *,
        model_id: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AbstractAsyncContextManager[object]:
        _ = model_id, reasoning_effort
        raise AssertionError("default recall 不得调用聊天模型")

    def independent_execution(
        self,
        *,
        model_id: str | None = None,
        reasoning_effort: str | None = None,
    ) -> AbstractAsyncContextManager[object]:
        _ = model_id, reasoning_effort
        raise AssertionError("default recall 不得调用聊天模型")

    async def resolve(self, use: object, choice: object, session: object = None) -> object:
        _ = use, choice, session
        raise AssertionError("default recall 不得解析模型配置")


async def _deterministic_vectors(texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
    vectors: list[tuple[float, ...]] = []
    for text in texts:
        if "羽毛球" in text:
            vectors.append((0.0, 1.0, 0.0, 0.0))
        else:
            vectors.append((1.0, 0.0, 0.0, 0.0))
    return tuple(vectors)


async def _run_compaction_suite(ws: Path, results: dict[str, bool]) -> dict[str, object]:
    from plugins.compaction.records import SummaryRecord, SummaryRecords
    from plugins.content.plugin import check_text
    from plugins.context.contract import SummaryCoverage, extend_coverage
    from plugins.ledger.contract import ContentPart, Input, MessageConflict, Output
    from plugins.ledger.log import MessageLog
    from scripts.workspace_audit import audit_transition, capture_snapshot

    db_path = ws / "sessions.db"
    log = MessageLog(db_path)
    try:
        conv_in = log.writer("s1", author="user", source="conversation", body_types=(Input,), content={"text": check_text})
        conv_out = log.writer("s1", author="assistant", source="conversation", body_types=(Output,), content={"text": check_text})
        auto_in = log.writer("s1", author="automation", source="automation", body_types=(Input,), content={"text": check_text})

        conv_in.append("m0", Input((ContentPart("text", "第0轮问题"),)))
        conv_out.append("m1", Output((ContentPart("text", "第0轮回答"),), "complete"))
        conv_in.append("m2", Input((ContentPart("text", "第1轮问题"),)))
        conv_out.append("m3", Output((ContentPart("text", "第1轮回答"),), "complete"))
        auto_in.append("m4", Input((ContentPart("text", "后台事件插队（暂未结算进一代）"),)))
        conv_in.append("m5", Input((ContentPart("text", "第2轮问题"),)))
        conv_out.append("m6", Output((ContentPart("text", "第2轮回答"),), "complete"))
        conv_in.append("m7", Input((ContentPart("text", "第3轮问题"),)))
    finally:
        log.close()

    before_snap = capture_snapshot(ws)
    log = MessageLog(db_path)
    try:
        reader = log.reader("s1")
        records = SummaryRecords(log.owner("compaction"))

        # 1. Gen 1 覆盖 m0,m1,m2,m3,m5，将未选入的 m4(seq=4) 记为空洞
        rows1 = reader.seq_ids(after_seq=-1, through_seq=5)
        cov1 = extend_coverage(None, rows1, ("m0", "m1", "m2", "m3", "m5"))
        assert cov1.through_seq == 5 and cov1.holes == (4,) and cov1.count == 5 and cov1.window_after == 3, cov1

        rec1 = SummaryRecord(
            reference="sum-gen1",
            session_id="s1",
            generation=1,
            parent=None,
            content="## Goal\nGen1 summary",
            through_seq=cov1.through_seq,
            anchor=cov1.anchor,
            count=cov1.count,
            holes=cov1.holes,
            summary_message_ids=("m0", "m1", "m2", "m3", "m5"),
            model_call_ids=("call-1",),
            trigger="soft_limit",
            context_window=32000,
            max_output_tokens=4096,
            keep_recent_tokens=4000,
            tokens_before=12000,
            tokens_after=1500,
        )
        assert await records.publish(rec1, reader, parent=None) == rec1
        assert records.head("s1") == rec1

        # 幂等重放、同出处内容漂移拒绝与过期 parent 冲突
        assert await records.publish(rec1, reader, parent=None) == rec1
        drifted = rec1.model_copy(update={"content": "## Goal\nDrifted"})
        try:
            _ = await records.publish(drifted, reader, parent=None)
            raise AssertionError("同出处内容漂移未被拒绝")
        except ValueError:
            pass
        stale_race = rec1.model_copy(update={"reference": "sum-gen1-race"})
        try:
            _ = await records.publish(stale_race, reader, parent=None)
            raise AssertionError("过期 parent 竞争未被拒绝")
        except MessageConflict:
            pass
        results["compaction_v4_gen1_hole_and_conflicts"] = True

        # 2. Gen 2 补齐空洞 m4 并推进边界到 seq=7
        rows2 = reader.seq_ids(after_seq=cov1.window_after, through_seq=7)
        cov2 = extend_coverage(cov1, rows2, ("m4", "m6", "m7"))
        assert cov2.through_seq == 7 and cov2.holes == () and cov2.count == 8 and cov2.window_after == 7, cov2
        assert cov2.extends(cov1) is True

        rec2 = SummaryRecord(
            reference="sum-gen2",
            session_id="s1",
            generation=2,
            parent=rec1.reference,
            content="## Goal\nGen2 summary",
            through_seq=cov2.through_seq,
            anchor=cov2.anchor,
            count=cov2.count,
            holes=cov2.holes,
            summary_message_ids=("m4", "m6", "m7"),
            model_call_ids=("call-2",),
            trigger="soft_limit",
            context_window=32000,
            max_output_tokens=4096,
            keep_recent_tokens=4000,
            tokens_before=15000,
            tokens_after=1800,
        )
        assert await records.publish(rec2, reader, parent=rec1) == rec2
        assert records.head("s1") == rec2
        assert SummaryCoverage(through_seq=5, anchor="m5", count=5, holes=()).extends(cov2) is False
        results["compaction_v4_gen2_close_hole_and_monotonic"] = True
    finally:
        log.close()

    # 3. 重开账本核对原文未损 + workspace_audit 前后零违规
    reopened = MessageLog(db_path)
    try:
        msgs = reopened.reader("s1").snapshot()
        assert [m.message_id for m in msgs] == [f"m{i}" for i in range(8)], msgs
        assert [m.seq for m in msgs] == list(range(8)), msgs
        head = SummaryRecords(reopened.owner("compaction")).head("s1")
        assert head is not None and head.reference == "sum-gen2" and head.count == 8, head
    finally:
        reopened.close()

    audit_report = audit_transition(before_snap, capture_snapshot(ws), expect_clean_shutdown=True)
    assert audit_report["ok"] is True and not audit_report["violations"], audit_report
    results["compaction_nondestructive_ledger_audit"] = True
    return before_snap


async def _run_default_memory_suite(ws: Path, before_snap: dict[str, object], results: dict[str, bool]) -> None:
    from plugins.default_memory.classic import RetrievalConfig
    from plugins.default_memory.plugin import Config
    from plugins.default_memory.query import Queries
    from plugins.default_memory.schema import Draft, Fact, Source
    from plugins.default_memory.scopes import ScopeRoutes
    from plugins.default_memory.store import Store
    from plugins.ledger.log import MessageCatalog, MessageLog
    from plugins.models.contract import ChatModels
    from scripts.workspace_audit import audit_transition, capture_snapshot

    # 1. ADR 0171 默认关闭 HyDE
    cfg = Config()
    assert cfg.hyde_enabled is False, cfg
    results["default_memory_hyde_disabled_by_default"] = True

    db_file = ws / "memory" / "default-v2.db"
    store = Store(db_file)
    store.initialize()
    store.space("probe-embed:v1", 4, initialize=True)

    source = Source(
        key="turn:s1:m3",
        graph="default",
        session_id="s1",
        ending_id="m3",
        timestamp="2026-12-12T10:00:00+00:00",
        message_ids=("m0", "m1", "m2", "m3"),
        user_ids=("m0", "m2"),
        digest="probe-digest-1",
        text="用户喜欢深色纸感主题，每周三晚上打羽毛球。",
    )
    draft = Draft(
        facts=(
            Fact(kind="preference", summary="用户偏好深色纸感主题", evidence_ids=("m0",)),
            Fact(kind="event", summary="用户每周三晚上打羽毛球", happened_at="2026-12-09", evidence_ids=("m2",)),
        ),
    )
    _ = store.stage(source, draft, model="probe-extract")
    ids = store.apply(source, draft, ((1.0, 0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0)))
    assert len(ids) == 2, ids

    log = MessageLog(ws / "sessions.db")
    try:
        scopes = ScopeRoutes(MessageCatalog(log), {})
        queries = Queries(
            store,
            scopes,
            cast(ChatModels, _ForbidChatModels()),
            _deterministic_vectors,
            max_chars=4000,
            strategy="classic",
            config=RetrievalConfig(),
            model_id=None,
            hyde_enabled=cfg.hyde_enabled,
            hyde_timeout=cfg.hyde_timeout,
        )
        res = await queries.recall("probe-recall-theme", "s1", "用户偏好什么主题？", limit=5, intent="answer")
        assert res["hypotheses"] == [], res
        assert "用户偏好深色纸感主题" in str(res["text"]), res
        # 幂等回执复读
        res2 = await queries.recall("probe-recall-theme", "s1", "用户偏好什么主题？", limit=5, intent="answer")
        assert res2 == res, (res2, res)
        results["default_memory_answer_recall_no_llm"] = True
    finally:
        log.close()

    # 2. 重开持久库 + 验证 sessions.db 零篡改
    reopened_store = Store(db_file)
    reopened_store.initialize()
    persisted = reopened_store.items("default")
    assert {item.fact.summary for item in persisted} == {"用户偏好深色纸感主题", "用户每周三晚上打羽毛球"}, persisted
    audit_report = audit_transition(before_snap, capture_snapshot(ws), expect_clean_shutdown=True)
    assert audit_report["ok"] is True and not audit_report["violations"], audit_report
    results["default_memory_persists_and_keeps_ledger_intact"] = True


async def main() -> None:
    results: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="akashic-compaction-memory-probe-") as td:
        ws = Path(td)
        before_snap = await _run_compaction_suite(ws, results)
        await _run_default_memory_suite(ws, before_snap, results)
    assert len(results) == 6 and all(results.values()), results
    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
