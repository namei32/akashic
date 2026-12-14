"""内容寻址的模型大字段 blob 存储（zstd/zlib 压缩 + 内存 LRU）。"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import threading
import uuid
import zlib
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

from core.common.frozen_json import freeze_json

_MAGIC_ZSTD, _MAGIC_ZLIB, _MISSING = b"ZSTD", b"ZLIB", object()
_HEX_CHARS = frozenset("0123456789abcdef")
try:
    _ZSTD: Any | None = importlib.import_module("compression.zstd")
except ModuleNotFoundError:
    _ZSTD = None


def is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_CHARS for ch in value)


def _canonical_json_bytes(value: Any) -> bytes:
    def default(item: object) -> object:
        if isinstance(item, Mapping):
            return dict(item)
        raise TypeError(f"model blob 仅接受 JSON 值，收到 {type(item).__name__}")

    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False, default=default,
    ).encode("utf-8")


class ModelBlobStore:
    """按规范 UTF-8 JSON SHA-256 分片保存压缩 blob，写盘原子且读时验签。"""

    def __init__(self, root: Path, *, max_entries: int = 128) -> None:
        self.root, self._max_entries = root, max(1, max_entries)
        self._lock, self._cache = threading.Lock(), OrderedDict[str, Any]()

    def _cache_put(self, digest: str, value: Any) -> None:
        with self._lock:
            self._cache[digest] = value
            self._cache.move_to_end(digest)
            if len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)

    def _store_raw(self, raw: bytes, value: Any) -> str:
        digest = hashlib.sha256(raw).hexdigest()
        target = self.root / digest[:2] / f"{digest}.blob"
        if not target.is_file():
            encoded = _MAGIC_ZSTD + _ZSTD.compress(raw) if _ZSTD is not None else _MAGIC_ZLIB + zlib.compress(raw, 6)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.parent / f".{digest}.{uuid.uuid4().hex}.tmp"
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, target)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        self._cache_put(digest, value if type(value) is str else freeze_json(value))
        return digest

    def put(self, value: Any) -> str:
        return self._store_raw(_canonical_json_bytes(value), value)

    def put_if_large(self, value: Any, *, threshold: int) -> str | None:
        raw = _canonical_json_bytes(value)
        return None if len(raw) <= threshold else self._store_raw(raw, value)

    def get(self, digest: str) -> Any:
        if not is_sha256_hex(digest):
            raise ValueError(f"model blob 摘要无效: {digest!r}")
        with self._lock:
            if (cached := self._cache.get(digest, _MISSING)) is not _MISSING:
                self._cache.move_to_end(digest)
                return cached
        try:
            data = (self.root / digest[:2] / f"{digest}.blob").read_bytes()
        except FileNotFoundError as exc:
            raise ValueError(f"model blob 缺失: {digest}") from exc
        header, payload = data[:4], data[4:]
        err: type[BaseException]
        if header == _MAGIC_ZSTD:
            if _ZSTD is None:
                raise RuntimeError(f"当前 Python 运行时缺少 zstd 解压支持: {digest}")
            decompress, err = _ZSTD.decompress, cast(type[BaseException], getattr(_ZSTD, "ZstdError", ValueError))
        elif header == _MAGIC_ZLIB:
            decompress, err = zlib.decompress, zlib.error
        else:
            raise ValueError(f"model blob 格式无效: {digest}")
        try:
            raw = decompress(payload)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(f"model blob 校验和不匹配: {digest}")
            decoded = freeze_json(json.loads(raw.decode("utf-8")))
        except (ValueError, TypeError, UnicodeDecodeError, err) as exc:
            raise ValueError(f"model blob 已损坏: {digest}") from exc
        self._cache_put(digest, decoded)
        return decoded
