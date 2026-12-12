#!/usr/bin/env python3
"""真实入口验证 files 安全/并发约束（FS-001/FS-002/WSP-002）与 codemode QuickJS 沙箱边界。"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import json
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


async def _run_files_suite(root: Path, results: dict[str, bool]) -> None:
    from plugins.files.filesystem import EditFileTool, ListDirTool, ReadFileTool, WriteFileTool
    from plugins.host_execution.contract import FileError
    from plugins.host_execution.files import Files

    allowed = root / "allowed"
    outside = root / "outside"
    allowed.mkdir()
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")
    (allowed / "link_secret.txt").symlink_to(secret)
    (allowed / "link_dir").symlink_to(outside)

    files = Files()
    reader = ReadFileTool(files, allowed)
    writer = WriteFileTool(files, allowed)
    editor = EditFileTool(files, allowed)
    lister = ListDirTool(files, allowed)
    try:
        # 1. 正常写、读与精确替换
        w1 = await writer.execute(path="hello.txt", content="line1\nline2\nline3\n")
        assert isinstance(w1, str), w1
        r1 = await reader.execute(path="hello.txt")
        assert isinstance(r1, str) and "1→line1" in r1 and "2→line2" in r1, r1
        e1 = await editor.execute(path="hello.txt", old_text="line2", new_text="LINE2")
        assert isinstance(e1, str), e1
        assert (allowed / "hello.txt").read_text(encoding="utf-8") == "line1\nLINE2\nline3\n"
        results["files_write_read_edit"] = True

        # 2. FS-001 / WSP-002：写、改、列目录拒绝越界目录与符号链接逃逸
        for escape in ("../outside/secret.txt", "link_secret.txt", "link_dir/secret.txt"):
            assert isinstance(await writer.execute(path=escape, content="PWN"), FileError), escape
            assert isinstance(await editor.execute(path=escape, old_text="TOP", new_text="BAD"), FileError), escape
        for escape_dir in ("../outside", "link_dir"):
            assert isinstance(await lister.execute(path=escape_dir), FileError), escape_dir
        assert secret.read_text(encoding="utf-8") == "TOP_SECRET"
        results["files_escape_rejected"] = True

        # 3. FS-002：缺失、多处匹配拒绝与 BOM/CRLF 保留
        assert isinstance(await editor.execute(path="hello.txt", old_text="not-there", new_text="x"), FileError)
        assert (allowed / "hello.txt").read_text(encoding="utf-8") == "line1\nLINE2\nline3\n"

        assert isinstance(await writer.execute(path="dup.txt", content="dup\ndup\n"), str)
        assert isinstance(await editor.execute(path="dup.txt", old_text="dup", new_text="x"), FileError)
        assert (allowed / "dup.txt").read_text(encoding="utf-8") == "dup\ndup\n"
        assert isinstance(await editor.execute(path="dup.txt", old_text="dup", new_text="x", replace_all=True), str)
        assert (allowed / "dup.txt").read_text(encoding="utf-8") == "x\nx\n"

        bom_file = allowed / "bom_crlf.txt"
        bom_file.write_bytes(b"\xef\xbb\xbfa\r\nb\r\nc\r\n")
        assert isinstance(await editor.execute(path="bom_crlf.txt", old_text="b", new_text="B"), str)
        assert bom_file.read_bytes() == b"\xef\xbb\xbfa\r\nB\r\nc\r\n"
        results["files_edit_precision_and_bom_crlf"] = True

        # 4. FS-001：同文件并发编辑串行加锁，不丢更新
        conc_file = allowed / "concurrent.txt"
        conc_file.write_text("".join(f"item-{i}\n" for i in range(8)), encoding="utf-8")
        outcomes = await asyncio.gather(*(
            editor.execute(path="concurrent.txt", old_text=f"item-{i}", new_text=f"DONE-{i}")
            for i in range(8)
        ))
        assert all(isinstance(item, str) for item in outcomes), outcomes
        final_text = conc_file.read_text(encoding="utf-8")
        assert all(f"DONE-{i}" in final_text and f"item-{i}" not in final_text for i in range(8)), final_text
        results["files_concurrent_edits_serialized"] = True
    finally:
        await reader.aclose()
        await writer.aclose()
        await editor.aclose()
        await lister.aclose()


async def _run_codemode_suite(root: Path, results: dict[str, bool]) -> None:
    import plugins.codemode.plugin as codemode_plugin
    from plugins.codemode.plugin import CodemodeTool
    from plugins.files.filesystem import ReadFileTool, WriteFileTool
    from plugins.host_execution.contract import FileError
    from plugins.host_execution.files import Files
    from plugins.ledger.contract import ContentPart
    from plugins.tools.contract import (
        NestedToolRef,
        Result,
        push_nested_tool_scope,
        reset_nested_tool_scope,
    )

    sandbox_dir = root / "codemode"
    sandbox_dir.mkdir()
    files = Files()
    writer = WriteFileTool(files, sandbox_dir)
    reader = ReadFileTool(files, sandbox_dir)
    tool = CodemodeTool()

    class _FilesScope:
        def __init__(self) -> None:
            self.tools = {
                "write_file": NestedToolRef(
                    name="write_file",
                    owner="files",
                    description={"description": "写文件", "parameters": writer.parameters},
                    binding_id="b-write",
                ),
                "read_file": NestedToolRef(
                    name="read_file",
                    owner="files",
                    description={"description": "读文件", "parameters": reader.parameters},
                    binding_id="b-read",
                ),
            }

        async def call(self, name: str, arguments: Mapping[str, object]) -> Result:
            if name == "write_file":
                out = await writer.execute(path=str(arguments["path"]), content=str(arguments["content"]))
            elif name == "read_file":
                out = await reader.execute(path=str(arguments["path"]))
            else:
                return Result("error", (ContentPart("text", f"未知工具: {name}"),))
            if isinstance(out, FileError):
                return Result("error", (ContentPart("text", out.text),))
            return Result("success", (ContentPart("text", str(out)),))

    try:
        # 1. 无嵌套作用域调用与非法参数校验
        outside_res = await tool.invoke("codemode", {"code": "return 1;"})
        assert outside_res.outcome == "error", outside_res
        bad_prep = await tool.prepare({"code": "return 1;", "extra_field": 1})
        assert isinstance(bad_prep, str), bad_prep
        results["codemode_scope_and_schema_guard"] = True

        token = push_nested_tool_scope(_FilesScope())
        try:
            # 2. 多步 JS 编排真实文件工具
            res_ok = await tool.invoke("codemode", {
                "code": (
                    'const names = tools.list().map(t => t.name);\n'
                    'await tools.write_file({ path: "from_js.txt", content: "hello-quickjs" });\n'
                    'const r = await tools.read_file({ path: "from_js.txt" });\n'
                    'console.log("ok");\n'
                    'return { names, written: true, text: r.text };\n'
                ),
            })
            assert res_ok.outcome == "success", res_ok
            body_ok = str(res_ok.parts[0].value)
            assert "calls=2" in body_ok and "hello-quickjs" in body_ok, body_ok
            assert (sandbox_dir / "from_js.txt").read_text(encoding="utf-8") == "hello-quickjs"
            results["codemode_nested_tools_success"] = True

            # 3. 死循环硬超时打断且不阻塞事件循环心跳
            ticks = 0
            stop_tick = asyncio.Event()

            async def _heartbeat() -> None:
                nonlocal ticks
                while not stop_tick.is_set():
                    ticks += 1
                    await asyncio.sleep(0.05)

            hb = asyncio.create_task(_heartbeat())
            started = monotonic()
            try:
                res_loop = await tool.invoke("codemode", {"code": "while (true) {}", "timeout_ms": 1000})
            finally:
                stop_tick.set()
                await hb
            elapsed = monotonic() - started
            assert elapsed < 5.0, f"死循环超时耗时过长: {elapsed:.2f}s"
            assert res_loop.outcome == "error" and "超时" in str(res_loop.parts[0].value), res_loop
            assert ticks >= 5, f"事件循环被阻塞，心跳仅 {ticks} 次"
            results["codemode_timeout_and_nonblocking"] = True

            # 4. 内存上限拦截无限分配
            res_oom = await tool.invoke("codemode", {
                "code": 'const a = []; while (true) a.push("x".repeat(1024 * 1024));',
                "timeout_ms": 5000,
            })
            assert res_oom.outcome == "error", res_oom
            results["codemode_memory_limit"] = True

            # 5. max_calls 次数上限拦截
            res_cap = await tool.invoke("codemode", {
                "code": (
                    'let caught = "";\n'
                    'for (let i = 0; i < 4; i++) {\n'
                    '  try { await tools.read_file({ path: "from_js.txt" }); }\n'
                    '  catch (e) { caught = String(e && e.message || e); break; }\n'
                    '}\n'
                    'return { caught };\n'
                ),
                "max_calls": 2,
            })
            assert res_cap.outcome == "success", res_cap
            body_cap = str(res_cap.parts[0].value)
            assert "calls=2" in body_cap and "Exceeded max_calls limit (2)" in body_cap, body_cap
            results["codemode_max_calls_enforced"] = True
        finally:
            reset_nested_tool_scope(token)

        if codemode_plugin._retiring:
            await asyncio.wait_for(
                asyncio.gather(*list(codemode_plugin._retiring), return_exceptions=True),
                timeout=5.0,
            )
    finally:
        await reader.aclose()
        await writer.aclose()


async def main() -> None:
    os.environ["AKASHIC_EXECUTION_MODE"] = "local"
    results: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="akashic-files-codemode-probe-") as td:
        root = Path(td)
        await _run_files_suite(root, results)
        await _run_codemode_suite(root, results)
    assert len(results) == 9 and all(results.values()), results
    print(json.dumps(results, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
