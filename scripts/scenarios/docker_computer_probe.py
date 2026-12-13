"""Stage 5 local probe: one-click Docker Computer lifecycle & gateway smoke check."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import secrets
import subprocess
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

_REPO_ROOT = Path(__file__).resolve().parents[2]
_COMPUTER_DIR = _REPO_ROOT / "docker" / "computer"
_DEFAULT_TEST_FILES = ("test/computer_lifecycle.test.mjs", "test/spaces.test.mjs", "test/accessibility.test.mjs")


@dataclass(frozen=True, slots=True)
class ProbeStep:
    """Recorded verification step for Docker Computer probe."""

    name: str
    status: str
    detail: str


def _run_cmd(args: list[str], *, cwd: Path | None = None, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout, check=False)


def _http_json(
    url: str, *, method: str = "GET", payload: dict[str, Any] | None = None, timeout: float = 35.0
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"content-type": "application/json"} if data is not None else {}
    try:
        with urlopen(Request(url, data=data, headers=headers, method=method), timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}") from exc


def _read_first_sse_state(url: str, timeout: float = 10.0) -> dict[str, Any]:
    with urlopen(Request(url, method="GET"), timeout=timeout) as resp:
        assert resp.status == 200
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            event = json.loads(line[len("data:") :].strip())
            if event.get("type") == "state":
                return event
    raise RuntimeError(f"No state event received from {url}")


def _discover_local_image() -> str | None:
    proc = _run_cmd(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}", "ghcr.io/namei32/akashic-computer"])
    if proc.returncode != 0:
        return None
    return next((line.strip() for line in proc.stdout.splitlines() if line.strip() and "<none>" not in line), None)


def _published_port(container: str, container_port: str) -> int:
    proc = _run_cmd(["docker", "port", container, container_port], timeout=10.0)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"docker port {container} {container_port} failed: {proc.stderr.strip()}")
    return int(proc.stdout.splitlines()[0].strip().rsplit(":", 1)[1])


def _wait_ready_health(base_url: str, container: str, timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_error = "unpolled"
    while time.monotonic() < deadline:
        inspect = _run_cmd(["docker", "inspect", "--format", "{{.State.Running}}", container], timeout=5.0)
        if inspect.returncode == 0 and inspect.stdout.strip() == "false":
            logs = _run_cmd(["docker", "logs", "--tail", "40", container], timeout=5.0)
            raise RuntimeError(f"Container exited during startup:\n{logs.stdout}\n{logs.stderr}")
        try:
            status, payload = _http_json(f"{base_url}/health", timeout=3.0)
            if status == 200 and payload.get("status") == "ready":
                return payload
        except (URLError, TimeoutError, RuntimeError, OSError) as exc:
            last_error = str(exc)
        time.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for {base_url}/health: {last_error}")


def _run_node_tests() -> ProbeStep:
    proc = _run_cmd(["node", "--test", *_DEFAULT_TEST_FILES], cwd=_COMPUTER_DIR, timeout=60.0)
    if proc.returncode != 0:
        return ProbeStep("computer_lifecycle_node_tests", "failed", (proc.stdout + "\n" + proc.stderr).strip()[-800:])
    summary = next((line.strip() for line in proc.stdout.splitlines() if line.startswith("# pass ")), "passed")
    return ProbeStep("computer_lifecycle_node_tests", "passed", summary)


def _run_live_container(image: str) -> ProbeStep:
    container = f"akashic-computer-probe-{secrets.token_hex(4)}"
    seccomp_profile = _REPO_ROOT / "plugins" / "host_execution" / "userns-seccomp.json"
    start = _run_cmd(
        [
            "docker", "run", "-d", "--label", "akashic.probe=docker-computer", "--name", container,
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--security-opt", f"seccomp={seccomp_profile}",
            "-p", "127.0.0.1:0:8080", "-p", "127.0.0.1:0:19827", "-e", "COMPUTER_IDLE_MS=20000", image,
        ],
        timeout=30.0,
    )
    if start.returncode != 0:
        return ProbeStep("live_container_lifecycle_smoke", "failed", start.stderr.strip())
    try:
        base_url = f"http://127.0.0.1:{_published_port(container, '8080/tcp')}"
        spaces_url = f"http://127.0.0.1:{_published_port(container, '19827/tcp')}"

        health = _wait_ready_health(base_url, container)
        assert health.get("control") == "ready" and health.get("browser") == "sleeping", f"unexpected health: {health}"

        _, driver_status = _http_json(f"{base_url}/driver/status")
        assert driver_status.get("version") == 3 and driver_status.get("ready") is True
        assert driver_status.get("browser", {}).get("state") == "sleeping"

        _, spaces_health = _http_json(f"{spaces_url}/spaces/health")
        assert spaces_health.get("ok") is True and spaces_health.get("state") == "sleeping"
        assert _read_first_sse_state(f"{base_url}/events").get("browser", {}).get("state") == "sleeping"

        run_code = (
            "var tab = await browser.tabs.new(); "
            "await tab.goto('data:text/html,<title>ProbeOK</title><h1>AkashicProbe</h1>'); "
            "nodeRepl.write(await tab.ax.get());"
        )
        status_code, exec_reply = _http_json(
            f"{base_url}/driver/run", method="POST", timeout=40.0,
            payload={"context": {"session_id": "probe", "turn_id": "t1", "call_id": "c1"}, "code": run_code, "timeoutMs": 30000},
        )
        assert status_code == 200
        text_out = "\n".join(item.get("text", "") for item in exec_reply.get("content", []) if item.get("type") == "text")
        assert "AkashicProbe" in text_out, f"unexpected ax output: {text_out!r}"

        _, end_reply = _http_json(
            f"{base_url}/driver/run", method="POST",
            payload={"context": {"session_id": "probe", "turn_id": "t1", "call_id": "c2"}, "endTurn": True},
        )
        assert end_reply.get("call_id") == "c2"
        _, ready_status = _http_json(f"{base_url}/driver/status")
        assert ready_status.get("browser", {}).get("state") == "ready", f"expected ready browser: {ready_status}"

        # ADR 0115: manual /restart is rejected unless Computer is in 'failed' state.
        restart_rejected = False
        try:
            _ = _http_json(f"{base_url}/restart", method="POST", timeout=10.0)
        except RuntimeError as exc:
            assert "only a failed Computer can be restarted" in str(exc), str(exc)
            restart_rejected = True
        assert restart_rejected, "expected /restart while ready to be rejected"

        stop = _run_cmd(["docker", "stop", "-t", "20", container], timeout=35.0)
        assert stop.returncode == 0, f"docker stop failed: {stop.stderr.strip()}"
        exit_proc = _run_cmd(["docker", "inspect", "--format", "{{.State.ExitCode}}", container], timeout=10.0)
        # tini + /bin/sh returns 0 or 143 (128+SIGTERM) on graceful SIGTERM, never 137 (SIGKILL).
        assert exit_proc.stdout.strip() in {"0", "143"}, f"unexpected stop exit code: {exit_proc.stdout.strip()}"
        logs = _run_cmd(["docker", "logs", container], timeout=10.0)
        assert "Computer driver input release confirmed" in (logs.stdout + "\n" + logs.stderr)
        return ProbeStep(
            "live_container_lifecycle_smoke", "passed",
            f"image={image}, cold=sleeping, wake+ax+endTurn+restart-guard+stop(exit={exit_proc.stdout.strip()}) ok",
        )
    except Exception as exc:
        logs = _run_cmd(["docker", "logs", "--tail", "30", container], timeout=5.0)
        tail = (logs.stdout + "\n" + logs.stderr).strip()[-400:]
        return ProbeStep("live_container_lifecycle_smoke", "failed", f"{type(exc).__name__}: {exc}" + (f" | logs: {tail}" if tail else ""))
    finally:
        _ = _run_cmd(["docker", "rm", "-f", container], timeout=15.0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Docker Computer lifecycle locally.")
    _ = parser.add_argument("--image", help="Container image ref (auto-detects local ghcr.io/namei32/akashic-computer:* if omitted).")
    _ = parser.add_argument("--build", action="store_true", help="Build docker/computer/Dockerfile into a temporary probe tag.")
    _ = parser.add_argument("--node-tests-only", action="store_true", help="Run only docker/computer Node lifecycle tests.")
    _ = parser.add_argument("--json", action="store_true", help="Emit JSON output only.")
    args = parser.parse_args(argv)

    steps: list[ProbeStep] = [_run_node_tests()]
    exit_code = 0 if steps[0].status == "passed" else 1
    if exit_code == 0 and not args.node_tests_only:
        info = _run_cmd(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=10.0)
        if info.returncode != 0:
            steps.append(ProbeStep("docker_daemon_and_image", "blocked", f"Docker daemon unavailable: {info.stderr.strip()}"))
            exit_code = 2
        else:
            image: str | None = args.image
            if args.build:
                tag = f"akashic-computer:probe-{secrets.token_hex(4)}"
                build = _run_cmd(["docker", "build", "-f", "docker/computer/Dockerfile", "-t", tag, "."], cwd=_REPO_ROOT, timeout=1800.0)
                if build.returncode != 0:
                    steps.append(ProbeStep("docker_daemon_and_image", "failed", build.stderr.strip()[-600:]))
                    exit_code = 1
                else:
                    image = tag
            elif not image:
                image = _discover_local_image()

            if image and exit_code == 0:
                steps.append(ProbeStep("docker_daemon_and_image", "passed", f"docker={info.stdout.strip()}, image={image}"))
                live = _run_live_container(image)
                steps.append(live)
                if live.status != "passed":
                    exit_code = 1
            elif exit_code == 0:
                steps.append(ProbeStep("docker_daemon_and_image", "blocked", "No local akashic-computer image found; pass --image or --build"))
                exit_code = 2

    payload: dict[str, object] = {"probe": "docker_computer", "passed": exit_code == 0, "steps": [asdict(step) for step in steps]}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for step in steps:
            print(f"[{step.status.upper()}] {step.name}: {step.detail}")
        print(json.dumps(payload, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
