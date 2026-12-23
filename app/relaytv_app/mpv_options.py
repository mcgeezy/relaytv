# SPDX-License-Identifier: GPL-3.0-only
"""Shared mpv CLI option policy, language-list formatting, and runtime property resets.

Pure-Python leaf module shared by ``player.py`` and ``qt_shell_engine.py``.
Environment-agnostic: never reads process env directly or imports Qt/state/routes.
"""

from __future__ import annotations

from typing import Callable, Mapping, Sequence

# Structural flags owned by RelayTV process/IPC/embedding orchestration that
# operator override strings must never clobber across any mpv backend.
PROTECTED_STRUCTURAL_OPTIONS: frozenset[str] = frozenset(
    {
        "--input-ipc-server",
        "--wid",
        "--idle",
        "--terminal",
        "--input-terminal",
    }
)

# Embedded libmpv additionally forbids video-output / window-display flags that
# would break QOpenGLWidget FBO rendering.
LIBMPV_PROTECTED_OPTIONS: frozenset[str] = PROTECTED_STRUCTURAL_OPTIONS | frozenset(
    {
        "--vo",
        "--gpu-context",
        "--gpu-api",
        "--wayland-display",
        "--x11-display",
    }
)

_VALUE_TAKING_PROTECTED_OPTIONS: frozenset[str] = frozenset(
    {
        "--input-ipc-server",
        "--wid",
        "--idle",
        "--vo",
        "--gpu-context",
        "--gpu-api",
        "--wayland-display",
        "--x11-display",
    }
)

SINGLETON_MPV_OPTIONS: tuple[str, ...] = (
    "--input-ipc-server",
    "--wid",
    "--idle",
    "--terminal",
    "--input-terminal",
    "--vo",
    "--ao",
    "--gpu-context",
    "--drm-device",
    "--drm-connector",
    "--drm-mode",
    "--hwdec",
    "--hwdec-codecs",
    "--video-sync",
    "--framedrop",
    "--cache",
    "--cache-secs",
    "--demuxer-readahead-secs",
    "--demuxer-seekable-cache",
    "--demuxer-max-back-bytes",
    "--force-seekable",
    "--rtsp-transport",
    "--load-scripts",
    "--log-file",
    "--msg-level",
    "--osd-level",
    "--osd-playing-msg",
    "--term-playing-msg",
    "--osc",
    "--audio-file",
    "--audio-device",
    "--volume",
    "--mute",
    "--ytdl",
    "--script-opts",
    "--ytdl-format",
    "--ytdl-raw-options",
    "--user-agent",
    "--referrer",
    "--start",
    "--alang",
    "--slang",
    "--sid",
    "--sub-auto",
)

# Exact historical singleton set for player.py (_first_wins_dedupe, external_mpv, splash).
PLAYER_SINGLETON_MPV_OPTIONS: tuple[str, ...] = (
    "--vo",
    "--ao",
    "--gpu-context",
    "--drm-device",
    "--drm-connector",
    "--drm-mode",
    "--hwdec",
    "--hwdec-codecs",
    "--video-sync",
    "--framedrop",
    "--cache",
    "--cache-secs",
    "--demuxer-readahead-secs",
    "--demuxer-seekable-cache",
    "--demuxer-max-back-bytes",
    "--force-seekable",
    "--rtsp-transport",
    "--load-scripts",
    "--msg-level",
    "--osd-level",
    "--osd-playing-msg",
    "--term-playing-msg",
    "--ytdl-format",
    "--user-agent",
    "--referrer",
    "--start",
    "--alang",
    "--slang",
    "--sid",
)


def optional_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        if value is None or value == "":
            return None
        return float(value)
    except Exception:
        return None


def optional_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def parse_mpv_flag(token: str) -> tuple[str, str | None, bool] | None:
    """Parse ``--opt=val``, ``--no-opt``, or ``--opt`` into ``(name, value, negated)``."""
    raw = str(token or "").strip()
    if not raw.startswith("--") or raw in ("--", "--{", "--}"):
        return None
    body = raw[2:]
    if not body:
        return None
    if "=" in body:
        name, value = body.split("=", 1)
        name = name.strip()
        if not name:
            return None
        return name, value, False
    if body.startswith("no-") and len(body) > 3:
        return body[3:], "no", True
    return body, None, False


def canonical_mpv_flag(token: str) -> str | None:
    """Return canonical ``--name`` for a CLI flag token, or ``None`` for non-flags."""
    parsed = parse_mpv_flag(token)
    if parsed is None:
        return None
    return f"--{parsed[0]}"


