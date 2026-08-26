from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest

from claude_slack_bot.agent.backend import EventType, SessionEvent
from claude_slack_bot.core.coordinator import (
    PARALLEL_STATUS_TIMEOUT,
    ThreadCoordinator,
    is_foreground_monitor_command,
    is_status_ping,
)
from claude_slack_bot.db import queries
from claude_slack_bot.db.database import Database
from claude_slack_bot.db.models import Thread


def test_parallel_status_default_timeout_is_ten_minutes() -> None:
    assert PARALLEL_STATUS_TIMEOUT == 10 * 60


@pytest.mark.parametrize(
    "text",
    [
        "how're we doing?",
        "Howre we doing now?",
        "How it going",
        "status?",
        "still alive?",
        "any update",
        "what's the status",
        "progress?",
        "you there?",
        "Hello?",
        "ping?",
        "anyone there?",
        "how're we doing on putpot? did we get 40 successful demos generated?",
    ],
)
def test_is_status_ping_matches_common_phrases(text: str) -> None:
    assert is_status_ping(text)


@pytest.mark.parametrize(
    "text",
    [
        "How is vae TRT 0ms, for the current observation",
        "please fix the eval script on 211.98",
        "poll 10m check status",
        "btw how is it going",
    ],
)
def test_is_status_ping_rejects_substantive_or_command_messages(text: str) -> None:
    assert not is_status_ping(text)


@pytest.mark.asyncio
async def test_busy_status_ping_runs_parallel_btw(db: Database, mock_say: AsyncMock) -> None:
    thread_ts = "1234567890.000301"
    thread = Thread(thread_ts=thread_ts, channel_id="C123", session_id="sess-main")
    async with db._connect() as conn:
        await queries.upsert_thread(conn, thread)

    coordinator = ThreadCoordinator(AsyncMock(), db)

    async def _block() -> None:
        await asyncio.Event().wait()

    coordinator._active[thread_ts] = asyncio.create_task(_block())

    client = AsyncMock()
    with patch.object(coordinator, "_process_btw", new=AsyncMock()) as process_btw:
        await coordinator.handle_user_message(
            thread_ts,
            "C123",
            "how're we doing?",
            mock_say,
            client,
            user_id="U123",
        )
        await asyncio.sleep(0)

    process_btw.assert_awaited_once()
    await_args = process_btw.await_args
    assert await_args is not None
    kwargs = await_args.kwargs
    assert kwargs["parallel_kind"] == "parallel_status"
    assert "Parallel status check" in await_args.args[2]
    assert thread_ts not in coordinator._queues


@pytest.mark.asyncio
async def test_btw_includes_same_bounded_recent_context(db: Database, mock_say: AsyncMock) -> None:
    thread_ts = "1234567890.000306"
    thread = Thread(thread_ts=thread_ts, channel_id="C123", session_id="sess-main")
    async with db._connect() as conn:
        await queries.upsert_thread(conn, thread)
        await queries.add_message(conn, thread_ts, "user", "old context that should be omitted")
        for index in range(3):
            await queries.add_message(conn, thread_ts, "user", f"recent user {index}")
            await queries.add_message(conn, thread_ts, "assistant", f"recent assistant {index}")

    coordinator = ThreadCoordinator(AsyncMock(), db)
    with patch.object(coordinator, "_process_btw", new=AsyncMock()) as process_btw:
        await coordinator.handle_user_message(
            thread_ts,
            "C123",
            "btw: what does that result mean?",
            mock_say,
            AsyncMock(),
            user_id="U123",
        )
        await asyncio.sleep(0)

    process_btw.assert_awaited_once()
    prompt = process_btw.await_args.args[2]
    assert prompt.startswith("what does that result mean?")
    assert "Recent thread context:" in prompt
    assert "User: recent user 0" in prompt
    assert "Assistant: recent assistant 2" in prompt
    assert "old context that should be omitted" not in prompt


