#!/usr/bin/env python3
"""从 workflow_dispatch 输入或 PR 正文解析并校验 akashic-plugins 的 git ref。"""
from __future__ import annotations

import os
import re
import sys

_LINE_RE = re.compile(r"^\s*Extra-Ref\s*:\s*(\S.*?)\s*$", re.IGNORECASE | re.MULTILINE)
_VALID_REF_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def validate_ref(raw: str) -> str:
    ref = raw.strip()
    if len(ref) >= 2 and ref.startswith("`") and ref.endswith("`"):
        ref = ref[1:-1].strip()
    if (
        not ref
        or len(ref) > 200
        or not _VALID_REF_RE.fullmatch(ref)
        or ref.startswith(("-", "/"))
        or ref.endswith(("/", ".lock"))
        or ".." in ref
        or "//" in ref
        or "@{" in ref
    ):
        raise ValueError(f"非法的 Extra-Ref 引用：{raw!r}")
    return ref


def resolve_ref(input_ref: str, pr_body: str) -> str:
    explicit = input_ref.strip()
    if explicit:
        return validate_ref(explicit)
    matches = [validate_ref(m.group(1)) for m in _LINE_RE.finditer(pr_body or "")]
    if not matches:
        return "main"
    unique = set(matches)
    if len(unique) > 1:
        raise ValueError(f"PR 正文出现多个不同的 Extra-Ref：{sorted(unique)}")
    return matches[0]


def main() -> None:
    try:
        ref = resolve_ref(os.environ.get("INPUT_REF", ""), os.environ.get("PR_BODY", ""))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from error
    print(ref)


if __name__ == "__main__":
    main()
