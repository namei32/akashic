from __future__ import annotations

import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Iterator, Mapping, cast

from pythonjsonlogger.json import JsonFormatter

_DIAG_FIELDS = (
    "event",
    "flow",
    "phase",
    "session",
    "turn",
    "tick",
    "action",
    "reason",
    "duration_ms",
    "counts",
    "error_type",
    "error_fp",
    "note",
)

_STRUCTURED_FIELDS = frozenset(
    {
        "action",
        "boot_id",
        "client_message_id",
        "command_bytes",
        "command_fp",
        "content_fp",
        "counts",
        "cwd",
        "description",
        "device_id",
        "duration_ms",
        "error_fp",
        "error_type",
        "event",
        "execution_id",
        "exit_code",
        "finish_reason",
        "fiber",
        "flow",
        "generation_id",
        "login",
        "manager_id",
        "measurement",
        "measurement_unit",
        "measurement_value",
        "method",
        "observation_kind",
        "operation",
        "operation_id",
        "parent_operation_id",
        "plugin_id",
        "plugin_entrypoint",
        "origin",
        "outcome",
        "connection_epoch",
        "output_bytes",
        "output_omitted_bytes",
        "phase",
        "reason",
        "release_commit",
        "request_id",
        "receipt_replayed",
        "reply_type",
        "session",
        "session_id",
        "shell_kind",
        "source",
        "tick",
        "toolchain_digest",
        "turn",
        "turn_id",
        "tty",
    }
)
_SAFE_STRUCTURED_FIELDS = frozenset({
    "boot_id", "event", "fiber", "generation_id", "measurement",
    "measurement_unit", "observation_kind", "operation", "operation_id",
    "outcome", "parent_operation_id", "plugin_entrypoint", "plugin_id",
    "release_commit",
})
_STANDARD_LOG_KEYS = (
    "timestamp", "level", "service", "logger", "message", "pid", "exception", "stack_info",
)
_SAFE_EVENT_MESSAGES: set[str] = set()
_SECRET_PATTERN = re.compile(
    r"(?i)(authorization|api[-_]?key|token|password|passwd|secret|cookie)"
    r"(\s*[:=]\s*|\s+)([^\s,;]+)"
)
_DIAGNOSTIC_EVENT_PATTERN = re.compile(
    r"^\[(?P<operation>[^]]+)](?:\s+\S+)*\s+event=(?P<event>[^\s]+)"
)
_MAX_LOG_TEXT = 4096

diagnostic_session: ContextVar[str | None] = ContextVar(
    "diagnostic_session", default=None
)
diagnostic_flow: ContextVar[str | None] = ContextVar("diagnostic_flow", default=None)
diagnostic_phase: ContextVar[str | None] = ContextVar("diagnostic_phase", default=None)
diagnostic_turn: ContextVar[str | None] = ContextVar("diagnostic_turn", default=None)
diagnostic_tick: ContextVar[str | None] = ContextVar("diagnostic_tick", default=None)
diagnostic_request: ContextVar[str | None] = ContextVar(
    "diagnostic_request", default=None
)
diagnostic_execution: ContextVar[str | None] = ContextVar(
    "diagnostic_execution", default=None
)
_CONTEXT_VARS: tuple[tuple[str, ContextVar[str | None]], ...] = (
    ("session", diagnostic_session), ("flow", diagnostic_flow),
    ("phase", diagnostic_phase), ("turn", diagnostic_turn),
    ("tick", diagnostic_tick), ("request_id", diagnostic_request),
    ("execution_id", diagnostic_execution),
)

_TIMING_ENABLED = False
_RELEASE_COMMIT: str | None = None
_BOOT_ID: str | None = None


def refresh_logging_env() -> None:
    """Refresh cached process-level logging environment flags."""
    global _TIMING_ENABLED, _RELEASE_COMMIT, _BOOT_ID
    _TIMING_ENABLED = os.environ.get("AKASHIC_TIMING") == "1"
    _RELEASE_COMMIT = os.environ.get("AKASHIC_RUNTIME_COMMIT") or None
    _BOOT_ID = os.environ.get("AKASHIC_BOOT_ID") or None


