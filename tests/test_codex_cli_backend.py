from __future__ import annotations

import asyncio
import signal
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

import claude_slack_bot.agent.codex_cli as codex_cli_module
from claude_slack_bot.agent.backend import EventType, SessionEvent
from claude_slack_bot.agent.codex_cli import CodexCliBackend
from claude_slack_bot.agent.prompts import SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_create_session() -> None:
    backend = CodexCliBackend()
    session_id = await backend.create_session()
    assert session_id
    assert len(session_id) == 32


def test_parse_thread_started() -> None:
    backend = CodexCliBackend()
    event = backend._parse_json_event("s1", '{"type":"thread.started","thread_id":"codex-thread"}')
    assert event is None
    assert backend.get_cc_session_id("s1") == "codex-thread"


def test_parse_command_activity() -> None:
    backend = CodexCliBackend()
    event = backend._parse_json_event(
        "s1",
        '{"type":"item.started","item":{"type":"command_execution","command":"/bin/bash -lc pwd"}}',
    )
    assert event is not None
    assert event.type == EventType.TOOL_ACTIVITY
    assert event.tool_name == "/bin/bash -lc pwd"


def test_parse_agent_message() -> None:
    backend = CodexCliBackend()
    event = backend._parse_json_event(
        "s1",
        '{"type":"item.completed","item":{"type":"agent_message","text":"hello"}}',
    )
    assert event is not None
    assert event.type == EventType.TEXT
    assert event.text == "hello"


def test_parse_rollout_checkpoint_only_emits_completed_final_answers() -> None:
    commentary = (
        '{"type":"event_msg","payload":{"type":"agent_message","phase":"commentary","message":"still working"}}'
    )
    final = (
        '{"type":"event_msg","payload":{"type":"agent_message","phase":"final_answer","message":"finished sub-turn"}}'
    )
    complete = '{"type":"event_msg","payload":{"type":"task_complete"}}'

    assert CodexCliBackend._parse_rollout_checkpoint(commentary) is None
    assert CodexCliBackend._parse_rollout_checkpoint(final) == ("final_answer", "finished sub-turn")
    assert CodexCliBackend._parse_rollout_checkpoint(complete) == ("task_complete", "")


@pytest.mark.asyncio
async def test_iter_stdout_lines_skips_oversized_command_event() -> None:
    backend = CodexCliBackend()
    backend.STDOUT_LINE_BYTE_LIMIT = 80
    reader = asyncio.StreamReader()
    reader.feed_data(
        b'{"type":"item.completed","item":{"type":"command_execution","aggregated_output":"'
        + (b"x" * 200)
        + b'"}}\n'
        + b'{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n'
    )
    reader.feed_eof()

    lines = [line async for line in backend._iter_stdout_lines(reader)]

    assert lines == ['{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}']


@pytest.mark.asyncio
async def test_read_stderr_accepts_line_larger_than_streamreader_limit() -> None:
    backend = CodexCliBackend()
    proc = MagicMock()
    proc.stderr = asyncio.StreamReader(limit=64 * 1024)
    proc.stderr.feed_data(("x" * (128 * 1024) + "\nnext line\n").encode())
    proc.stderr.feed_eof()
    stderr_parts: list[str] = []

    await backend._read_stderr(proc, stderr_parts)

    assert stderr_parts == ["x" * (128 * 1024), "next line"]


def test_parse_error_event_collects_error_detail() -> None:
    backend = CodexCliBackend()
    errors: list[str] = []
    event = backend._parse_json_event(
        "s1",
        '{"type":"turn.failed","error":{"message":"context limit exceeded"}}',
        errors,
    )
    assert event is None
    assert errors == ["context limit exceeded"]


def test_parse_completed_command_execution_skips_large_payload() -> None:
    backend = CodexCliBackend()
    event = backend._parse_json_event(
        "s1",
        '{"type":"item.completed","item":{"type":"command_execution","aggregated_output":"large"}}',
    )
    assert event is None


def test_meaningful_stderr_filters_codex_noise() -> None:
    backend = CodexCliBackend()
    stderr = backend._meaningful_stderr(
        [
            "Reading additional input from stdin...",
            "2026-04-27T07:21:02Z ERROR codex_core::session: failed to record rollout items: thread x not found",
            "real error",
        ]
    )
    assert stderr == "real error"


