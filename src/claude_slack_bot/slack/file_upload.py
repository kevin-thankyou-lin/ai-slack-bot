from __future__ import annotations

import hashlib
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import aiohttp
import structlog

from ..db import queries
from ..db.database import Database
from ..db.models import Artifact

logger = structlog.get_logger()

MAX_SLACK_FILE_BYTES = 50 * 1024 * 1024
UPLOADABLE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".mp4", ".webm", ".pdf", ".zip"}

FILE_OUTPUT_PATTERNS = [
    re.compile(r"(?:saved?|writ(?:ten|e)|output|created|generated)\s+(?:to\s+)?['\"]?(/tmp/[^\s'\"]+)", re.IGNORECASE),
    re.compile(r"(/tmp/\S+\.(?:png|jpg|jpeg|gif|mp4|webm|pdf|svg|zip))\b"),
]
DRIVE_URL_RE = re.compile(r"https://(?:drive|docs)\.google\.com/[^\s>|]+", re.IGNORECASE)


@dataclass(frozen=True)
class SlackUploadResult:
    file_id: str | None
    error: str | None = None


@dataclass(frozen=True)
class ArtifactUploadResult:
    artifact_id: str
    path: str
    status: str
    slack_file_id: str | None = None
    error: str | None = None


async def _upload_file_to_thread(
    client: object,
    channel_id: str,
    thread_ts: str,
    file_bytes: bytes,
    filename: str,
    initial_comment: str = "",
) -> SlackUploadResult:
    try:
        upload_info = await client.files_getUploadURLExternal(  # type: ignore[attr-defined]
            length=len(file_bytes),
            filename=filename,
        )
        upload_url = upload_info["upload_url"]
        file_id = upload_info["file_id"]

        async with aiohttp.ClientSession() as session:
            async with session.post(upload_url, data=file_bytes) as resp:
                if resp.status != 200:
                    error = f"Slack content upload returned HTTP {resp.status}"
                    logger.error("file_upload.upload_failed", status=resp.status, filename=filename)
                    return SlackUploadResult(file_id=None, error=error)

        await client.files_completeUploadExternal(  # type: ignore[attr-defined]
            files=[{"id": file_id, "title": filename}],
            channel_id=channel_id,
            thread_ts=thread_ts,
            initial_comment=initial_comment,
        )
        logger.info("file_upload.success", filename=filename, file_id=file_id)
        return SlackUploadResult(file_id=file_id)
    except Exception as exc:
        logger.exception("file_upload.error", filename=filename)
        return SlackUploadResult(file_id=None, error=f"{type(exc).__name__}: {exc}"[:500])


async def upload_file_to_thread(
    client: object,
    channel_id: str,
    thread_ts: str,
    file_bytes: bytes,
    filename: str,
    initial_comment: str = "",
) -> str | None:
    """Upload a file to Slack; retained as a compatibility wrapper."""
    result = await _upload_file_to_thread(client, channel_id, thread_ts, file_bytes, filename, initial_comment)
    return result.file_id


def _media_type(path: Path) -> str:
    guessed, _encoding = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


async def _persist_artifact(db: Database, artifact: Artifact) -> Artifact:
    async with db._connect() as conn:
        return await queries.add_artifact(conn, artifact)


async def _set_delivery(
    db: Database,
    artifact_id: str,
    status: str,
    *,
    file_id: str | None = None,
    error: str | None = None,
) -> None:
    async with db._connect() as conn:
        await queries.update_artifact_delivery(
            conn,
            artifact_id,
            slack_status=status,
            slack_file_id=file_id,
            slack_error=error,
        )


async def _already_uploaded(db: Database, thread_ts: str, path: str, sha256: str) -> Artifact | None:
    async with db._connect() as conn:
        artifact = await queries.find_artifact_by_content(conn, thread_ts, path, sha256)
    if artifact is not None and artifact.slack_status == "uploaded":
        return artifact
    return None


