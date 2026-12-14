#!/usr/bin/env python3
"""Offline safe SQLite VACUUM INTO maintenance tool (STA-003 / BAK-001).

Default mode (`--dry-run`) is strictly read-only (`?mode=ro`). Compaction needs
explicit `--apply` and verifies integrity, foreign keys, every table row count,
and deterministic `messages` SHA-256 before atomic swap.
"""

from __future__ import annotations

import argparse
import base64
import errno
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_WORKSPACE_MARKERS = (".runtime-ready.json", ".instance.lock", ".supervisor.lock")


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _unlink_sidecars(path: Path, *, include_self: bool = False) -> None:
    for item in ((path,) if include_self else ()) + (Path(f"{path}-wal"), Path(f"{path}-shm")):
        item.unlink(missing_ok=True)


def _wal_bytes(db_path: Path) -> int:
    wal = Path(f"{db_path}-wal")
    return wal.stat().st_size if wal.exists() else 0


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


@contextmanager
def _hold_flocks(paths: list[Path], *, shared: bool = False) -> Iterator[None]:
    mode = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    fds: list[int] = []
    try:
        for path in paths:
            if not path.exists():
                continue
            fd = os.open(path, os.O_RDONLY)
            try:
                fcntl.flock(fd, mode)
            except OSError as exc:
                os.close(fd)
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    raise BlockingIOError(f"refusing --apply: lock held by another process ({path})") from exc
                raise
            fds.append(fd)
        yield
    finally:
        while fds:
            fd = fds.pop()
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _flock_held(path: Path) -> bool:
    try:
        with _hold_flocks([path], shared=True):
            return False
    except BlockingIOError:
        return True


