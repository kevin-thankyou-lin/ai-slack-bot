from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from claude_slack_bot.agent.backend import EventType, SessionEvent
from claude_slack_bot.core.coordinator import TEXT_DELTA_FINAL_MARKER, ThreadCoordinator, _StreamBuffer


def _make_buf(*, emit_deltas: bool) -> tuple[_StreamBuffer, AsyncMock]:
    say = AsyncMock(return_value={"ts": "1.0", "channel": "C1"})
    buf = _StreamBuffer(
        "123.456",
        say,
        AsyncMock(),
        user_id="U1",
        stream_updates=True,
        emit_deltas=emit_deltas,
    )
    return buf, say


@pytest.mark.asyncio
async def test_delta_flush_waits_for_line_boundary() -> None:
    buf, say = _make_buf(emit_deltas=True)
    await buf.append("Hello wor")
    buf._first_delta_time = time.monotonic() - 1  # skip first-post delay
    await buf.flush()
    say.assert_not_awaited()  # mid-sentence — nothing posted

    await buf.append("ld.\nNext part")
    await buf.flush()
    say.assert_awaited_once()
    assert say.await_args.kwargs["text"] == "Hello world."

    final = await buf.finalize()
    assert final == "Hello world.\nNext part"
    posted = say.await_args.kwargs["text"]
    assert posted == f"Next part\n\n{TEXT_DELTA_FINAL_MARKER}"


@pytest.mark.asyncio
async def test_delta_flush_holds_open_code_fence() -> None:
    buf, say = _make_buf(emit_deltas=True)
    buf._first_delta_time = time.monotonic() - 1
    await buf.append("```\nsome code\n")
    await buf.flush()
    say.assert_not_awaited()  # inside an open fence

    await buf.append("```\n")
    await buf.flush()
    say.assert_awaited_once()
    assert say.await_args.kwargs["text"] == "```\nsome code\n```"


@pytest.mark.asyncio
async def test_long_single_line_flushes_at_sentence_end() -> None:
    buf, say = _make_buf(emit_deltas=True)
    buf._first_delta_time = time.monotonic() - 1
    first = "A" * 320 + " done. Second sentence starts here. "
    tail = "and keeps going"
    await buf.append(first + tail)
    await buf.flush()
    say.assert_awaited_once()
    assert say.await_args.kwargs["text"] == first.rstrip()
    assert buf._pending_delta_text == tail


@pytest.mark.asyncio
async def test_long_poll_sentinel_is_never_delta_flushed() -> None:
    buf, say = _make_buf(emit_deltas=True)
    buf._first_delta_time = time.monotonic() - 1
    await buf.append("Done.\n")
    await buf.flush()
    assert say.await_args.kwargs["text"] == "Done."

    say.reset_mock()
    sentinel = "POLL_START: 2m " + "A" * 320 + ". summary appears or the process died"
    await buf.append(sentinel)
    await buf.flush()

    say.assert_not_awaited()
    assert buf._pending_delta_text == sentinel


@pytest.mark.asyncio
async def test_new_delta_does_not_cancel_in_flight_post(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("claude_slack_bot.core.coordinator.STREAM_DEBOUNCE_DELAY", 0)
    monkeypatch.setattr("claude_slack_bot.core.coordinator.STREAM_FIRST_POST_DELAY", 0)
    posted: list[str] = []
    first_post_started = asyncio.Event()
    release_first_post = asyncio.Event()

    async def say(**kwargs: str) -> dict[str, str]:
        if not posted:
            first_post_started.set()
            await release_first_post.wait()
        posted.append(kwargs["text"])
        return {"ts": "1.0", "channel": "C1"}

    buf = _StreamBuffer("123.456", say, AsyncMock(), stream_updates=True, emit_deltas=True)
    await buf.append("*1. Important heading.*\n")
    await first_post_started.wait()

    await buf.append("- body remains\n")
    release_first_post.set()
    debounce_task = buf._debounce_task
    if debounce_task:
        await debounce_task

    assert posted == ["*1. Important heading.*", "- body remains"]
    assert buf._text == "*1. Important heading.*\n- body remains\n"


@pytest.mark.asyncio
async def test_cancelled_delta_post_requeues_exact_chunk() -> None:
    post_started = asyncio.Event()

    async def say(**_: str) -> None:
        post_started.set()
        await asyncio.Event().wait()

    buf = _StreamBuffer("123.456", say, AsyncMock(), stream_updates=True, emit_deltas=True)
    buf._text = "*1. Important heading.*\n"
    buf._pending_delta_text = buf._text
    buf._dirty = True
    buf._first_delta_time = time.monotonic() - 1

    post_task = asyncio.create_task(buf.flush())
    await post_started.wait()
    post_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await post_task

    assert buf._pending_delta_text == "*1. Important heading.*\n"
    assert buf._dirty is True


@pytest.mark.asyncio
async def test_short_single_line_is_held() -> None:
    buf, say = _make_buf(emit_deltas=True)
    buf._first_delta_time = time.monotonic() - 1
    await buf.append("Short answer. But under the threshold")
    await buf.flush()
    say.assert_not_awaited()


@pytest.mark.asyncio
async def test_delta_post_failure_requeues_chunk() -> None:
    buf, say = _make_buf(emit_deltas=True)
    buf._first_delta_time = time.monotonic() - 1
    say.side_effect = RuntimeError("ratelimited")
    await buf.append("line one\nline two")
    await buf.flush()
    say.assert_awaited_once()
    # Failed chunk is requeued ahead of the remainder instead of being dropped
    assert buf._pending_delta_text == "line one\nline two"
    assert buf._dirty is True

    say.side_effect = None
    say.reset_mock()
    final = await buf.finalize()
    assert final == "line one\nline two"
    assert say.await_args.kwargs["text"] == f"line one\nline two\n\n{TEXT_DELTA_FINAL_MARKER}"


@pytest.mark.asyncio
async def test_text_block_dedupes_streamed_deltas() -> None:
    buf, _ = _make_buf(emit_deltas=False)
    await buf.append("Hello")
    await buf.append_text_block("Hello")  # already streamed — skipped
    assert buf._text == "Hello"
    await buf.append_text_block("Second segment")  # missed segment — appended
    assert buf._text == "Hello\n\nSecond segment"


@pytest.mark.asyncio
async def test_text_block_completes_partial_deltas() -> None:
    buf, _ = _make_buf(emit_deltas=False)
    await buf.append("Hello wo")  # deltas cut off mid-block
    await buf.append_text_block("Hello world.")
    assert buf._text == "Hello world."


@pytest.mark.asyncio
async def test_force_flush_publishes_completed_subturn_in_non_verbose_mode() -> None:
    say = AsyncMock(return_value={"ts": "1.0", "channel": "C1"})
    buf = _StreamBuffer("123.456", say, AsyncMock(), stream_updates=False, emit_deltas=False)
    await buf.append_text_block("Completed checkpoint")

    await buf.flush(force=True)

    say.assert_awaited_once()
    assert say.await_args.kwargs["text"] == "Completed checkpoint :writing_hand:"


@pytest.mark.asyncio
async def test_subturn_end_forces_active_stream_buffer_checkpoint() -> None:
    coordinator = object.__new__(ThreadCoordinator)
    buf = AsyncMock()
    coordinator._stream_buffers = {"123.456": buf}

    await coordinator._handle_event(
        SessionEvent(type=EventType.SUBTURN_END),
        "123.456",
        "session-1",
        "U1",
        AsyncMock(),
        AsyncMock(),
    )

    buf.flush.assert_awaited_once_with(force=True)
