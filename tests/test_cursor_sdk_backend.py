from __future__ import annotations

import signal
from types import SimpleNamespace
from typing import Any

import pytest

import claude_slack_bot.agent.cursor_sdk as cursor_sdk_module
from claude_slack_bot.agent.backend import EventType, SessionEvent
from claude_slack_bot.agent.cursor_sdk import CursorSdkBackend


class _AsyncContext:
    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class _FakeRun:
    def __init__(self, *messages: object, result: str = "done", status: str = "finished") -> None:
        self.id = "run-1"
        self.status = "running"
        self._messages = messages
        self._result = SimpleNamespace(status=status, result=result)
        self.cancelled = False

    async def messages(self) -> Any:
        for message in self._messages:
            yield message

    async def wait(self) -> object:
        self.status = self._result.status
        return self._result

    async def cancel(self) -> None:
        self.cancelled = True
        self.status = "cancelled"


class _FakeAgent(_AsyncContext):
    def __init__(self, run: _FakeRun, agent_id: str = "cursor-agent-1") -> None:
        self.agent_id = agent_id
        self.run = run
        self.prompts: list[str] = []

    async def send(self, prompt: str) -> _FakeRun:
        self.prompts.append(prompt)
        return self.run


class _FakeAgents:
    def __init__(self, agent: _FakeAgent) -> None:
        self.agent = agent
        self.created = 0
        self.resumed: list[str] = []

    async def create(self, options: object) -> _FakeAgent:
        self.created += 1
        return self.agent

    async def resume(self, agent_id: str, options: object) -> _FakeAgent:
        self.resumed.append(agent_id)
        return self.agent


class _FakeClient(_AsyncContext):
    def __init__(self, agent: _FakeAgent) -> None:
        self.agents = _FakeAgents(agent)

    async def aclose(self) -> None:
        return None


async def _collect(backend: CursorSdkBackend, session_id: str, content: str) -> list[Any]:
    return [event async for event in backend.send_message(session_id, content)]


@pytest.mark.asyncio
async def test_cursor_backend_requires_api_key() -> None:
    backend = CursorSdkBackend(api_key="")
    session_id = await backend.create_session()

    events = await _collect(backend, session_id, "hello")

    assert [event.type for event in events] == [EventType.ERROR, EventType.TURN_END]
    assert "CURSOR_API_KEY" in events[0].error_message


@pytest.mark.asyncio
async def test_cursor_backend_streams_and_persists_agent_id(monkeypatch: pytest.MonkeyPatch) -> None:
    message = SimpleNamespace(
        type="assistant",
        message=SimpleNamespace(content=[SimpleNamespace(type="text", text="hello")]),
    )
    agent = _FakeAgent(_FakeRun(message))
    client = _FakeClient(agent)

    async def launch_bridge(**kwargs: object) -> _FakeClient:
        assert kwargs["workspace"] == "/tmp/project"
        return client

    monkeypatch.setattr(cursor_sdk_module.AsyncClient, "launch_bridge", launch_bridge)
    backend = CursorSdkBackend(api_key="cursor-key", cwd="/tmp/project")
    session_id = await backend.create_session()

    events = await _collect(backend, session_id, "do the task")

    assert [event.type for event in events] == [EventType.TEXT_DELTA, EventType.TURN_END]
    assert events[0].text == "hello"
    assert "Current user message:\ndo the task" in agent.prompts[0]
    assert backend.get_cc_session_id(session_id) == "cursor-agent-1"
    assert client.agents.created == 1


@pytest.mark.asyncio
async def test_cursor_backend_retries_callback_token_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _FakeAgent(_FakeRun(result="recovered"))
    client = _FakeClient(agent)
    attempts = 0

    async def launch_bridge(**kwargs: object) -> _FakeClient:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise cursor_sdk_module.CursorAgentError(
                "Bridge exited before discovery: Missing value for --tool-callback-auth-token"
            )
        return client

    monkeypatch.setattr(cursor_sdk_module.AsyncClient, "launch_bridge", launch_bridge)
    backend = CursorSdkBackend(api_key="cursor-key", cwd="/tmp/project")
    session_id = await backend.create_session()

    events = await _collect(backend, session_id, "do the task")

    assert attempts == 2
    assert [event.type for event in events] == [EventType.TEXT, EventType.TURN_END]
    assert events[0].text == "recovered"


