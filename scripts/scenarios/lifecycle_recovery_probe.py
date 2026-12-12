#!/usr/bin/env python3
"""夜间/发布候选全生命周期与恢复探针：真实安装制品、旧库 Yoyo 升级、SIGKILL 恢复、派生向量重建、滚动备份还原。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import cast

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def _sha256_ledger_rows(db_path: Path) -> str:
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
        rows = conn.execute("SELECT seq, id, author, source, body FROM messages ORDER BY seq").fetchall()
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _probe_pkg_and_snapshot(root_dir: Path) -> bool:
    """用真实打包裸仓 + install_git_plugin + pkg_main list + capability_snapshot diff 验证制品链。"""
    from agent.plugins.install import install_git_plugin
    from agent.plugins.packages import pkg_main
    from scripts.pkg_fixture_repo import ensure_bare_repo, release_plugin

    bare_repo = root_dir / "release-fixture.git"
    ensure_bare_repo(bare_repo)
    rel = release_plugin(ROOT, "HEAD", "plugins", "files", bare_repo, generated_root=None)
    assert rel["name"] == "files" and rel["branch"] == "release/files", rel

    ws, home, cfg = root_dir / "pkg_ws", root_dir / "pkg_home", root_dir / "pkg_config.toml"
    ws.mkdir(parents=True)
    home.mkdir(parents=True)
    cfg.write_text(f'[runtime]\nworkspace = "{ws}"\n', encoding="utf-8")

    installed = install_git_plugin(
        workspace=ws,
        source=str(bare_repo),
        marketplace="release",
        ref_name="release/files",
        plugins_home=home,
    )
    assert installed.plugin_name == "files" and installed.marketplace == "release" and installed.installed_path.is_dir(), installed

    # 验证 pkg list --json 可读取已装包事实，capability_snapshot diff 支持 --ignore-source/--ignore-build
    list_proc = subprocess.run(
        [sys.executable, "-c", (
            "import sys; sys.path.insert(0, %r); from pathlib import Path; "
            "from agent.plugins.packages import pkg_main; "
            "raise SystemExit(pkg_main(['list', '--repo', %r, '--json'], workspace=Path(%r), config_path=Path(%r)))"
        ) % (str(ROOT), str(bare_repo), str(ws), str(cfg))],
        env={**os.environ, "HOME": str(home), "AKASHIC_PLUGIN_HOME": str(home)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _ = pkg_main  # 确保静态类型引用一致
    assert list_proc.returncode == 0, list_proc.stderr
    rows = cast(list[dict[str, object]], json.loads(list_proc.stdout))
    assert any(item.get("plugin_id") == "files@release" for item in rows), rows

    base_sections: dict[str, object] = {
        **{k: [] for k in ("commands", "ui_slots", "dashboards", "settings_forms", "skills", "rpc_methods", "documents")},
        "preset": "base",
        "plugins": [{"id": "files@builtin", "source": "builtin"}],
        "tools": [{"name": "read_file", "owner": "files@builtin"}],
        "web_modules": [{"owner": "shell-ui@builtin", "module_sha256": "1" * 64, "contract_digests": {"a": "b"}}],
    }
    snap_a = dict(base_sections)
    snap_b = {
        **base_sections,
        "plugins": [{"id": "files@release", "source": "extra"}],
        "tools": [{"name": "read_file", "owner": "files@release"}],
        "web_modules": [{"owner": "shell-ui@release", "module_sha256": "2" * 64, "contract_digests": {"a": "b"}}],
    }
    snap_broken = {**snap_b, "tools": []}
    p_a, p_b, p_broken = root_dir / "snap_a.json", root_dir / "snap_b.json", root_dir / "snap_broken.json"
    for p, obj in ((p_a, snap_a), (p_b, snap_b), (p_broken, snap_broken)):
        p.write_text(json.dumps(obj), encoding="utf-8")

    def run_diff(right: Path) -> int:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "capability_snapshot.py"), "diff", str(p_a), str(right),
             "--ignore-source", "--ignore-build"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ).returncode

    return run_diff(p_b) == 0 and run_diff(p_broken) == 1


def _probe_old_db_yoyo_upgrade(root_dir: Path) -> bool:
    """构造旧 schema sessions.db 与旧行，验证 MigrationRunner 真实推进并保留旧数据且二次幂等。"""
    from agent.migrations.runner import MigrationRunner
    from agent.plugins.source_resolver import ResolvedPluginSource
    from agent.plugins.static_manifest import load_static_plugin_manifest
    from plugins.ledger.log import MessageLog, _OLD_MESSAGE_SCHEMA, _OLD_SESSION_SCHEMA, _SESSION_ATTRIBUTES_COLUMN

    ws, home, cfg = root_dir / "yoyo_ws", root_dir / "yoyo_home", root_dir / "yoyo_config.toml"
    ws.mkdir(parents=True)
    home.mkdir(parents=True)
    cfg.write_text(f'[runtime]\nworkspace = "{ws}"\n', encoding="utf-8")

    # 1. 创建仅含旧 schema 的 sessions.db（缺 deleted_at/title、prefix_revision 与索引）
    db_path = ws / "sessions.db"
    old_session_sql = _OLD_SESSION_SCHEMA.rstrip()[:-2] + ",\n    " + _SESSION_ATTRIBUTES_COLUMN + "\n);"
    old_body = json.dumps({"kind": "input", "parts": [{"kind": "text", "value": "历史旧库消息"}]})
    with closing(sqlite3.connect(db_path)) as conn, conn:
        _ = conn.execute(old_session_sql)
        _ = conn.execute(_OLD_MESSAGE_SCHEMA)
        _ = conn.execute(
            "INSERT INTO sessions (key, created_at, updated_at, metadata, next_seq) VALUES (?, ?, ?, ?, ?)",
            ("s-legacy", "2026-08-01T00:00:00Z", "2026-08-01T00:00:00Z", None, 1),
        )
        _ = conn.execute(
            "INSERT INTO messages (id, session_key, seq, ts, author, source, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("m-legacy-0", "s-legacy", 0, "2026-08-01T00:00:00Z", "user", "conversation", old_body),
        )

    ledger_root = ROOT / "plugins" / "ledger"
    ledger_source = ResolvedPluginSource(ledger_root, "builtin", "", "ledger", load_static_plugin_manifest(ledger_root))
    runner = MigrationRunner(repo_root=ROOT, config_path=cfg, workspace=ws, plugins_home=home, fixed_sources=(ledger_source,))
    first = runner.run()
    second = runner.run()

    log = MessageLog(db_path)
    try:
        msg = log.reader("s-legacy").get("m-legacy-0")
        with closing(sqlite3.connect(db_path)) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    finally:
        log.close()

    return (
        first.state == "migrated"
        and len(first.migrations) > 0
        and second.state == "current"
        and second.migrations == ()
        and (ws / "migrations.sqlite3").is_file()
        and {"attributes", "deleted_at", "title"} <= cols
        and msg is not None
        and msg.message_id == "m-legacy-0"
    )


async def _sigkill_worker(db_path: Path, sentinel_path: Path, message_id: str) -> int:
    """子进程：把非幂等发送推进到 phase=started 并标记哨兵，随后阻塞等待真实 SIGKILL。"""
    from agent.plugin_composition.tasks import Tasks
    from plugins.content.plugin import check_text
    from plugins.delivery.api import Sink
    from plugins.delivery.contract import Receipt as ContractReceipt, Sender
    from plugins.delivery.execution import Deliveries
    from plugins.delivery.records import DeliveryRecords
    from plugins.ledger.contract import ContentPart, Message, Output
    from plugins.ledger.log import MessageCatalog, MessageLog

    log = MessageLog(db_path)
    writer = log.writer("s-kill", author="assistant", source="conversation", body_types=(Output,), content={"text": check_text})
    message = await asyncio.to_thread(writer.append, message_id, Output((ContentPart("text", "SIGKILL 前待投递"),), "complete"))
    records = DeliveryRecords(log.owner("delivery"), recovery_owner="probe")

    class _HangingSender:
        @property
        def idempotent(self) -> bool:
            return False

        async def send(self, key: str, address: str, message: Message) -> ContractReceipt:
            _ = key, address, message
            await asyncio.to_thread(sentinel_path.write_text, "started", "utf-8")
            await asyncio.Future()
            raise AssertionError("unreachable")

        async def query(self, key: str, address: str) -> ContractReceipt | None:
            _ = key, address
            return None

    @asynccontextmanager
    async def _open_sender(binding_id: str) -> AsyncIterator[Sender]:
        _ = binding_id
        yield _HangingSender()

    deliveries = Deliveries(records, MessageCatalog(log), Tasks(), _open_sender, task_key="probe")
    reader = log.reader("s-kill")
    _ = await deliveries.prepare_async(reader, message, (Sink(name="stub", binding_id="b1", address="addr-1"),))
    _ = await deliveries.send(message_id, "stub")
    return 0


async def _probe_sigkill_delivery_recovery(root_dir: Path) -> bool:
    """真实 SIGKILL 杀掉正在发送的子进程，验证重启后不自动重发并能凭 query 结算。"""
    from agent.plugin_composition.tasks import Tasks
    from plugins.content.plugin import check_text
    from plugins.delivery.api import Receipt, Sink
    from plugins.delivery.contract import Receipt as ContractReceipt, Sender
    from plugins.delivery.execution import Deliveries
    from plugins.delivery.records import DeliveryRecords
    from plugins.ledger.contract import ContentPart, Message, Output
    from plugins.ledger.log import MessageCatalog, MessageLog

    db_path = root_dir / "delivery_sessions.db"
    sentinel_path = root_dir / "delivery.started"
    # 先用 MessageLog 初始化完整表结构
    await asyncio.to_thread(lambda: MessageLog(db_path).close())

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        __file__,
        "--sigkill-worker",
        str(db_path),
        str(sentinel_path),
        "m-kill",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    deadline = time.monotonic() + 15.0
    while not sentinel_path.exists():
        if time.monotonic() >= deadline or proc.returncode is not None:
            out, err = await proc.communicate()
            raise RuntimeError(f"SIGKILL worker 未就绪 rc={proc.returncode} out={out!r} err={err!r}")
        await asyncio.sleep(0.05)

    os.kill(proc.pid, signal.SIGKILL)
    rc = await proc.wait()

    # 重开账本：验证 m-kill（无回执）落 failed 且不重发；同时验证 m-queried 凭 query 收敛 delivered
    log = MessageLog(db_path)
    try:
        send_calls: list[str] = []
        queried_result: dict[str, Receipt | None] = {"m-kill": None, "m-queried": Receipt(status="delivered", provider_ids=("ext-1",))}

        class _RecoverySender:
            @property
            def idempotent(self) -> bool:
                return False

            async def send(self, key: str, address: str, message: Message) -> ContractReceipt:
                _ = address, message
                send_calls.append(key)
                raise AssertionError(f"禁止自动重发未知发送: {key}")

            async def query(self, key: str, address: str) -> ContractReceipt | None:
                _ = address
                return next((val for mid, val in queried_result.items() if mid in key), None)

        @asynccontextmanager
        async def _open_sender(binding_id: str) -> AsyncIterator[Sender]:
            _ = binding_id
            yield _RecoverySender()

        records = DeliveryRecords(log.owner("delivery"), recovery_owner="probe")
        deliveries = Deliveries(records, MessageCatalog(log), Tasks(), _open_sender, task_key="probe")
        kill_receipt = await deliveries.send("m-kill", "stub")

        # 构造另一条在 crashed 期间持久化为 started 但外部实际已送达的消息
        writer = log.writer("s-kill", author="assistant", source="conversation", body_types=(Output,), content={"text": check_text})
        q_msg = await asyncio.to_thread(writer.append, "m-queried", Output((ContentPart("text", "外部已送达消息"),), "complete"))
        sink = Sink(name="stub", binding_id="b1", address="addr-1")
        _ = await deliveries.prepare_async(log.reader("s-kill"), q_msg, (sink,))
        row, delivery = records.read("m-queried", "stub")
        _ = await records.save_async("m-queried", row, delivery.model_copy(update={"phase": "started"}))
        query_receipt = await deliveries.send("m-queried", "stub")

        return (
            rc == -signal.SIGKILL
            and kill_receipt.status == "failed"
            and kill_receipt.error is not None
            and "不自动重发" in kill_receipt.error
            and query_receipt.status == "delivered"
            and query_receipt.provider_ids == ("ext-1",)
            and send_calls == []
        )
    finally:
        log.close()


def _probe_derived_vector_rebuild(root_dir: Path) -> bool:
    """删除派生向量库 sessions-derived.db 后从权威账本 sessions.db 重建向量，源消息保持不变。"""
    from plugins.content.plugin import check_text
    from plugins.ledger.contract import ContentPart, Input, Message, Output
    from plugins.ledger.embedding_store import MessageEmbeddings
    from plugins.ledger.log import MessageLog

    ws = root_dir / "vec_ws"
    ws.mkdir()
    db_path = ws / "sessions.db"
    derived_path = ws / "sessions-derived.db"

    def embed(msg: Message) -> tuple[float, ...]:
        text = "".join(str(p.value) for p in getattr(msg.body, "parts", ()) if getattr(p, "kind", "") == "text")
        return (1.0, 0.0, 0.0, 0.0) if "咖啡" in text else (0.0, 1.0, 0.0, 0.0)

    def extract(msg: Message) -> str:
        return "".join(str(p.value) for p in getattr(msg.body, "parts", ()) if getattr(p, "kind", "") == "text")

    log = MessageLog(db_path)
    try:
        u_writer = log.writer("s-vec", author="user", source="conversation", body_types=(Input,), content={"text": check_text})
        a_writer = log.writer("s-vec", author="assistant", source="conversation", body_types=(Output,), content={"text": check_text})
        m0 = u_writer.append("v0", Input((ContentPart("text", "我喜欢手冲咖啡"),)))
        m1 = a_writer.append("v1", Output((ContentPart("text", "已记下偏好"),), "complete"))
        before_digest = _sha256_ledger_rows(db_path)

        emb = MessageEmbeddings(log, derived_path)
        rec = emb.bind(extract)
        rec.save(m0, model="embed-local", embedding=embed(m0))
        rec.save(m1, model="embed-local", embedding=embed(m1))
        assert rec.read(m0, model="embed-local", dimension=4) == (1.0, 0.0, 0.0, 0.0)
        emb.close()

        # 模拟派生库彻底丢失
        for victim in (derived_path, derived_path.with_name(derived_path.name + "-wal"), derived_path.with_name(derived_path.name + "-shm")):
            victim.unlink(missing_ok=True)
        assert not derived_path.exists()

        rebuilt = MessageEmbeddings(log, derived_path)
        rec2 = rebuilt.bind(extract)
        reader = log.reader("s-vec")
        page = reader.read_tail(limit=10)
        missing_count = sum(1 for item in page.messages if rec2.read(item, model="embed-local", dimension=4) is None)
        for item in page.messages:
            if rec2.read(item, model="embed-local", dimension=4) is None:
                rec2.save(item, model="embed-local", embedding=embed(item))
        restored_v0 = rec2.read(m0, model="embed-local", dimension=4)
        restored_v1 = rec2.read(m1, model="embed-local", dimension=4)
        rebuilt.close()
        after_digest = _sha256_ledger_rows(db_path)
        return (
            missing_count == 2
            and restored_v0 == (1.0, 0.0, 0.0, 0.0)
            and restored_v1 == (0.0, 1.0, 0.0, 0.0)
            and before_digest == after_digest
        )
    finally:
        log.close()


def _probe_rolling_backup_and_restore(root_dir: Path) -> bool:
    """运行 rolling_backup.py 3 次核验 retention=2、manifest SHA-256 及毁损后完整恢复。"""
    from plugins.content.plugin import check_text
    from plugins.ledger.contract import ContentPart, Input
    from plugins.ledger.log import MessageLog

    live = root_dir / "live_ws"
    (live / "memory").mkdir(parents=True)
    db_path = live / "sessions.db"
    cfg_path = live / "config.toml"
    mem_path = live / "memory" / "MEMORY.md"
    cfg_path.write_text('[runtime]\nworkspace = "live"\n', encoding="utf-8")
    mem_path.write_text("- 长期偏好：必须通过真实备份演练\n", encoding="utf-8")

    log = MessageLog(db_path)
    try:
        u_writer = log.writer("s-bak", author="user", source="conversation", body_types=(Input,), content={"text": check_text})
        _ = u_writer.append("b0", Input((ContentPart("text", "需要保留的关键账本消息"),)))
        expected_digest = _sha256_ledger_rows(db_path)
    finally:
        log.close()

    backups = root_dir / "backups"
    cmd = [
        sys.executable, str(ROOT / "scripts" / "rolling_backup.py"),
        "--sqlite", f"sessions.db={db_path}",
        "--file", f"config.toml={cfg_path}",
        "--directory", f"memory={live / 'memory'}",
        "--destination", str(backups),
        "--retention", "2",
    ]
    for _ in range(3):
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert proc.returncode == 0, proc.stderr

    snapshots = sorted(p for p in backups.iterdir() if p.is_dir() and p.name.startswith("snapshot-"))
    assert len(snapshots) == 2, [p.name for p in snapshots]
    latest = snapshots[-1]
    manifest = cast(dict[str, object], json.loads((latest / "manifest.json").read_text(encoding="utf-8")))
    files_meta = cast(dict[str, dict[str, object]], manifest["files"])
    db_sha = hashlib.sha256((latest / "sessions.db").read_bytes()).hexdigest()
    assert files_meta["sessions.db"]["sha256"] == db_sha

    # 模拟在线数据毁损，再从最新快照恢复至新目录并核对 PRAGMA integrity_check 与消息行
    db_path.write_bytes(b"corrupted")
    mem_path.unlink()
    restored = root_dir / "restored_ws"
    restored.mkdir()
    _ = shutil.copy2(latest / "sessions.db", restored / "sessions.db")
    _ = shutil.copy2(latest / "config.toml", restored / "config.toml")
    _ = shutil.copytree(latest / "memory", restored / "memory")
    with closing(sqlite3.connect(restored / "sessions.db")) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()
    return (
        integrity is not None
        and integrity[0] == "ok"
        and _sha256_ledger_rows(restored / "sessions.db") == expected_digest
        and (restored / "memory" / "MEMORY.md").read_text(encoding="utf-8").startswith("- 长期偏好：")
    )


async def run_all() -> dict[str, object]:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="akashic-lifecycle-") as td:
        root_dir = Path(td)
        results: dict[str, bool] = {
            "distribution_pkg_install_and_capability_snapshot": await asyncio.to_thread(_probe_pkg_and_snapshot, root_dir),
            "old_db_yoyo_migration_upgrade": await asyncio.to_thread(_probe_old_db_yoyo_upgrade, root_dir),
            "sigkill_uncertain_delivery_recovery": await _probe_sigkill_delivery_recovery(root_dir),
            "derived_vector_loss_and_rebuild": await asyncio.to_thread(_probe_derived_vector_rebuild, root_dir),
            "rolling_backup_and_restore_smoke": await asyncio.to_thread(_probe_rolling_backup_and_restore, root_dir),
        }
    return {
        "checks": results,
        "all_passed": len(results) == 5 and all(results.values()),
        "elapsed_s": round(time.monotonic() - started, 3),
    }


def main() -> int:
    if len(sys.argv) == 5 and sys.argv[1] == "--sigkill-worker":
        return asyncio.run(_sigkill_worker(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]))
    report = asyncio.run(run_all())
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
