from __future__ import annotations

import re

# Slack mrkdwn does not render GitHub-flavored markdown. Models (especially the
# Claude Code backend, whose harness prompt says output is GFM) emit **bold**,
# ### headers, and [text](url) links that Slack shows literally. Convert the
# common GFM constructs to mrkdwn at the posting boundary.

_CODE_SPLIT_RE = re.compile(r"(```.*?```|```.*$|``[^`\n]+``|`[^`\n]*`)", re.DOTALL)
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_BOLD_UNDERSCORE_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)", re.DOTALL)
_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)
_HEADER_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")


def _convert_prose(text: str) -> str:
    text = _BOLD_RE.sub(r"*\1*", text)
    text = _BOLD_UNDERSCORE_RE.sub(r"*\1*", text)
    text = _STRIKE_RE.sub(r"~\1~", text)
    text = _HEADER_RE.sub(r"*\1*", text)
    text = _LINK_RE.sub(r"<\2|\1>", text)
    return text


def _convert_code(part: str) -> str:
    # GFM double-backtick spans (``x``) are not valid mrkdwn — Slack renders
    # them as garbage. Rewrite to a plain single-backtick span.
    if part.startswith("``") and not part.startswith("```"):
        return f"`{part[2:-2].strip()}`"
    return part


def gfm_to_mrkdwn(text: str) -> str:
    """Convert GitHub-flavored markdown to Slack mrkdwn, leaving code spans intact."""
    if not text:
        return text
    parts = _CODE_SPLIT_RE.split(text)
    return "".join(_convert_code(part) if part.startswith("`") else _convert_prose(part) for part in parts)
