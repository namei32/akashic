"""Dual-trigger micro-batching (count + idle/session-switch flush) with zero schema migration."""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from .schema import Source
from .store import digest


@dataclass(frozen=True)
class BatchPlan:
    sources: tuple[Source, ...]
    members: dict[str, tuple[Source, ...]]
    buffered_turns: int
    next_flush_delay: float | None


def _parse_timestamp(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def make_batch_source(chunk: Sequence[Source]) -> Source:
    if not chunk:
        raise ValueError("Cannot create micro-batch from empty turns")
    if len(chunk) == 1:
        return chunk[0]
    ids = tuple(dict.fromkeys(identity for turn in chunk for identity in turn.message_ids))
    users = tuple(dict.fromkeys(identity for turn in chunk for identity in turn.user_ids))
    rows = [row for turn in chunk for row in json.loads(turn.text)]
    return Source(
        "batch:" + digest([turn.key for turn in chunk]),
        chunk[0].graph,
        chunk[0].session_id,
        chunk[-1].ending_id,
        chunk[-1].timestamp,
        ids,
        users,
        digest(["batch-v1", [turn.digest for turn in chunk]]),
        json.dumps(rows, ensure_ascii=False),
    )


def apply_batch_coverage(direct_turns: Sequence[Source], *,
                         applied_batches: Sequence[Source]) -> tuple[Source, ...]:
    """Preserve applied micro-batches when batch_learning is disabled so rollback never re-learns."""
    if not applied_batches:
        return tuple(direct_turns)
    by_session_users: dict[str, set[str]] = {}
    for turn in direct_turns:
        by_session_users.setdefault(turn.session_id, set()).update(turn.user_ids)
    kept_batches = [
        batch for batch in applied_batches
        if batch.session_id in by_session_users and set(batch.user_ids) <= by_session_users[batch.session_id]
    ]
    batched_users = {uid for batch in kept_batches for uid in batch.user_ids}
    kept_turns = [turn for turn in direct_turns if not (set(turn.user_ids) <= batched_users)]
    return tuple(sorted((*kept_turns, *kept_batches), key=lambda row: (row.timestamp, row.session_id, row.key)))


def plan_batches(
    direct_turns: Sequence[Source],
    *,
    covered_users: frozenset[str],
    applied_batches: Sequence[Source],
    staged_batches: Sequence[Source],
    batch_turns: int,
    idle_flush_seconds: int,
    max_batch_chars: int,
    open_sessions: frozenset[str],
    flush_idle: bool,
    now: datetime,
) -> BatchPlan:
    by_session: dict[str, list[Source]] = {}
    for turn in direct_turns:
        by_session.setdefault(turn.session_id, []).append(turn)

    latest_ts = {
        session: max(_parse_timestamp(turn.timestamp) for turn in turns)
        for session, turns in by_session.items()
    }
    applied_by_session: dict[str, list[Source]] = {}
    for batch in applied_batches:
        applied_by_session.setdefault(batch.session_id, []).append(batch)
    staged_by_session: dict[str, list[Source]] = {}
    for batch in staged_batches:
        staged_by_session.setdefault(batch.session_id, []).append(batch)

    sources: list[Source] = []
    members: dict[str, tuple[Source, ...]] = {}
    buffered_turns = 0
    min_delay: float | None = None

    for session_id, session_turns in by_session.items():
        session_user_ids = {uid for turn in session_turns for uid in turn.user_ids}
        kept_applied_batches = [
            batch for batch in applied_by_session.get(session_id, ())
            if set(batch.user_ids) <= session_user_ids
        ]
        batch_covered_users = {uid for batch in kept_applied_batches for uid in batch.user_ids}
        sources.extend(kept_applied_batches)

        uncovered: list[Source] = []
        for turn in session_turns:
            turn_users = set(turn.user_ids)
            if turn_users <= covered_users:
                if not (turn_users <= batch_covered_users):
                    sources.append(turn)
            else:
                uncovered.append(turn)

        if not uncovered:
            continue

        # Resume any durably staged draft batch matching a contiguous prefix before re-chunking.
        cursor = 0
        staged_for_session = sorted(staged_by_session.get(session_id, ()), key=lambda row: (row.timestamp, row.key))
        for staged in staged_for_session:
            if cursor >= len(uncovered):
                break
            target_users = staged.user_ids
            accum_users: list[str] = []
            matched_end: int | None = None
            for idx in range(cursor, len(uncovered)):
                for uid in uncovered[idx].user_ids:
                    if uid not in accum_users:
                        accum_users.append(uid)
                if tuple(accum_users) == target_users:
                    matched_end = idx + 1
                    break
                if len(accum_users) >= len(target_users):
                    break
            if matched_end is not None:
                chunk = tuple(uncovered[cursor:matched_end])
                rebuilt = make_batch_source(chunk)
                if rebuilt.key == staged.key and rebuilt.digest == staged.digest:
                    sources.append(rebuilt)
                    if len(chunk) > 1:
                        members[rebuilt.key] = chunk
                    cursor = matched_end

        remaining = uncovered[cursor:]
        if not remaining:
            continue

        chunks: list[list[Source]] = []
        current: list[Source] = []
        current_chars = 0
        for turn in remaining:
            turn_chars = len(turn.text)
            if current and (len(current) >= batch_turns or current_chars + turn_chars > max_batch_chars):
                chunks.append(current)
                current = []
                current_chars = 0
            current.append(turn)
            current_chars += turn_chars
        if current:
            chunks.append(current)

        for index, chunk_list in enumerate(chunks):
            chunk = tuple(chunk_list)
            is_tail = index == len(chunks) - 1
            reached_threshold = len(chunk) >= batch_turns or sum(len(t.text) for t in chunk) >= max_batch_chars
            if not is_tail or reached_threshold or flush_idle:
                batched = make_batch_source(chunk)
                sources.append(batched)
                if len(chunk) > 1:
                    members[batched.key] = chunk
                continue

            tail_ts = _parse_timestamp(chunk[-1].timestamp)
            elapsed = (now - tail_ts).total_seconds()
            is_open = session_id in open_sessions
            has_newer_other = any(other != session_id and ts > tail_ts for other, ts in latest_ts.items())
            if not is_open and (elapsed >= idle_flush_seconds or has_newer_other):
                batched = make_batch_source(chunk)
                sources.append(batched)
                if len(chunk) > 1:
                    members[batched.key] = chunk
            else:
                buffered_turns += len(chunk)
                wait = float(idle_flush_seconds) if is_open else max(0.5, idle_flush_seconds - elapsed)
                min_delay = wait if min_delay is None else min(min_delay, wait)

    ordered = tuple(sorted(sources, key=lambda row: (row.timestamp, row.session_id, row.key)))
    return BatchPlan(ordered, members, buffered_turns, min_delay)
