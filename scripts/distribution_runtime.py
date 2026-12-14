#!/usr/bin/env python3
"""验证正式 Core/插件分发身份并写入镜像运行身份。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import cast

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from utils.timing import measure


def prepare_wheels(distribution: Path) -> None:
    """Resolve dependency wheels with the target Python while building the image."""
    from agent.plugins.python_environment import wheel_tree_sha256
    from agent.plugins.static_manifest import load_static_plugin_manifest

    report = _report(distribution / "distribution.json")
    for row in cast(list[dict[str, str]], report["plugins"]):
        source = distribution / "sources" / row["name"]
        manifest = load_static_plugin_manifest(source)
        requirements = [source / runtime.requirements for runtime in manifest.python
                        if (source / runtime.requirements).read_text().strip()]
        if not requirements:
            continue
        wheels = distribution / "wheels" / row["name"]
        wheels.mkdir(parents=True, exist_ok=True)
        for requirement in requirements:
            with measure("build.wheels", plugin=row["name"], requirements=str(requirement.relative_to(source))):
                subprocess.run([sys.executable, "-m", "pip", "download", "--only-binary=:all:",
                                "--dest", str(wheels), "-r", str(requirement)], check=True)
        (wheels.parent / f'{row["name"]}.sha256').write_text(wheel_tree_sha256(wheels) + "\n")

_REVISION = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _report(path: Path) -> dict[str, object]:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("distribution report 必须是 object")
    return document


def write_runtime_info(
    *,
    distribution: Path,
    output: Path,
    source_commit: str,
    source_tree: str,
    core_sha256: str,
    base_image: str,
    arch_snapshot: str,
    pypi_index_url: str,
) -> dict[str, object]:
    """核对 build args 与分发报告后写镜像内不可变身份。"""

    if _REVISION.fullmatch(source_commit) is None or _REVISION.fullmatch(source_tree) is None:
        raise ValueError("source commit/tree 必须是完整小写 SHA")
    if _SHA256.fullmatch(core_sha256) is None:
        raise ValueError("Core sha256 必须是完整 SHA256")
    if "@sha256:" not in base_image:
        raise ValueError("base image 必须固定 digest")
    report_path = distribution / "distribution.json"
    report = _report(report_path)
    if report.get("source_commit") != source_commit or report.get("source_tree") != source_tree:
        raise ValueError("distribution source identity 与 Docker build args 不一致")
    core = report.get("core")
    if not isinstance(core, dict) or core.get("sha256") != core_sha256:
        raise ValueError("distribution Core sha256 与 Docker build args 不一致")
    profile_path = distribution / "bundles" / "base.toml"
    if not profile_path.is_file():
        raise ValueError("发行版缺少 base bundle")
    lock_path = Path("/opt/akashic/source/docker/host-runtime/requirements.lock")
    runtime: dict[str, object] = {
        "schemaVersion": 3,
        "sourceCommit": source_commit,
        "sourceTree": source_tree,
        "coreSha256": core_sha256,
        "distributionReportSha256": _sha256(report_path),
        "defaultBundle": "base",
        "defaultBundleSha256": _sha256(profile_path),
        "baseImage": base_image,
        "archSnapshot": arch_snapshot,
        "pypiIndexUrl": pypi_index_url,
        "requirementsLockSha256": _sha256(lock_path),
        "pythonVersion": platform.python_version(),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(runtime, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return runtime


def check_runtime_info(path: Path, *, source_commit: str, source_tree: str) -> None:
    """在每次容器启动前核对运行身份环境变量。"""

    runtime = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(runtime, dict):
        raise ValueError("runtime-info 必须是 object")
    if runtime.get("schemaVersion") != 3:
        raise ValueError("runtime-info schemaVersion 不受支持")
    if runtime.get("sourceCommit") != source_commit:
        raise ValueError("runtime source commit 与 AKASHIC_RUNTIME_COMMIT 不一致")
    if runtime.get("sourceTree") != source_tree:
        raise ValueError("runtime source tree 与 AKASHIC_RUNTIME_TREE 不一致")


def write_manifest_index(distribution: Path) -> dict[str, object]:
    """为只读发行版 sources/ 生成与 distribution.json SHA-256 绑定的预计算索引。"""
    from agent.plugins.static_manifest import write_distribution_manifest_index

    return write_distribution_manifest_index(distribution)


def _file_stat_stamp(path: Path) -> list[int] | None:
    try:
        info = os.lstat(path)
        return [info.st_mtime_ns, info.st_size] if stat.S_ISREG(info.st_mode) else None
    except OSError:
        return None


def _startup_migration_snapshot(
    *, distribution: Path, workspace: Path, plugins_home: Path, config_path: Path,
) -> dict[str, object] | None:
    try:
        dist_root, ws_root = distribution.expanduser().resolve(strict=True), workspace.expanduser().resolve(strict=True)
        cfg_path = config_path.expanduser().resolve(strict=True)
        report_path, selection_path = dist_root / "distribution.json", ws_root / "runtime" / "plugin-stable.json"
        if not stat.S_ISREG(os.lstat(report_path).st_mode) or not stat.S_ISREG(os.lstat(selection_path).st_mode):
            return None
        report_bytes, selection_bytes = report_path.read_bytes(), selection_path.read_bytes()
        report, selection_doc = json.loads(report_bytes), json.loads(selection_bytes)
        selection_mtime_ns = os.lstat(selection_path).st_mtime_ns
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict) or not isinstance(selection_doc, dict) or not selection_doc.get("root_ref"):
        return None
    return {
        "workspace": str(ws_root), "config_path": str(cfg_path),
        "plugins_home": str(plugins_home.expanduser().resolve(strict=False)),
        "distribution_root": str(dist_root), "distribution_commit": str(report.get("source_commit", "")),
        "distribution_sha256": hashlib.sha256(report_bytes).hexdigest(),
        "selection_sha256": hashlib.sha256(selection_bytes).hexdigest(),
        "selection_mtime_ns": selection_mtime_ns,
        "ledger_stat": _file_stat_stamp(ws_root / "migrations.sqlite3"),
        "bundle_patch_stat": _file_stat_stamp(ws_root / "bundle.patch.toml"),
    }


def clear_startup_migration_receipt(path: Path) -> None:
    target = path.expanduser()
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError(f"migration receipt 必须是普通文件: {target}")
    target.unlink(missing_ok=True)


def write_startup_migration_receipt(
    path: Path, *, distribution: Path, workspace: Path, plugins_home: Path, config_path: Path, target_pid: int,
) -> None:
    clear_startup_migration_receipt(path)
    snapshot = _startup_migration_snapshot(
        distribution=distribution, workspace=workspace, plugins_home=plugins_home, config_path=config_path,
    )
    if snapshot is None:
        return
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    temporary = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps({"schema_version": 1, "target_pid": target_pid, "created_at": time.time(), "snapshot": snapshot}, ensure_ascii=False, sort_keys=True) + "\n")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def verify_startup_migration_receipt(path: Path, *, config_path: Path, workspace: Path) -> bool:
    """核验并消费容器入口预检写出的一次性迁移凭据；任何不符都回退执行迁移。"""
    from agent.plugins.manifest import plugins_root

    target = path.expanduser()
    try:
        info = os.lstat(target)
        if not stat.S_ISREG(info.st_mode) or (hasattr(os, "geteuid") and info.st_uid != os.geteuid()):
            return False
    except OSError:
        return False
    try:
        raw = json.loads(target.read_bytes())
    except (OSError, ValueError):
        return False
    finally:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
    receipt = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    created_at, expected, dist_env = receipt.get("created_at"), receipt.get("snapshot"), os.environ.get("AKASHIC_PLUGIN_DISTRIBUTION", "")
    if (not dist_env or type(receipt.get("schema_version")) is not int or receipt["schema_version"] != 1
            or type(receipt.get("target_pid")) is not int or receipt["target_pid"] != os.getpid()
            or isinstance(created_at, bool) or not isinstance(created_at, (int, float))
            or abs(time.time() - float(created_at)) > 120.0 or not isinstance(expected, dict)):
        return False
    try:
        current = _startup_migration_snapshot(
            distribution=Path(dist_env), workspace=workspace, plugins_home=plugins_root().resolve(), config_path=config_path,
        )
    except (OSError, ValueError):
        return False
    expected_commit = os.environ.get("AKASHIC_RUNTIME_COMMIT")
    return current is not None and current == expected and (not expected_commit or current["distribution_commit"] == expected_commit)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    wheels = subparsers.add_parser("prepare-wheels")
    wheels.add_argument("--distribution", type=Path, required=True)
    manifest_index = subparsers.add_parser("write-manifest-index")
    manifest_index.add_argument("--distribution", type=Path, required=True)
    write = subparsers.add_parser("write")
    write.add_argument("--distribution", type=Path, required=True)
    write.add_argument("--output", type=Path, required=True)
    write.add_argument("--source-commit", required=True)
    write.add_argument("--source-tree", required=True)
    write.add_argument("--core-sha256", required=True)
    write.add_argument("--base-image", required=True)
    write.add_argument("--arch-snapshot", required=True)
    write.add_argument("--pypi-index-url", required=True)
    check = subparsers.add_parser("check")
    check.add_argument("--runtime-info", type=Path, required=True)
    check.add_argument("--expected-commit", required=True)
    check.add_argument("--expected-tree", required=True)
    args = parser.parse_args()
    if args.command == "prepare-wheels":
        prepare_wheels(args.distribution.resolve())
    elif args.command == "write-manifest-index":
        write_manifest_index(args.distribution.resolve())
    elif args.command == "write":
        write_runtime_info(
            distribution=args.distribution,
            output=args.output,
            source_commit=args.source_commit,
            source_tree=args.source_tree,
            core_sha256=args.core_sha256,
            base_image=args.base_image,
            arch_snapshot=args.arch_snapshot,
            pypi_index_url=args.pypi_index_url,
        )
    else:
        check_runtime_info(
            args.runtime_info,
            source_commit=args.expected_commit,
            source_tree=args.expected_tree,
        )


if __name__ == "__main__":
    main()
