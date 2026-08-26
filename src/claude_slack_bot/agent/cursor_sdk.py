from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

import structlog
from cursor_sdk import AgentOptions, AsyncClient, AsyncRun, CursorAgentError, LocalAgentOptions

from .backend import EventType, SessionEvent
from .prompts import SYSTEM_PROMPT

logger = structlog.get_logger()

_BRIDGE_LAUNCH_ATTEMPTS = 3
_BRIDGE_CONNECT_ATTEMPTS = 2
_CALLBACK_TOKEN_PARSE_ERRORS = (
    "Missing value for --tool-callback-auth-token",
    "Missing value for --store-callback-auth-token",
)
_BRIDGE_CONNECT_ERROR_MARKERS = (
    "connecterror",
    "connection attempts failed",
    "bridge request failed",
)


@dataclass
class _BridgeEntry:
    client: AsyncClient
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)


def _resolve_workspace(cwd: str) -> str:
    return str(Path(cwd).expanduser().resolve())


def _is_bridge_connect_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _BRIDGE_CONNECT_ERROR_MARKERS)


def cleanup_stale_cursor_bridges() -> int:
    """Terminate orphaned ``cursor-sdk-bridge`` node processes for this user."""
    result = subprocess.run(
        ["pgrep", "-f", "cursor-sdk-bridge.js"],
        capture_output=True,
        text=True,
        check=False,
    )
    pids = [int(pid) for pid in result.stdout.split() if pid.strip().isdigit()]
    if not pids:
        return 0

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue

    time.sleep(0.5)
    remaining = 0
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        remaining += 1
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue

    cleaned = len(pids) - remaining
    if cleaned:
        logger.info("cursor_sdk_backend.stale_bridges_cleaned", count=cleaned, pids=pids)
    return cleaned