async def register_and_upload_artifact(
    client: object,
    db: Database,
    channel_id: str,
    thread_ts: str,
    file_path: str,
    *,
    producer_kind: str,
    producer_ref: str = "",
    producer_tool: str = "",
    drive_url: str | None = None,
    retention_state: str = "temporary",
    initial_comment: str = "",
) -> ArtifactUploadResult:
    """Register one artifact before attempting Slack delivery, then persist the outcome."""
    path = Path(file_path)
    normalized_path = str(path)
    media_type = _media_type(path)
    size_bytes: int | None = None
    sha256: str | None = None
    status = "pending"
    error: str | None = None
    file_bytes: bytes | None = None

    if not path.exists() or not path.is_file():
        status = "missing"
        error = "file does not exist"
        retention_state = "missing"
    elif path.suffix.lower() not in UPLOADABLE_EXTENSIONS:
        size_bytes = path.stat().st_size
        status = "unsupported"
        error = f"unsupported file extension: {path.suffix or '(none)'}"
    else:
        size_bytes = path.stat().st_size
        if size_bytes == 0:
            status = "empty"
            error = "file is empty"
        elif size_bytes > MAX_SLACK_FILE_BYTES:
            status = "too_large"
            error = f"file exceeds {MAX_SLACK_FILE_BYTES} byte Slack upload limit"
        else:
            file_bytes = path.read_bytes()
            sha256 = hashlib.sha256(file_bytes).hexdigest()

    if sha256 is not None:
        prior = await _already_uploaded(db, thread_ts, normalized_path, sha256)
        if prior is not None:
            if drive_url and drive_url != prior.drive_url:
                async with db._connect() as conn:
                    await queries.update_artifact_links_and_retention(conn, prior.artifact_id, drive_url=drive_url)
            logger.info("artifact_manifest.already_uploaded", artifact_id=prior.artifact_id, path=normalized_path)
            return ArtifactUploadResult(
                artifact_id=prior.artifact_id,
                path=normalized_path,
                status="uploaded",
                slack_file_id=prior.slack_file_id,
            )

    artifact = await _persist_artifact(
        db,
        Artifact(
            id=0,
            artifact_id=f"art_{uuid4().hex}",
            thread_ts=thread_ts,
            channel_id=channel_id,
            path=normalized_path,
            filename=path.name,
            media_type=media_type,
            size_bytes=size_bytes,
            sha256=sha256,
            producer_kind=producer_kind,
            producer_ref=producer_ref,
            producer_tool=producer_tool,
            slack_status=status,
            slack_error=error,
            drive_url=drive_url,
            retention_state=retention_state,
        ),
    )

    if status != "pending" or file_bytes is None:
        logger.warning(
            "artifact_manifest.not_uploaded",
            artifact_id=artifact.artifact_id,
            path=normalized_path,
            status=status,
            error=error,
        )
        return ArtifactUploadResult(artifact.artifact_id, normalized_path, status, error=error)

    upload = await _upload_file_to_thread(
        client,
        channel_id,
        thread_ts,
        file_bytes,
        path.name,
        initial_comment=initial_comment or f"Generated: `{path.name}`",
    )
    status = "uploaded" if upload.file_id else "failed"
    await _set_delivery(db, artifact.artifact_id, status, file_id=upload.file_id, error=upload.error)
    return ArtifactUploadResult(
        artifact_id=artifact.artifact_id,
        path=normalized_path,
        status=status,
        slack_file_id=upload.file_id,
        error=upload.error,
    )


def _candidate_paths(command: str, output: str) -> list[str]:
    candidates: set[str] = set()
    for pattern in FILE_OUTPUT_PATTERNS:
        candidates.update(match.group(1) for match in pattern.finditer(output))
        candidates.update(match.group(1) for match in pattern.finditer(command))
    return sorted(candidates)


async def _report_delivery_failures(
    client: object,
    channel_id: str,
    thread_ts: str,
    results: list[ArtifactUploadResult],
) -> None:
    failures = [result for result in results if result.status not in {"uploaded"}]
    if not failures:
        return
    lines = [":warning: Artifact delivery did not complete:"]
    for result in failures:
        detail = result.error or result.status
        lines.append(f"• `{result.path}` — {detail} (`{result.artifact_id}`)")
    try:
        await client.chat_postMessage(  # type: ignore[attr-defined]
            channel=channel_id,
            thread_ts=thread_ts,
            text="\n".join(lines),
        )
    except Exception:
        logger.exception("artifact_manifest.failure_notice_error", thread_ts=thread_ts)


async def scan_and_upload_files(
    client: object,
    channel_id: str,
    thread_ts: str,
    command: str,
    output: str,
    *,
    db: Database | None = None,
    producer_kind: str = "assistant_output",
    producer_ref: str = "",
    producer_tool: str = "",
) -> list[ArtifactUploadResult]:
    """Discover declared /tmp artifacts and record their complete delivery lifecycle."""
    candidates = _candidate_paths(command, output)
    if db is None:
        # Compatibility for third-party callers; coordinator paths always provide
        # a database and therefore always create durable manifests.
        for file_path_str in candidates:
            path = Path(file_path_str)
            if not path.is_file() or path.suffix.lower() not in UPLOADABLE_EXTENSIONS:
                continue
            file_bytes = path.read_bytes()
            if not file_bytes or len(file_bytes) > MAX_SLACK_FILE_BYTES:
                continue
            await upload_file_to_thread(
                client,
                channel_id,
                thread_ts,
                file_bytes,
                path.name,
                initial_comment=f"Generated: `{path.name}`",
            )
        return []

    drive_links = list(dict.fromkeys(DRIVE_URL_RE.findall(output)))
    inferred_drive_url = drive_links[0] if len(candidates) == 1 and len(drive_links) == 1 else None
    results = [
        await register_and_upload_artifact(
            client,
            db,
            channel_id,
            thread_ts,
            file_path,
            producer_kind=producer_kind,
            producer_ref=producer_ref,
            producer_tool=producer_tool,
            drive_url=inferred_drive_url,
        )
        for file_path in candidates
    ]
    await _report_delivery_failures(client, channel_id, thread_ts, results)
    return results
