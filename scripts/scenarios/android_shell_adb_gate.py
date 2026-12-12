"""Stage 5 device gate: Android Shell isolated ADB acceptance runner enforcing TST-008."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
from typing import Any

_DEFAULT_PROTECTED = ("com.akashic.shell",)
_APP_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
_AAPT_PKG_RE = re.compile(r"package:\s+name='([^']+)'")
_INSTR_TARGET_RE = re.compile(r"instrumentation:.*?name='([^']+)'")
_INST_STATUS_LINE_RE = re.compile(r"^INSTRUMENTATION_STATUS:\s*([^=]+)=(.*)$")
_INST_CODE_RE = re.compile(r"^INSTRUMENTATION_STATUS_CODE:\s*(-?\d+)\s*$")
_OK_COUNT_RE = re.compile(r"^OK\s*\((\d+)\s+tests?\)", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class GateConfig:
    """Configuration for a single isolated Android Shell ADB gate run."""

    android_repo: Path
    app_apk: Path
    test_apk: Path
    runner: str = "androidx.test.runner.AndroidJUnitRunner"
    profile: str = "isolated-shell"
    serial: str | None = None
    app_id: str | None = None
    test_app_id: str | None = None
    expected_run_id: str | None = None
    expected_tests: int = 1
    expected_method: str | None = None
    build_cmd: str | None = None
    adb_bin: str | None = None
    reverse_specs: tuple[str, ...] = ()
    protected_packages: tuple[str, ...] = _DEFAULT_PROTECTED
    report_path: Path | None = None


def _run(args: list[str], *, cwd: Path | None = None, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout, check=False)


def _git_identity(repo: Path) -> tuple[str, str, bool]:
    head = _run(["git", "rev-parse", "HEAD"], cwd=repo, timeout=15.0)
    tree = _run(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, timeout=15.0)
    status = _run(["git", "status", "--porcelain"], cwd=repo, timeout=15.0)
    if head.returncode != 0 or tree.returncode != 0 or status.returncode != 0:
        raise RuntimeError(f"Invalid git repo {repo}: {head.stderr or status.stderr}")
    return head.stdout.strip(), tree.stdout.strip(), status.stdout.strip() == ""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inspect_apk_id(apk: Path) -> tuple[str | None, str | None]:
    if aapt2 := shutil.which("aapt2"):
        proc = _run([aapt2, "dump", "badging", str(apk)], timeout=20.0)
        if proc.returncode == 0:
            pkg, inst = _AAPT_PKG_RE.search(proc.stdout), _INSTR_TARGET_RE.search(proc.stdout)
            return (pkg.group(1) if pkg else None, inst.group(1) if inst else None)
    if apkanalyzer := shutil.which("apkanalyzer"):
        proc = _run([apkanalyzer, "manifest", "application-id", str(apk)], timeout=20.0)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip(), None
    return None, None


def _parse_packages_u(stdout: str) -> set[str]:
    return {line.strip()[len("package:") :].strip() for line in stdout.splitlines() if line.strip().startswith("package:")}


def parse_instrument_output(
    stdout: str, *, exit_code: int, expected_tests: int, expected_method: str | None
) -> dict[str, Any]:
    """Verify `am instrument -r` oracle beyond process exit code (TST-008)."""
    passed_tests: set[str] = set()
    failed_tests: set[str] = set()
    current: dict[str, str] = {}
    short_msg = ""

    for line in (raw.strip() for raw in stdout.splitlines()):
        if match := _INST_STATUS_LINE_RE.match(line):
            current[match.group(1).strip()] = match.group(2).strip()
        elif match := _INST_CODE_RE.match(line):
            code = int(match.group(1))
            test_name = f"{current.get('class', '')}#{current.get('test', '')}".strip("#")
            if code == 0 and test_name:
                passed_tests.add(test_name)
            elif code in {-1, -2} and test_name:
                failed_tests.add(test_name)
            current.clear()
        elif line.startswith("shortMsg="):
            short_msg = line[len("shortMsg=") :].strip()

    ok_match = _OK_COUNT_RE.search(stdout)
    reported_ok = int(ok_match.group(1)) if ok_match else len(passed_tests)
    aborted = any(m in stdout for m in ("Process crashed", "INSTRUMENTATION_FAILED", "FAILURES!!!", "shortMsg=Process crashed"))
    missing_method = bool(expected_method and not any(n == expected_method or n.endswith(f"#{expected_method}") for n in passed_tests))
    tests_run = max(reported_ok, len(passed_tests)) if not aborted and not failed_tests else len(passed_tests)
    ok = exit_code == 0 and not aborted and not failed_tests and tests_run >= max(1, expected_tests) and not missing_method
    return {
        "passed": ok, "exit_code": exit_code, "tests_run": tests_run, "expected_tests": expected_tests,
        "passed_tests": sorted(passed_tests), "failed_tests": sorted(failed_tests),
        "expected_method_matched": not missing_method, "aborted": aborted, "short_msg": short_msg,
    }


def _snapshot_protected(adb: str, serial: str, packages: tuple[str, ...]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for pkg in packages:
        text = _run([adb, "-s", serial, "shell", "dumpsys", "package", pkg], timeout=20.0).stdout
        if "Unable to find package:" in text or not text.strip():
            out[pkg] = {"installed": "false"}
            continue
        fields = {"installed": "true"}
        for key in ("versionCode", "versionName", "firstInstallTime", "lastUpdateTime", "codePath", "dataDir"):
            if m := re.search(rf"\b{key}=([^\s]+)", text):
                fields[key] = m.group(1)
        out[pkg] = fields
    return out


def _select_device(adb: str, requested_serial: str | None) -> tuple[str | None, dict[str, str]]:
    proc = _run([adb, "devices", "-l"], timeout=15.0)
    if proc.returncode != 0:
        return None, {"error": f"adb devices failed: {proc.stderr.strip()}"}
    devices = [(parts[0], line.strip()) for line in proc.stdout.splitlines()[1:] if len(parts := line.split()) >= 2 and parts[1] == "device"]
    if not devices:
        return None, {"error": "No online ADB device in 'device' state"}
    if requested_serial:
        matched = [row for row in devices if row[0] == requested_serial]
        return (matched[0][0], {"line": matched[0][1]}) if matched else (None, {"error": f"Requested serial {requested_serial!r} not found"})
    if len(devices) > 1:
        return None, {"error": f"Multiple ADB devices attached ({[d[0] for d in devices]}); pass --serial"}
    return devices[0][0], {"line": devices[0][1]}


def run_gate(config: GateConfig) -> tuple[int, dict[str, Any]]:
    """Execute one isolated Android Shell ADB gate run adhering strictly to TST-008."""
    adb_calls = 0
    owned_packages: list[str] = []
    added_reverses: list[str] = []
    report: dict[str, Any] = {
        "gate_result": "failed_setup", "profile": config.profile, "source": {}, "apks": {}, "device": {},
        "protected_before": {}, "protected_after": {}, "instrument_oracle": {},
        "cleanup": {"owned_packages": [], "residual_packages": [], "reverses_removed": []}, "adb_calls_made": 0,
    }

    def finalize(code: int, status: str, reason: str) -> tuple[int, dict[str, Any]]:
        report["gate_result"], report["reason"], report["adb_calls_made"] = status, reason, adb_calls
        if config.report_path is not None:
            config.report_path.parent.mkdir(parents=True, exist_ok=True)
            _ = config.report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return code, report

    def adb_call(adb_bin: str, args: list[str], *, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        nonlocal adb_calls
        adb_calls += 1
        return _run([adb_bin, *args], timeout=timeout)

    git_dir_proc = _run(["git", "rev-parse", "--git-dir"], cwd=config.android_repo, timeout=10.0)
    if git_dir_proc.returncode != 0:
        return finalize(2, "failed_setup", f"Invalid git repo: {config.android_repo}")
    git_dir = Path(git_dir_proc.stdout.strip())
    if not git_dir.is_absolute():
        git_dir = (config.android_repo / git_dir).resolve()
    lock_file = git_dir / "akashic-adb-gate.lock"

    with lock_file.open("w", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return finalize(2, "failed_setup", f"Another ADB gate already holds lock {lock_file}")

        initial_head, initial_tree, clean_start = _git_identity(config.android_repo)
        report["source"] = {"head": initial_head, "tree": initial_tree, "clean_start": clean_start}
        if not clean_start:
            return finalize(2, "failed_setup", "Android worktree is dirty before build; refusing ADB calls")
        if config.build_cmd and _run(["bash", "-lc", config.build_cmd], cwd=config.android_repo, timeout=600.0).returncode != 0:
            return finalize(2, "failed_setup", "Candidate build failed")

        head_now, tree_now, clean_now = _git_identity(config.android_repo)
        if not clean_now or head_now != initial_head or tree_now != initial_tree:
            report["source"]["drift"] = {"head": head_now, "tree": tree_now, "clean": clean_now}
            return finalize(2, "failed_setup", "Source commit/tree drifted after build; aborting before ADB")
        if not config.app_apk.is_file() or not config.test_apk.is_file():
            return finalize(2, "failed_setup", "Candidate app_apk or test_apk file is missing")

        detected_app, _ = _inspect_apk_id(config.app_apk)
        detected_test, detected_runner = _inspect_apk_id(config.test_apk)
        app_id, test_app_id = config.app_id or detected_app, config.test_app_id or detected_test
        if not app_id or not test_app_id:
            return finalize(2, "failed_setup", "Could not read app/test application ID")
        if not _APP_ID_RE.fullmatch(app_id) or not _APP_ID_RE.fullmatch(test_app_id) or app_id == test_app_id:
            return finalize(2, "failed_setup", f"Invalid or identical run-specific IDs: app={app_id!r}, test={test_app_id!r}")
        if config.expected_run_id and config.expected_run_id not in app_id:
            return finalize(2, "failed_setup", f"app_id {app_id!r} missing expected_run_id {config.expected_run_id!r}")
        if app_id in config.protected_packages or test_app_id in config.protected_packages:
            return finalize(2, "blocked", "Candidate package matches protected package; refusing")

        report["apks"] = {
            "app_id": app_id, "test_app_id": test_app_id, "runner": detected_runner or config.runner,
            "app_sha256": _sha256_file(config.app_apk), "test_sha256": _sha256_file(config.test_apk),
        }
        adb = config.adb_bin or shutil.which("adb")
        if not adb:
            return finalize(3, "blocked", "adb binary not installed in PATH")

        adb_calls += 1
        serial, dev_info = _select_device(adb, config.serial)
        if serial is None:
            return finalize(3, "blocked", dev_info["error"])
        props = adb_call(adb, ["-s", serial, "shell", "getprop", "ro.build.version.sdk"], timeout=15.0)
        report["device"] = {"serial": serial, "api_level": props.stdout.strip(), **dev_info}

        pkg_proc = adb_call(adb, ["-s", serial, "shell", "pm", "list", "packages", "-u"], timeout=20.0)
        if pkg_proc.returncode != 0:
            return finalize(3, "blocked", f"pm list packages -u failed: {pkg_proc.stderr.strip()}")
        existing = _parse_packages_u(pkg_proc.stdout)
        collisions = [pkg for pkg in (app_id, test_app_id) if pkg in existing]
        if collisions:
            return finalize(3, "blocked", f"Collision in pm list packages -u (no replace allowed): {collisions}")

        report["protected_before"] = _snapshot_protected(adb, serial, config.protected_packages)
        adb_calls += len(config.protected_packages)
        test_ok, test_reason = False, ""
        try:
            for pkg, apk_path in ((app_id, config.app_apk), (test_app_id, config.test_apk)):
                inst = adb_call(adb, ["-s", serial, "install", str(apk_path)], timeout=90.0)
                if inst.returncode != 0:
                    raise RuntimeError(f"install_failed:{pkg}: {(inst.stdout + inst.stderr).strip()}")
                owned_packages.append(pkg)

            for spec in config.reverse_specs:
                remote, local = spec.split(":", 1)
                if adb_call(adb, ["-s", serial, "reverse", remote, local], timeout=15.0).returncode != 0:
                    raise RuntimeError(f"reverse_failed:{spec}")
                added_reverses.append(remote)

            instr_args = ["-s", serial, "shell", "am", "instrument", "-r", "-w"]
            if config.expected_method:
                instr_args.extend(["-e", "class", config.expected_method])
            instr_args.append(f"{test_app_id}/{report['apks']['runner']}")
            run_inst = adb_call(adb, instr_args, timeout=180.0)
            oracle = parse_instrument_output(
                run_inst.stdout, exit_code=run_inst.returncode, expected_tests=config.expected_tests, expected_method=config.expected_method,
            )
            report["instrument_oracle"] = oracle
            test_ok = bool(oracle["passed"])
            test_reason = "instrument oracle passed" if test_ok else "instrument oracle failed"
        except Exception as exc:
            test_ok, test_reason = False, str(exc)
        finally:
            uninstall_errors: list[str] = []
            reverses_removed: list[str] = []
            for remote in reversed(added_reverses):
                if adb_call(adb, ["-s", serial, "reverse", "--remove", remote], timeout=15.0).returncode == 0:
                    reverses_removed.append(remote)
                else:
                    uninstall_errors.append(f"reverse --remove {remote} failed")
            for pkg in reversed(owned_packages):
                uninst = adb_call(adb, ["-s", serial, "uninstall", pkg], timeout=30.0)
                if uninst.returncode != 0:
                    uninstall_errors.append(f"uninstall {pkg} failed: {(uninst.stdout + uninst.stderr).strip()}")
            post_u = adb_call(adb, ["-s", serial, "shell", "pm", "list", "packages", "-u"], timeout=20.0)
            post_pkgs = _parse_packages_u(post_u.stdout) if post_u.returncode == 0 else set(owned_packages)
            residuals = [pkg for pkg in owned_packages if pkg in post_pkgs]
            report["protected_after"] = _snapshot_protected(adb, serial, config.protected_packages)
            adb_calls += len(config.protected_packages)
            protected_changed = report["protected_before"] != report["protected_after"]
            report["cleanup"] = {
                "owned_packages": list(owned_packages), "reverses_removed": reverses_removed,
                "uninstall_errors": uninstall_errors, "residual_packages": residuals, "protected_unchanged": not protected_changed,
            }

        cleanup_ok = not uninstall_errors and not residuals and not protected_changed
        if not cleanup_ok:
            return finalize(4, "failed_cleanup", f"Cleanup incomplete; residual={residuals}")
        if not test_ok:
            return finalize(1, "failed_setup" if test_reason.startswith("install_failed:") else "failed_test", test_reason)
        return finalize(0, "passed", "Isolated ADB gate & post-cleanup verification passed")


_FAKE_ADB_SCRIPT = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
sf, lf = Path(os.environ["FAKE_ADB_STATE"]), Path(os.environ["FAKE_ADB_LOG"])
with lf.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
st = json.loads(sf.read_text(encoding="utf-8"))
a = sys.argv[1:]
if a[:2] == ["devices", "-l"]:
    print("List of devices attached\\nemulator-5554\\tdevice product:sdk model:Pixel"); sys.exit(0)
if a[:2] == ["-s", "emulator-5554"]:
    r = a[2:]
    if r == ["shell", "getprop", "ro.build.version.sdk"]: print("35"); sys.exit(0)
    if r == ["shell", "pm", "list", "packages", "-u"]:
        print("\\n".join(f"package:{p}" for p in st["packages"])); sys.exit(0)
    if r[:3] == ["shell", "dumpsys", "package"]:
        p = r[3]
        print(f"Unable to find package: {p}" if p not in st["packages"] else f"Package [{p}]\\n  versionCode=100 versionName=1.0 codePath=/data/app/{p}")
        sys.exit(0)
    if r and r[0] == "install":
        if st.get("fail_second_install") and "test" in r[-1]: print("Failure"); sys.exit(1)
        p = st["apk_map"][r[-1]]
        if p not in st["packages"]: st["packages"].append(p); sf.write_text(json.dumps(st), encoding="utf-8")
        print("Success"); sys.exit(0)
    if r[:1] == ["uninstall"]:
        p = r[1]
        if st.get("keep_residual") == p: print("Failure"); sys.exit(1)
        if p in st["packages"]: st["packages"].remove(p); sf.write_text(json.dumps(st), encoding="utf-8")
        print("Success"); sys.exit(0)
    if r and r[0] == "reverse": print("ok"); sys.exit(0)
    if r[:4] == ["shell", "am", "instrument", "-r"]:
        m = st.get("instrument_mode", "pass")
        if m == "zero": print("OK (0 tests)")
        elif m == "crash": print("INSTRUMENTATION_RESULT: shortMsg=Process crashed.\\nINSTRUMENTATION_CODE: 0")
        else: print("INSTRUMENTATION_STATUS: class=com.akashic.shell.SmokeTest\\nINSTRUMENTATION_STATUS: test=testLaunch\\nINSTRUMENTATION_STATUS_CODE: 0\\nOK (1 test)")
        sys.exit(0)
sys.exit(1)
"""


