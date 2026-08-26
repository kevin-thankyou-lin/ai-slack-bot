from __future__ import annotations

import json

import aiosqlite

from .models import Artifact, Message, PendingConfirmation, Poll, Thread

# ── Threads ────────────────────────────────────────────────────────────────────


async def get_thread(db: aiosqlite.Connection, thread_ts: str) -> Thread | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM threads WHERE thread_ts = ?", (thread_ts,)) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    return Thread(
        thread_ts=row["thread_ts"],
        channel_id=row["channel_id"],
        session_id=row["session_id"],
        backend_type=row["backend_type"],
        surface=row["surface"] if "surface" in row.keys() else "slack_thread",
        auto_approve=bool(row["auto_approve"]),
        cwd=row["cwd"] if "cwd" in row.keys() else "",
        cc_session_id=row["cc_session_id"] if "cc_session_id" in row.keys() else "",
        model=row["model"] if "model" in row.keys() else "",
        effort=row["effort"] if "effort" in row.keys() else "",
        service_tier=row["service_tier"] if "service_tier" in row.keys() else "",
        verbose=bool(row["verbose"]) if "verbose" in row.keys() else False,
        text_delta_only=bool(row["text_delta_only"]) if "text_delta_only" in row.keys() else True,
        status=row["status"],
        user_id=row["user_id"] if "user_id" in row.keys() else "",
    )


async def upsert_thread(db: aiosqlite.Connection, thread: Thread) -> None:
    await db.execute(
        """INSERT INTO threads (thread_ts, channel_id, session_id, backend_type, surface, auto_approve, cwd, cc_session_id, model, effort, service_tier, verbose, text_delta_only, status, user_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(thread_ts) DO UPDATE SET
               channel_id = excluded.channel_id,
               session_id = excluded.session_id,
               backend_type = excluded.backend_type,
               surface = excluded.surface,
               auto_approve = excluded.auto_approve,
               cwd = excluded.cwd,
               cc_session_id = excluded.cc_session_id,
               model = excluded.model,
               effort = excluded.effort,
               service_tier = excluded.service_tier,
               verbose = excluded.verbose,
               text_delta_only = excluded.text_delta_only,
               status = excluded.status,
               user_id = excluded.user_id,
               updated_at = datetime('now')""",
        (
            thread.thread_ts,
            thread.channel_id,
            thread.session_id,
            thread.backend_type,
            thread.surface,
            int(thread.auto_approve),
            thread.cwd,
            thread.cc_session_id,
            thread.model,
            thread.effort,
            thread.service_tier,
            int(thread.verbose),
            int(thread.text_delta_only),
            thread.status,
            thread.user_id,
        ),
    )
    await db.commit()


async def set_cwd(db: aiosqlite.Connection, thread_ts: str, cwd: str) -> None:
    await db.execute(
        "UPDATE threads SET cwd = ?, updated_at = datetime('now') WHERE thread_ts = ?",
        (cwd, thread_ts),
    )
    await db.commit()


async def set_auto_approve(db: aiosqlite.Connection, thread_ts: str, *, enabled: bool) -> None:
    await db.execute(
        "UPDATE threads SET auto_approve = ?, updated_at = datetime('now') WHERE thread_ts = ?",
        (int(enabled), thread_ts),
    )
    await db.commit()


async def set_verbose(db: aiosqlite.Connection, thread_ts: str, *, enabled: bool) -> None:
    await db.execute(
        "UPDATE threads SET verbose = ?, text_delta_only = 0, updated_at = datetime('now') WHERE thread_ts = ?",
        (int(enabled), thread_ts),
    )
    await db.commit()


async def set_text_delta_only(db: aiosqlite.Connection, thread_ts: str, *, enabled: bool) -> None:
    await db.execute(
        "UPDATE threads SET verbose = 0, text_delta_only = ?, updated_at = datetime('now') WHERE thread_ts = ?",
        (int(enabled), thread_ts),
    )
    await db.commit()


# ── Messages ───────────────────────────────────────────────────────────────────