@pytest.mark.asyncio
async def test_busy_non_status_message_is_queued(db: Database, mock_say: AsyncMock) -> None:
    thread_ts = "1234567890.000302"
    thread = Thread(thread_ts=thread_ts, channel_id="C123", session_id="sess-main", verbose=True)
    async with db._connect() as conn:
        await queries.upsert_thread(conn, thread)

    coordinator = ThreadCoordinator(AsyncMock(), db)

    async def _block() -> None:
        await asyncio.Event().wait()

    coordinator._active[thread_ts] = asyncio.create_task(_block())

    client = AsyncMock()
    with patch.object(coordinator, "_process_btw", new=AsyncMock()) as process_btw:
        await coordinator.handle_user_message(
            thread_ts,
            "C123",
            "please rerun the eval on 211.98",
            mock_say,
            client,
            user_id="U123",
        )

    process_btw.assert_not_awaited()
    assert thread_ts in coordinator._queues
    assert coordinator._queues[thread_ts].qsize() == 1
    mock_say.assert_awaited_once()
    say_args = mock_say.await_args
    assert say_args is not None
    assert "Queued behind the current task" in say_args.kwargs["text"]


@pytest.mark.asyncio
async def test_idle_status_ping_uses_parallel_status_turn(db: Database, mock_say: AsyncMock) -> None:
    thread_ts = "1234567890.000303"
    coordinator = ThreadCoordinator(AsyncMock(), db)
    client = AsyncMock()

    with (
        patch.object(coordinator, "_process_btw", new=AsyncMock()) as process_btw,
        patch.object(coordinator, "_process_and_drain", new=AsyncMock()) as process_and_drain,
    ):
        await coordinator.handle_user_message(
            thread_ts,
            "C123",
            "how're we doing?",
            mock_say,
            client,
            user_id="U123",
        )
        await asyncio.sleep(0.05)

    process_btw.assert_awaited_once()
    await_args = process_btw.await_args
    assert await_args is not None
    assert await_args.kwargs["parallel_kind"] == "parallel_status"
    process_and_drain.assert_not_awaited()


@pytest.mark.parametrize(
    "command",
    [
        "sleep 45; tmux capture-pane -pt repair -S -80",
        "watch -n 5 jobctl status abc",
        "/bin/bash -lc 'watch -n 5 jobctl status abc'",
        "tail -f /tmp/repair.log",
        "while true; do tmux capture-pane -pt repair; sleep 5; done",
    ],
)
def test_foreground_monitor_commands_are_detected(command: str) -> None:
    assert is_foreground_monitor_command(command)


@pytest.mark.parametrize(
    "command",
    [
        "tmux capture-pane -pt repair -S -80",
        "sleep 1; tmux send-keys -t repair Enter",
        "tail -n 80 /tmp/repair.log",
        "jobctl status abc",
    ],
)
def test_one_shot_status_commands_are_allowed(command: str) -> None:
    assert not is_foreground_monitor_command(command)


@pytest.mark.asyncio
async def test_parallel_status_interrupts_foreground_monitor(
    db: Database,
    mock_say: AsyncMock,
) -> None:
    backend = AsyncMock()
    backend.create_session.return_value = "status-session"

    async def _events() -> AsyncIterator[SessionEvent]:
        yield SessionEvent(
            type=EventType.TOOL_ACTIVITY,
            tool_name="sleep 45; tmux capture-pane -pt repair -S -80",
        )

    backend.send_message = lambda _session_id, _text: _events()
    coordinator = ThreadCoordinator(backend, db)

    await coordinator._process_btw(
        "1234567890.000304",
        "C123",
        "status",
        mock_say,
        AsyncMock(),
        parallel_kind="parallel_status",
    )

    backend.interrupt.assert_awaited_once_with("status-session")
    backend._reset_client.assert_awaited_once_with("status-session")
    say_args = mock_say.await_args
    assert say_args is not None
    assert "attempted foreground monitoring" in say_args.kwargs["text"]


@pytest.mark.asyncio
async def test_parallel_status_has_hard_deadline(db: Database, mock_say: AsyncMock) -> None:
    backend = AsyncMock()
    backend.create_session.return_value = "status-session"

    async def _events() -> AsyncIterator[SessionEvent]:
        await asyncio.Event().wait()
        yield SessionEvent(type=EventType.TURN_END)

    backend.send_message = lambda _session_id, _text: _events()
    coordinator = ThreadCoordinator(backend, db)

    with patch("claude_slack_bot.core.coordinator.PARALLEL_STATUS_TIMEOUT", 0.01):
        await coordinator._process_btw(
            "1234567890.000305",
            "C123",
            "status",
            mock_say,
            AsyncMock(),
            parallel_kind="parallel_status",
        )

    backend.interrupt.assert_awaited_once_with("status-session")
    backend._reset_client.assert_awaited_once_with("status-session")
    say_args = mock_say.await_args
    assert say_args is not None
    assert "10-minute limit" in say_args.kwargs["text"]