class CursorSdkBackend:
    """Agent backend using local Cursor SDK agents.

    Cursor agent IDs are stored through the existing ``cc_session_id`` field so
    each Slack thread can resume its conversation after a bot restart.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "composer-2.5",
        cwd: str | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.default_cwd = cwd
        self._session_cwd: dict[str, str] = {}
        self._session_model: dict[str, str] = {}
        self._cursor_agent_ids: dict[str, str] = {}
        self._new_sessions: set[str] = set()
        self._active_runs: dict[str, AsyncRun] = {}
        self._bridges: dict[str, _BridgeEntry] = {}
        self._bridges_guard = asyncio.Lock()

    async def create_session(self, system_prompt: str | None = None) -> str:
        session_id = uuid.uuid4().hex
        self._new_sessions.add(session_id)
        logger.info("cursor_sdk_backend.session_created", session_id=session_id)
        return session_id

    def set_cc_session_id(self, session_id: str, cc_session_id: str) -> None:
        """Restore the Cursor agent ID persisted for this Slack thread."""
        if cc_session_id:
            self._cursor_agent_ids[session_id] = cc_session_id
            self._new_sessions.discard(session_id)

    def get_cc_session_id(self, session_id: str) -> str:
        return self._cursor_agent_ids.get(session_id, "")

    async def set_session_cwd(self, session_id: str, cwd: str) -> None:
        old_cwd = self._session_cwd.get(session_id) or self.default_cwd
        self._session_cwd[session_id] = cwd
        if old_cwd != cwd:
            # Local Cursor persistence is workspace-scoped. A changed workspace
            # must start a new agent rather than resuming one bound elsewhere.
            self._cursor_agent_ids.pop(session_id, None)
            self._new_sessions.add(session_id)

    async def set_session_model(self, session_id: str, model: str) -> None:
        self._session_model[session_id] = model

    def set_auto_approve(self, session_id: str, *, enabled: bool) -> None:
        # Cursor SDK tool approval is controlled by local sandbox/Auto-review
        # settings rather than the Slack permission callback.
        return None

    async def interrupt(self, session_id: str) -> None:
        run = self._active_runs.get(session_id)
        if run is not None and self._status_value(run.status) not in {"finished", "error", "cancelled", "expired"}:
            await run.cancel()
            logger.info("cursor_sdk_backend.interrupted", session_id=session_id)

    async def _reset_client(self, session_id: str) -> None:
        await self.interrupt(session_id)

    @staticmethod
    async def _launch_bridge(cwd: str) -> AsyncClient:
        """Retry a known cursor-sdk bug with hyphen-prefixed callback tokens."""
        for attempt in range(1, _BRIDGE_LAUNCH_ATTEMPTS + 1):
            try:
                return await AsyncClient.launch_bridge(workspace=cwd)
            except CursorAgentError as exc:
                callback_token_parse_error = any(marker in str(exc) for marker in _CALLBACK_TOKEN_PARSE_ERRORS)
                if not callback_token_parse_error or attempt == _BRIDGE_LAUNCH_ATTEMPTS:
                    raise
                logger.warning(
                    "cursor_sdk_backend.bridge_token_retry",
                    attempt=attempt,
                )
        raise RuntimeError("Cursor SDK bridge launch retry loop exited unexpectedly")

    async def _borrow_client(self, cwd: str) -> tuple[AsyncClient, asyncio.Lock]:
        workspace = _resolve_workspace(cwd)
        async with self._bridges_guard:
            entry = self._bridges.get(workspace)
            if entry is None:
                client = await self._launch_bridge(workspace)
                entry = _BridgeEntry(client=client)
                self._bridges[workspace] = entry
                logger.info("cursor_sdk_backend.bridge_started", workspace=workspace)
            entry.last_used = time.monotonic()
            return entry.client, entry.lock

    async def _discard_bridge(self, cwd: str) -> None:
        workspace = _resolve_workspace(cwd)
        async with self._bridges_guard:
            entry = self._bridges.pop(workspace, None)
        if entry is None:
            return
        try:
            await entry.client.aclose()
        except Exception:
            logger.exception("cursor_sdk_backend.bridge_close_error", workspace=workspace)
        logger.info("cursor_sdk_backend.bridge_discarded", workspace=workspace)

    async def _run_turn(
        self,
        session_id: str,
        client: AsyncClient,
        *,
        cwd: str,
        model: str,
        content: str,
    ) -> AsyncIterator[SessionEvent]:
        agent_id = self._cursor_agent_ids.get(session_id)
        agent = None
        options = AgentOptions(
            api_key=self.api_key,
            model=model,
            local=LocalAgentOptions(cwd=cwd),
        )
        if agent_id:
            try:
                agent = await client.agents.resume(agent_id, options)
            except CursorAgentError:
                logger.warning(
                    "cursor_sdk_backend.resume_failed_retrying_fresh",
                    session_id=session_id,
                    cursor_agent_id=agent_id,
                )
                self._cursor_agent_ids.pop(session_id, None)
                self._new_sessions.add(session_id)

        if agent is None:
            agent = await client.agents.create(options)
            self._cursor_agent_ids[session_id] = agent.agent_id

        async with agent:
            is_new_session = session_id in self._new_sessions
            prompt = content
            if is_new_session:
                prompt = f"{SYSTEM_PROMPT}\n\nCurrent user message:\n{content}"

            run = await agent.send(prompt)
            if is_new_session:
                self._new_sessions.discard(session_id)
            self._active_runs[session_id] = run
            logger.info(
                "cursor_sdk_backend.run_started",
                session_id=session_id,
                cursor_agent_id=agent.agent_id,
                run_id=run.id,
                model=model,
                cwd=cwd,
            )

            got_text = False
            async for message in run.messages():
                if message.type == "assistant":
                    for block in message.message.content:
                        if block.type == "text" and block.text:
                            got_text = True
                            yield SessionEvent(type=EventType.TEXT_DELTA, text=block.text)
                elif message.type == "tool_call":
                    tool_name = str(getattr(message, "name", ""))
                    if tool_name:
                        yield SessionEvent(type=EventType.TOOL_ACTIVITY, tool_name=tool_name)

            result = await run.wait()
            status = self._status_value(result.status)
            if status == "finished":
                if result.result and not got_text:
                    yield SessionEvent(type=EventType.TEXT, text=result.result)
                yield SessionEvent(type=EventType.TURN_END, is_final=True)
            else:
                detail = result.result or f"Cursor agent run ended with status: {status}"
                yield SessionEvent(type=EventType.ERROR, error_message=detail)
                yield SessionEvent(type=EventType.TURN_END, is_final=True)

    async def send_message(self, session_id: str, content: str) -> AsyncIterator[SessionEvent]:
        if not self.api_key:
            yield SessionEvent(
                type=EventType.ERROR,
                error_message="CURSOR_API_KEY is required when using the cursor backend.",
            )
            yield SessionEvent(type=EventType.TURN_END, is_final=True)
            return

        cwd = self._session_cwd.get(session_id) or self.default_cwd or os.getcwd()
        model = self._session_model.get(session_id) or self.model

        try:
            for attempt in range(1, _BRIDGE_CONNECT_ATTEMPTS + 1):
                try:
                    client, bridge_lock = await self._borrow_client(cwd)
                    async with bridge_lock:
                        async for event in self._run_turn(
                            session_id,
                            client,
                            cwd=cwd,
                            model=model,
                            content=content,
                        ):
                            yield event
                    return
                except (CursorAgentError, OSError) as exc:
                    if _is_bridge_connect_error(exc) and attempt < _BRIDGE_CONNECT_ATTEMPTS:
                        logger.warning(
                            "cursor_sdk_backend.bridge_connect_retry",
                            session_id=session_id,
                            attempt=attempt,
                            error=str(exc)[:200],
                        )
                        await self._discard_bridge(cwd)
                        continue
                    raise
        except CursorAgentError as exc:
            logger.exception("cursor_sdk_backend.startup_error", session_id=session_id)
            yield SessionEvent(type=EventType.ERROR, error_message=str(exc))
            yield SessionEvent(type=EventType.TURN_END, is_final=True)
        except Exception as exc:
            logger.exception("cursor_sdk_backend.send_error", session_id=session_id)
            yield SessionEvent(type=EventType.ERROR, error_message=str(exc))
            yield SessionEvent(type=EventType.TURN_END, is_final=True)
        finally:
            self._active_runs.pop(session_id, None)

    async def send_tool_result(self, session_id: str, tool_use_id: str, result: str) -> AsyncIterator[SessionEvent]:
        yield SessionEvent(type=EventType.TURN_END, is_final=True)

    async def send_tool_confirmation(
        self, session_id: str, tool_use_id: str, allowed: bool
    ) -> AsyncIterator[SessionEvent]:
        yield SessionEvent(type=EventType.TURN_END, is_final=True)

    async def shutdown(self) -> None:
        for session_id in list(self._active_runs):
            await self.interrupt(session_id)
        async with self._bridges_guard:
            entries = list(self._bridges.values())
            self._bridges.clear()
        for entry in entries:
            try:
                await entry.client.aclose()
            except Exception:
                logger.exception("cursor_sdk_backend.bridge_shutdown_error")

    @staticmethod
    def _status_value(status: Any) -> str:
        return str(getattr(status, "value", status))
