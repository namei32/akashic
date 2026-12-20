#!/usr/bin/env python3
"""隔离 Akashic workspace 前后状态审计工具：只读快照与不变量比对（TST-002、TST-003）。"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from typing import cast


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return _sha256_bytes(value)
    return _sha256_bytes(str(value).encode("utf-8"))


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]) for row in rows}


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows}


def _capture_sessions_db(db_path: Path) -> dict[str, object] | None:
    if not db_path.is_file():
        return None
    with closing(_connect_ro(db_path)) as conn:
        integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
        tables = _existing_tables(conn)
        sessions: dict[str, dict[str, object]] = {}
        if "sessions" in tables:
            cols = _table_columns(conn, "sessions")
            has_attr = "attributes" in cols
            select = "SELECT key, created_at, next_seq" + (", attributes" if has_attr else "") + " FROM sessions"
            for row in conn.execute(select):
                sessions[str(row[0])] = {
                    "created_at": str(row[1]),
                    "next_seq": int(row[2]),
                    "attributes": row[3] if has_attr else None,
                }

        messages: dict[str, list[dict[str, object]]] = {}
        if "messages" in tables:
            cols = _table_columns(conn, "messages")
            has_meta = "metadata" in cols
            select = (
                "SELECT id, session_key, seq, ts, author, source, body"
                + (", metadata" if has_meta else "")
                + " FROM messages ORDER BY session_key, seq, id"
            )
            for row in conn.execute(select):
                session_key = str(row[1])
                messages.setdefault(session_key, []).append({
                    "id": str(row[0]),
                    "seq": int(row[2]),
                    "ts": str(row[3]),
                    "author": str(row[4]),
                    "source": str(row[5]),
                    "body_sha256": _sha256_text(row[6]),
                    "metadata_sha256": _sha256_text(row[7]) if has_meta else None,
                })

        bindings: dict[str, str | None] = {}
        if "bindings" in tables:
            for row in conn.execute("SELECT binding_id, descriptor FROM bindings"):
                bindings[str(row[0])] = _sha256_text(row[1])

        message_bindings: list[list[str]] = []
        if "message_bindings" in tables:
            for row in conn.execute("SELECT message_id, binding_id FROM message_bindings ORDER BY message_id, binding_id"):
                message_bindings.append([str(row[0]), str(row[1])])

    return {
        "integrity": integrity,
        "sessions": sessions,
        "messages": messages,
        "bindings": bindings,
        "message_bindings": message_bindings,
    }


def _capture_derived_db(db_path: Path) -> dict[str, object] | None:
    if not db_path.is_file():
        return None
    with closing(_connect_ro(db_path)) as conn:
        integrity = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
        tables = _existing_tables(conn)
        embeddings: dict[str, str] = {}
        if "message_embeddings" in tables:
            cols = _table_columns(conn, "message_embeddings")
            dim_col = "dim" if "dim" in cols else ("dimension" if "dimension" in cols else "0")
            for row in conn.execute(f"SELECT message_id, model, {dim_col}, embedding FROM message_embeddings"):
                key = f"{row[0]}|{row[1]}|{int(row[2])}"
                raw = row[3] if isinstance(row[3], bytes) else str(row[3]).encode("utf-8")
                embeddings[key] = _sha256_bytes(raw)
    return {"integrity": integrity, "embeddings": embeddings}


def _capture_endpoints(workspace: Path) -> list[object] | str:
    path = workspace / "runtime" / "endpoints.json"
    if not path.is_file():
        return []
    try:
        payload = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as error:
        return f"invalid:{error}"
    if isinstance(payload, dict):
        items = cast(dict[str, object], payload).get("endpoints")
        if isinstance(items, list):
            return list(cast(list[object], items))
        return [payload] if payload else []
    if isinstance(payload, list):
        return list(cast(list[object], payload))
    return [payload]


def _capture_plugin_data(workspace: Path) -> dict[str, dict[str, object]]:
    root = workspace / "plugin-data"
    if not root.exists():
        return {}
    if root.is_symlink():
        return {".": {"symlink": True}}
    files: dict[str, dict[str, object]] = {}
    resolved_root = root.resolve()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            files[rel] = {"symlink": True}
            continue
        if path.is_file():
            resolved = path.resolve()
            if resolved != resolved_root and resolved_root not in resolved.parents:
                files[rel] = {"escaped": True}
                continue
            data = path.read_bytes()
            files[rel] = {"size": len(data), "sha256": _sha256_bytes(data)}
    return files


def capture_snapshot(workspace: Path) -> dict[str, object]:
    """只读采集 workspace 当前数据库、运行端点与 plugin-data 状态摘要。"""
    root = workspace.resolve()
    return {
        "workspace": str(root),
        "sessions_db": _capture_sessions_db(root / "sessions.db"),
        "derived_db": _capture_derived_db(root / "sessions-derived.db"),
        "endpoints": _capture_endpoints(root),
        "plugin_data": _capture_plugin_data(root),
    }


def _message_count(sessions_db: dict[str, object] | None) -> int:
    if sessions_db is None:
        return 0
    messages = cast(dict[str, list[dict[str, object]]], sessions_db.get("messages") or {})
    return sum(len(items) for items in messages.values())


def audit_snapshot(snapshot: dict[str, object], *, expect_clean_shutdown: bool = True) -> dict[str, object]:
    """校验单点快照的数据库完整性、seq 单调性与停机清理状态。"""
    violations: list[str] = []
    sessions_db = cast(dict[str, object] | None, snapshot.get("sessions_db"))
    derived_db = cast(dict[str, object] | None, snapshot.get("derived_db"))

    if sessions_db is not None:
        if sessions_db.get("integrity") != ["ok"]:
            violations.append(f"sessions.db integrity_check 异常: {sessions_db.get('integrity')}")
        sessions = cast(dict[str, dict[str, object]], sessions_db.get("sessions") or {})
        messages = cast(dict[str, list[dict[str, object]]], sessions_db.get("messages") or {})
        for session_key, rows in messages.items():
            prev_seq = -1
            for item in rows:
                seq = cast(int, item["seq"])
                if seq < 0 or seq <= prev_seq:
                    violations.append(f"session={session_key} seq 非严格递增: prev={prev_seq}, cur={seq}, id={item['id']}")
                prev_seq = seq
            if rows and session_key in sessions:
                next_seq = cast(int, sessions[session_key]["next_seq"])
                if next_seq <= prev_seq:
                    violations.append(f"session={session_key} next_seq={next_seq} 未大于最大 seq={prev_seq}")

    if derived_db is not None and derived_db.get("integrity") != ["ok"]:
        violations.append(f"sessions-derived.db integrity_check 异常: {derived_db.get('integrity')}")

    endpoints = snapshot.get("endpoints")
    if expect_clean_shutdown and endpoints:
        violations.append(f"停机后仍残留活跃端点: {endpoints}")

    return {
        "ok": not violations,
        "violations": violations,
        "stats": {"messages": _message_count(sessions_db)},
    }


def audit_transition(
    before: dict[str, object],
    after: dict[str, object],
    *,
    expect_clean_shutdown: bool = True,
    allow_derived_changes: bool = False,
    protect_plugin_data: bool = False,
    allowed_deleted_sessions: frozenset[str] = frozenset(),
) -> dict[str, object]:
    """比对前后快照：断言消息只追加、Session 属性固定、绑定与受保护数据未被篡改。"""
    point = audit_snapshot(after, expect_clean_shutdown=expect_clean_shutdown)
    violations = list(cast(list[str], point["violations"]))

    before_sdb = cast(dict[str, object] | None, before.get("sessions_db"))
    after_sdb = cast(dict[str, object] | None, after.get("sessions_db"))
    if before_sdb is not None and after_sdb is None:
        violations.append("sessions.db 在操作后消失")
    elif before_sdb is not None and after_sdb is not None:
        before_sessions = cast(dict[str, dict[str, object]], before_sdb.get("sessions") or {})
        after_sessions = cast(dict[str, dict[str, object]], after_sdb.get("sessions") or {})
        for session_key, b_row in before_sessions.items():
            if session_key in allowed_deleted_sessions:
                continue
            a_row = after_sessions.get(session_key)
            if a_row is None:
                violations.append(f"session={session_key} 行被删除")
                continue
            if a_row.get("attributes") != b_row.get("attributes"):
                violations.append(f"session={session_key} attributes 被改写")
            if cast(int, a_row["next_seq"]) < cast(int, b_row["next_seq"]):
                violations.append(
                    f"session={session_key} next_seq 回退: {b_row['next_seq']} -> {a_row['next_seq']}"
                )

        before_msgs = cast(dict[str, list[dict[str, object]]], before_sdb.get("messages") or {})
        after_msgs = cast(dict[str, list[dict[str, object]]], after_sdb.get("messages") or {})
        for session_key, rows in before_msgs.items():
            if session_key in allowed_deleted_sessions:
                continue
            after_by_id = {row["id"]: row for row in after_msgs.get(session_key, [])}
            for item in rows:
                msg_id = cast(str, item["id"])
                cur = after_by_id.get(msg_id)
                if cur is None:
                    violations.append(f"既有消息被删除: session={session_key}, seq={item['seq']}, id={msg_id}")
                    continue
                for field in ("seq", "ts", "author", "source", "body_sha256", "metadata_sha256"):
                    if cur.get(field) != item.get(field):
                        violations.append(
                            f"既有消息字段被篡改: session={session_key}, seq={item['seq']}, id={msg_id}, field={field}"
                        )

        before_bindings = cast(dict[str, str | None], before_sdb.get("bindings") or {})
        after_bindings = cast(dict[str, str | None], after_sdb.get("bindings") or {})
        for bid, digest in before_bindings.items():
            if bid not in after_bindings:
                violations.append(f"binding 被删除: {bid}")
            elif after_bindings[bid] != digest:
                violations.append(f"binding 内容被改写: {bid}")

        before_mb = {tuple(pair) for pair in cast(list[list[str]], before_sdb.get("message_bindings") or [])}
        after_mb = {tuple(pair) for pair in cast(list[list[str]], after_sdb.get("message_bindings") or [])}
        for pair in sorted(before_mb - after_mb):
            violations.append(f"message_bindings 关联丢失: {pair[0]} -> {pair[1]}")

    before_ddb = cast(dict[str, object] | None, before.get("derived_db"))
    after_ddb = cast(dict[str, object] | None, after.get("derived_db"))
    if not allow_derived_changes and before_ddb is not None:
        if after_ddb is None:
            violations.append("sessions-derived.db 在操作后消失")
        else:
            before_emb = cast(dict[str, str], before_ddb.get("embeddings") or {})
            after_emb = cast(dict[str, str], after_ddb.get("embeddings") or {})
            for key, digest in before_emb.items():
                if key not in after_emb:
                    violations.append(f"既有派生向量被删除: {key}")
                elif after_emb[key] != digest:
                    violations.append(f"既有派生向量被改写: {key}")

    if protect_plugin_data:
        before_pd = cast(dict[str, dict[str, object]], before.get("plugin_data") or {})
        after_pd = cast(dict[str, dict[str, object]], after.get("plugin_data") or {})
        for rel, meta in before_pd.items():
            if rel not in after_pd:
                violations.append(f"plugin-data 文件被删除: {rel}")
            elif after_pd[rel] != meta:
                violations.append(f"plugin-data 文件被修改: {rel}")

    before_cnt = _message_count(before_sdb)
    after_cnt = _message_count(after_sdb)
    return {
        "ok": not violations,
        "violations": violations,
        "stats": {
            "before_messages": before_cnt,
            "after_messages": after_cnt,
            "added_messages": after_cnt - before_cnt,
        },
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Akashic 隔离 workspace 状态审计工具")
    sub = parser.add_subparsers(dest="command", required=True)

    snap_p = sub.add_parser("snapshot", help="采集只读基线快照")
    snap_p.add_argument("--workspace", type=Path, required=True)
    snap_p.add_argument("--out", type=Path, required=True)

    verify_p = sub.add_parser("verify", help="比对前后状态并输出审计报告")
    verify_p.add_argument("--before", type=Path, required=True)
    verify_p.add_argument("--workspace", type=Path, required=True)
    verify_p.add_argument("--allow-live", action="store_true")
    verify_p.add_argument("--allow-derived-changes", action="store_true")
    verify_p.add_argument("--protect-plugin-data", action="store_true")

    check_p = sub.add_parser("check", help="核对当前单点状态完整性")
    check_p.add_argument("--workspace", type=Path, required=True)
    check_p.add_argument("--allow-live", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "snapshot":
        snap = capture_snapshot(args.workspace)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        _ = args.out.write_text(json.dumps(snap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "out": str(args.out), "messages": _message_count(cast(dict[str, object] | None, snap["sessions_db"]))}))
        return 0

    if args.command == "check":
        report = audit_snapshot(capture_snapshot(args.workspace), expect_clean_shutdown=not args.allow_live)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    before = cast(dict[str, object], json.loads(args.before.read_text(encoding="utf-8")))
    after = capture_snapshot(args.workspace)
    report = audit_transition(
        before,
        after,
        expect_clean_shutdown=not args.allow_live,
        allow_derived_changes=args.allow_derived_changes,
        protect_plugin_data=args.protect_plugin_data,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
