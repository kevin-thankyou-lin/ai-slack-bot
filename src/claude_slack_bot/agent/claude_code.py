from __future__ import annotations

import asyncio
import time
import uuid
from typing import AsyncIterator

import structlog
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    StreamEvent,
    TextBlock,
)

from .backend import EventType, SessionEvent
from .prompts import SYSTEM_PROMPT

logger = structlog.get_logger()

# Image tool results are base64-encoded twice in Claude Code's JSONL event, so
# allow a bounded image-sized event instead of the SDK's 1 MiB default.
CLAUDE_SDK_MAX_BUFFER_SIZE = 16 * 1024 * 1024

# Pre-approve all built-in tools so no permission prompts are needed.
# This is more reliable than can_use_tool callback which has a bug
# where it stops being invoked after the first client in a process.
ALL_TOOLS = [
    "Bash",
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "WebFetch",
    "WebSearch",
    "NotebookEdit",
]


class ClaudeCodeBackend:
    """Agent backend using the Claude Code SDK with persistent subprocesses.

    One SDK client per Slack thread. Each thread gets its own ``claude``
    process so conversations run fully in parallel with no cross-talk.

    Claude Code session IDs are captured from ResultMessage and stored
    so sessions can be resumed after a bot restart.
    """

    IDLE_TIMEOUT = 7 * 24 * 60 * 60  # disconnect clients idle for 7 days

    def __init__(
        self,
        *,
        model: str = "claude-opus-5",
        max_turns: int | None = None,
        cwd: str | None = None,
        effort: str | None = "high",
    ) -> None:
        self.model = model
        self.max_turns = max_turns
        self.default_cwd = cwd
        self.effort = effort
        self._auto_approve: set[str] = set()

        # One SDK client per session (thread)
        self._clients: dict[str, ClaudeSDKClient] = {}
        # The task that connected each client. AnyIO task groups must be closed
        # by this same task, so other control handlers can only defer cleanup.
        self._client_tasks: dict[str, asyncio.Task[object]] = {}
        # session_id -> cwd
        self._session_cwd: dict[str, str] = {}
        # session_id -> model override
        self._session_model: dict[str, str] = {}
        # session_id -> effort override
        self._session_effort: dict[str, str] = {}
        # session_id -> Claude Code's own session UUID (for resume)
        self._cc_session_ids: dict[str, str] = {}
        # session_id -> last activity timestamp
        self._last_active: dict[str, float] = {}
        # Background cleanup task
        self._cleanup_task: asyncio.Task[None] | None = None

    async def _get_client(self, session_id: str) -> ClaudeSDKClient:
        """Get or create an SDK client for this session."""
        if session_id in self._clients:
            return self._clients[session_id]

        cwd = self._session_cwd.get(session_id) or self.default_cwd
        cc_session_id = self._cc_session_ids.get(session_id)

        client = await self._connect_client(session_id, cwd, cc_session_id)
        self._clients[session_id] = client
        return client

    async def _connect_client(self, session_id: str, cwd: str | None, cc_session_id: str | None) -> ClaudeSDKClient:
        """Connect an SDK client, falling back to a fresh session if resume fails."""

        def _make_opts(resume: str | None) -> ClaudeAgentOptions:
            effective_model = self._session_model.get(session_id) or self.model
            effective_effort = self._session_effort.get(session_id) or self.effort
            extra_args: dict[str, str | None] = {}
            if effective_effort:
                extra_args["effort"] = effective_effort
            return ClaudeAgentOptions(
                model=effective_model,
                max_turns=self.max_turns,
                system_prompt={"type": "preset", "preset": "claude_code", "append": SYSTEM_PROMPT},
                allowed_tools=ALL_TOOLS,
                include_partial_messages=True,
                cwd=cwd,
                resume=resume,
                extra_args=extra_args,
                max_buffer_size=CLAUDE_SDK_MAX_BUFFER_SIZE,
            )

        client = ClaudeSDKClient(_make_opts(cc_session_id))
        try:
            await client.connect()
        except Exception:
            if cc_session_id:
                logger.warning(
                    "claude_code_backend.resume_failed_retrying_fresh",
                    session_id=session_id,
                    cc_session_id=cc_session_id,
                )
                self._cc_session_ids.pop(session_id, None)
                client = ClaudeSDKClient(_make_opts(None))
                await client.connect()
                cc_session_id = None
            else:
                raise

        logger.info(
            "claude_code_backend.client_connected",
            session_id=session_id,
            cwd=cwd or "(default)",
            resume=cc_session_id or "(new)",
        )
        return client

    async def create_session(self, system_prompt: str | None = None) -> str:
        session_id = uuid.uuid4().hex
        logger.info("claude_code_backend.session_created", session_id=session_id)
        return session_id

    def set_cc_session_id(self, session_id: str, cc_session_id: str) -> None:
        """Set the Claude Code session UUID for resume support."""
        self._cc_session_ids[session_id] = cc_session_id

    def get_cc_session_id(self, session_id: str) -> str:
        """Get the Claude Code session UUID if known."""
        return self._cc_session_ids.get(session_id, "")

    async def set_session_cwd(self, session_id: str, cwd: str) -> None:
        old_cwd = self._session_cwd.get(session_id)
        self._session_cwd[session_id] = cwd
        if old_cwd != cwd and session_id in self._clients:
            await self._reset_client(session_id)

    async def set_session_model(self, session_id: str, model: str) -> None:
        old = self._session_model.get(session_id)
        self._session_model[session_id] = model
        if old != model and session_id in self._clients:
            await self._reset_client(session_id)

    async def set_session_effort(self, session_id: str, effort: str) -> None:
        old = self._session_effort.get(session_id)
        self._session_effort[session_id] = effort
        if old != effort and session_id in self._clients:
            await self._reset_client(session_id)

    def set_auto_approve(self, session_id: str, *, enabled: bool) -> None:
        if enabled:
            self._auto_approve.add(session_id)
        else:
            self._auto_approve.discard(session_id)

    async def interrupt(self, session_id: str) -> None:
        """Interrupt the running query for a session."""
        client = self._clients.get(session_id)
        if client:
            await client.interrupt()
            logger.info("claude_code_backend.interrupted", session_id=session_id)

    def _start_cleanup_loop(self) -> None:
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_idle_clients())

    async def _cleanup_idle_clients(self) -> None:
        """Periodically disconnect clients that have been idle too long."""
        while True:
            await asyncio.sleep(60)
            now = time.monotonic()
            to_remove = [
                sid
                for sid, last in self._last_active.items()
                if now - last > self.IDLE_TIMEOUT and sid in self._clients
            ]
            for sid in to_remove:
                logger.info("claude_code_backend.idle_cleanup", session_id=sid)
                await self._reset_client(sid)
                self._last_active.pop(sid, None)

    async def send_message(self, session_id: str, content: str) -> AsyncIterator[SessionEvent]:
        """Send a message. Each session has its own client — fully parallel, no cross-talk."""
        self._start_cleanup_loop()
        self._last_active[session_id] = time.monotonic()
        owner_task = asyncio.current_task()
        if owner_task is not None:
            self._client_tasks[session_id] = owner_task
        try:
            client = await self._get_client(session_id)

            await client.query(content, session_id=session_id)
            got_deltas = False

            async for msg in client.receive_response():
                if isinstance(msg, StreamEvent):
                    # Check for tool use activity
                    tool_name = self._extract_tool_start(msg)
                    if tool_name:
                        yield SessionEvent(type=EventType.TOOL_ACTIVITY, tool_name=tool_name)
                    delta_text = self._extract_text_delta(msg)
                    if delta_text:
                        got_deltas = True
                        yield SessionEvent(type=EventType.TEXT_DELTA, text=delta_text)
                elif isinstance(msg, AssistantMessage):
                    # Complete text blocks are the authoritative record. Partial
                    # deltas can be missing for some segments of a multi-part turn
                    # (text -> tool -> text); yield each block as TEXT and let the
                    # stream buffer dedupe against text already streamed as deltas.
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text:
                            yield SessionEvent(type=EventType.TEXT, text=block.text)
                elif isinstance(msg, ResultMessage):
                    if msg.session_id:
                        self._cc_session_ids[session_id] = msg.session_id
                    # If no text deltas were streamed, emit the result as TEXT
                    # so the stream buffer has something to post
                    if msg.result and not got_deltas:
                        yield SessionEvent(type=EventType.TEXT, text=msg.result)
                    yield SessionEvent(type=EventType.TURN_END, is_final=True)
                    return

            yield SessionEvent(type=EventType.TURN_END, is_final=True)

        except Exception as e:
            logger.exception("claude_code_backend.send_error", session_id=session_id)
            yield SessionEvent(type=EventType.ERROR, error_message=str(e))
        finally:
            # The SDK's AnyIO task group was entered in this turn task. Closing
            # it here avoids cross-task cancel-scope errors from control handlers.
            await self._reset_client(session_id)
            if self._client_tasks.get(session_id) is owner_task:
                self._client_tasks.pop(session_id, None)

    async def send_tool_result(self, session_id: str, tool_use_id: str, result: str) -> AsyncIterator[SessionEvent]:
        yield SessionEvent(type=EventType.TURN_END, is_final=True)

    async def send_tool_confirmation(
        self, session_id: str, tool_use_id: str, allowed: bool
    ) -> AsyncIterator[SessionEvent]:
        yield SessionEvent(type=EventType.TURN_END, is_final=True)

    async def shutdown(self) -> None:
        for sid in list(self._clients.keys()):
            await self._reset_client(sid)

    def _extract_tool_start(self, event: StreamEvent) -> str:
        """Extract tool name from a content_block_start event."""
        evt = event.event
        if evt.get("type") == "content_block_start":
            block = evt.get("content_block", {})
            if block.get("type") == "tool_use":
                return block.get("name", "")
        return ""

    def _extract_text_delta(self, event: StreamEvent) -> str:
        evt = event.event
        if evt.get("type") == "content_block_delta":
            delta = evt.get("delta", {})
            if delta.get("type") == "text_delta":
                return delta.get("text", "")
        return ""

    async def _reset_client(self, session_id: str) -> None:
        owner_task = self._client_tasks.get(session_id)
        if owner_task is not None and owner_task is not asyncio.current_task() and not owner_task.done():
            logger.info("claude_code_backend.reset_deferred", session_id=session_id)
            return
        client = self._clients.pop(session_id, None)
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                logger.exception("claude_code_backend.disconnect_error", session_id=session_id)