@pytest.mark.asyncio
async def test_cursor_backend_resumes_existing_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _FakeAgent(_FakeRun(result="follow-up"))
    client = _FakeClient(agent)

    async def launch_bridge(**kwargs: object) -> _FakeClient:
        return client

    monkeypatch.setattr(cursor_sdk_module.AsyncClient, "launch_bridge", launch_bridge)
    backend = CursorSdkBackend(api_key="cursor-key", cwd="/tmp/project")
    session_id = await backend.create_session()
    backend.set_cc_session_id(session_id, "persisted-agent")

    events = await _collect(backend, session_id, "continue")

    assert client.agents.resumed == ["persisted-agent"]
    assert client.agents.created == 0
    assert agent.prompts == ["continue"]
    assert [event.type for event in events] == [EventType.TEXT, EventType.TURN_END]


@pytest.mark.asyncio
async def test_cursor_backend_reuses_bridge_for_same_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _FakeAgent(_FakeRun(result="one"))
    client = _FakeClient(agent)
    launches = 0

    async def launch_bridge(**kwargs: object) -> _FakeClient:
        nonlocal launches
        launches += 1
        return client

    monkeypatch.setattr(cursor_sdk_module.AsyncClient, "launch_bridge", launch_bridge)
    backend = CursorSdkBackend(api_key="cursor-key", cwd="/tmp/project")
    session_a = await backend.create_session()
    session_b = await backend.create_session()

    await _collect(backend, session_a, "first")
    await _collect(backend, session_b, "second")

    assert launches == 1


@pytest.mark.asyncio
async def test_cursor_backend_retries_connect_error_with_fresh_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _FakeAgent(_FakeRun(result="recovered"))
    client = _FakeClient(agent)
    launches = 0
    run_calls = 0

    async def launch_bridge(**kwargs: object) -> _FakeClient:
        nonlocal launches
        launches += 1
        return client

    async def flaky_run_turn(
        self: CursorSdkBackend,
        session_id: str,
        client_obj: _FakeClient,
        *,
        cwd: str,
        model: str,
        content: str,
    ) -> Any:
        nonlocal run_calls
        run_calls += 1
        if run_calls == 1:
            raise cursor_sdk_module.CursorAgentError(
                "Bridge request failed: ConnectError: All connection attempts failed"
            )
        yield SessionEvent(type=EventType.TEXT, text="recovered")
        yield SessionEvent(type=EventType.TURN_END, is_final=True)

    monkeypatch.setattr(cursor_sdk_module.AsyncClient, "launch_bridge", launch_bridge)
    monkeypatch.setattr(CursorSdkBackend, "_run_turn", flaky_run_turn)
    backend = CursorSdkBackend(api_key="cursor-key", cwd="/tmp/project")
    session_id = await backend.create_session()

    events = await _collect(backend, session_id, "do the task")

    assert launches == 2
    assert [event.type for event in events] == [EventType.TEXT, EventType.TURN_END]


def test_cleanup_stale_cursor_bridges(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[tuple[int, int]] = []
    dead: set[int] = set()

    class _Result:
        stdout = "111\n222\n"

    monkeypatch.setattr(
        cursor_sdk_module.subprocess,
        "run",
        lambda *args, **kwargs: _Result(),
    )

    def fake_kill(pid: int, sig: int) -> None:
        killed.append((pid, sig))
        if sig == signal.SIGTERM:
            dead.add(pid)
        elif sig == signal.SIGKILL:
            dead.add(pid)
        elif sig == 0 and pid in dead:
            raise ProcessLookupError(pid)

    monkeypatch.setattr(cursor_sdk_module.os, "kill", fake_kill)
    monkeypatch.setattr(cursor_sdk_module.time, "sleep", lambda _secs: None)

    count = cursor_sdk_module.cleanup_stale_cursor_bridges()

    assert count == 2
    assert (111, signal.SIGTERM) in killed
    assert (222, signal.SIGTERM) in killed


@pytest.mark.asyncio
async def test_changing_cwd_starts_a_new_cursor_agent() -> None:
    backend = CursorSdkBackend(api_key="cursor-key", cwd="/tmp/old")
    session_id = await backend.create_session()
    backend.set_cc_session_id(session_id, "old-agent")

    await backend.set_session_cwd(session_id, "/tmp/new")

    assert backend.get_cc_session_id(session_id) == ""
