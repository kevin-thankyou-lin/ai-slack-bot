from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, StreamEvent
from claude_agent_sdk._internal.message_parser import parse_message

from claude_slack_bot.agent.backend import EventType
from claude_slack_bot.agent.claude_code import CLAUDE_SDK_MAX_BUFFER_SIZE, ClaudeCodeBackend


def _make_stream_delta(text: str) -> MagicMock:
    msg = MagicMock(spec=StreamEvent)
    msg.event = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}
    return msg


def _make_result_msg(result: str | None = None, session_id: str = "cc-test-123") -> MagicMock:
    msg = MagicMock(spec=ResultMessage)
    msg.result = result
    msg.session_id = session_id
    return msg


def test_default_idle_timeout_is_7_days() -> None:
    assert ClaudeCodeBackend.IDLE_TIMEOUT == 7 * 24 * 60 * 60


def test_sdk_buffer_accepts_image_tool_results() -> None:
    options = ClaudeAgentOptions(max_buffer_size=CLAUDE_SDK_MAX_BUFFER_SIZE)

    assert CLAUDE_SDK_MAX_BUFFER_SIZE == 16 * 1024 * 1024
    assert options.max_buffer_size == CLAUDE_SDK_MAX_BUFFER_SIZE


def test_sdk_ignores_tool_progress_messages() -> None:
    message = {
        "type": "tool_progress",
        "tool_use_id": "tool-1",
        "tool_name": "Bash",
        "elapsed_time_seconds": 30,
    }

    assert parse_message(message) is None


@pytest.mark.asyncio
async def test_create_session() -> None:
    backend = ClaudeCodeBackend()
    session_id = await backend.create_session()
    assert session_id
    assert len(session_id) == 32


@pytest.mark.asyncio
async def test_send_message_success() -> None:
    backend = ClaudeCodeBackend()

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def mock_receive() -> AsyncIterator[MagicMock]:
        yield _make_stream_delta("Hello ")
        yield _make_stream_delta("from Claude!")
        yield _make_result_msg("Hello from Claude!")

    mock_client.receive_response = mock_receive

    session_id = await backend.create_session()
    backend._clients[session_id] = mock_client

    events = []
    async for event in backend.send_message(session_id, "Hi"):
        events.append(event)

    assert len(events) == 3
    assert events[0].type == EventType.TEXT_DELTA
    assert events[0].text == "Hello "
    assert events[1].type == EventType.TEXT_DELTA
    assert events[1].text == "from Claude!"
    assert events[2].type == EventType.TURN_END

    mock_client.query.assert_called_once_with("Hi", session_id=session_id)


@pytest.mark.asyncio
async def test_send_message_error_resets_client() -> None:
    backend = ClaudeCodeBackend()

    mock_client = AsyncMock()
    mock_client.query = AsyncMock(side_effect=RuntimeError("connection lost"))
    mock_client.disconnect = AsyncMock()

    session_id = await backend.create_session()
    backend._clients[session_id] = mock_client

    events = []
    async for event in backend.send_message(session_id, "Hi"):
        events.append(event)

    assert len(events) == 1
    assert events[0].type == EventType.ERROR
    assert "connection lost" in events[0].error_message
    assert session_id not in backend._clients


@pytest.mark.asyncio
async def test_interrupt_awaits_sdk_client() -> None:
    backend = ClaudeCodeBackend()
    mock_client = AsyncMock()
    session_id = await backend.create_session()
    backend._clients[session_id] = mock_client

    await backend.interrupt(session_id)

    mock_client.interrupt.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_turn_closes_client_in_its_owner_task() -> None:
    backend = ClaudeCodeBackend()
    mock_client = AsyncMock()
    started = asyncio.Event()
    release = asyncio.Event()

    async def mock_receive() -> AsyncIterator[MagicMock]:
        started.set()
        await release.wait()
        yield _make_result_msg()

    mock_client.receive_response = mock_receive
    session_id = await backend.create_session()
    backend._clients[session_id] = mock_client

    async def consume() -> None:
        async for _ in backend.send_message(session_id, "Hi"):
            pass

    task = asyncio.create_task(consume())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    mock_client.disconnect.assert_awaited_once()
    assert session_id not in backend._clients
    assert session_id not in backend._client_tasks


@pytest.mark.asyncio
async def test_auto_approve_tracking() -> None:
    backend = ClaudeCodeBackend()
    session_id = await backend.create_session()

    assert session_id not in backend._auto_approve
    backend.set_auto_approve(session_id, enabled=True)
    assert session_id in backend._auto_approve
    backend.set_auto_approve(session_id, enabled=False)
    assert session_id not in backend._auto_approve


@pytest.mark.asyncio
async def test_shutdown() -> None:
    backend = ClaudeCodeBackend()
    mock_client = AsyncMock()
    session_id = await backend.create_session()
    backend._clients[session_id] = mock_client

    await backend.shutdown()
    mock_client.disconnect.assert_called_once()
    assert len(backend._clients) == 0


@pytest.mark.asyncio
async def test_session_cwd() -> None:
    backend = ClaudeCodeBackend()
    session_id = await backend.create_session()
    await backend.set_session_cwd(session_id, "/home/user/project")
    assert backend._session_cwd[session_id] == "/home/user/project"


@pytest.mark.asyncio
async def test_parallel_sessions_isolated() -> None:
    """Two sessions should use separate clients."""
    backend = ClaudeCodeBackend()

    mock_a = AsyncMock()
    mock_b = AsyncMock()

    session_a = await backend.create_session()
    session_b = await backend.create_session()

    backend._clients[session_a] = mock_a
    backend._clients[session_b] = mock_b

    assert backend._clients[session_a] is not backend._clients[session_b]