async def add_message(
    db: aiosqlite.Connection,
    thread_ts: str,
    role: str,
    content: str,
    slack_msg_ts: str | None = None,
) -> int:
    async with db.execute(
        "INSERT INTO messages (thread_ts, role, content, slack_msg_ts) VALUES (?, ?, ?, ?)",
        (thread_ts, role, content, slack_msg_ts),
    ) as cur:
        row_id = cur.lastrowid
    await db.commit()
    return row_id or 0


async def get_messages(db: aiosqlite.Connection, thread_ts: str) -> list[Message]:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM messages WHERE thread_ts = ? ORDER BY id ASC", (thread_ts,)) as cur:
        rows = await cur.fetchall()
    return [
        Message(
            id=row["id"],
            thread_ts=row["thread_ts"],
            role=row["role"],
            content=row["content"],
            slack_msg_ts=row["slack_msg_ts"],
        )
        for row in rows
    ]


async def get_message_count(db: aiosqlite.Connection, thread_ts: str) -> int:
    async with db.execute("SELECT COUNT(*) FROM messages WHERE thread_ts = ?", (thread_ts,)) as cur:
        row = await cur.fetchone()
    return row[0] if row else 0


# ── Polls ─────────────────────────────────────────────────────────────────────


# Artifact manifests


def _artifact_from_row(row: aiosqlite.Row) -> Artifact:
    return Artifact(
        id=row["id"],
        artifact_id=row["artifact_id"],
        thread_ts=row["thread_ts"],
        channel_id=row["channel_id"],
        path=row["path"],
        filename=row["filename"],
        media_type=row["media_type"],
        size_bytes=row["size_bytes"],
        sha256=row["sha256"],
        producer_kind=row["producer_kind"],
        producer_ref=row["producer_ref"],
        producer_tool=row["producer_tool"],
        slack_status=row["slack_status"],
        slack_file_id=row["slack_file_id"],
        slack_error=row["slack_error"],
        drive_url=row["drive_url"],
        retention_state=row["retention_state"],
    )


