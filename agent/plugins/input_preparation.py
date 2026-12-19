"""准备当前安装输入，不复制插件运行代码。"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from agent.plugin_composition.config_input import load_config, config_bytes, CONFIG_INPUT
from agent.plugins.drain_safety import check_drain_safety_source, PluginDrainSafetyError
from agent.plugins.importer import (
    ensure_source_compiles,
    record_source_compile,
    source_compile_verified,
)
from agent.plugins.selection import PluginSelection
from agent.plugins.manifest import (
    validate_workspace_plugin_data_path,
    workspace_plugin_data_dir,
)
from agent.plugins.resources import declared_refs
from agent.plugins.python_environment import ENVIRONMENT_FILE, PythonEnvironments, inprocess_runtime, read_environment_refs
from agent.plugins.source_revision import (
    SOURCE_EXCLUDED_NAMES as SOURCE_EXCLUDED_NAMES,
    _source_revision as _source_revision,
    source_revisions as source_revisions,
)
from agent.plugins.static_manifest import (
    PluginSourceCompileError,
    PluginSourceContentError,
    StaticPluginManifest,
    load_static_plugin_manifest,
)

PLUGIN_INPUT_API = 3
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PreparedPluginInput:
    """一次加载的安装路径、配置与来源事实。"""

    plugin_id: str
    input_ref: str
    source_revision: str
    runtime_revision: str
    config_revision: str
    config: dict[str, object]
    static_manifest: StaticPluginManifest
    plugin_dir: Path
    code_dir: Path
    data_dir: Path
    source_type: Literal["builtin", "installed"]


class PluginInitialConfigError(PluginSourceContentError):
    pass


# Check packaged defaults without reading or changing the workspace configuration.
def read_initial_config(plugin_dir: Path) -> tuple[dict[str, object], str] | None:
    path = plugin_dir / "initial_config.json"
    if path.is_symlink():
        raise PluginInitialConfigError(f"初始配置不能是符号链接: {path}")
    if not path.exists():
        return None
    if not path.is_file():
        raise PluginInitialConfigError(f"初始配置必须是普通文件: {path}")
    try:
        config = json.loads(path.read_bytes())
        if not isinstance(config, dict):
            raise ValueError("初始配置必须是映射")
        revision = hashlib.sha256(config_bytes(config)).hexdigest()
    except ValueError as error:
        raise PluginInitialConfigError(f"初始配置无效: {path}: {error}") from error
    return config, revision


# Check every Python source before publishing an installation pointer.
def check_plugin_source(code_dir: Path, *, enforce_drain_safety: bool = False) -> None:
    drain_violations: list[str] = []
    for source_path in sorted(code_dir.rglob("*.py")):
        if any(part in {"__pycache__", ".venv", "node_modules"} for part in source_path.parts):
            continue
        try:
            source_bytes = source_path.read_bytes()
            # UTF-8 严格性保持不变；同一内容只在首次真正编译，之后以内容哈希
            # 事实命中；未命中时经与导入共用的 PEP 552 缓存编译，同时温暖导入。
            source_text = source_bytes.decode("utf-8")
            if not source_compile_verified(source_bytes):
                ensure_source_compiles(source_bytes, str(source_path))
                record_source_compile(source_bytes)
        except (SyntaxError, UnicodeError) as error:
            raise PluginSourceCompileError(
                f"插件源码无法编译: {source_path}"
            ) from error
        rel = source_path.relative_to(code_dir).as_posix()
        drain_violations.extend(check_drain_safety_source(source_text, rel))
    if drain_violations:
        if enforce_drain_safety:
            raise PluginDrainSafetyError("插件排空安全检查未通过:\n" + "\n".join(drain_violations))
        logger.warning("已安装插件存在排空安全告警 (%s): %s", code_dir.name, "; ".join(drain_violations))


def prepare_plugin_input(
    mod: Mapping[str, str], *, workspace: Path, selection: PluginSelection, initial: bool = False,
) -> PreparedPluginInput:
    """校验并编译已安装源码，不提前导入模块。"""

    # 1. Check the discovered source identity and read its current config.
    plugin_id = _resolve_plugin_id(mod)
    plugin_dir = Path(mod["plugin_root"])
    entry = plugin_dir / "plugin.py"
    if Path(mod["module_path"]).absolute() != entry.absolute():
        raise RuntimeError("source discovery module path 与制品 plugin.py 不一致")
    if entry.is_symlink() or not entry.is_file():
        raise ValueError(f"插件 plugin.py 必须是普通文件: {entry}")
    identity = load_static_plugin_manifest(plugin_dir)
    if mod.get("manifest_digest", "") != identity.identity_digest:
        raise RuntimeError("source discovery identity 已漂移")
    revision, runtime_revision = source_revisions(plugin_dir)
    data_dir = _resolve_plugin_data_dir(mod["name"], mod, workspace)
    validate_workspace_plugin_data_path(data_dir, workspace)
    config, config_revision = load_config(data_dir)
    if initial and not (data_dir / CONFIG_INPUT).exists():
        defaults = read_initial_config(plugin_dir)
        if defaults is not None:
            config, config_revision = defaults

    # 2. 直接编译安装目录；外部环境变化不会被另一个代码快照隐藏。
    code_dir = plugin_dir.resolve(strict=True)
    check_plugin_source(code_dir)

    # 3. 准备当前选择的元数据；代码字段只表示实际安装路径。
    environments: dict[str, str] = {}
    if mod["source_type"] != "installed" and declared_refs(plugin_dir):
        raise RuntimeError(f"内置插件不支持声明资源（resources.json）：{plugin_id}；资源只在安装流程里取回")
    if identity.python or inprocess_runtime(plugin_dir) is not None or declared_refs(plugin_dir):
        if (plugin_dir / ENVIRONMENT_FILE).exists():
            environments = read_environment_refs(plugin_dir, identity)
        elif mod["source_type"] == "installed":
            raise RuntimeError("插件尚未准备固定 Python 环境；请通过安装流程重建")
        elif "distribution_source" in mod:
            owner = PythonEnvironments(workspace)
            environments = {
                runtime.runtime_root: owner.prepared(
                    plugin_dir, runtime,
                    wheel_digest=mod.get("wheel_tree_sha256", "")
                    if (plugin_dir / runtime.requirements).read_text().strip() else "",
                ) for runtime in identity.python
            }
    ref = selection.prepare({
        "version": 6, "code": str(code_dir), "python_environments": environments,
        "entrypoints": dict(identity.entrypoints),
        "plugin_id": plugin_id, "source_revision": revision,
        "config_revision": config_revision,
        "source_type": mod["source_type"],
        **({"distribution_source": mod["distribution_source"]} if "distribution_source" in mod else {}),
        "data_dir": data_dir.resolve().relative_to(workspace.resolve()).as_posix(),
        "runtime": {"python_tag": sys.implementation.cache_tag, "binding_api": PLUGIN_INPUT_API},
    })
    return PreparedPluginInput(
        plugin_id=plugin_id, input_ref=ref,
        source_revision=revision, runtime_revision=runtime_revision,
        config_revision=config_revision, config=config,
        static_manifest=identity, plugin_dir=plugin_dir, code_dir=code_dir,
        data_dir=data_dir,
        source_type=cast(Literal["builtin", "installed"], mod["source_type"]),
    )


def _resolve_plugin_id(mod: Mapping[str, str]) -> str:
    name = mod["name"]
    marketplace = mod.get("marketplace", "").strip()
    if not marketplace:
        return name
    return f"{name}@{marketplace}"


def _resolve_plugin_data_dir(
    name: str, mod: Mapping[str, str], workspace: Path,
) -> Path:
    """Use the plugin's existing private data path in this workspace."""
    marketplace = mod.get("marketplace", "").strip()
    suffix = marketplace or "builtin"
    return workspace_plugin_data_dir(workspace, name, suffix)
