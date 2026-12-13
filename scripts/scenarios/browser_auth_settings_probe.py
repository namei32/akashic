#!/usr/bin/env python3
"""真实浏览器与真实 PluginManager + WebShell 验证 web_auth、Onboarding 与声明式 plugin_settings。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

_PROBE_PLUGIN = '''from __future__ import annotations

from collections.abc import Mapping
from pydantic import BaseModel, ConfigDict

from agent.plugin_composition import Context
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from plugins.onboarding.contract import ONBOARDING, Ability
from plugins.plugin_settings.contract import (
    SETTINGS_FORMS,
    SettingsField,
    SettingsForm,
    Setup,
    declare_settings,
    declare_setup,
)

api_version = 3
name = "probe_settings"
version = "1.0.0"
desc = "浏览器设置与引导验证探针"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = "default-note"
    flag: bool = False


FORM = SettingsForm(
    title="探针设置",
    description="真实浏览器设置修改、未保存拦截与持久化验证表单",
    fields=(
        SettingsField("note", "备注", kind="text", hint="验证持久化文本"),
        SettingsField("flag", "开关", kind="toggle", hint="验证布尔开关"),
    ),
    setup=Setup(
        group="probe_setup",
        title="探针引导配置",
        ability=Ability(
            pitch="真实浏览器端到端引导",
            benefit="确认首次进入展示引导并能跳转设置",
            required=True,
        ),
    ),
)


async def apply(ctx: Context) -> None:
    async def status() -> Mapping[str, object]:
        cfg = Config.model_validate(ctx.config)
        return {"ready": cfg.note != "default-note", "reason": "等待设置备注"}

    _ = await ctx.inject(
        (SETTINGS_FORMS, PLUGIN_CONFIG),
        lambda child: declare_settings(child, Config, FORM, status=status),
        name="settings",
    )
    _ = await ctx.inject(
        (SETTINGS_FORMS, PLUGIN_CONFIG, ONBOARDING),
        lambda child: declare_setup(child, Config, FORM, status=status),
        name="onboarding",
    )
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _prepare_isolated_tree(directory: Path) -> tuple[Path, Path, Path]:
    from agent.plugins.bundles import set_plugin_choice
    from agent.plugins.selection import PluginSelection
    from agent.plugins.static_manifest import load_static_plugin_manifest

    workspace, home, sources = directory / "workspace", directory / "home", directory / "sources"
    workspace.mkdir(parents=True)
    home.mkdir(parents=True)
    PluginSelection(workspace).initialize()
    shutil.copytree(ROOT / "plugins", sources, ignore=shutil.ignore_patterns("__pycache__"))
    probe_dir = sources / "probe_settings"
    probe_dir.mkdir()
    (probe_dir / "plugin.py").write_text(_PROBE_PLUGIN, encoding="utf-8")

    enabled = {
        "web-auth",
        "ledger",
        "sources",
        "channels",
        "akashic_clients",
        "ui",
        "shell-ui",
        "conversation-ui",
        "onboarding",
        "plugin_settings",
        "probe_settings",
    }
    for path in sources.iterdir():
        if (path / "plugin.py").is_file():
            plugin_name = load_static_plugin_manifest(path).name
            _ = set_plugin_choice(workspace, plugin_name, enabled=plugin_name in enabled)
    return workspace, home, sources


def _read_auth_inputs(workspace: Path) -> tuple[str, str]:
    from plugins.web_auth.state import OwnerAuth

    root = workspace / "web-auth"
    initial_password = (root / "initial-password").read_text(encoding="utf-8").strip()
    ticket = OwnerAuth(root).issue_ticket()
    return initial_password, ticket


def _detect_chrome() -> str | None:
    for env_key in ("CHROMIUM_PATH", "CHROME_BIN"):
        value = os.environ.get(env_key)
        if value and Path(value).is_file():
            return value
    for candidate in (shutil.which("google-chrome"), shutil.which("chromium"), "/opt/google/chrome/chrome", "/usr/bin/chromium"):
        if candidate and Path(candidate).is_file():
            return candidate
    cache_root = Path.home() / ".cache" / "ms-playwright"
    if cache_root.is_dir():
        for entry in sorted(cache_root.iterdir(), reverse=True):
            chrome = entry / "chrome-linux64" / "chrome"
            if chrome.is_file():
                return str(chrome)
    return None


async def _run_probe() -> int:
    from agent.plugins.manager import PluginManager
    from bootstrap.web_shell import create_web_shell_server

    detected_chrome = _detect_chrome()
    browsers_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path.home() / ".cache" / "ms-playwright")
    with tempfile.TemporaryDirectory(prefix="akashic-browser-auth-") as td:
        root_dir = Path(td)
        workspace, home, sources = await asyncio.to_thread(_prepare_isolated_tree, root_dir)
        os.environ.update(
            HOME=str(home),
            AKASHIC_WORKSPACE=str(workspace),
            AKASHIC_PLUGIN_HOME=str(home),
            AKASHIC_PLUGIN_DISTRIBUTION="",
            AKASHIC_EXTRA_PLUGIN_DIRS="",
            AKASHIC_EXECUTION_MODE="local",
        )
        node_env = {k: v for k, v in os.environ.items() if k not in {"DISPLAY", "WAYLAND_DISPLAY"}}
        node_env["PLAYWRIGHT_BROWSERS_PATH"] = browsers_path
        if detected_chrome and not node_env.get("CHROMIUM_PATH"):
            node_env["CHROMIUM_PATH"] = detected_chrome
        manager = PluginManager([sources], workspace=workspace, installed_cache_root=home / "cache")
        shell = None
        shell_task: asyncio.Task[None] | None = None
        try:
            await manager.load_all()
            port = _free_port()
            shell = create_web_shell_server(workspace, host="127.0.0.1", port=port)
            shell_task = asyncio.create_task(shell.serve(), name="probe_web_shell")
            started = await asyncio.to_thread(shell.startup_event.wait, 10)
            if not started or not shell.started:
                raise RuntimeError("WebShell 未在期限内启动")

            initial_pw, ticket = await asyncio.to_thread(_read_auth_inputs, workspace)
            proc = await asyncio.create_subprocess_exec(
                "node",
                str(ROOT / "scripts" / "scenarios" / "browser_auth_settings_probe.mjs"),
                f"--url=http://127.0.0.1:{port}",
                f"--initial-password={initial_pw}",
                f"--ticket={ticket}",
                cwd=str(ROOT),
                env=node_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
            if stderr:
                sys.stderr.write(stderr.decode("utf-8", errors="replace"))
            if stdout:
                sys.stdout.write(stdout.decode("utf-8", errors="replace"))
            data = json.loads(stdout.decode("utf-8")) if stdout else {"all_passed": False}
            return 0 if proc.returncode == 0 and bool(data.get("all_passed")) else 1
        finally:
            if shell is not None:
                shell.should_exit = True
            if shell_task is not None:
                try:
                    await asyncio.wait_for(shell_task, timeout=10)
                except (asyncio.CancelledError, TimeoutError):
                    _ = shell_task.cancel()
            await manager.terminate_all()


def main() -> int:
    return asyncio.run(_run_probe())


if __name__ == "__main__":
    raise SystemExit(main())