def _detect_workspace(db_path: Path, explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit.resolve()
    for candidate in (db_path.parent, db_path.parent.parent):
        if any((candidate / m).exists() for m in _WORKSPACE_MARKERS):
            return candidate
    return None


def _read_runtime_ready(workspace: Path | None) -> tuple[int | None, bool, str | None, str | None]:
    if workspace is None or not (ready_path := workspace / ".runtime-ready.json").exists():
        return None, False, None, None
    try:
        doc = json.loads(ready_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, False, None, f"unreadable {ready_path}: {exc}"
    if not isinstance(doc, dict):
        return None, False, None, f"invalid {ready_path}: expected JSON object"
    state = doc["state"] if isinstance(doc.get("state"), str) else None
    pid = doc.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool):
        alive = _is_pid_alive(pid)
        return pid, alive, state, (f"active pid {pid} in {ready_path}" if alive else None)
    return None, False, state, None


def _inspect_live_status(db_path: Path, workspace: Path | None) -> dict[str, Any]:
    pid, alive, state, ready_err = _read_runtime_ready(workspace)
    reasons = [ready_err] if ready_err else []
    lock_candidates = [db_path.with_name(f"{db_path.name}.hostlock")]
    if workspace is not None:
        lock_candidates = [workspace / ".instance.lock", workspace / ".supervisor.lock", *lock_candidates]
    locks_held = [str(p) for p in lock_candidates if _flock_held(p)]
    reasons.extend(f"active lock: {p}" for p in locks_held)
    return {
        "workspace": str(workspace) if workspace else None,
        "runtime_ready_pid": pid, "runtime_ready_pid_alive": alive, "runtime_ready_state": state,
        "locks_held": locks_held, "live_blocked": bool(reasons), "live_reasons": reasons,
    }


def _read_db_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    page_size, page_count, freelist_count = (
        int(conn.execute(f"PRAGMA {p}").fetchone()[0]) for p in ("page_size", "page_count", "freelist_count")
    )
    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
    tables = [str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    counts = {t: int(conn.execute(f"SELECT COUNT(*) FROM {_quote(t)}").fetchone()[0]) for t in tables}
    return {
        "page_size": page_size, "page_count": page_count, "freelist_count": freelist_count,
        "reclaimable_bytes": freelist_count * page_size, "journal_mode": journal_mode, "table_counts": counts,
    }


def _json_default(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__bytes__": base64.b64encode(value).decode("ascii")}
    raise TypeError(f"unsupported SQLite cell type: {type(value).__name__}")


def _messages_checksum(conn: sqlite3.Connection, counts: dict[str, int]) -> str | None:
    if "messages" not in counts:
        return None
    cols = [str(r[1]) for r in conn.execute('PRAGMA table_info("messages")')]
    select_cols = ", ".join(_quote(c) for c in cols)
    order_by = '"session_key", "seq", "id"' if {"session_key", "seq", "id"}.issubset(cols) else "rowid"
    hasher = hashlib.sha256()
    hasher.update(json.dumps(cols, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
    cursor = conn.execute(f'SELECT {select_cols} FROM "messages" ORDER BY {order_by}')
    while batch := cursor.fetchmany(1000):
        for row in batch:
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=_json_default)
            hasher.update(line.encode() + b"\n")
    return hasher.hexdigest()


def _inspect_db_readonly(db_path: Path, workspace: Path | None) -> dict[str, Any]:
    if not db_path.is_file():
        raise FileNotFoundError(f"database not found: {db_path}")
    live = _inspect_live_status(db_path, workspace)
    immutable = not live["live_blocked"] and not Path(f"{db_path}-wal").exists() and not Path(f"{db_path}-shm").exists()
    uri = f"{db_path.as_uri()}?mode=ro{'&immutable=1' if immutable else ''}"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        stats = _read_db_stats(conn)
    if immutable:
        with db_path.open("rb") as fh:
            if fh.read(20)[18:20] == b"\x02\x02":
                stats["journal_mode"] = "wal"
    return {
        "mode": "dry-run", "path": str(db_path), "file_bytes": db_path.stat().st_size, **stats,
        "reclaimable_mib": round(stats["reclaimable_bytes"] / (1024 * 1024), 2),
        "wal_bytes": _wal_bytes(db_path), "live_status": live,
    }


def _backup_original(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except FileExistsError as exc:
        raise FileExistsError(f"refusing to overwrite existing backup: {dst}") from exc
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
                shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
                out_fh.flush()
                os.fsync(out_fh.fileno())
        except BaseException:
            dst.unlink(missing_ok=True)
            raise
    os.chmod(dst, 0o600)


def _verify_compacted(temp_path: Path, pre: dict[str, Any], pre_sha: str | None) -> tuple[dict[str, Any], str | None]:
    with closing(sqlite3.connect(str(temp_path), timeout=0.0, isolation_level=None)) as conn:
        if (integrity := [str(r[0]) for r in conn.execute("PRAGMA integrity_check")]) != ["ok"]:
            raise RuntimeError(f"compacted DB failed integrity_check: {integrity}")
        if fk := conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError(f"compacted DB failed foreign_key_check: {len(fk)} violations")
        post = _read_db_stats(conn)
        if post["table_counts"] != pre["table_counts"]:
            raise RuntimeError(f"table count mismatch: before={pre['table_counts']} after={post['table_counts']}")
        if (post_sha := _messages_checksum(conn, post["table_counts"])) != pre_sha:
            raise RuntimeError(f"messages SHA-256 mismatch: before={pre_sha} after={post_sha}")
        if pre["journal_mode"].lower() == "wal":
            conn.execute("PRAGMA journal_mode = WAL")
        return post, post_sha


def _apply_vacuum(db_path: Path, workspace: Path | None, *, allow_live: bool) -> dict[str, Any]:
    if not db_path.is_file():
        raise FileNotFoundError(f"database not found: {db_path}")
    if not allow_live:
        _pid, alive, _state, ready_err = _read_runtime_ready(workspace)
        if alive or ready_err:
            raise RuntimeError(f"refusing --apply: {ready_err}")

    locks = [db_path.with_name(f"{db_path.name}.hostlock")]
    if not allow_live and workspace is not None:
        locks = [workspace / ".supervisor.lock", workspace / ".instance.lock", *locks]
    temp_path = db_path.with_name(f".{db_path.name}.vacuum.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = db_path.with_name(f"{db_path.name}.before-vacuum.{ts}.bak")
    backup_created = swapped = False

    with _hold_flocks(locks):
        try:
            before_bytes, before_wal = db_path.stat().st_size, _wal_bytes(db_path)
            with closing(sqlite3.connect(str(db_path), timeout=0.0, isolation_level=None)) as conn:
                conn.execute("PRAGMA busy_timeout = 0")
                conn.execute("PRAGMA locking_mode = EXCLUSIVE")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    raise RuntimeError(f"refusing --apply: database write lock busy ({exc})") from exc
                try:
                    pre = _read_db_stats(conn)
                    pre_sha = _messages_checksum(conn, pre["table_counts"])
                finally:
                    conn.execute("COMMIT")
                est_need = max((pre["page_count"] - pre["freelist_count"]) * pre["page_size"], 1024 * 1024)
                if shutil.disk_usage(db_path.parent).free < int(est_need * 1.1):
                    raise RuntimeError(f"insufficient disk space in {db_path.parent}")
                if pre["journal_mode"].lower() == "wal":
                    if int(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]) != 0:
                        raise RuntimeError("refusing --apply: WAL checkpoint busy (active reader/writer)")
                old_umask = os.umask(0o077)
                try:
                    conn.execute("VACUUM INTO ?", (str(temp_path),))
                finally:
                    os.umask(old_umask)
                os.chmod(temp_path, 0o600)

            post, post_sha = _verify_compacted(temp_path, pre, pre_sha)
            _unlink_sidecars(temp_path)
            os.chmod(temp_path, 0o600)
            _fsync_path(temp_path)
            if _wal_bytes(db_path) > 0:
                raise RuntimeError(f"refusing swap: non-empty WAL remains at {db_path}-wal")

            _backup_original(db_path, backup_path)
            backup_created = True
            os.replace(temp_path, db_path)
            swapped = True
            _unlink_sidecars(db_path)
            _fsync_path(db_path.parent)

            after_bytes = db_path.stat().st_size
            saved = before_bytes - after_bytes
            return {
                "mode": "apply", "path": str(db_path),
                "before_bytes": before_bytes, "before_wal_bytes": before_wal,
                "after_bytes": after_bytes, "saved_bytes": saved, "saved_mib": round(saved / (1024 * 1024), 2),
                "page_size": pre["page_size"],
                "before_page_count": pre["page_count"], "before_freelist_count": pre["freelist_count"],
                "after_page_count": post["page_count"], "after_freelist_count": post["freelist_count"],
                "journal_mode": pre["journal_mode"], "backup_path": str(backup_path),
                "integrity_check": "ok", "foreign_key_violations": 0,
                "table_counts": post["table_counts"], "messages_sha256": post_sha,
            }
        except BaseException:
            if not swapped:
                _unlink_sidecars(temp_path, include_self=True)
                if backup_created:
                    backup_path.unlink(missing_ok=True)
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect or offline-compact Akashic SQLite DBs via VACUUM INTO.")
    parser.add_argument("--db", action="append", type=Path, default=[], help="SQLite DB path (repeatable)")
    parser.add_argument("--workspace", type=Path, default=None, help="Workspace dir (targets sessions.db)")
    parser.add_argument("--include-model-registry", action="store_true", help="Also target model-registry.sqlite3")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Read-only inspection (default)")
    mode.add_argument("--apply", action="store_true", help="Perform verified offline VACUUM INTO")
    parser.add_argument("--allow-live", action="store_true", help="Bypass workspace live-instance check")
    args = parser.parse_args(argv)

    raw = [args.workspace / "sessions.db"] if args.workspace else []
    if args.workspace and args.include_model_registry:
        raw.append(args.workspace / "model-registry.sqlite3")
    targets = list(dict.fromkeys(p.resolve() for p in (*raw, *args.db)))
    if not targets:
        parser.error("provide at least one --db or --workspace")

    results: list[dict[str, Any]] = []
    try:
        for db_path in targets:
            ws = _detect_workspace(db_path, args.workspace)
            results.append(_apply_vacuum(db_path, ws, allow_live=args.allow_live) if args.apply else _inspect_db_readonly(db_path, ws))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(results[0] if len(results) == 1 else {"databases": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