def test_build_prompt_caps_history() -> None:
    backend = CodexCliBackend()
    backend._history["s1"] = [
        ("assistant", "x" * (backend.HISTORY_TRANSCRIPT_CHAR_LIMIT * 2)),
        ("user", "current"),
    ]
    prompt = backend._build_prompt("s1", "current")
    assert "...[truncated]..." in prompt
    assert len(prompt) < backend.HISTORY_TRANSCRIPT_CHAR_LIMIT + len(SYSTEM_PROMPT) + 100


def test_build_args_uses_codex_options() -> None:
    backend = CodexCliBackend(model="gpt-test", cwd="/tmp/project", effort="medium", service_tier="fast")
    args = backend._build_args("s1", "prompt")
    assert args[:3] == ["exec", "--json", "--skip-git-repo-check"]
    assert "--dangerously-bypass-approvals-and-sandbox" in args
    assert args[args.index("-C") + 1] == "/tmp/project"
    assert args[args.index("-m") + 1] == "gpt-test"
    assert 'model_reasoning_effort="medium"' in args
    assert 'service_tier="fast"' in args
    assert args[-1] == "prompt"


def test_build_args_resumes_without_replaying_cwd_flag() -> None:
    backend = CodexCliBackend(model="gpt-test", cwd="/tmp/project", effort="medium", service_tier="fast")
    args = backend._build_args("s1", "next message", resume_thread_id="codex-thread")

    assert args[:4] == ["exec", "resume", "--json", "--skip-git-repo-check"]
    assert "-C" not in args
    assert args[-2:] == ["codex-thread", "next message"]
    assert args[args.index("-m") + 1] == "gpt-test"
    assert 'model_reasoning_effort="medium"' in args
    assert 'service_tier="fast"' in args


def test_build_args_defaults_to_high_effort() -> None:
    backend = CodexCliBackend(model="gpt-test")
    args = backend._build_args("s1", "prompt")
    assert 'model_reasoning_effort="high"' in args


def test_default_idle_timeout_is_7_days() -> None:
    assert CodexCliBackend.IDLE_TIMEOUT == 7 * 24 * 60 * 60


class _CompletedProcess:
    def __init__(self, *lines: str, returncode: int = 0) -> None:
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        for line in lines:
            self.stdout.feed_data(f"{line}\n".encode())
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode


async def _collect_events(backend: CodexCliBackend, session_id: str, content: str) -> list[EventType]:
    return [event.type async for event in backend.send_message(session_id, content)]