refresh_logging_env()


class AkashicJsonFormatter(JsonFormatter):
    """Apply the Akashic field and redaction policy before library serialization."""

    def process_log_record(self, log_data: dict[str, Any]) -> dict[str, Any]:
        """Reduce library-extracted data to the owned diagnostic schema."""
        global _RELEASE_COMMIT, _BOOT_ID

        # 1. Normalize standard fields extracted by python-json-logger.
        document: dict[str, Any] = {}
        for key in _STANDARD_LOG_KEYS:
            value = log_data.get(key)
            if value is not None and value != "":
                document[key] = value
        document["level"] = str(document["level"]).lower()
        raw_fields = log_data.get("akashic_fields")
        is_mapping = isinstance(raw_fields, dict) or isinstance(raw_fields, Mapping)
        message = document["message"]
        if not (
            is_mapping
            and isinstance(message, str)
            and message == raw_fields.get("event")
            and _is_safe_event_message(message)
        ):
            document["message"] = _redact(message)
        if "exception" in document:
            document["exception"] = _redact(document["exception"], keep_tail=True)
        if "stack_info" in document:
            document["stack_info"] = _redact(document["stack_info"])

        # 2. Attach context and explicitly owned application fields.
        for key, var in _CONTEXT_VARS:
            if ctx_value := var.get():
                document[key] = ctx_value
        if is_mapping:
            fields = cast(Mapping[str, object], raw_fields)
            for key, value in fields.items():
                if value is None or value == "":
                    continue
                if key in _SAFE_STRUCTURED_FIELDS:
                    if isinstance(value, str) and len(value) <= _MAX_LOG_TEXT and "\x00" not in value:
                        document[key] = value
                    else:
                        document[key] = _bounded_value(value)
                elif key in _STRUCTURED_FIELDS:
                    document[key] = _bounded_value(value)
        if "event" not in document:
            diagnostic = _DIAGNOSTIC_EVENT_PATTERN.match(str(document["message"]))
            if diagnostic is not None:
                document["event"] = diagnostic.group("event")
                document["operation"] = diagnostic.group("operation")

        # 3. Add immutable process identity supplied by the runtime.
        if _RELEASE_COMMIT is None and (val := os.environ.get("AKASHIC_RUNTIME_COMMIT")):
            _RELEASE_COMMIT = val
        if _BOOT_ID is None and (val := os.environ.get("AKASHIC_BOOT_ID")):
            _BOOT_ID = val
        if _RELEASE_COMMIT and "release_commit" not in document:
            document["release_commit"] = _RELEASE_COMMIT
        if _BOOT_ID and "boot_id" not in document:
            document["boot_id"] = _BOOT_ID
        return document


def configure_logging() -> None:
    """Configure stderr logging from the process environment."""

    refresh_logging_env()

    level_name = os.environ.get("AKASHIC_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        raise ValueError(f"AKASHIC_LOG_LEVEL 无效: {level_name}")
    handler = logging.StreamHandler(sys.stderr)
    if os.environ.get("AKASHIC_LOG_FORMAT", "text").lower() == "json":
        handler.setFormatter(
            AkashicJsonFormatter(
                ("levelname", "name", "message", "process"),
                rename_fields={
                    "levelname": "level",
                    "name": "logger",
                    "process": "pid",
                    "exc_info": "exception",
                },
                static_fields={
                    "service": os.environ.get("AKASHIC_SERVICE_NAME", "akashic")
                },
                timestamp=True,
                json_ensure_ascii=False,
            )
        )
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S%z",
            )
        )
    root = logging.getLogger()
    previous_handlers = tuple(root.handlers)
    root.handlers[:] = [handler]
    for previous_handler in previous_handlers:
        if previous_handler is not handler:
            previous_handler.close()
    root.setLevel(level)


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    *,
    message: str = "",
    exc_info: bool | tuple[type[BaseException], BaseException, TracebackType | None] = False,
    **fields: object,
) -> None:
    """Emit one allow-listed event without attaching arbitrary payloads."""

    if not (fields.keys() <= _STRUCTURED_FIELDS):
        unknown = set(fields) - _STRUCTURED_FIELDS
        raise ValueError(f"未知结构化日志字段: {', '.join(sorted(unknown))}")
    if isinstance(level, int) and not logger.isEnabledFor(level):
        return
    fields["event"] = event
    logger.log(
        level,
        message or event,
        extra={"akashic_fields": fields},
        exc_info=exc_info,
    )


