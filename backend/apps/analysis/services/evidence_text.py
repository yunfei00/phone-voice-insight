"""Canonical evidence coordinates for structured text analysis.

Keep the original body first so legacy body offsets remain valid. Titles of
replies/append reviews may refer to another author's post, and are not evidence.
"""

from __future__ import annotations

EVIDENCE_SOURCE_LEGACY = "content-v1"
EVIDENCE_SOURCE_VERSION = "analysis-text-v2"


def build_analysis_text(*, title: str, content: str, record_type: str) -> str:
    """Return the exact text sent to the model and used for evidence validation."""
    own_title = title if record_type in {"THREAD", "REVIEW"} and title.strip() else ""
    if not content.strip():
        return own_title
    if not own_title or own_title.strip() == content.strip():
        return content
    return f"{content}\n{own_title}"