@pytest.mark.asyncio
async def test_second_turn_resumes_with_only_new_message(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = CodexCliBackend(cwd="/tmp")
    session_id = await backend.create_session()
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    processes = iter(
        [
            _CompletedProcess(
                '{"type":"thread.started","thread_id":"codex-thread"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"first"}}',
            ),
            _CompletedProcess('{"type":"item.completed","item":{"type":"agent_message","text":"second"}}'),
        ]
    )
    monkeypatch.setattr(codex_cli_module.shutil, "which", lambda _: "/usr/bin/codex")

    async def create_process(*args: object, **kwargs: object) -> _CompletedProcess:
        calls.append((args, kwargs))
        return next(processes)

    monkeypatch.setattr(codex_cli_module.asyncio, "create_subprocess_exec", create_process)

    assert await _collect_events(backend, session_id, "first message") == [EventType.TEXT, EventType.TURN_END]
    assert await _collect_events(backend, session_id, "second message") == [EventType.TEXT, EventType.TURN_END]

    first_args, first_kwargs = calls[0]
    second_args, second_kwargs = calls[1]
    assert first_args[1] == "exec"
    assert "Current user message:\nfirst message" in str(first_args[-1])
    assert first_kwargs["cwd"] is None
    assert first_kwargs["start_new_session"] is True
    assert second_args[1:3] == ("exec", "resume")
    assert second_args[-2:] == ("codex-thread", "second message")
    assert second_kwargs["cwd"] == "/tmp"
    assert second_kwargs["start_new_session"] is True


@pytest.mark.asyncio
async def test_failed_resume_retries_with_full_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = CodexCliBackend(cwd="/tmp")
    session_id = await backend.create_session()
    backend.set_cc_session_id(session_id, "stale-thread")
    calls: list[tuple[object, ...]] = []
    processes = iter(
        [
            _CompletedProcess('{"type":"turn.failed","error":{"message":"thread not found"}}', returncode=1),
            _CompletedProcess(
                '{"type":"thread.started","thread_id":"fresh-thread"}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"recovered"}}',
            ),
        ]
    )
    monkeypatch.setattr(codex_cli_module.shutil, "which", lambda _: "/usr/bin/codex")

    async def create_process(*args: object, **kwargs: object) -> _CompletedProcess:
        calls.append(args)
        return next(processes)

    monkeypatch.setattr(codex_cli_module.asyncio, "create_subprocess_exec", create_process)

    assert await _collect_events(backend, session_id, "recover me") == [EventType.TEXT, EventType.TURN_END]
    assert calls[0][1:3] == ("exec", "resume")
    assert calls[1][1] == "exec"
    assert calls[1][2] == "--json"
    assert "Current user message:\nrecover me" in str(calls[1][-1])
    assert backend.get_cc_session_id(session_id) == "fresh-thread"


class _BlockingProcess:
    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode: int | None = None
        self.terminate = MagicMock(side_effect=self._terminate)
        self.kill = MagicMock()

    def _terminate(self) -> None:
        self.returncode = -15
        self.stdout.feed_eof()
        self.stderr.feed_eof()

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0


@pytest.mark.asyncio
async def test_cancelled_turn_runs_subprocess_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = CodexCliBackend()
    proc = _BlockingProcess()
    monkeypatch.setattr(codex_cli_module.shutil, "which", lambda _: "/usr/bin/codex")

    async def create_process(*args: object, **kwargs: object) -> _BlockingProcess:
        return proc

    monkeypatch.setattr(codex_cli_module.asyncio, "create_subprocess_exec", create_process)

    async def consume() -> None:
        async for _ in backend.send_message("session-1", "hello"):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0)
    assert "session-1" in backend._processes
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    proc.terminate.assert_called_once()
    assert "session-1" not in backend._processes


@pytest.mark.asyncio
async def test_completed_goal_subturn_yields_and_stops_foreground_codex_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    codex_home = tmp_path / "codex-home"
    rollout = codex_home / "sessions" / "2026" / "08" / "17" / "rollout-test-codex-thread.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("")

    backend = CodexCliBackend(cwd="/tmp")
    backend.ROLLOUT_POLL_INTERVAL = 0.01
    backend.set_cc_session_id("session-1", "codex-thread")
    proc = _BlockingProcess()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(codex_cli_module.shutil, "which", lambda _: "/usr/bin/codex")

    async def create_process(*args: object, **kwargs: object) -> _BlockingProcess:
        return proc

    monkeypatch.setattr(codex_cli_module.asyncio, "create_subprocess_exec", create_process)
    stream = backend.send_message("session-1", "upload videos")
    first_event = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.02)
    with rollout.open("a") as handle:
        handle.write(
            '{"type":"event_msg","payload":{"type":"agent_message",'
            '"phase":"final_answer","message":"35 videos uploaded"}}\n'
        )
        handle.write('{"type":"event_msg","payload":{"type":"task_complete"}}\n')

    text_event = await asyncio.wait_for(first_event, timeout=1)
    checkpoint_event = await asyncio.wait_for(anext(stream), timeout=1)

    assert text_event.type == EventType.TEXT
    assert text_event.text == "35 videos uploaded"
    assert checkpoint_event.type == EventType.SUBTURN_END
    assert proc.returncode == -15

    assert await asyncio.wait_for(anext(stream), timeout=1) == SessionEvent(
        type=EventType.TURN_END,
        is_final=True,
    )
    assert "session-1" not in backend._processes


@pytest.mark.asyncio
async def test_interrupt_signals_entire_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = CodexCliBackend()
    proc = MagicMock()
    proc.pid = 43210
    proc.returncode = None
    backend._processes["session-1"] = cast(Any, proc)
    killpg = MagicMock()
    monkeypatch.setattr(codex_cli_module.os, "killpg", killpg)

    await backend.interrupt("session-1")

    killpg.assert_called_once_with(43210, signal.SIGTERM)
    proc.terminate.assert_not_called()