def has_opt(args: Sequence[str], opt: str) -> bool:
    """Return True if ``args`` contains ``opt`` (``--opt``, ``--opt=...``, or ``--no-opt``)."""
    target = canonical_mpv_flag(opt) or str(opt or "").strip()
    if not target:
        return False
    return any(canonical_mpv_flag(a) == target for a in args)


def filter_protected_extra_args(
    extra: Sequence[str] | None,
    *,
    protected: frozenset[str] = PROTECTED_STRUCTURAL_OPTIONS,
) -> list[str]:
    """Strip protected structural flags (including separated ``--flag val``) from extra args."""
    tokens = list(extra or [])
    out: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        parsed = parse_mpv_flag(tok)
        if parsed is not None:
            name, value, negated = parsed
            canon = f"--{name}"
            if canon in protected:
                if (
                    value is None
                    and not negated
                    and canon in _VALUE_TAKING_PROTECTED_OPTIONS
                    and idx + 1 < len(tokens)
                    and not str(tokens[idx + 1] or "").startswith("-")
                ):
                    idx += 2
                else:
                    idx += 1
                continue
        out.append(tok)
        idx += 1
    return out


def iter_libmpv_extra_options(
    extra: Sequence[str] | None,
    *,
    protected: frozenset[str] = LIBMPV_PROTECTED_OPTIONS,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Convert extra CLI tokens into ``(accepted_option_pairs, dropped_tokens)`` for libmpv."""
    tokens = list(extra or [])
    accepted: list[tuple[str, str]] = []
    dropped: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = str(tokens[idx] or "").strip()
        parsed = parse_mpv_flag(tok)
        if parsed is None:
            idx += 1
            continue
        name, value, negated = parsed
        canon = f"--{name}"
        if canon in protected:
            dropped.append(tok)
            if (
                value is None
                and not negated
                and canon in _VALUE_TAKING_PROTECTED_OPTIONS
                and idx + 1 < len(tokens)
                and not str(tokens[idx + 1] or "").startswith("-")
            ):
                idx += 2
            else:
                idx += 1
            continue
        accepted.append((name, value if value is not None else "yes"))
        idx += 1
    return accepted, dropped


def first_wins_dedupe(
    args: Sequence[str],
    *,
    singletons: Sequence[str] = PLAYER_SINGLETON_MPV_OPTIONS,
) -> list[str]:
    """Drop duplicate singleton mpv options; keep the first value."""
    singleton_set = frozenset(singletons)
    seen: set[str] = set()
    out: list[str] = []
    for tok in args:
        canon = canonical_mpv_flag(tok)
        if canon is None or canon not in singleton_set:
            out.append(tok)
            continue
        if canon in seen:
            continue
        seen.add(canon)
        out.append(tok)
    return out


def dedupe_mpv_args(
    base: Sequence[str],
    extra: Sequence[str] | None = None,
    *,
    protected: frozenset[str] = PROTECTED_STRUCTURAL_OPTIONS,
    singletons: Sequence[str] = SINGLETON_MPV_OPTIONS,
) -> list[str]:
    """Deduplicate singleton mpv options while protecting structural base flags.

    Strips protected structural options from ``extra``, then lets remaining
    tunable options in ``extra`` override ``base`` (with last-wins among
    duplicates in ``extra`` to match mpv CLI parsing).
    """
    singleton_set = frozenset(singletons)
    safe_extra = filter_protected_extra_args(extra, protected=protected)
    extra_keys: set[str] = set()
    for token in safe_extra:
        canon = canonical_mpv_flag(token)
        if canon is not None and canon in singleton_set:
            extra_keys.add(canon)

    seen_base: set[str] = set()
    filtered_base: list[str] = []
    for token in base:
        canon = canonical_mpv_flag(token)
        if canon is None or canon not in singleton_set:
            filtered_base.append(token)
            continue
        if canon in extra_keys or canon in seen_base:
            continue
        seen_base.add(canon)
        filtered_base.append(token)

    last_extra_idx: dict[str, int] = {}
    for idx, token in enumerate(safe_extra):
        canon = canonical_mpv_flag(token)
        if canon is not None and canon in singleton_set:
            last_extra_idx[canon] = idx

    filtered_extra: list[str] = []
    for idx, token in enumerate(safe_extra):
        canon = canonical_mpv_flag(token)
        if canon is not None and canon in singleton_set and last_extra_idx.get(canon) != idx:
            continue
        filtered_extra.append(token)

    return filtered_base + filtered_extra


def format_mpv_lang_list(
    raw: str,
    *,
    iso_map: Mapping[str, Sequence[str]] | None = None,
    normalize_fn: Callable[..., str] | None = None,
) -> str:
    """Format a comma-separated list of language tags for mpv's --alang / --slang options."""
    if iso_map is None or normalize_fn is None:
        from .config import MEDIA_LANG_ISO_MAP, normalize_media_lang_list

        if iso_map is None:
            iso_map = MEDIA_LANG_ISO_MAP
        if normalize_fn is None:
            normalize_fn = normalize_media_lang_list
    normalized = normalize_fn(raw, allow_off=False)
    if not normalized:
        return ""
    tags: list[str] = []
    seen: set[str] = set()
    for token in normalized.split(","):
        tok = token.strip().lower().replace("_", "-")
        if not tok or tok in seen:
            continue
        seen.add(tok)
        tags.append(tok)
        if "-" in tok:
            base_stem = tok.split("-", 1)[0]
            if base_stem and base_stem not in seen:
                seen.add(base_stem)
                tags.append(base_stem)
            tok = base_stem
        for eq in iso_map.get(tok, ()):
            if eq not in seen:
                seen.add(eq)
                tags.append(eq)
    return ",".join(tags)


def compute_load_stream_property_updates(
    options: Mapping[str, object] | None,
    *,
    sub_forced_off: bool = False,
) -> tuple[list[tuple[str, object]], bool]:
    """Translate an atomic ``load_stream`` options dict into ordered mpv property sets.

    Returns ``(property_updates, next_sub_forced_off)``.
    """
    if not isinstance(options, Mapping) or not options:
        return [], bool(sub_forced_off)

    updates: list[tuple[str, object]] = []
    next_sub_off = bool(sub_forced_off)

    if "pi_hls_height" in options:
        updates.append(("user-data/relaytv-pi-height", str(options["pi_hls_height"])))
    if "user_agent" in options and options["user_agent"] is not None:
        updates.append(("user-agent", str(options["user_agent"])))
    if "referrer" in options and options["referrer"] is not None:
        updates.append(("referrer", str(options["referrer"])))
    if "http_header_fields" in options and options["http_header_fields"] is not None:
        header_fields = options["http_header_fields"]
        if isinstance(header_fields, (list, tuple)):
            updates.append(("http-header-fields", [str(item) for item in header_fields]))
        else:
            updates.append(("http-header-fields", str(header_fields)))
    if "ytdl_format" in options and options["ytdl_format"] is not None:
        updates.append(("ytdl-format", str(options["ytdl_format"])))
    if "ytdl_raw_options" in options and options["ytdl_raw_options"] is not None:
        updates.append(("ytdl-raw-options", str(options["ytdl_raw_options"])))
    if "audio_lang" in options and options["audio_lang"] is not None:
        updates.append(("alang", str(options["audio_lang"])))

    has_sub_off = "sub_off" in options and options["sub_off"] is not None
    has_sub_lang = "sub_lang" in options and options["sub_lang"] is not None
    sub_off_val = bool(options["sub_off"]) if has_sub_off else None
    sub_lang_str = str(options.get("sub_lang") or "").strip() if has_sub_lang else ""

    if sub_off_val is True:
        updates.append(("sub-auto", "no"))
        updates.append(("slang", ""))
        updates.append(("sid", "no"))
        next_sub_off = True
    elif sub_off_val is False:
        if sub_lang_str:
            updates.append(("sub-auto", "fuzzy"))
            updates.append(("slang", sub_lang_str))
            if next_sub_off:
                updates.append(("sid", "auto"))
        else:
            updates.append(("slang", ""))
            if next_sub_off:
                updates.append(("sub-auto", "exact"))
                updates.append(("sid", "auto"))
        next_sub_off = False
    elif has_sub_lang:
        if sub_lang_str:
            updates.append(("sub-auto", "fuzzy"))
            updates.append(("slang", sub_lang_str))
            if next_sub_off:
                updates.append(("sid", "auto"))
            next_sub_off = False
        else:
            updates.append(("slang", ""))
            if next_sub_off:
                updates.append(("sub-auto", "exact"))
                updates.append(("sid", "auto"))
                next_sub_off = False

    if "sub_visibility" in options and options["sub_visibility"] is not None:
        sub_vis = optional_bool(options["sub_visibility"])
        if sub_vis is not None:
            updates.append(("sub-visibility", sub_vis))

    if "audio_device" in options and options["audio_device"] is not None:
        audio_dev = str(options["audio_device"]).strip()
        updates.append(("audio-device", audio_dev if audio_dev else "auto"))
    if "volume" in options and options["volume"] is not None:
        vol = optional_float(options["volume"])
        if vol is not None:
            updates.append(("volume", vol))
    if "mute" in options and options["mute"] is not None:
        mute_val = optional_bool(options["mute"])
        if mute_val is not None:
            updates.append(("mute", mute_val))

    return updates, next_sub_off
