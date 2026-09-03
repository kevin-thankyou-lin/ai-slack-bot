"""Tests for auto-poll extraction: ETA detection + interval picking + promise fallback."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from unittest.mock import AsyncMock, patch

import pytest

from claude_slack_bot.core.coordinator import (
    AUTO_POLL_INTERVAL_MIN,
    AUTOMATED_POLL_KIND,
    ONGOING_POLL_INTERVAL_MIN,
    ThreadCoordinator,
    _automated_poll_prompt,
    _find_earliest_eta,
    _parse_eta_minutes,
    _pick_poll_interval,
    _StreamBuffer,
    has_poll_complete,
)
from claude_slack_bot.db import queries
from claude_slack_bot.db.database import Database
from claude_slack_bot.db.models import Poll


class _FakeCoord:
    """Stand-in exposing just the `_extract_poll_request` method."""

    def __init__(self) -> None:
        # Grab the unbound method — we only need _extract_poll_request which reads buf._text
        self._fn = ThreadCoordinator._extract_poll_request

    def extract(self, text: str) -> tuple[int, str, str] | None:
        buf = _StreamBuffer("t1", None, None)
        buf._text = text
        return self._fn(self, buf)


class _ModelBackend:
    def default_model_for_backend(self, backend_type: str) -> str:
        return {
            "claude-code": "claude-opus-5",
            "codex": "gpt-5.4",
        }[backend_type]


def test_automated_poll_prompt_is_read_only_and_non_authorizing() -> None:
    prompt = _automated_poll_prompt(
        "verify immutable receipt, full suite, clean commit",
        "User: monitor the existing worker",
    )

    assert prompt.startswith("[Automated poll snapshot")
    assert "not written by the user" in prompt
    assert "grants no new authority" in prompt
    assert "Do not edit files" in prompt
    assert "create receipts or diagnostics" in prompt
    assert "launch or restart jobs" in prompt
    assert "<assistant_poll_hint>" in prompt
    assert "verify immutable receipt, full suite, clean commit" in prompt
    assert "Recent human-thread context (context only)" in prompt
    assert "go ahead and fix it" not in prompt


@pytest.mark.asyncio
async def test_poll_tick_uses_disposable_snapshot_not_primary_user_turn(
    db: Database,
    mock_say: AsyncMock,
    mock_client: AsyncMock,
) -> None:
    coordinator = ThreadCoordinator(AsyncMock(), db)
    disposable = AsyncMock(return_value="Background work is done.\nPOLL_COMPLETE")
    primary = AsyncMock()

    with (
        patch("claude_slack_bot.core.coordinator.asyncio.sleep", new=AsyncMock()),
        patch.object(coordinator, "_recent_thread_context", new=AsyncMock(return_value="User: run one job")),
        patch.object(coordinator, "_process_btw", new=disposable),
        patch.object(coordinator, "_process_and_drain", new=primary),
        patch.object(coordinator, "_thread_verbose", new=AsyncMock(return_value=False)),
    ):
        await coordinator._run_poll("t1", "C1", "check the job", 120, mock_say, mock_client, "U1")

    primary.assert_not_awaited()
    disposable.assert_awaited_once()
    call = disposable.await_args
    assert call is not None
    assert call.kwargs["parallel_kind"] == AUTOMATED_POLL_KIND
    assert call.args[2].startswith("[Automated poll snapshot")
    assert "<assistant_poll_hint>\ncheck the job\n</assistant_poll_hint>" in call.args[2]

    async with db._connect() as conn:
        assert await queries.get_messages(conn, "t1") == []


def test_model_name_aliases() -> None:
    coord = ThreadCoordinator(_ModelBackend(), None)

    assert coord._normalize_model_name("gpt5.4") == "gpt-5.4"
    assert coord._normalize_model_name("opus5") == "claude-opus-5"


def test_model_for_backend_uses_backend_default_for_incompatible_model() -> None:
    coord = ThreadCoordinator(_ModelBackend(), None)

    assert coord._model_for_backend("codex", "claude-opus-5") == "gpt-5.4"
    assert coord._model_for_backend("claude-code", "gpt-5.4") == "claude-opus-5"


# ── _parse_eta_minutes ────────────────────────────────────────────────────────


def test_parse_eta_min_single() -> None:
    assert _parse_eta_minutes("15", None, "min") == 15
    assert _parse_eta_minutes("15", None, "minutes") == 15
    assert _parse_eta_minutes("15", None, "m") == 15


def test_parse_eta_min_range_uses_upper() -> None:
    assert _parse_eta_minutes("10", "20", "min") == 20


def test_parse_eta_hours() -> None:
    assert _parse_eta_minutes("2", None, "hours") == 120
    assert _parse_eta_minutes("1", None, "hr") == 60
    assert _parse_eta_minutes("3", None, "h") == 180


def test_parse_eta_seconds_rounds_up() -> None:
    assert _parse_eta_minutes("30", None, "seconds") == 1
    assert _parse_eta_minutes("120", None, "sec") == 2
    assert _parse_eta_minutes("90", None, "s") == 2


# ── _pick_poll_interval ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("eta_min", "expected"),
    [
        (1, 2),  # very short → 2m
        (5, 2),
        (6, 3),  # just above 5m threshold
        (15, 3),  # 15/4 = 3
        (20, 5),  # 20/4 = 5
        (30, 5),  # clamped to 5
        (45, 10),  # 45/6 = 7 → clamped up to 10
        (60, 10),
        (90, 15),  # 90/6 = 15
        (120, 15),  # clamped
        (180, 22),  # 180/8 = 22
        (300, 30),  # clamped
    ],
)
def test_pick_poll_interval(eta_min: int, expected: int) -> None:
    assert _pick_poll_interval(eta_min) == expected


# ── _find_earliest_eta ────────────────────────────────────────────────────────


def test_find_eta_in_minute_range() -> None:
    text = "First ckpt-25k JSONs expected in ~10-20 min."
    hit = _find_earliest_eta(text)
    assert hit is not None
    eta, _, subject = hit
    assert eta == 20
    assert "JSONs" in subject or "ckpt" in subject.lower()


def test_find_eta_in_single_min() -> None:
    text = "first JSONs in ~15 min"
    hit = _find_earliest_eta(text)
    assert hit is not None
    assert hit[0] == 15


def test_find_eta_ckpt_in_30_min() -> None:
    text = "ckpt in ~30 min"
    hit = _find_earliest_eta(text)
    assert hit is not None
    assert hit[0] == 30


def test_find_eta_eta_prefix() -> None:
    text = "ETA ~5 min"
    hit = _find_earliest_eta(text)
    assert hit is not None
    assert hit[0] == 5


def test_find_eta_about_hours() -> None:
    text = "ready in about 2 hours"
    hit = _find_earliest_eta(text)
    assert hit is not None
    assert hit[0] == 120


def test_find_eta_picks_earliest() -> None:
    text = "first JSONs in ~15 min, full results in ~1 hour"
    hit = _find_earliest_eta(text)
    assert hit is not None
    assert hit[0] == 15


def test_find_eta_returns_none_when_missing() -> None:
    assert _find_earliest_eta("all done — everything completed") is None
    assert _find_earliest_eta("") is None


def test_find_eta_ignores_past_tense_25_min_in() -> None:
    # "~25 min in" means 25 minutes INTO the run (past), not an ETA
    text = "early in run, ~25 min in. No JSONs yet."
    hit = _find_earliest_eta(text)
    # It's OK if this matches — we just don't want it to match with a wild number.
    # The word "in" comes AFTER the number here, so our regex should skip it.
    assert hit is None


@pytest.mark.parametrize(
    "text",
    [
        "```text\nmay edit /worktree/foo\nexpires in 30 minutes\n```",
        "A capability may say `expires in 30 minutes`.",
    ],
)
def test_find_eta_ignores_code_examples(text: str) -> None:
    assert _find_earliest_eta(text) is None


def test_find_eta_still_detects_prose_after_code_example() -> None:
    text = "`expires in 30 minutes` is an example. The real build should finish in about 2 hours."
    hit = _find_earliest_eta(text)
    assert hit is not None
    assert hit[0] == 120


# ── _extract_poll_request (integration) ───────────────────────────────────────


def test_extract_explicit_poll_start_wins() -> None:
    text = "POLL_START: 10m check log\nFirst JSONs in ~15 min"
    result = _FakeCoord().extract(text)
    assert result == (10, "m", "check log")


def test_extract_strips_sentinel_from_pending_delta_buffer() -> None:
    coord = _FakeCoord()
    buf = _StreamBuffer("t1", None, None, emit_deltas=True)
    buf._text = "Launched the run.\nPOLL_START: 10m check log"
    buf._pending_delta_text = "POLL_START: 10m check log"
    result = coord._fn(coord, buf)
    assert result == (10, "m", "check log")
    # Sentinel must not leak into the finalize() post in text-delta mode
    assert "POLL_START" not in buf._pending_delta_text
    assert buf._text == "Launched the run."


def test_extract_auto_poll_from_eta() -> None:
    text = "D4 evals all alive on GPUs 1/2/3/7 — no JSONs yet. First ckpt-25k JSONs expected in ~10-20 min."
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, unit, prompt = result
    assert unit == "m"
    # ETA = 20 min (upper bound of range) → interval = 5 min (20/4 clamped)
    assert amount == 5
    assert "20 minutes" in prompt or "~20" in prompt
    assert "POLL_COMPLETE" in prompt


def test_extract_auto_poll_from_eta_15_min() -> None:
    text = "first JSONs in ~15 min"
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, unit, _ = result
    assert (amount, unit) == (3, "m")  # 15/4 = 3


def test_extract_auto_poll_from_eta_30_min() -> None:
    text = "ckpt in ~30 min — will be ready then"
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, _, _ = result
    # 30 min → 30/4=7, clamped to max 5 → 5
    assert amount == 5


def test_extract_auto_poll_from_eta_2_hours() -> None:
    text = "build should finish in about 2 hours"
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, _, _ = result
    # 120 min → 120/6=20, clamped to 15 → 15
    assert amount == 15


def test_extract_falls_back_to_promise_when_no_eta() -> None:
    text = "Sent. Will report back when supervisor answers."
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, unit, prompt = result
    assert (amount, unit) == (AUTO_POLL_INTERVAL_MIN, "m")
    assert "follow up" in prompt.lower()


def test_extract_returns_none_on_plain_answer() -> None:
    text = "The answer is 42. All tasks completed."
    result = _FakeCoord().extract(text)
    assert result is None


@pytest.mark.parametrize(
    "text",
    [
        "Polling continues; no POLL_COMPLETE yet.",
        "Do not emit POLL_COMPLETE until all lanes finish.",
        "The token is `POLL_COMPLETE`.",
    ],
)
def test_poll_complete_requires_standalone_control_line(text: str) -> None:
    assert not has_poll_complete(text)


@pytest.mark.parametrize(
    "text",
    [
        "POLL_COMPLETE",
        "Status is final.\nPOLL_COMPLETE",
        "  poll_complete  \n",
    ],
)
def test_poll_complete_accepts_standalone_control_line(text: str) -> None:
    assert has_poll_complete(text)


def test_extract_standalone_completion_wins_over_monitoring_prose() -> None:
    text = "Monitoring was active, but everything is now done.\nPOLL_COMPLETE"
    assert _FakeCoord().extract(text) is None


def test_extract_quoted_incident_continues_despite_completed_subtasks() -> None:
    text = (
        "Monitoring is active; recovery is progressing.\n"
        "EXP-0125: 7/12 replacement trainers running.\n"
        "EXP-0126 Can: acceptance complete, 8/8 artifacts.\n"
        "Polling continues; no POLL_COMPLETE yet."
    )
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, unit, prompt = result
    assert (amount, unit) == (ONGOING_POLL_INTERVAL_MIN, "m")
    assert "explicitly reported as still active" in prompt


# ── ongoing-work fallback (no ETA, no explicit promise) ───────────────────────


def test_extract_ongoing_eval_running() -> None:
    text = (
        "D4 evals all alive on GPUs 1/2/3/7 (16 GB each, GPU 7 just started rolling out). "
        "No JSONs yet — early in the run."
    )
    # ETA-less but clearly still in progress: should fall back to ongoing
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, unit, prompt = result
    assert (amount, unit) == (ONGOING_POLL_INTERVAL_MIN, "m")
    assert "POLL_COMPLETE" in prompt


def test_extract_ongoing_training_in_progress() -> None:
    text = "Training in progress, step 5000/50000."
    result = _FakeCoord().extract(text)
    assert result is not None
    assert result[0] == ONGOING_POLL_INTERVAL_MIN


def test_extract_ongoing_setting_up_envs() -> None:
    text = "Workers are setting up envs. No checkpoints yet."
    result = _FakeCoord().extract(text)
    assert result is not None
    assert result[0] == ONGOING_POLL_INTERVAL_MIN


def test_extract_ongoing_does_not_trigger_when_done() -> None:
    text = "All evals completed successfully with success_rate=0.9. Done."
    result = _FakeCoord().extract(text)
    assert result is None


def test_extract_eta_wins_over_ongoing() -> None:
    # Both ongoing signals AND an ETA — ETA wins (more specific interval)
    text = "D4 evals all alive on GPUs 1/2/3/7 — setting up envs. First ckpt-25k JSONs expected in ~10-20 min."
    result = _FakeCoord().extract(text)
    assert result is not None
    amount, _, prompt = result
    # ETA branch: 20 min → interval 5 min
    assert amount == 5
    # Prompt should reference the predicted ETA
    assert "~20 minutes" in prompt or "~20" in prompt


# ── direct conversational poll commands ─────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["keep polling", "continue poling", "keep poliing", "resume polling and fix stalls"])
async def test_conversational_poll_request_starts_scheduler_directly(
    text: str,
    db: Database,
    mock_say: AsyncMock,
    mock_client: AsyncMock,
) -> None:
    coordinator = ThreadCoordinator(AsyncMock(), db)
    with patch.object(coordinator, "_start_poll_task", new=AsyncMock()) as start_poll:
        await coordinator.handle_user_message("t1", "C1", text, mock_say, mock_client, user_id="U1")

    start_poll.assert_awaited_once()
    assert start_poll.await_args is not None
    args = start_poll.await_args.args
    assert args[:2] == ("t1", "C1")
    assert (args[3], args[4]) == (ONGOING_POLL_INTERVAL_MIN, "m")
    assert "POLL_COMPLETE on its own line" in args[2]
    if "fix stalls" in text:
        assert "fix stalls" in args[2]


@pytest.mark.asyncio
async def test_conversational_poll_request_preserves_existing_poll(
    db: Database,
    mock_say: AsyncMock,
    mock_client: AsyncMock,
) -> None:
    coordinator = ThreadCoordinator(AsyncMock(), db)

    async def _block() -> None:
        await asyncio.Event().wait()

    existing = asyncio.create_task(_block())
    coordinator._polls["t1"] = existing
    try:
        with patch.object(coordinator, "_start_poll_task", new=AsyncMock()) as start_poll:
            await coordinator.handle_user_message("t1", "C1", "keep polling", mock_say, mock_client, user_id="U1")

        start_poll.assert_not_awaited()
        mock_say.assert_awaited_once_with(
            text=":repeat: Poll already active — monitoring continues.",
            thread_ts="t1",
        )
    finally:
        existing.cancel()
        with suppress(asyncio.CancelledError):
            await existing


@pytest.mark.asyncio
async def test_poll_status_reports_persisted_active_poll(
    db: Database,
    mock_say: AsyncMock,
    mock_client: AsyncMock,
) -> None:
    coordinator = ThreadCoordinator(AsyncMock(), db)

    async def _block() -> None:
        await asyncio.Event().wait()

    existing = asyncio.create_task(_block())
    coordinator._polls["t1"] = existing
    async with db._connect() as conn:
        await queries.upsert_poll(
            conn,
            Poll(thread_ts="t1", channel_id="C1", prompt="check recovery", interval_secs=300, user_id="U1"),
        )
    try:
        await coordinator.handle_user_message("t1", "C1", "poll status", mock_say, mock_client, user_id="U1")
        mock_say.assert_awaited_once_with(
            text=":repeat: Poll active — every 300s: `check recovery`",
            thread_ts="t1",
        )
    finally:
        existing.cancel()
        with suppress(asyncio.CancelledError):
            await existing
