"""为消息来源状态与会话目录查询新增派生状态表、触发器与索引。

只新增可重建的派生结构（session_source_state、idx_session_source_open、
idx_sessions_directory 及同步触发器），不改写任何已有消息或会话记录。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing

from yoyo import step

from agent.migrations.context import current_migration_context
from ledger_migrations.helpers.timing import measure

__depends__ = {"20261201_02_summary_coverage"}

_INPUT_EXPR = "json_extract(body, '$.kind') = 'input'"
_TERMINAL_OUTPUT_EXPR = (
    "json_extract(body, '$.kind') = 'output' "
    "AND json_extract(body, '$.finish') IN ('complete', 'quiet')"
)


def _recompute_source_state(ref: str) -> str:
    return f"""DELETE FROM session_source_state
        WHERE session_key = {ref}.session_key AND source = {ref}.source;
        INSERT INTO session_source_state (
            session_key, source, last_input_seq, last_terminal_output_seq
        )
        SELECT
            {ref}.session_key,
            {ref}.source,
            COALESCE(MAX(CASE WHEN {_INPUT_EXPR} THEN seq END), -1),
            COALESCE(MAX(CASE WHEN {_TERMINAL_OUTPUT_EXPR} THEN seq END), -1)
        FROM messages
        WHERE session_key = {ref}.session_key AND source = {ref}.source
        HAVING MAX(CASE WHEN {_INPUT_EXPR} THEN seq END) IS NOT NULL
            OR MAX(CASE WHEN {_TERMINAL_OUTPUT_EXPR} THEN seq END) IS NOT NULL;"""


_SOURCE_STATE_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS session_source_state (
        session_key TEXT NOT NULL,
        source TEXT NOT NULL,
        last_input_seq INTEGER NOT NULL DEFAULT -1,
        last_terminal_output_seq INTEGER NOT NULL DEFAULT -1,
        PRIMARY KEY (session_key, source)
    );""",
    """CREATE INDEX IF NOT EXISTS idx_session_source_open
        ON session_source_state (session_key, source, last_input_seq, last_terminal_output_seq)
        WHERE last_input_seq > last_terminal_output_seq;""",
    """CREATE TRIGGER IF NOT EXISTS session_source_state_insert
        AFTER INSERT ON messages
        WHEN json_extract(NEW.body, '$.kind') = 'input'
            OR (json_extract(NEW.body, '$.kind') = 'output'
                AND json_extract(NEW.body, '$.finish') IN ('complete', 'quiet'))
        BEGIN
            INSERT INTO session_source_state (
                session_key, source, last_input_seq, last_terminal_output_seq
            ) VALUES (
                NEW.session_key,
                NEW.source,
                CASE WHEN json_extract(NEW.body, '$.kind') = 'input' THEN NEW.seq ELSE -1 END,
                CASE WHEN json_extract(NEW.body, '$.kind') = 'output'
                     AND json_extract(NEW.body, '$.finish') IN ('complete', 'quiet')
                     THEN NEW.seq ELSE -1 END
            )
            ON CONFLICT(session_key, source) DO UPDATE SET
                last_input_seq = MAX(last_input_seq, excluded.last_input_seq),
                last_terminal_output_seq = MAX(last_terminal_output_seq, excluded.last_terminal_output_seq);
        END;""",
    f"""CREATE TRIGGER IF NOT EXISTS session_source_state_update
        AFTER UPDATE OF session_key, source, seq, body ON messages
        BEGIN
            {_recompute_source_state("OLD")}
            {_recompute_source_state("NEW")}
        END;""",
    f"""CREATE TRIGGER IF NOT EXISTS session_source_state_delete
        AFTER DELETE ON messages
        WHEN json_extract(OLD.body, '$.kind') = 'input'
            OR (json_extract(OLD.body, '$.kind') = 'output'
                AND json_extract(OLD.body, '$.finish') IN ('complete', 'quiet'))
        BEGIN
            {_recompute_source_state("OLD")}
        END;""",
)

_BACKFILL_SQL = f"""INSERT OR REPLACE INTO session_source_state (
    session_key, source, last_input_seq, last_terminal_output_seq
)
SELECT
    session_key,
    source,
    COALESCE(MAX(CASE WHEN {_INPUT_EXPR} THEN seq END), -1),
    COALESCE(MAX(CASE WHEN {_TERMINAL_OUTPUT_EXPR} THEN seq END), -1)
FROM messages
WHERE {_INPUT_EXPR} OR ({_TERMINAL_OUTPUT_EXPR})
GROUP BY session_key, source;"""

_SESSION_DIRECTORY_INDEX_SQL = """CREATE INDEX IF NOT EXISTS idx_sessions_directory
    ON sessions (
        deleted_at,
        json_extract(attributes, '$.visibility'),
        julianday(updated_at) DESC,
        key ASC
    );"""


def upgrade(connection: sqlite3.Connection) -> None:
    """建立 session_source_state 派生表、同步触发器与会话目录复合索引。"""
    path = current_migration_context().workspace / "sessions.db"
    if not path.exists():
        return
    with closing(sqlite3.connect(path)) as messages:
        if messages.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone() is None:
            return
        with measure("migration.session_source_state_and_indexes"):
            with messages:
                messages.execute("BEGIN IMMEDIATE")
                for statement in _SOURCE_STATE_STATEMENTS:
                    messages.execute(statement)
                messages.execute("DELETE FROM session_source_state")
                messages.execute(_BACKFILL_SQL)
                session_columns = {
                    row[1] for row in messages.execute("PRAGMA table_info(sessions)")
                }
                if {"deleted_at", "attributes", "updated_at", "key"} <= session_columns:
                    messages.execute(_SESSION_DIRECTORY_INDEX_SQL)


steps = [step(upgrade, None)]
