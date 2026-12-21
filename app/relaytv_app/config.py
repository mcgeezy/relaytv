# SPDX-License-Identifier: GPL-3.0-only
"""Shared typed environment parsing and the runtime configuration service.

Consolidates the per-module ``_env_*`` helpers and owns the settings-driven
runtime configuration (docs/ARCHITECTURE.md).
Parsing semantics are preserved exactly: ``env_choice`` keeps the two
historical spelling sets behind the ``extended`` flag because the route-side
copies accepted "enable(d)" / "disable(d)" while the child-process copies did
not.

Every settings-bus mutation goes through ``RuntimeConfig.set_value``, which
updates an immutable ``SettingsSnapshot`` and mirrors to ``os.environ`` only
for the pinned subprocess contract (``MIRRORED_TO_ENV``). In-process
consumers read snapshots; the process environment is an input at startup
(``refresh_from_env``) and an output boundary for child processes, not an
in-process config bus.
"""

from __future__ import annotations

import os
import re
import sys
import threading
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

from .debug import get_logger

logger = get_logger("config")

_TRUE_SPELLINGS = ("1", "true", "yes", "on")
_FALSE_SPELLINGS = ("0", "false", "no", "off")
_TRUE_SPELLINGS_EXTENDED = (*_TRUE_SPELLINGS, "enable", "enabled")
_FALSE_SPELLINGS_EXTENDED = (*_FALSE_SPELLINGS, "disable", "disabled")
_CAST_WATCH_ATTRIBUTION_OFF_SPELLINGS = frozenset({*_FALSE_SPELLINGS_EXTENDED, "none"})
SEERR_REQUEST_MODES = frozenset({"disabled", "shared_admin", "caller_session"})
JELLYFIN_CAST_WATCH_ATTRIBUTION_MODES = frozenset({"initiating_user", "off"})
RTSP_TRANSPORTS = frozenset({"tcp", "udp", "udp_multicast", "http"})
ALLOWED_VIDEO_MODES = frozenset({"auto", "drm", "x11", "wayland", "headless"})
_DRM_CONNECTOR_RE = re.compile(r"\A(?:card\d+-)?[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_DRM_MODE_RE = re.compile(r"\A(?:\d{1,3}|\d{3,5}x\d{3,5}(?:@\d{1,3}(?:\.\d{1,3})?)?[ip]?)\Z")
_MEDIA_LANG_OFF_SPELLINGS = frozenset({"off", "none", "disabled", "false", "0"})
_MEDIA_LANG_TAG_RE = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*$")
_MEDIA_LANG_MAX_TAGS = 8

# Bidirectional ISO-639-1 <-> ISO-639-2/B/T equivalence groups covering all
# active ISO-639-1 codes plus legacy Hebrew ("iw") and the full Norwegian group
# ("nb"/"nn"/"no"/"nob"/"nno"/"nor").
_MEDIA_LANG_ISO_GROUPS: tuple[tuple[str, ...], ...] = (
    ("aa", "aar"),
    ("ab", "abk"),
    ("ae", "ave"),
    ("af", "afr"),
    ("ak", "aka"),
    ("am", "amh"),
    ("an", "arg"),
    ("ar", "ara"),
    ("as", "asm"),
    ("av", "ava"),
    ("ay", "aym"),
    ("az", "aze"),
    ("ba", "bak"),
    ("be", "bel"),
    ("bg", "bul"),
    ("bi", "bis"),
    ("bm", "bam"),
    ("bn", "ben"),
    ("bo", "bod", "tib"),
    ("br", "bre"),
    ("bs", "bos"),
    ("ca", "cat"),
    ("ce", "che"),
    ("ch", "cha"),
    ("co", "cos"),
    ("cr", "cre"),
    ("cs", "ces", "cze"),
    ("cu", "chu"),
    ("cv", "chv"),
    ("cy", "cym", "wel"),
    ("da", "dan"),
    ("de", "deu", "ger"),
    ("dv", "div"),
    ("dz", "dzo"),
    ("ee", "ewe"),
    ("el", "ell", "gre"),
    ("en", "eng"),
    ("eo", "epo"),
    ("es", "spa"),
    ("et", "est"),
    ("eu", "eus", "baq"),
    ("fa", "fas", "per"),
    ("ff", "ful"),
    ("fi", "fin"),
    ("fj", "fij"),
    ("fo", "fao"),
    ("fr", "fra", "fre"),
    ("fy", "fry"),
    ("ga", "gle"),
    ("gd", "gla"),
    ("gl", "glg"),
    ("gn", "grn"),
    ("gu", "guj"),
    ("gv", "glv"),
    ("ha", "hau"),
    ("he", "heb", "iw"),
    ("hi", "hin"),
    ("ho", "hmo"),
    ("hr", "hrv"),
    ("ht", "hat"),
    ("hu", "hun"),
    ("hy", "hye", "arm"),
    ("hz", "her"),
    ("ia", "ina"),
    ("id", "ind"),
    ("ie", "ile"),
    ("ig", "ibo"),
    ("ii", "iii"),
    ("ik", "ipk"),
    ("io", "ido"),
    ("is", "isl", "ice"),
    ("it", "ita"),
    ("iu", "iku"),
    ("ja", "jpn"),
    ("jv", "jav"),
    ("ka", "kat", "geo"),
    ("kg", "kon"),
    ("ki", "kik"),
    ("kj", "kua"),
    ("kk", "kaz"),
    ("kl", "kal"),
    ("km", "khm"),
    ("kn", "kan"),
    ("ko", "kor"),
    ("kr", "kau"),
    ("ks", "kas"),
    ("ku", "kur"),
    ("kv", "kom"),
    ("kw", "cor"),
    ("ky", "kir"),
    ("la", "lat"),
    ("lb", "ltz"),
    ("lg", "lug"),
    ("li", "lim"),
    ("ln", "lin"),
    ("lo", "lao"),
    ("lt", "lit"),
    ("lu", "lub"),
    ("lv", "lav"),
    ("mg", "mlg"),
    ("mh", "mah"),
    ("mi", "mri", "mao"),
    ("mk", "mkd", "mac"),
    ("ml", "mal"),
    ("mn", "mon"),
    ("mr", "mar"),
    ("ms", "msa", "may"),
    ("mt", "mlt"),
    ("my", "mya", "bur"),
    ("na", "nau"),
    ("nb", "nob", "nor", "no", "nn", "nno"),
    ("nd", "nde"),
    ("ne", "nep"),
    ("ng", "ndo"),
    ("nl", "nld", "dut"),
    ("nr", "nbl"),
    ("nv", "nav"),
    ("ny", "nya"),
    ("oc", "oci"),
    ("oj", "oji"),
    ("om", "orm"),
    ("or", "ori"),
    ("os", "oss"),
    ("pa", "pan"),
    ("pi", "pli"),
    ("pl", "pol"),
    ("ps", "pus"),
    ("pt", "por"),
    ("qu", "que"),
    ("rm", "roh"),
    ("rn", "run"),
    ("ro", "ron", "rum"),
    ("ru", "rus"),
    ("rw", "kin"),
    ("sa", "san"),
    ("sc", "srd"),
    ("sd", "snd"),
    ("se", "sme"),
    ("sg", "sag"),
    ("si", "sin"),
    ("sk", "slk", "slo"),
    ("sl", "slv"),
    ("sm", "smo"),
    ("sn", "sna"),
    ("so", "som"),
    ("sq", "sqi", "alb"),
    ("sr", "srp"),
    ("ss", "ssw"),
    ("st", "sot"),
    ("su", "sun"),
    ("sv", "swe"),
    ("sw", "swa"),
    ("ta", "tam"),
    ("te", "tel"),
    ("tg", "tgk"),
    ("th", "tha"),
    ("ti", "tir"),
    ("tk", "tuk"),
    ("tl", "tgl"),
    ("tn", "tsn"),
    ("to", "ton"),
    ("tr", "tur"),
    ("ts", "tso"),
    ("tt", "tat"),
    ("tw", "twi"),
    ("ty", "tah"),
    ("ug", "uig"),
    ("uk", "ukr"),
    ("ur", "urd"),
    ("uz", "uzb"),
    ("ve", "ven"),
    ("vi", "vie"),
    ("vo", "vol"),
    ("wa", "wln"),
    ("wo", "wol"),
    ("xh", "xho"),
    ("yi", "yid"),
    ("yo", "yor"),
    ("za", "zha"),
    ("zh", "zho", "chi"),
    ("zu", "zul"),
)


def _build_media_lang_iso_map() -> dict[str, tuple[str, ...]]:
    mapping: dict[str, tuple[str, ...]] = {}
    for group in _MEDIA_LANG_ISO_GROUPS:
        for code in group:
            mapping[code] = tuple(other for other in group if other != code)
    # Preserve historical preference order for "no" ("nor" first).
    mapping["no"] = ("nor", "nb", "nob", "nn", "nno")
    return mapping


MEDIA_LANG_ISO_MAP: dict[str, tuple[str, ...]] = _build_media_lang_iso_map()

_MEDIA_LANG_NAME_TO_CODE: dict[str, str] = {
    "english": "en",
    "spanish": "es",
    "castilian": "es",
    "german": "de",
    "french": "fr",
    "portuguese": "pt",
    "japanese": "ja",
    "polish": "pl",
    "arabic": "ar",
    "hebrew": "he",
    "chinese": "zh",
    "mandarin": "zh",
    "korean": "ko",
    "italian": "it",
    "russian": "ru",
    "dutch": "nl",
    "turkish": "tr",
    "swedish": "sv",
    "danish": "da",
    "finnish": "fi",
    "norwegian": "nb",
    "czech": "cs",
    "greek": "el",
    "hungarian": "hu",
    "romanian": "ro",
    "ukrainian": "uk",
}


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in _TRUE_SPELLINGS


def env_choice(name: str, *, extended: bool = False) -> bool | None:
    value = os.getenv(name)
    if value is None:
        return None
    text = value.strip().lower()
    if text in (_TRUE_SPELLINGS_EXTENDED if extended else _TRUE_SPELLINGS):
        return True
    if text in (_FALSE_SPELLINGS_EXTENDED if extended else _FALSE_SPELLINGS):
        return False
    return None


def env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    try:
        value = int(str(os.getenv(name, str(default))).strip())
    except Exception:
        value = int(default)
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def env_float(
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except Exception:
        value = float(default)
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def env_str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip()


def normalize_optional_positive_int(value: object) -> int | None:
    """Return a positive integer or ``None`` for empty/invalid input."""
    if value is None or str(value).strip() == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def normalize_seerr_request_mode(
    value: object,
    *,
    shared_requests_enabled: bool = False,
) -> str:
    """Normalize the explicit Seerr identity mode with its legacy fallback."""
    mode = str(value or "").strip().lower()
    if mode in SEERR_REQUEST_MODES:
        return mode
    return "shared_admin" if shared_requests_enabled else "disabled"


def seerr_settings_from_env() -> dict[str, object]:
    """Parse operator-provided Seerr defaults for the persistent settings layer."""
    shared_requests_enabled = env_bool("RELAYTV_SEERR_SHARED_REQUESTS_ENABLED", False)
    request_mode = normalize_seerr_request_mode(
        os.getenv("RELAYTV_SEERR_REQUEST_MODE"),
        shared_requests_enabled=shared_requests_enabled,
    )
    return {
        "seerr_enabled": env_bool("RELAYTV_SEERR_ENABLED", False),
        "seerr_server_url": env_str("RELAYTV_SEERR_SERVER_URL"),
        "seerr_api_key": env_str("RELAYTV_SEERR_API_KEY"),
        "seerr_shared_requests_enabled": request_mode == "shared_admin",
        "seerr_request_mode": request_mode,
        "seerr_request_user_id": normalize_optional_positive_int(
            os.getenv("RELAYTV_SEERR_REQUEST_USER_ID")
        ),
    }


def normalize_jellyfin_cast_watch_attribution(value: object) -> str:
    """Normalize shared Jellyfin cast watch-state attribution policy.

    Unset/empty defaults to ``"initiating_user"``. Explicit off spellings
    (``"off"``, ``"0"``, ``"false"``, ``"no"``, ``"none"``, ``"disable"``,
    ``"disabled"``) normalize to ``"off"``. Unrecognized non-empty values fail
    closed to ``"off"`` and log a warning.
    """
    if value is None:
        return "initiating_user"
    mode = str(value).strip().lower()
    if not mode:
        return "initiating_user"
    if mode in JELLYFIN_CAST_WATCH_ATTRIBUTION_MODES:
        return mode
    if mode in _CAST_WATCH_ATTRIBUTION_OFF_SPELLINGS:
        return "off"
    logger.warning(
        "jellyfin_cast_watch_attribution_unrecognized value=%r defaulting=off",
        mode[:64],
    )
    return "off"


def normalize_rtsp_transport(value: object, *, default: str = "tcp") -> str:
    """Normalize the operator RTSP transport override.

    An explicit empty string defers to mpv's built-in default; unset or
    unrecognized values fall back to ``default`` (``"tcp"``).
    """
    if value is None:
        return default
    mode = str(value).strip().lower()
    if mode == "":
        return ""
    if mode in RTSP_TRANSPORTS:
        return mode
    return default


def normalize_video_mode(val: object, *, strict: bool = False) -> str:
    """Normalize display video output mode (``auto|drm|x11|wayland|headless``)."""
    if val is None:
        return "auto"
    if isinstance(val, bool):
        if strict:
            raise ValueError("Invalid video_mode")
        return "auto"
    mode = str(val).strip().lower()
    if not mode:
        return "auto"
    if mode in ALLOWED_VIDEO_MODES:
        return mode
    if strict:
        raise ValueError(f"Invalid video_mode: {mode!r}")
    return "auto"


def normalize_drm_connector(val: object, *, strict: bool = False) -> str:
    """Normalize DRM connector name (e.g. ``HDMI-A-1`` or ``card0-HDMI-A-1``)."""
    if val is None:
        return ""
    if isinstance(val, bool):
        if strict:
            raise ValueError("Invalid drm_connector")
        return ""
    text = str(val).strip()
    if not text:
        return ""
    if not text.startswith("-") and _DRM_CONNECTOR_RE.fullmatch(text):
        return text
    if strict:
        raise ValueError("Invalid drm_connector")
    return ""


def normalize_drm_mode(val: object, *, strict: bool = False) -> str:
    """Normalize DRM mode string (e.g. ``preferred`` or ``3840x2160@60``)."""
    if val is None:
        return ""
    if isinstance(val, bool):
        if strict:
            raise ValueError("Invalid drm_mode")
        return ""
    text = str(val).strip()
    if not text:
        return ""
    low = text.lower()
    if low in ("preferred", "highest"):
        return low
    if _DRM_MODE_RE.fullmatch(text):
        return text
    if strict:
        raise ValueError("Invalid drm_mode")
    return ""


def normalize_media_lang_list(value: object, *, allow_off: bool = False) -> str:
    """Normalize a comma-/semicolon-separated media language priority list.

    Accepts empty/unset strings (``""``) or up to 8 deduplicated BCP-47 /
    ISO-639-1 / ISO-639-2 language tags normalized lowercase with ``-``.
    When ``allow_off=True`` (for subtitles), ``off`` / ``none`` / ``disabled`` /
    ``false`` / ``0`` normalize to ``"off"``. Invalid tokens are stripped
    cleanly without raising.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "off" if (allow_off and value is False) else ""
    raw = str(value).strip()
    if not raw:
        return ""
    low = raw.lower()
    if allow_off and low in _MEDIA_LANG_OFF_SPELLINGS:
        return "off"
    tags: list[str] = []
    seen: set[str] = set()
    saw_off = False
    for piece in re.split(r"[,;]+", raw):
        tok = piece.strip().replace("_", "-").lower()
        if not tok:
            continue
        if tok in _MEDIA_LANG_OFF_SPELLINGS:
            saw_off = True
            continue
        if not _MEDIA_LANG_TAG_RE.fullmatch(tok):
            continue
        if tok in seen:
            continue
        seen.add(tok)
        tags.append(tok)
        if len(tags) >= _MEDIA_LANG_MAX_TAGS:
            break
    if allow_off and saw_off and not tags:
        return "off"
    return ",".join(tags)


def warn_subtitle_no_means_norwegian(settings: Mapping[str, object]) -> list[str]:
    """Warn at startup about subtitle preferences set to exactly ``no``.

    Up to v0.13 ``no`` turned subtitles off; it is now the ISO-639-1 tag for
    Norwegian. A stored ``no`` may mean either, so it is reported, not migrated.
    Returns the affected setting names.
    """
    snapshot = runtime_config.snapshot()
    affected: list[str] = []
    for key, env_name in (
        ("sub_lang", "RELAYTV_SUB_LANG"),
        ("jellyfin_sub_lang", "RELAYTV_JELLYFIN_SUB_LANG"),
    ):
        value = settings.get(key) or snapshot.raw(env_name)
        if normalize_media_lang_list(value, allow_off=True) != "no":
            continue
        affected.append(key)
        logger.warning(
            "subtitle_language_no_means_norwegian setting=%s env=%s: 'no' now selects "
            "Norwegian subtitles; use 'off' to disable subtitles, or 'nor' to keep "
            "Norwegian without this warning",
            key,
            env_name,
        )
    return affected


def parse_media_lang_priority(
    value: object, *, allow_off: bool = False
) -> tuple[list[str], bool]:
    """Return ``(ordered_tags, explicitly_off)`` for a media language setting."""
    normalized = normalize_media_lang_list(value, allow_off=allow_off)
    if allow_off and normalized == "off":
        return [], True
    if not normalized:
        return [], False
    return [tok for tok in normalized.split(",") if tok], False


def _canonical_media_lang_parts(raw: object) -> tuple[str, str]:
    """Return ``(canonical_base, subtag_suffix)`` for a single language tag/name."""
    text = str(raw or "").strip().lower().replace("_", "-")
    if not text:
        return "", ""
    if "," in text:
        text = text.split(",", 1)[0].strip()
    if not text:
        return "", ""
    if text in _MEDIA_LANG_NAME_TO_CODE:
        text = _MEDIA_LANG_NAME_TO_CODE[text]
    stem, _, rest = text.partition("-")
    if stem in {"no", "nor", "nob", "nno", "nb", "nn"}:
        base = "no"
    elif stem in {"iw", "heb", "he"}:
        base = "he"
    else:
        iso_eq = MEDIA_LANG_ISO_MAP.get(stem, ())
        two_letter = next((code for code in (stem, *iso_eq) if len(code) == 2), "")
        base = two_letter or stem
    return base, rest


def _chinese_script_group(suffix: str) -> str:
    if not suffix:
        return ""
    parts = [p for p in suffix.split("-") if p]
    if "hant" in parts:
        return "hant"
    if "hans" in parts:
        return "hans"
    if any(p in {"tw", "hk", "mo"} for p in parts):
        return "hant"
    if any(p in {"cn", "sg"} for p in parts):
        return "hans"
    return ""


def media_lang_match_rank(pref_tag: str, candidate: object) -> int:
    """Score how closely ``candidate`` matches ``pref_tag`` (0 = no match, 1..3 = best).

    - ``3``: exact regional/script match (or both base-only, e.g. ``en`` == ``eng``)
    - ``2``: generic base match against a regional tag (e.g. ``pt-br`` vs ``por``)
    - ``1``: sibling regional fallback (e.g. ``pt-br`` vs ``pt-PT`` when no ``pt-BR`` exists)
    - ``0``: unrelated language, or opposite Chinese script (``zh-hant`` vs ``zh-hans``)
    """
    p_base, p_rest = _canonical_media_lang_parts(pref_tag)
    c_base, c_rest = _canonical_media_lang_parts(candidate)
    if not p_base or not c_base or p_base != c_base:
        return 0
    if p_base == "zh":
        p_zh = _chinese_script_group(p_rest)
        c_zh = _chinese_script_group(c_rest)
        if p_zh and c_zh:
            if p_zh != c_zh:
                return 0
            return 3 if p_rest == c_rest else 2
        if not p_zh and not c_zh:
            return 3
        return 1
    if p_rest and c_rest:
        return 3 if p_rest == c_rest else 1
    if not p_rest and not c_rest:
        return 3
    return 2


def media_lang_aliases(raw: object) -> set[str]:
    """Expand a single media stream language tag or name into matching aliases."""
    text = str(raw or "").strip().lower().replace("_", "-")
    if not text:
        return set()
    if "," in text:
        text = text.split(",", 1)[0].strip()
    if not text:
        return set()
    if text in _MEDIA_LANG_NAME_TO_CODE:
        text = _MEDIA_LANG_NAME_TO_CODE[text]
    aliases: set[str] = {text}
    stem = text.split("-", 1)[0]
    if stem:
        aliases.add(stem)
    for eq in MEDIA_LANG_ISO_MAP.get(text, ()):
        aliases.add(eq)
    for eq in MEDIA_LANG_ISO_MAP.get(stem, ()):
        aliases.add(eq)
    if "pt" in aliases:
        aliases.update({"pt-br", "pt-pt"})
    if "en" in aliases:
        aliases.update({"en-us", "en-gb"})
    if "es" in aliases:
        aliases.update({"es-419", "es-es"})
    return {a for a in aliases if a}


def media_lang_matches(pref_tag: str, candidate: object) -> bool:
    """Return whether a single preference tag matches a track's language tag/name."""
    return media_lang_match_rank(pref_tag, candidate) > 0


def server_port() -> int:
    """The TCP port the HTTP server listens on.

    ``RELAYTV_PORT`` is the documented knob (entrypoint, mDNS, Flatpak
    launcher); ``PORT`` stays as a legacy fallback for existing deployments.
    """
    raw = (os.getenv("RELAYTV_PORT") or os.getenv("PORT") or "8787").strip()
    try:
        port = int(float(raw or "8787"))
    except Exception:
        port = 8787
    return max(1, min(65535, port))


def _resolved_state_dir() -> str:
    state_mod = sys.modules.get("relaytv_app.state")
    if state_mod is not None:
        candidate = str(getattr(state_mod, "STATE_DIR", "") or "").strip()
        if candidate:
            return candidate
    return (
        os.getenv("RELAYTV_STATE_DIR") or os.getenv("BRAVECAST_STATE_DIR") or "/data"
    ).strip() or "/data"


def youtube_cookie_target_path() -> str:
    explicit = str(
        os.getenv("RELAYTV_YTDLP_COOKIES_UPLOAD_PATH") or os.getenv("YTDLP_COOKIES") or ""
    ).strip()
    if explicit:
        return explicit
    return os.path.join(_resolved_state_dir(), "cookies.txt")


def has_usable_cookies_file(value: object) -> bool:
    """Return True only when ``value`` is a non-empty, non-whitespace file."""
    raw = str(value or "").strip()
    if not raw:
        return False
    try:
        if not os.path.isfile(raw) or os.path.getsize(raw) <= 0:
            return False
        with open(raw, "rb") as fh:
            head = fh.read(4096)
        return bool(head.strip())
    except OSError:
        return False


def is_allowed_youtube_cookies_path(value: object) -> bool:
    raw = str(value or "").strip()
    if not raw:
        return True
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        return False
    norm = os.path.normpath(raw)
    if not os.path.isabs(norm):
        return False
    if ".." in raw.replace("\\", "/").split("/"):
        return False
    allowed_files: set[str] = set()
    for candidate in (
        youtube_cookie_target_path(),
        os.getenv("RELAYTV_YTDLP_COOKIES_UPLOAD_PATH") or "",
        os.getenv("YTDLP_COOKIES") or "",
        "/data/cookies.txt",
    ):
        cand = str(candidate or "").strip()
        if cand:
            allowed_files.add(os.path.abspath(cand))
            allowed_files.add(os.path.realpath(cand))
    abs_raw = os.path.abspath(raw)
    real_raw = os.path.realpath(raw)
    if abs_raw in allowed_files and real_raw in allowed_files:
        return True
    if not real_raw.lower().endswith((".txt", ".cookies")):
        return False
    allowed_roots = [
        os.path.realpath(_resolved_state_dir()),
        os.path.realpath("/data"),
    ]
    for root in allowed_roots:
        if not root:
            continue
        try:
            if os.path.commonpath([real_raw, root]) == root and real_raw != root:
                return True
        except ValueError:
            continue
    return False


def has_operator_audio_device_env() -> bool:
    """Return whether container/operator env pins a non-auto ``MPV_AUDIO_DEVICE``."""
    raw = (os.getenv("MPV_AUDIO_DEVICE") or "").strip().lower()
    return bool(raw) and raw != "auto"


# The settings bus: variables the app itself writes to os.environ at runtime
# (startup sync in main.py, settings apply in routes/settings.py, Jellyfin
# track preference in routes/jellyfin.py, video-mode restart in player.py).
# Kept in sync with docs/ENV_INVENTORY.md.
SETTINGS_BUS_VARS = frozenset(
    {
        "INVIDIOUS_BASE",
        "MPV_AUDIO_DEVICE",
        "RELAYTV_API_TOKEN",
        "RELAYTV_AUDIO_LANG",
        "RELAYTV_CEC",
        "RELAYTV_CEC_ENABLED",
        "RELAYTV_CLOCK_FORMAT",
        "RELAYTV_DEVICE_NAME",
        "RELAYTV_DRM_CONNECTOR",
        "RELAYTV_DRM_MODE",
        "RELAYTV_IDLE_DASHBOARD_ENABLED",
        "RELAYTV_IDLE_NOTIFICATIONS_ENABLED",
        "RELAYTV_IDLE_QR_ENABLED",
        "RELAYTV_IDLE_QR_SIZE",
        "RELAYTV_IPTV_ENABLED",
        "RELAYTV_JELLYFIN_API_KEY",
        "RELAYTV_JELLYFIN_AUDIO_LANG",
        "RELAYTV_JELLYFIN_AUTH_ENABLED",
        "RELAYTV_JELLYFIN_CAST_WATCH_ATTRIBUTION",
        "RELAYTV_JELLYFIN_CLIENT_NAME",
        "RELAYTV_JELLYFIN_DEVICE_NAME",
        "RELAYTV_JELLYFIN_ENABLED",
        "RELAYTV_JELLYFIN_PASSWORD",
        "RELAYTV_JELLYFIN_PLAYBACK_MODE",
        "RELAYTV_JELLYFIN_SERVER_TYPE",
        "RELAYTV_JELLYFIN_SERVER_URL",
        "RELAYTV_JELLYFIN_SUB_LANG",
        "RELAYTV_JELLYFIN_USERNAME",
        "RELAYTV_JELLYFIN_USER_ID",
        "RELAYTV_LOCALE",
        "RELAYTV_QUALITY_CAP",
        "RELAYTV_QUALITY_MODE",
        "RELAYTV_SEERR_API_KEY",
        "RELAYTV_SEERR_ENABLED",
        "RELAYTV_SEERR_REQUEST_USER_ID",
        "RELAYTV_SEERR_REQUEST_MODE",
        "RELAYTV_SEERR_SERVER_URL",
        "RELAYTV_SEERR_SHARED_REQUESTS_ENABLED",
        "RELAYTV_SUB_LANG",
        "RELAYTV_UPLOAD_MAX_SIZE_GB",
        "RELAYTV_UPLOAD_RETENTION_HOURS",
        "RELAYTV_VIDEO_MODE",
        "RELAYTV_YTDLP_AUTO_UPDATE",
        "RELAYTV_YTDLP_COOKIES",
        "USE_INVIDIOUS",
        "YTDLP_FORMAT",
    }
)

# Subprocess mirroring contract (docs/ENV_INVENTORY.md):
# settings-bus variables still mirrored to os.environ because a runtime child
# process reads them. qt_shell_app falls back to RELAYTV_DEVICE_NAME when
# persisted settings are unavailable. tests/test_env_inventory.py pins the
# child-reader set; extend this only together with that contract.
MIRRORED_TO_ENV = frozenset({"RELAYTV_DEVICE_NAME"})

_EMPTY_VALUES: Mapping[str, str] = MappingProxyType({})


@dataclass(frozen=True)
class SettingsSnapshot:
    """Immutable point-in-time view of the settings-driven configuration.

    Accessors mirror the env parsing helpers so migrated consumers keep their
    per-site defaults: ``flag`` matches ``env_bool``, ``integer`` matches
    ``env_int``, ``number`` matches ``env_float``, and ``text`` matches
    ``env_str``.
    """

    values: Mapping[str, str] = field(default_factory=lambda: _EMPTY_VALUES)

    def raw(self, name: str, default: str | None = None) -> str | None:
        return self.values.get(name, default)

    def text(self, name: str, default: str = "") -> str:
        value = self.values.get(name)
        if value is None:
            return default
        return value.strip()

    def flag(self, name: str, default: bool = False) -> bool:
        value = self.values.get(name)
        if value is None:
            return default
        return value.strip().lower() in _TRUE_SPELLINGS

    def integer(
        self,
        name: str,
        default: int,
        *,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int:
        try:
            value = int(str(self.values.get(name, str(default))).strip())
        except Exception:
            value = int(default)
        if minimum is not None:
            value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    def number(
        self,
        name: str,
        default: float,
        *,
        minimum: float | None = None,
        maximum: float | None = None,
    ) -> float:
        try:
            value = float(self.values.get(name, str(default)))
        except Exception:
            value = float(default)
        if minimum is not None:
            value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value


def _mirror_to_env(name: str, text: str) -> None:
    """Mirror only the pinned subprocess contract in ``MIRRORED_TO_ENV``.

    The explicit ``RELAYTV_DEVICE_NAME`` branch keeps the subprocess write
    statically visible to ``tests/test_env_inventory.py``.
    """
    if name == "RELAYTV_DEVICE_NAME":
        os.environ["RELAYTV_DEVICE_NAME"] = text
    elif name in MIRRORED_TO_ENV:
        os.environ[name] = text


class RuntimeConfig:
    """Single source of truth for settings-driven runtime configuration."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, str] = {}
        self._snapshot = SettingsSnapshot()

    def refresh_from_env(self) -> SettingsSnapshot:
        """Capture the current process environment for all settings-bus vars.

        Startup-only in production (before the persisted-settings sync):
        calling this after ``set_value`` / ``update_values`` writes discards
        them, because applied values are no longer mirrored to the environment.
        """
        with self._lock:
            self._values = {
                name: os.environ[name] for name in SETTINGS_BUS_VARS if name in os.environ
            }
            self._snapshot = SettingsSnapshot(MappingProxyType(dict(self._values)))
            return self._snapshot

    def set_value(self, name: str, value: str) -> None:
        """Write one settings-bus variable to the snapshot.

        Mirrors to ``os.environ`` only for the pinned subprocess contract in
        ``MIRRORED_TO_ENV``.
        """
        text = str(value)
        with self._lock:
            _mirror_to_env(name, text)
            self._values[name] = text
            self._snapshot = SettingsSnapshot(MappingProxyType(dict(self._values)))

    def update_values(self, updates: Mapping[str, str]) -> SettingsSnapshot:
        """Atomically write multiple settings-bus variables in one snapshot update.

        Mirrors to ``os.environ`` only for the pinned subprocess contract in
        ``MIRRORED_TO_ENV``.
        """
        if not updates:
            return self.snapshot()
        normalized = {str(name): str(value) for name, value in updates.items()}
        with self._lock:
            for name, text in normalized.items():
                _mirror_to_env(name, text)
                self._values[name] = text
            self._snapshot = SettingsSnapshot(MappingProxyType(dict(self._values)))
            return self._snapshot

    def snapshot(self) -> SettingsSnapshot:
        with self._lock:
            return self._snapshot


runtime_config = RuntimeConfig()
