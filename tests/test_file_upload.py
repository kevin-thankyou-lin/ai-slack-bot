from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from claude_slack_bot.db import queries
from claude_slack_bot.db.database import Database
from claude_slack_bot.db.models import Thread
from claude_slack_bot.slack import file_upload


async def _thread(db: Database, thread_ts: str = "1234567890.000901") -> None:
    async with db._connect() as conn:
        await queries.upsert_thread(conn, Thread(thread_ts=thread_ts, channel_id="C123", session_id="sess-art"))


@pytest.mark.asyncio
async def test_successful_upload_creates_complete_manifest(
    db: Database,
    mock_client: AsyncMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _thread(db)
    path = tmp_path / "plot.png"
    path.write_bytes(b"fake-png")
    upload = AsyncMock(return_value=file_upload.SlackUploadResult(file_id="F900"))
    monkeypatch.setattr(file_upload, "_upload_file_to_thread", upload)

    results = await file_upload.scan_and_upload_files(
        mock_client,
        "C123",
        "1234567890.000901",
        "",
        f"Saved to {path}",
        db=db,
        producer_kind="assistant_message",
        producer_ref="42",
    )

    assert len(results) == 1
    assert results[0].status == "uploaded"
    async with db._connect() as conn:
        artifacts = await queries.get_thread_artifacts(conn, "1234567890.000901")
    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact.path == str(path)
    assert artifact.media_type == "image/png"
    assert artifact.size_bytes == 8
    assert artifact.sha256 == hashlib.sha256(b"fake-png").hexdigest()
    assert artifact.producer_kind == "assistant_message"
    assert artifact.producer_ref == "42"
    assert artifact.slack_status == "uploaded"
    assert artifact.slack_file_id == "F900"
    assert artifact.retention_state == "temporary"
    mock_client.chat_postMessage.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_content_is_not_uploaded_twice(
    db: Database,
    mock_client: AsyncMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _thread(db)
    path = tmp_path / "video.mp4"
    path.write_bytes(b"video")
    upload = AsyncMock(return_value=file_upload.SlackUploadResult(file_id="F901"))
    monkeypatch.setattr(file_upload, "_upload_file_to_thread", upload)

    for producer_ref in ("tool-1", "message-1"):
        results = await file_upload.scan_and_upload_files(
            mock_client,
            "C123",
            "1234567890.000901",
            "",
            f"/tmp ignored; generated {path}",
            db=db,
            producer_kind="tool",
            producer_ref=producer_ref,
        )
        assert results[0].status == "uploaded"

    upload.assert_awaited_once()
    async with db._connect() as conn:
        artifacts = await queries.get_thread_artifacts(conn, "1234567890.000901")
    assert len(artifacts) == 1


@pytest.mark.asyncio
async def test_missing_artifact_is_manifested_and_reported(
    db: Database,
    mock_client: AsyncMock,
) -> None:
    await _thread(db)
    missing = "/tmp/artifact-that-does-not-exist.png"

    results = await file_upload.scan_and_upload_files(
        mock_client,
        "C123",
        "1234567890.000901",
        "",
        f"Saved to {missing}",
        db=db,
        producer_kind="assistant_message",
        producer_ref="43",
    )

    assert results[0].status == "missing"
    async with db._connect() as conn:
        artifacts = await queries.get_thread_artifacts(conn, "1234567890.000901")
    assert artifacts[0].path == missing
    assert artifacts[0].slack_status == "missing"
    assert artifacts[0].slack_error == "file does not exist"
    assert artifacts[0].retention_state == "missing"
    notice = mock_client.chat_postMessage.await_args.kwargs["text"]
    assert "Artifact delivery did not complete" in notice
    assert artifacts[0].artifact_id in notice


@pytest.mark.asyncio
async def test_slack_failure_and_drive_link_are_persisted(
    db: Database,
    mock_client: AsyncMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _thread(db)
    path = tmp_path / "report.pdf"
    path.write_bytes(b"pdf")
    upload = AsyncMock(return_value=file_upload.SlackUploadResult(file_id=None, error="Slack unavailable"))
    monkeypatch.setattr(file_upload, "_upload_file_to_thread", upload)
    drive_url = "https://drive.google.com/file/d/example/view"

    results = await file_upload.scan_and_upload_files(
        mock_client,
        "C123",
        "1234567890.000901",
        "",
        f"Saved to {path}\nDrive: {drive_url}",
        db=db,
        producer_kind="tool",
        producer_ref="tool-2",
        producer_tool="bash",
    )

    assert results[0].status == "failed"
    async with db._connect() as conn:
        artifact = (await queries.get_thread_artifacts(conn, "1234567890.000901"))[0]
    assert artifact.drive_url == drive_url
    assert artifact.producer_tool == "bash"
    assert artifact.slack_status == "failed"
    assert artifact.slack_error == "Slack unavailable"


@pytest.mark.asyncio
async def test_retention_and_drive_link_can_be_updated(db: Database, mock_client: AsyncMock) -> None:
    await _thread(db)
    result = await file_upload.register_and_upload_artifact(
        mock_client,
        db,
        "C123",
        "1234567890.000901",
        "/tmp/missing-retention.zip",
        producer_kind="tool",
    )
    async with db._connect() as conn:
        await queries.update_artifact_links_and_retention(
            conn,
            result.artifact_id,
            drive_url="https://drive.google.com/file/d/archive/view",
            retention_state="deleted",
        )
        artifact = await queries.get_artifact(conn, result.artifact_id)

    assert artifact is not None
    assert artifact.drive_url == "https://drive.google.com/file/d/archive/view"
    assert artifact.retention_state == "deleted"
