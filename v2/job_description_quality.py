"""Conservative checks for whether a captured job description is usable for alerts.

Listings with only a search-card preview remain visible in the feed, but must not
be treated as a complete source of requirements when sending a preference alert.
"""

from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup


_PREVIEW_MARKERS = re.compile(
    r"\b(?:actively hiring|be an early applicant|see responsibilities|"
    r"see qualifications|see similar jobs|view similar jobs|"
    r"apply for .{3,100}\s+see (?:responsibilities|qualifications))\b",
    re.I,
)
_PLACEHOLDER_MARKERS = re.compile(
    r"\b(?:job description unavailable|description not available|"
    r"no job description provided|job details unavailable|"
    r"this job is no longer available)\b",
    re.I,
)
_SENTENCE_END = re.compile(r"[.!?](?:\s|$)")
_BULLET_LINE = re.compile(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+\S")
_SECTION_LINE = re.compile(
    r"(?im)^\s*(?:#{1,6}\s+)?(?:about (?:the )?(?:job|role)|"
    r"responsibilities|qualifications|requirements|what you(?:'|’)ll do|"
    r"what we(?:'|’)re looking for|skills|experience|benefits)\s*:?[ \t]*$"
)


def assess_job_description(
    description: Any,
    *,
    title: str = "",
    company: str = "",
    source_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify captured text as missing, preview-only, or sufficiently detailed.

    This is deliberately conservative and only controls notification readiness;
    callers should continue showing partial listings in the all-jobs feed.
    """
    raw = str(description or "").strip()
    if not raw:
        return {"status": "missing", "reason": "description_missing", "word_count": 0}

    # LinkedIn cards precede the body after enrichment. Assess the body itself
    # so card metadata cannot make a short preview look complete.
    body_match = re.search(r"\bJD:\s*(.+)$", raw, flags=re.I | re.S)
    body = body_match.group(1).strip() if body_match else raw
    soup = BeautifulSoup(body, "html.parser")
    for node in soup.select("script, style, template, iframe, form, nav, footer"):
        node.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
    if not text:
        return {"status": "missing", "reason": "description_empty_after_cleanup", "word_count": 0}

    words = re.findall(r"[A-Za-z0-9+#./'-]+", text)
    word_count = len(words)
    if _PLACEHOLDER_MARKERS.search(text):
        return {"status": "preview", "reason": "source_placeholder", "word_count": word_count}

    details = source_details if isinstance(source_details, dict) else {}
    if details.get("description_is_excerpt") is True:
        return {"status": "preview", "reason": "source_excerpt", "word_count": word_count}
    if details.get("description_complete") is True and len(text) >= 100 and word_count >= 18:
        return {"status": "complete", "reason": "source_marks_description_complete", "word_count": word_count}

    preview = bool(_PREVIEW_MARKERS.search(text))
    title_key = re.sub(r"[^a-z0-9]+", " ", title.casefold()).strip()
    company_key = re.sub(r"[^a-z0-9]+", " ", company.casefold()).strip()
    normalized = re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()
    repeated_card = bool(
        title_key
        and company_key
        and normalized.count(title_key) >= 2
        and company_key in normalized
        and word_count < 65
    )
    if (preview or repeated_card) and word_count < 90:
        return {"status": "preview", "reason": "search_result_preview", "word_count": word_count}

    # Keep structure from the source HTML/Markdown in the score. A plain-text
    # API response can still qualify by having several complete sentences.
    line_count = len([line for line in body.splitlines() if line.strip()])
    bullets = len(_BULLET_LINE.findall(body))
    sections = len(_SECTION_LINE.findall(body))
    sentences = len(_SENTENCE_END.findall(text))
    structured = bullets >= 2 or sections >= 1 or line_count >= 3 or sentences >= 2

    if len(text) >= 150 and word_count >= 24 and structured:
        return {"status": "complete", "reason": "substantive_description", "word_count": word_count}
    if len(text) >= 300 and word_count >= 48:
        return {"status": "complete", "reason": "substantive_plain_text", "word_count": word_count}
    return {"status": "preview", "reason": "insufficient_description_evidence", "word_count": word_count}