def log_timing(phase: str, *, session_id: str = "", source: str = "",
               operation_id: str = "", request_id: str = "", parent_operation_id: str = "",
               counts: Mapping[str, int] | None = None) -> None:
    """按需记录无正文的链路时刻；同主机单调时钟用于跨进程耗时对账。"""
    if not _TIMING_ENABLED:
        return
    log_event(logging.getLogger("akashic.timing"), logging.INFO, "runtime.timing",
              phase=phase, session_id=session_id, source=source,
              operation_id=operation_id, request_id=request_id, parent_operation_id=parent_operation_id,
              counts=dict(counts or {}), measurement_unit="monotonic_ns", measurement_value=time.monotonic_ns())


def diagnostic_line(method: str, **fields: object) -> str:
    parts = [f"[{method}]"]
    for key in _DIAG_FIELDS:
        value = _clean(fields.get(key, "-"))
        if key == "note":
            value = f'"{value}"'
        parts.append(f"{key}={value}")
    return " ".join(parts)


@contextmanager
def diagnostic_context(
    *,
    session: str | None = None,
    flow: str | None = None,
    phase: str | None = None,
    turn: str | None = None,
    tick: str | None = None,
    request_id: str | None = None,
    execution_id: str | None = None,
) -> Iterator[None]:
    tokens = []
    if session is not None:
        tokens.append((diagnostic_session, diagnostic_session.set(session)))
    if flow is not None:
        tokens.append((diagnostic_flow, diagnostic_flow.set(flow)))
    if phase is not None:
        tokens.append((diagnostic_phase, diagnostic_phase.set(phase)))
    if turn is not None:
        tokens.append((diagnostic_turn, diagnostic_turn.set(turn)))
    if tick is not None:
        tokens.append((diagnostic_tick, diagnostic_tick.set(tick)))
    if request_id is not None:
        tokens.append((diagnostic_request, diagnostic_request.set(request_id)))
    if execution_id is not None:
        tokens.append((diagnostic_execution, diagnostic_execution.set(execution_id)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def current_diagnostic_context() -> dict[str, str]:
    return {
        "session": diagnostic_session.get() or "",
        "flow": diagnostic_flow.get() or "",
        "phase": diagnostic_phase.get() or "",
        "turn": diagnostic_turn.get() or "",
        "tick": diagnostic_tick.get() or "",
        "request_id": diagnostic_request.get() or "",
        "execution_id": diagnostic_execution.get() or "",
    }


def _clean(value: object) -> str:
    text = str(value if value is not None else "-").replace("\n", " ").strip()
    if not text:
        return "-"
    return text.replace('"', "'")


def _is_safe_event_message(message: str) -> bool:
    if message in _SAFE_EVENT_MESSAGES:
        return True
    if (len(message) <= _MAX_LOG_TEXT and "\x00" not in message
            and ":" not in message and "=" not in message and message.split() == [message]):
        if len(_SAFE_EVENT_MESSAGES) < 512:
            _SAFE_EVENT_MESSAGES.add(message)
        return True
    return False


def _redact(value: object, *, keep_tail: bool = False) -> str:
    """Remove secrets before bounding text; exception tails retain the final cause."""
    text = str(value).replace("\x00", "�")
    text = _SECRET_PATTERN.sub(r"\1\2[REDACTED]", text)
    if len(text) > _MAX_LOG_TEXT:
        if keep_tail:
            marker = "\n…[truncated]…\n"
            remaining = _MAX_LOG_TEXT - len(marker)
            head = remaining // 2
            return text[:head] + marker + text[-(remaining - head):]
        return f"{text[:_MAX_LOG_TEXT]}…[truncated]"
    return text


def _bounded_value(value: object) -> object:
    if isinstance(value, (bool, int, float)):
        return value
    return _redact(value)