async def add_artifact(db: aiosqlite.Connection, artifact: Artifact) -> Artifact:
    async with db.execute(
        """INSERT INTO artifacts (
               artifact_id, thread_ts, channel_id, path, filename, media_type,
               size_bytes, sha256, producer_kind, producer_ref, producer_tool,
               slack_status, slack_file_id, slack_error, drive_url, retention_state
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            artifact.artifact_id,
            artifact.thread_ts,
            artifact.channel_id,
            artifact.path,
            artifact.filename,
            artifact.media_type,
            artifact.size_bytes,
            artifact.sha256,
            artifact.producer_kind,
            artifact.producer_ref,
            artifact.producer_tool,
            artifact.slack_status,
            artifact.slack_file_id,
            artifact.slack_error,
            artifact.drive_url,
            artifact.retention_state,
        ),
    ) as cur:
        artifact.id = cur.lastrowid or 0
    await db.commit()
    return artifact


async def get_artifact(db: aiosqlite.Connection, artifact_id: str) -> Artifact | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)) as cur:
        row = await cur.fetchone()
    return _artifact_from_row(row) if row is not None else None


async def find_artifact_by_content(
    db: aiosqlite.Connection,
    thread_ts: str,
    path: str,
    sha256: str,
) -> Artifact | None:
    db.row_factory = aiosqlite.Row
    async with db.execute(
        """SELECT * FROM artifacts
           WHERE thread_ts = ? AND path = ? AND sha256 = ?
           ORDER BY id DESC LIMIT 1""",
        (thread_ts, path, sha256),
    ) as cur:
        row = await cur.fetchone()
    return _artifact_from_row(row) if row is not None else None


async def update_artifact_delivery(
    db: aiosqlite.Connection,
    artifact_id: str,
    *,
    slack_status: str,
    slack_file_id: str | None = None,
    slack_error: str | None = None,
) -> None:
    await db.execute(
        """UPDATE artifacts
           SET slack_status = ?, slack_file_id = ?, slack_error = ?, updated_at = datetime('now')
           WHERE artifact_id = ?""",
        (slack_status, slack_file_id, slack_error, artifact_id),
    )
    await db.commit()


async def update_artifact_links_and_retention(
    db: aiosqlite.Connection,
    artifact_id: str,
    *,
    drive_url: str | None = None,
    retention_state: str | None = None,
) -> None:
    await db.execute(
        """UPDATE artifacts
           SET drive_url = COALESCE(?, drive_url),
               retention_state = COALESCE(?, retention_state),
               updated_at = datetime('now')
           WHERE artifact_id = ?""",
        (drive_url, retention_state, artifact_id),
    )
    await db.commit()


async def get_thread_artifacts(db: aiosqlite.Connection, thread_ts: str) -> list[Artifact]:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM artifacts WHERE thread_ts = ? ORDER BY id ASC", (thread_ts,)) as cur:
        rows = await cur.fetchall()
    return [_artifact_from_row(row) for row in rows]


# Poll scheduling


async def upsert_poll(db: aiosqlite.Connection, poll: Poll) -> None:
    await db.execute(
        """INSERT INTO polls (thread_ts, channel_id, prompt, interval_secs, user_id)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(thread_ts) DO UPDATE SET
               channel_id = excluded.channel_id,
               prompt = excluded.prompt,
               interval_secs = excluded.interval_secs,
               user_id = excluded.user_id""",
        (poll.thread_ts, poll.channel_id, poll.prompt, poll.interval_secs, poll.user_id),
    )
    await db.commit()


async def delete_poll(db: aiosqlite.Connection, thread_ts: str) -> None:
    await db.execute("DELETE FROM polls WHERE thread_ts = ?", (thread_ts,))
    await db.commit()


async def get_all_polls(db: aiosqlite.Connection) -> list[Poll]:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM polls") as cur:
        rows = await cur.fetchall()
    return [
        Poll(
            thread_ts=row["thread_ts"],
            channel_id=row["channel_id"],
            prompt=row["prompt"],
            interval_secs=row["interval_secs"],
            user_id=row["user_id"],
        )
        for row in rows
    ]


# ── Pending confirmations ─────────────────────────────────────────────────────


async def add_pending_confirmation(
    db: aiosqlite.Connection,
    tool_use_id: str,
    thread_ts: str,
    tool_name: str,
    tool_input: dict[str, object],
    slack_msg_ts: str | None = None,
) -> None:
    await db.execute(
        """INSERT INTO pending_confirmations (tool_use_id, thread_ts, tool_name, tool_input, slack_msg_ts)
           VALUES (?, ?, ?, ?, ?)""",
        (tool_use_id, thread_ts, tool_name, json.dumps(tool_input), slack_msg_ts),
    )
    await db.commit()


async def get_pending_confirmation(db: aiosqlite.Connection, tool_use_id: str) -> PendingConfirmation | None:
    db.row_factory = aiosqlite.Row
    async with db.execute("SELECT * FROM pending_confirmations WHERE tool_use_id = ?", (tool_use_id,)) as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    return PendingConfirmation(
        tool_use_id=row["tool_use_id"],
        thread_ts=row["thread_ts"],
        tool_name=row["tool_name"],
        tool_input=row["tool_input"],
        status=row["status"],
        slack_msg_ts=row["slack_msg_ts"],
    )


async def resolve_confirmation(db: aiosqlite.Connection, tool_use_id: str, status: str) -> None:
    await db.execute(
        "UPDATE pending_confirmations SET status = ?, resolved_at = datetime('now') WHERE tool_use_id = ?",
        (status, tool_use_id),
    )
    await db.commit()


async def expire_old_confirmations(db: aiosqlite.Connection, timeout_seconds: int) -> list[PendingConfirmation]:
    db.row_factory = aiosqlite.Row
    async with db.execute(
        """SELECT * FROM pending_confirmations
           WHERE status = 'pending'
             AND created_at < datetime('now', ? || ' seconds')""",
        (f"-{timeout_seconds}",),
    ) as cur:
        rows = await cur.fetchall()

    expired = []
    for row in rows:
        expired.append(
            PendingConfirmation(
                tool_use_id=row["tool_use_id"],
                thread_ts=row["thread_ts"],
                tool_name=row["tool_name"],
                tool_input=row["tool_input"],
                status="expired",
                slack_msg_ts=row["slack_msg_ts"],
            )
        )
        await db.execute(
            "UPDATE pending_confirmations SET status = 'expired', resolved_at = datetime('now') WHERE tool_use_id = ?",
            (row["tool_use_id"],),
        )
    await db.commit()
    return expired
