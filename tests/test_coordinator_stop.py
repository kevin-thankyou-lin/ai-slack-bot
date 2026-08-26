from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from claude_slack_bot.core.coordinator import ThreadCoordinator
from claude_slack_bot.db import queries
from claude_slack_bot.db.database import Database
from claude_slack_bot.db.models import Thread


class _BlockingBackend:
    def __init__(self) -> None:
        self.interrupt = AsyncMock()
        self.cleaned_up = asyncio.Event()

    async def run_turn(self) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            self.cleaned_up.set()


@pytest.mark.asyncio
async def test_stop_awaits_active_turn_cleanup(db: Database, mock_say: AsyncMock) -> None:
    thread_ts = "1234567890.000201"
    thread = Thread(thread_ts=thread_ts, channel_id="C123", session_id="sess-stop")
    async with db._connect() as conn:
        await queries.upsert_thread(conn, thread)

    backend = _BlockingBackend()
    coordinator = ThreadCoordinator(backend, db)
    coordinator._active[thread_ts] = asyncio.create_task(backend.run_turn())
    await asyncio.sleep(0)

    await coordinator._handle_stop(thread_ts, mock_say)

    backend.interrupt.assert_awaited_once_with("sess-stop")
    assert backend.cleaned_up.is_set()
    assert thread_ts not in coordinator._active
