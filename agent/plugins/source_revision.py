"""发行版构建与运行时共用的插件源码身份计算，仅依赖标准库。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

ENVIRONMENT_FILE = ".akashic-python-environment"
# watcher 与运行变化比较共用排除规则；安装来源摘要仍包含来源标签。
SOURCE_EXCLUDED_NAMES = frozenset({
    ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".venv",
    "__pycache__", "node_modules", ENVIRONMENT_FILE, ".akashic-source.json",
})
_SOURCE_LABEL = ".akashic-source.json"


def _require_plugin_path(plugin_dir: Path, path: Path, label: str) -> None:
    try:
        _ = path.relative_to(plugin_dir)
    except ValueError as error:
        raise RuntimeError(f"插件 {label} 越界: {path}") from error


def _source_revision(plugin_dir: Path, *, runtime_only: bool = False) -> str:
    """校验完整源码；仅在比较运行变化时忽略来源标签。"""
    (digest,) = _digest_tree(plugin_dir, (not runtime_only,))
    return digest


# 一次遍历同时得到完整摘要与忽略来源标签的运行摘要。
def source_revisions(plugin_dir: Path) -> tuple[str, str]:
    source, runtime = _digest_tree(plugin_dir, (True, False))
    return source, runtime


# 每个摘要按是否包含来源标签取条目；喂入的字节与逐个单独遍历完全相同。
def _digest_tree(plugin_dir: Path, include_label: tuple[bool, ...]) -> tuple[str, ...]:
    digests = tuple(hashlib.sha256() for _ in include_label)
    labelled = tuple(digest for digest, include in zip(digests, include_label) if include)
    root = plugin_dir.resolve(strict=False)
    excluded = SOURCE_EXCLUDED_NAMES - {_SOURCE_LABEL} if labelled else SOURCE_EXCLUDED_NAMES
    for current, directories, filenames in os.walk(plugin_dir, followlinks=False):
        directories[:] = sorted(name for name in directories if name not in excluded)
        current_path = Path(current)
        for name in [*directories, *sorted(filenames)]:
            if name in excluded:
                continue
            path = current_path / name
            relative = path.relative_to(plugin_dir)
            targets = labelled if _SOURCE_LABEL in relative.parts else digests
            for chunk in _source_entry_chunks(root, path, relative):
                for digest in targets:
                    digest.update(chunk)
    return tuple(digest.hexdigest() for digest in digests)


# 单个源码条目参与摘要的字节；越界路径在读取前失败。
def _source_entry_chunks(root: Path, path: Path, relative: Path) -> tuple[bytes, ...]:
    if path.is_symlink():
        resolved = path.resolve(strict=False)
        _require_plugin_path(root, resolved, "源码符号链接")
        link = (str(relative).encode(), os.readlink(path).encode())
        return (*link, resolved.read_bytes()) if resolved.is_file() else link
    if not path.is_file():
        return ()
    resolved = path.resolve(strict=False)
    _require_plugin_path(root, resolved, "源码文件")
    return str(relative).encode(), path.read_bytes()
