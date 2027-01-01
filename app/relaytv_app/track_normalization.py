# SPDX-License-Identifier: GPL-3.0-only
"""Display-only track data. No player, configuration or catalog access."""

from __future__ import annotations

import re
from typing import Literal


def track_id(value: object, *, catalog: bool = False) -> int | None:
    """mpv IDs start at one. Source stream indexes start at zero."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value.strip()):
        value = int(value)
    if type(value) is int and (0 if catalog else 1) <= value <= 2**31 - 1:
        return value
    return None


def subtitle_state(sid: object, visible: object) -> Literal["active", "off", "unknown"]:
    if visible is False or str(sid).strip().lower() in {"false", "no", "0", "-1"}:
        return "off"
    return "active" if track_id(sid) is not None else "unknown"


_LANGUAGES = {
    "en": "English",
    "eng": "English",
    "es": "Spanish",
    "spa": "Spanish",
    "de": "German",
    "deu": "German",
    "ger": "German",
    "fr": "French",
    "fre": "French",
    "fra": "French",
    "ja": "Japanese",
    "jpn": "Japanese",
    "it": "Italian",
    "ita": "Italian",
    "pt": "Portuguese",
    "por": "Portuguese",
    "zh": "Chinese",
    "zho": "Chinese",
    "chi": "Chinese",
    "ko": "Korean",
    "kor": "Korean",
    "ar": "Arabic",
    "ara": "Arabic",
    "ru": "Russian",
    "rus": "Russian",
}


def _safe_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    # Slash-separated languages are labels. Reject paths, URIs and filenames
    # before truncation so an overlong name cannot hide its extension.
    if (
        not re.fullmatch(r"[\w .:&/+(),–—'\[\]-]*", text)
        or re.search(r"://|\.\./|(?:^|\s)(?:file:|[a-z]:/|\./|/\S)|^/", text, re.I)
        or re.search(
            r"\.(?:srt|ass|ssa|vtt|sub|idx|sup|smi|ttml|dfxp|lrc|mks|mkv|mp4|m4v|avi|mov|"
            r"webm|mpeg|mpg|ts|m2ts|wmv|flv|m3u8?|mp3|aac|flac|ogg|opus|m4a|wav|mka)$",
            text,
            re.I,
        )
    ):
        return ""
    return text[:80]


def normalize_tracks(rows: object, *, kind: str, catalog: bool = False) -> list[dict]:
    """Normalize one catalog stream list or filter a mixed mpv track-list."""
    result = []
    seen = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        if not catalog:
            media_type = str(row.get("type") or "").strip().lower()
            if media_type in ("sub", "subtitles"):
                media_type = "subtitle"
            if media_type != kind:
                continue
        tid = track_id(row.get("index" if catalog else "id"), catalog=catalog)
        if tid is None or tid in seen:
            continue
        seen.add(tid)
        flags = {
            key: bool(row.get(key, row.get("is_" + key)))
            for key in ("default", "forced", "external")
        }
        language = _safe_text(row.get("lang") or row.get("language"))
        if language.lower() in {"und", "unknown"}:
            language = ""
        codec = _safe_text(row.get("codec"))
        title = _safe_text(row.get("title") or row.get("display") or row.get("name"))
        external_file = str(row.get("external-filename") or "").replace("\\", "/")
        if external_file and title == external_file.rsplit("/", 1)[-1]:
            title = ""
        label = _LANGUAGES.get(language.lower(), language)
        if title and title.lower() != label.lower():
            label = (
                f"{label} — {title}"
                if label and not title.lower().startswith(label.lower())
                else title
            )
        label = label or f"Track #{tid}"
        if kind == "audio" and codec and codec.lower() not in label.lower():
            label += (" " if title else " — ") + codec.upper()
        if flags["forced"] and "forced" not in label.lower():
            label += " (Forced)"
        result.append(
            {
                "id": tid,
                "type": kind,
                "language": language,
                "codec": codec,
                "title": title,
                "label": label,
                "is_off": False,
                "selected": bool(row.get("selected")),
                **flags,
            }
        )
    return result
