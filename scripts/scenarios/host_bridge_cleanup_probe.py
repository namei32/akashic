"""Stage 5 local probe: Host Bridge cross-boot fencing, orphan cleanup, and lease reaping."""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile
import time

from plugins.host_execution.bridge import transport
from plugins.host_execution.bridge.client import HostBridgeShellProcessManager
from plugins.host_execution.bridge.factory import HostBridgeRpcError
from plugins.host_execution.bridge.server import HostBridgeService

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RELEASE_COMMIT = "a" * 40
_TOOLCHAIN_DIGEST = "b" * 64
_PID_PATTERN = re.compile(r"PID=(\d+)")
_SLEEP_CODE = "import os, time; print(f'PID={os.getpid()}', flush=True); time.sleep(60)"


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """Single probe check outcome."""

    name: str
    passed: bool
    detail: str


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_pid_dead(pid: int, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not _pid_alive(pid)


async def _spawn_sleep_child(
    client: HostBridgeShellProcessManager, owner_session_key: str, workdir: Path, *, yield_ms: int = 800
) -> tuple[int, int]:
    argv = [sys.executable, "-c", _SLEEP_CODE]
    result = await client.exec_command(
        command=" ".join(argv), argv=argv, cwd=workdir, env={}, tty=False,
        yield_time_ms=yield_ms, max_output_tokens=256, hard_timeout_s=120, owner_session_key=owner_session_key,
    )
    if result.execution_id is None:
        raise RuntimeError(f"Expected active child execution, exited early: {result}")
    execution_id = result.execution_id
    chunks = [result.output.decode("utf-8", errors="replace")]
    for _ in range(10):
        if match := _PID_PATTERN.search("".join(chunks)):
            return execution_id, int(match.group(1))
        polled = await client.write_stdin(
            execution_id=execution_id, chars="", yield_time_ms=400,
            max_output_tokens=256, owner_session_key=owner_session_key,
        )
        chunks.append(polled.output.decode("utf-8", errors="replace"))
    raise RuntimeError(f"Child PID not observed in output: {''.join(chunks)!r}")


def _new_client(socket_path: Path, boot_id: str, token: str) -> HostBridgeShellProcessManager:
    return HostBridgeShellProcessManager(
        socket_path=socket_path, boot_id=boot_id, token=token,
        expected_release_commit=_RELEASE_COMMIT, expected_toolchain_digest=_TOOLCHAIN_DIGEST,
    )


@asynccontextmanager
async def _running_bridge(*, lease_timeout_s: float, tracked_pids: list[int]) -> AsyncGenerator[tuple[Path, Path, str], None]:
    probe_root = Path(tempfile.mkdtemp(prefix="hb-probe-", dir="/tmp"))
    socket_path = probe_root / "bridge.sock"
    workdir = probe_root / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(16)
    service = HostBridgeService(
        token=token, lease_timeout_s=lease_timeout_s, artifact_root=probe_root / "artifacts",
        release_commit=_RELEASE_COMMIT, toolchain_digest=_TOOLCHAIN_DIGEST,
        runtime_checkout=_REPO_ROOT, bridge_python=Path(sys.executable),
    )
    server = transport.Server(service)
    await server.start(socket_path)
    os.chmod(socket_path, 0o600)
    watchdog = asyncio.create_task(service.reap_expired(), name="probe-reaper")
    try:
        yield socket_path, workdir, token
    finally:
        _ = watchdog.cancel()
        _ = await asyncio.gather(watchdog, return_exceptions=True)
        await service.shutdown()
        await server.stop()
        socket_path.unlink(missing_ok=True)
        for pid in tracked_pids:
            if _pid_alive(pid):
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
        shutil.rmtree(probe_root, ignore_errors=True)


async def _run_all_probes() -> list[CheckOutcome]:
    tracked_pids: list[int] = []
    outcomes: list[CheckOutcome] = []

    async def record(name: str, fn: Callable[[], Awaitable[str]]) -> None:
        try:
            outcomes.append(CheckOutcome(name=name, passed=True, detail=await fn()))
        except Exception as exc:
            outcomes.append(CheckOutcome(name=name, passed=False, detail=f"{type(exc).__name__}: {exc}"))

    # Lease > _HEARTBEAT_INTERVAL_S (2.0s) for cross-boot and owner operations.
    async with _running_bridge(lease_timeout_s=5.0, tracked_pids=tracked_pids) as (socket_path, workdir, token):
        async def check_boot_fencing() -> str:
            client_a = _new_client(socket_path, "boot-a", token)
            try:
                claim_a = await client_a.claim_boot()
                assert claim_a["ownerBootId"] == "boot-a"
                exec_id, pid = await _spawn_sleep_child(client_a, "session:boot-a", workdir)
                tracked_pids.append(pid)
                assert _pid_alive(pid) and exec_id in await client_a.active_execution_ids()
            finally:
                # Simulate Core A crashing abruptly without calling ShutdownManager.
                await client_a.close_transport()

            client_b = _new_client(socket_path, "boot-b", token)
            try:
                claim_b = await client_b.claim_boot()
                assert claim_b["ownerBootId"] == "boot-b" and claim_b["previousBootId"] == "boot-a"
                assert claim_b["cleanedManagerCount"] == 1 and claim_b["cleanedExecutionCount"] >= 1
                assert await _wait_pid_dead(pid), f"orphan pid {pid} survived ClaimBoot"
                return f"reaped pid={pid}, managers={claim_b['cleanedManagerCount']}, executions={claim_b['cleanedExecutionCount']}"
            finally:
                await client_b.close_transport()

        async def check_stale_boot_rejected() -> str:
            stale = _new_client(socket_path, "boot-a", token)
            try:
                for op in ("probe", "exec"):
                    rejected = False
                    try:
                        if op == "probe":
                            _ = await stale.probe()
                        else:
                            _ = await stale.exec_command(
                                command="echo stale", argv=[sys.executable, "-c", "print('stale')"],
                                cwd=workdir, env={}, tty=False, yield_time_ms=500,
                                max_output_tokens=64, hard_timeout_s=10, owner_session_key="session:stale",
                            )
                    except HostBridgeRpcError:
                        rejected = True
                    assert rejected, f"stale boot {op} unexpectedly succeeded"
                return "stale boot-a Probe and Exec both rejected via HostBridgeRpcError"
            finally:
                await stale.close_transport()

        async def check_owner_and_shutdown() -> str:
            client_c = _new_client(socket_path, "boot-c", token)
            try:
                claim_c = await client_c.claim_boot()
                assert claim_c["ownerBootId"] == "boot-c"
                _, pid = await _spawn_sleep_child(client_c, "session:owner-c", workdir)
                tracked_pids.append(pid)
                assert _pid_alive(pid)
                report = await client_c.terminate_owner("session:owner-c")
                assert not report.failures and len(report.cleaned_execution_ids) >= 1
                assert await _wait_pid_dead(pid), f"pid {pid} survived terminate_owner"
                shutdown_report = await client_c.shutdown()
                assert not shutdown_report.failures
                return f"terminate_owner cleaned={report.cleaned_execution_ids}, clean ShutdownManager ok"
            finally:
                await client_c.close_transport()

        await record("boot_fencing_reaps_orphan_processes", check_boot_fencing)
        await record("stale_boot_client_rejected_after_fencing", check_stale_boot_rejected)
        await record("owner_cleanup_and_clean_shutdown", check_owner_and_shutdown)

    # Short lease timeout (0.8s) to test watchdog expiry quickly.
    async with _running_bridge(lease_timeout_s=0.8, tracked_pids=tracked_pids) as (socket_path, workdir, token):
        async def check_lease_timeout_reap() -> str:
            client = _new_client(socket_path, "boot-lease", token)
            try:
                _ = await client.claim_boot()
                _, pid = await _spawn_sleep_child(client, "session:lease-drop", workdir, yield_ms=250)
                tracked_pids.append(pid)
                assert _pid_alive(pid)
            finally:
                await client.close_transport()
            assert await _wait_pid_dead(pid, timeout_s=5.0), f"pid {pid} not reaped on lease expiry"
            return f"watchdog reaped abandoned pid={pid} after lease_timeout_s=0.8"

        await record("lease_timeout_reaps_abandoned_manager", check_lease_timeout_reap)

    return outcomes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Host Bridge cross-boot process cleanup locally.")
    _ = parser.add_argument("--json", action="store_true", help="Emit JSON output only.")
    args = parser.parse_args(argv)

    outcomes = asyncio.run(_run_all_probes())
    passed = all(item.passed for item in outcomes)
    payload: dict[str, object] = {"probe": "host_bridge_cleanup", "passed": passed, "checks": [asdict(item) for item in outcomes]}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for item in outcomes:
            print(f"[{'PASS' if item.passed else 'FAIL'}] {item.name}: {item.detail}")
        print(json.dumps(payload, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