def run_self_check() -> tuple[bool, list[dict[str, Any]]]:
    """Deterministically verify all 6 TST-008 gate contracts offline without a physical device."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="adb-gate-self-") as tmp:
        root = Path(tmp)
        repo = root / "android-repo"
        repo.mkdir()
        for cmd in (["git", "init"], ["git", "config", "user.email", "p@a.local"], ["git", "config", "user.name", "P"]):
            _ = _run(cmd, cwd=repo)
        _ = (repo / "README.md").write_text("clean\n", encoding="utf-8")
        _ = _run(["git", "add", "README.md"], cwd=repo)
        _ = _run(["git", "commit", "-m", "init"], cwd=repo)

        app_apk, test_apk, fake_adb = root / "app.apk", root / "test.apk", root / "adb"
        _ = app_apk.write_bytes(b"apk-app")
        _ = test_apk.write_bytes(b"apk-test")
        _ = fake_adb.write_text(_FAKE_ADB_SCRIPT, encoding="utf-8")
        fake_adb.chmod(0o755)
        state_file, log_file = root / "state.json", root / "adb.log"
        os.environ["FAKE_ADB_STATE"], os.environ["FAKE_ADB_LOG"] = str(state_file), str(log_file)
        run_id = secrets.token_hex(4)
        app_id, test_id = f"com.akashic.shell.probe_{run_id}", f"com.akashic.shell.probe_{run_id}.test"

        def reset_state(**overrides: Any) -> None:
            _ = log_file.write_text("", encoding="utf-8")
            base: dict[str, Any] = {"packages": ["com.akashic.shell"], "apk_map": {str(app_apk): app_id, str(test_apk): test_id}}
            base.update(overrides)
            _ = state_file.write_text(json.dumps(base), encoding="utf-8")

        cfg = GateConfig(
            android_repo=repo, app_apk=app_apk, test_apk=test_apk, app_id=app_id, test_app_id=test_id,
            expected_run_id=run_id, expected_method="com.akashic.shell.SmokeTest#testLaunch",
            adb_bin=str(fake_adb), reverse_specs=("tcp:18080:tcp:18080",),
        )

        reset_state()
        _ = (repo / "dirty.txt").write_text("drift\n", encoding="utf-8")
        code, rep = run_gate(cfg)
        (repo / "dirty.txt").unlink()
        results.append({"name": "dirty_tree_fails_zero_adb", "passed": code != 0 and rep["gate_result"] == "failed_setup" and rep["adb_calls_made"] == 0})

        reset_state(packages=["com.akashic.shell", app_id])
        code, rep = run_gate(cfg)
        results.append({"name": "collision_blocks_without_install", "passed": code != 0 and rep["gate_result"] == "blocked" and '"install"' not in log_file.read_text(encoding="utf-8")})

        reset_state(instrument_mode="zero")
        cz, rz = run_gate(cfg)
        reset_state(instrument_mode="crash")
        cc, rc = run_gate(cfg)
        results.append({"name": "instrument_zero_and_crash_rejected", "passed": cz != 0 and rz["gate_result"] == "failed_test" and cc != 0 and rc["gate_result"] == "failed_test" and not rc["cleanup"]["residual_packages"]})

        reset_state(fail_second_install=True)
        code, _ = run_gate(cfg)
        uninstalled = [c[-1] for line in log_file.read_text(encoding="utf-8").splitlines() if line and "uninstall" in (c := json.loads(line))]
        results.append({"name": "partial_install_cleans_only_owned", "passed": code != 0 and uninstalled == [app_id]})

        reset_state(keep_residual=app_id)
        code, rep = run_gate(cfg)
        results.append({"name": "residual_triggers_failed_cleanup", "passed": code != 0 and rep["gate_result"] == "failed_cleanup" and rep["cleanup"]["residual_packages"] == [app_id]})

        reset_state()
        code, rep = run_gate(cfg)
        results.append({"name": "clean_isolated_run_passes", "passed": code == 0 and rep["gate_result"] == "passed" and rep["cleanup"]["protected_unchanged"] and not rep["cleanup"]["residual_packages"]})

    return all(item["passed"] for item in results), results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Android Shell isolated ADB acceptance gate (TST-008).")
    _ = parser.add_argument("--self-check", action="store_true", help="Verify TST-008 gate contracts offline.")
    _ = parser.add_argument("--android-repo", type=Path, help="Clean Android Shell checkout.")
    _ = parser.add_argument("--app-apk", type=Path, help="Candidate isolated app APK.")
    _ = parser.add_argument("--test-apk", type=Path, help="Candidate androidTest APK.")
    _ = parser.add_argument("--runner", default="androidx.test.runner.AndroidJUnitRunner")
    _ = parser.add_argument("--profile", default="isolated-shell")
    _ = parser.add_argument("--serial", help="Target ADB device serial.")
    _ = parser.add_argument("--app-id", help="Explicit app application ID.")
    _ = parser.add_argument("--test-app-id", help="Explicit test application ID.")
    _ = parser.add_argument("--expected-run-id", help="Unique run token required in app_id.")
    _ = parser.add_argument("--expected-tests", type=int, default=1)
    _ = parser.add_argument("--expected-method", help="Required Class#method in instrument oracle.")
    _ = parser.add_argument("--build-cmd", help="Optional build command executed after pre-clean check.")
    _ = parser.add_argument("--adb", dest="adb_bin", help="Path to adb binary.")
    _ = parser.add_argument("--reverse", action="append", default=[], help="ADB reverse spec <remote:local>.")
    _ = parser.add_argument("--report", type=Path, help="Write JSON gate report to path.")
    args = parser.parse_args(argv)

    if args.self_check:
        ok, checks = run_self_check()
        print(json.dumps({"probe": "android_shell_adb_gate_self_check", "passed": ok, "checks": checks}, ensure_ascii=False))
        return 0 if ok else 1
    if not args.android_repo or not args.app_apk or not args.test_apk:
        parser.error("--android-repo, --app-apk, and --test-apk are required unless --self-check is set")

    code, rep = run_gate(
        GateConfig(
            android_repo=args.android_repo.resolve(), app_apk=args.app_apk.resolve(), test_apk=args.test_apk.resolve(),
            runner=args.runner, profile=args.profile, serial=args.serial, app_id=args.app_id, test_app_id=args.test_app_id,
            expected_run_id=args.expected_run_id, expected_tests=args.expected_tests, expected_method=args.expected_method,
            build_cmd=args.build_cmd, adb_bin=args.adb_bin, reverse_specs=tuple(args.reverse),
            report_path=args.report.resolve() if args.report else None,
        )
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
