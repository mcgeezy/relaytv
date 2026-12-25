# SPDX-License-Identifier: GPL-3.0-only
import os
import platform
import re
from . import video_profile
from .config import env_bool as _env_bool
from .config import runtime_config
from typing import Any


def normalize_quality_mode(value: object) -> str:
    raw = str(value or "").strip().lower()
    if raw in ("auto", "auto_profile", "profile"):
        return "auto_profile"
    if raw == "manual":
        return "manual"
    return "auto_profile" if _env_bool("RELAYTV_AUTO_STREAM_PROFILE", True) else "manual"


def _parse_cap(value: object) -> int | None:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if not raw or raw == "auto" or raw == "worst":
        return None
    try:
        n = int(float(raw))
    except Exception:
        return None
    if n <= 0:
        return None
    return max(144, min(4320, n))


def extract_quality_cap_from_format(fmt: object) -> int | None:
    s = str(fmt or "").strip().lower()
    if not s:
        return None
    m = re.search(r"height<=([0-9]{3,4})", s)
    if not m:
        return None
    try:
        return _parse_cap(m.group(1))
    except Exception:
        return None


def expand_height_shorthand(raw: object) -> str | None:
    """Expand a UI height shorthand ('360', '480', '720', '1080') into a format selector."""
    s = str(raw or "").strip().lower()
    if s in {"360", "480", "720", "1080"}:
        return (
            f"bestvideo[vcodec!*=av01][height<={s}][fps<=60]+bestaudio"
            f"/best[height<={s}][fps<=60]/best"
        )
    return None


def _display_cap_height(profile: dict[str, Any] | None) -> int | None:
    if isinstance(profile, dict):
        cap = _parse_cap(profile.get("display_cap_height"))
        if cap is not None:
            return cap
    return _parse_cap(os.getenv("RELAYTV_DISPLAY_CAP_HEIGHT"))


# Implicit fallback strings produced by state._default_ytdlp_format() when
# YTDLP_FORMAT is unset. Treating their built-in height<=1080 clause as an
# explicit user cap would silently clamp 4K displays to 1080p in auto_profile.
_IMPLICIT_DEFAULT_YTDLP_FORMATS: frozenset[str] = frozenset(
    {
        "bestvideo[vcodec!*=av01][height<=1080][fps<=60]+bestaudio/best[vcodec!*=av01]/best",
        "bestvideo[vcodec!*=av01][height<=1080][fps<=60]+bestaudio/best[vcodec!*=av01][height<=1080]/best",
    }
)


def _user_cap(settings: dict[str, Any] | None) -> int | None:
    s = settings if isinstance(settings, dict) else {}
    cap = _parse_cap(s.get("quality_cap"))
    if cap is not None:
        return cap
    cap = _parse_cap(runtime_config.snapshot().raw("RELAYTV_QUALITY_CAP"))
    if cap is not None:
        return cap
    raw_fmt = str(s.get("ytdlp_format") or "").strip()
    if (
        raw_fmt in _IMPLICIT_DEFAULT_YTDLP_FORMATS
        and not (runtime_config.snapshot().raw("YTDLP_FORMAT") or "").strip()
    ):
        return None
    return extract_quality_cap_from_format(raw_fmt)


def _is_arm_profile(profile: dict[str, Any] | None) -> bool:
    if isinstance(profile, dict):
        decode_profile = str(profile.get("decode_profile") or "").strip().lower()
        if decode_profile in ("arm_safe", "rpi_v4l2m2m"):
            return True
        if profile.get("pi_generation") is not None:
            return True
        arch = str(profile.get("arch") or "").strip().lower()
        if arch:
            return arch.startswith(("arm", "aarch64"))
        if decode_profile:
            return False
    return (platform.machine() or "").strip().lower() in ("aarch64", "arm64")


def _target_cap(settings: dict[str, Any] | None, profile: dict[str, Any] | None, mode: str) -> int:
    display_cap = _display_cap_height(profile)
    user_cap = _user_cap(settings)
    if mode == "auto_profile":
        if display_cap and user_cap:
            return min(display_cap, user_cap)
        if display_cap:
            if _is_arm_profile(profile):
                return min(display_cap, _arm_default_quality_cap())
            return display_cap
        if user_cap:
            return user_cap
        if _is_arm_profile(profile):
            return min(1080, _arm_default_quality_cap())
        return 1080
    return user_cap or 1080


def _provider_specific_env(provider: str) -> str:
    key = {
        "youtube": "YTDLP_FORMAT_YOUTUBE",
        "twitch": "YTDLP_FORMAT_TWITCH",
        "tiktok": "YTDLP_FORMAT_TIKTOK",
        "rumble": "YTDLP_FORMAT_RUMBLE",
        "bitchute": "YTDLP_FORMAT_BITCHUTE",
    }.get((provider or "").strip().lower(), "")
    return (os.getenv(key) or "").strip() if key else ""


def _av1_allowed(profile: dict[str, Any] | None) -> bool:
    if isinstance(profile, dict) and profile.get("av1_allowed") is not None:
        return bool(profile.get("av1_allowed"))
    return False


def _av1_hwdec(profile: dict[str, Any] | None) -> bool | None:
    if isinstance(profile, dict) and "av1_hwdec" in profile and profile.get("av1_hwdec") is not None:
        return bool(profile.get("av1_hwdec"))
    return None


def _verified_or(profile: dict[str, Any] | None, codec_key: str, fallback: bool | None) -> bool | None:
    """A completed decode probe beats the older heuristic hardware flag."""
    verified = video_profile.verified_hwdec_support(profile, codec_key)
    return fallback if verified is None else verified


def _arm_default_quality_cap() -> int:
    return _parse_cap(os.getenv("RELAYTV_ARM_DEFAULT_QUALITY")) or 1080


def _is_pi4(profile: dict[str, Any] | None) -> bool:
    # The resolver fingerprint can lack a profile. Consult the installer
    # generation override without probing the host again on every request.
    if isinstance(profile, dict) and profile.get("pi_generation") is not None:
        return video_profile.is_pi4(profile)
    return video_profile._pi_generation(model="") == 4


def _quality_mode(settings: dict[str, Any] | None) -> str:
    mode = settings.get("quality_mode") if isinstance(settings, dict) else None
    return normalize_quality_mode(mode or runtime_config.snapshot().raw("RELAYTV_QUALITY_MODE"))


def pi4_auto_profile(
    settings: dict[str, Any] | None, *, provider: str, profile: dict[str, Any] | None
) -> bool:
    return (
        _is_pi4(profile)
        and _quality_mode(settings) == "auto_profile"
        and not _provider_specific_env(provider)
    )


def _pi4_auto_format(provider: str, cap: int, *, muxed_only: bool = False) -> str:
    cap = min(cap, _arm_default_quality_cap(), video_profile.PI4_MAX_HEIGHT)
    fps = video_profile.PI4_MAX_FPS
    hfr_cap = min(cap, video_profile.PI4_HIGH_FPS_MAX_HEIGHT)
    hfr_fps = video_profile.PI4_HIGH_FPS_MAX_FPS

    def preferred(kind: str) -> str:
        avc = f"{kind}[vcodec~='^(avc|h264)']"
        codecs = f"({avc}/{kind}[vcodec!^=?av01])"
        # Prefer known playable rates: >=720p at <=30fps first, then up to
        # 720p60 (whose pixel rate is lower than 1080p30 — essential for Twitch
        # streams whose ladder jumps from 720p60 down to 480p30), then
        # metadata-incomplete renditions whose known fields fit Pi 4 limits,
        # and finally an H.264-only <=cap@60fps last resort (e.g. unpartnered
        # Twitch streams that only publish 1080p60 source, which relaytv_pi_hls
        # paces to 30fps without drops).
        if cap >= video_profile.PI4_HIGH_FPS_MAX_HEIGHT:
            branches = (
                f"{codecs}[height>={hfr_cap}][height<={cap}][fps<={fps}]",
                f"{codecs}[height<={hfr_cap}][fps<={hfr_fps}]",
                f"{codecs}[height<=?{cap}][fps<=?{fps}]",
                f"{codecs}[height<=?{hfr_cap}][fps<=?{hfr_fps}]",
                f"{avc}[height<=?{cap}][fps<=?{hfr_fps}]",
            )
        else:
            branches = (
                f"{codecs}[height<={cap}][fps<={fps}]",
                f"{codecs}[height<={cap}][fps<={hfr_fps}]",
                f"{codecs}[height<=?{cap}][fps<=?{fps}]",
                f"{codecs}[height<=?{cap}][fps<=?{hfr_fps}]",
            )
        return f"({'/'.join(branches)})[width<=?{video_profile.PI4_MAX_WIDTH}]"

    p = (provider or "").strip().lower()
    muxed = preferred("best")
    if muxed_only or p in ("twitch", "tiktok", "bitchute"):
        return muxed
    # bestvideo* also considers muxed renditions, so even a lower H.264
    # stream beats VP9. Keep one top-level merge for postlive_relay.
    video = preferred("bestvideo*")
    # Rumble HLS variants can be marked video-only even without separate audio.
    fallback = video if p == "rumble" else muxed
    return f"{video}+bestaudio/{fallback}"


def _auto_provider_format(
    provider: str,
    cap: int,
    *,
    av1_allowed: bool,
    av1_hwdec: bool | None = None,
    vp9_hwdec: bool | None = None,
) -> str:
    p = str(provider or "other").strip().lower() or "other"
    if p == "rumble":
        # Rumble HLS manifests have shown that plain `best[...]` can still pick
        # the uncapped top rendition. Prefer `best*` first so yt-dlp applies the
        # height cap to the actual stream variant we hand off to mpv/resolver.
        return (
            f"best*[height<={cap}][fps<=60]/best*[height<={cap}]/best[height<={cap}][fps<=60]/best"
        )
    if p in ("twitch", "tiktok", "bitchute"):
        return f"best[height<={cap}][fps<=60]/best"
    high_res = cap > 1080
    no_vp9 = "[vcodec!*=vp9][vcodec!*=vp09]" if vp9_hwdec is False and high_res else ""
    never_av1 = "" if av1_allowed else "[vcodec!*=av01]"
    if not av1_allowed and not no_vp9:
        return (
            f"bestvideo[vcodec!*=av01][height<={cap}][fps<=60]+bestaudio"
            f"/best[vcodec!*=av01][height<={cap}]/best"
        )
    no_av1 = "[vcodec!*=av01]" if never_av1 or av1_hwdec is False else ""
    if no_av1 or no_vp9:
        excl = f"{no_av1}{no_vp9}"
        if high_res:
            # One grouped video branch: a >=1080p pick without the software-only
            # codecs, else the best <=1080p video in any allowed codec. Grouping
            # keeps the 1080p fallback when post_live splits video from audio, and
            # the >=1080 / >=720 floors stop a 360p H.264 rendition beating HD VP9/AV1.
            # Apply the same capped preference order to muxed fallbacks so a muxed
            # catalog neither downgrades to 360p nor bypasses the height cap.
            if av1_hwdec is False and not never_av1:
                return (
                    f"(bestvideo{excl}[height>=1080][height<={cap}][fps<=60]"
                    f"/bestvideo[vcodec!*=av01][height>=720][height<=1080][fps<=60]"
                    f"/bestvideo[height>=720][height<=1080][fps<=60]"
                    f"/bestvideo[vcodec!*=av01][height<=1080][fps<=60]"
                    f"/bestvideo[height<=1080][fps<=60])+bestaudio"
                    f"/best{excl}[height>=1080][height<={cap}][fps<=60]"
                    f"/best[vcodec!*=av01][height>=720][height<=1080][fps<=60]"
                    f"/best[height>=720][height<=1080][fps<=60]"
                    f"/best[vcodec!*=av01][height<=1080][fps<=60]"
                    f"/best[height<=1080][fps<=60]/best[height<={cap}]/best"
                )
            return (
                f"(bestvideo{excl}[height>=1080][height<={cap}][fps<=60]"
                f"/bestvideo{never_av1}[height<=1080][fps<=60])+bestaudio"
                f"/best{excl}[height>=1080][height<={cap}][fps<=60]"
                f"/best{never_av1}[height<=1080][fps<=60]/best[height<={cap}]/best"
            )
        # Prefer hardware-decodable VP9/H.264 over software AV1 even at <=1080p,
        # while keeping a >=720p floor so a 360p H.264 rendition never beats HD AV1
        # and keeping a capped any-codec muxed fallback before unrestricted /best.
        if cap >= 720:
            return (
                f"(bestvideo[vcodec!*=av01][height>=720][height<={cap}][fps<=60]"
                f"/bestvideo[height>=720][height<={cap}][fps<=60]"
                f"/bestvideo[vcodec!*=av01][height<={cap}][fps<=60]"
                f"/bestvideo[height<={cap}][fps<=60])+bestaudio"
                f"/best[vcodec!*=av01][height>=720][height<={cap}][fps<=60]"
                f"/best[height>=720][height<={cap}][fps<=60]"
                f"/best[vcodec!*=av01][height<={cap}][fps<=60]"
                f"/best[height<={cap}][fps<=60]/best[height<={cap}]/best"
            )
        return (
            f"(bestvideo[vcodec!*=av01][height<={cap}][fps<=60]"
            f"/bestvideo[height<={cap}][fps<=60])+bestaudio"
            f"/best[vcodec!*=av01][height<={cap}][fps<=60]"
            f"/best[height<={cap}][fps<=60]/best[height<={cap}]/best"
        )
    return f"bestvideo[height<={cap}][fps<=60]+bestaudio/best[height<={cap}]/best"


def youtube_progressive_startup_format(
    settings: dict[str, Any] | None,
    *,
    profile: dict[str, Any] | None = None,
) -> str:
    s = settings if isinstance(settings, dict) else {}
    mode = normalize_quality_mode(
        s.get("quality_mode") or runtime_config.snapshot().raw("RELAYTV_QUALITY_MODE")
    )
    cap = _target_cap(s, profile, mode)
    if cap <= 0:
        cap = 720
    arm_cap = _arm_default_quality_cap()
    machine = (platform.machine() or "").lower()
    if machine in ("aarch64", "arm64") or (
        isinstance(profile, dict)
        and str(profile.get("decode_profile") or "").strip().lower() == "arm_safe"
    ):
        cap = min(cap, arm_cap)
    return f"best*[height<={cap}][fps<=30][vcodec!=none][acodec!=none][vcodec^=avc1]/best*[height<={cap}][fps<=30][vcodec!=none][acodec!=none]/best[height<={cap}]/best"


def youtube_progressive_startup_candidates(
    settings: dict[str, Any] | None,
    *,
    profile: dict[str, Any] | None = None,
) -> list[str]:
    if pi4_auto_profile(settings, provider="youtube", profile=profile):
        cap = _target_cap(settings, profile, "auto_profile")
        return [
            _pi4_auto_format("youtube", cap, muxed_only=True),
            _pi4_auto_format("youtube", cap),
        ]
    strict = youtube_progressive_startup_format(settings, profile=profile)
    s = settings if isinstance(settings, dict) else {}
    mode = normalize_quality_mode(
        s.get("quality_mode") or runtime_config.snapshot().raw("RELAYTV_QUALITY_MODE")
    )
    cap = _target_cap(s, profile, mode)
    if cap <= 0:
        cap = 720
    arm_cap = _arm_default_quality_cap()
    machine = (platform.machine() or "").lower()
    if machine in ("aarch64", "arm64") or (
        isinstance(profile, dict)
        and str(profile.get("decode_profile") or "").strip().lower() == "arm_safe"
    ):
        cap = min(cap, arm_cap)
    return list(
        dict.fromkeys(
            [
                strict,
                f"best*[height<={cap}][vcodec!=none][acodec!=none]/best[height<={cap}]/best",
                f"best[height<={cap}]/best",
            ]
        )
    )


def youtube_progressive_startup_enabled(profile: dict[str, Any] | None = None) -> bool:
    env = os.getenv("RELAYTV_YOUTUBE_PROGRESSIVE_FIRST")
    if env is not None and str(env).strip() != "":
        return _env_bool("RELAYTV_YOUTUBE_PROGRESSIVE_FIRST", False)
    return False


def _arm_safe_if_needed(fmt: str, *, mode: str, cap: int) -> str:
    arch = (platform.machine() or "").lower()
    is_arm = arch in ("aarch64", "arm64")
    if not is_arm:
        return fmt
    if not _env_bool("RELAYTV_ARM_ENFORCE_SAFE_YTDL_FORMAT", False):
        return fmt

    arm_cap = _arm_default_quality_cap()
    safe_cap = min(arm_cap, cap) if cap > 0 else arm_cap
    safe_fmt = f"best[height<={safe_cap}][fps<=30][vcodec^=avc1]/best[height<={safe_cap}][fps<=30]/best[height<={safe_cap}]/best"
    low = (fmt or "").lower()
    heavy = ("bestvideo+" in low) or ("bestvideo[" in low) or (low == "bv*+ba/best")
    if mode == "auto_profile" or not low or heavy:
        return safe_fmt
    return fmt


def effective_ytdlp_format(
    settings: dict[str, Any] | None,
    *,
    provider: str = "other",
    profile: dict[str, Any] | None = None,
) -> str:
    s = settings if isinstance(settings, dict) else {}
    mode = _quality_mode(s)
    cap = _target_cap(s, profile, mode)

    explicit = _provider_specific_env(provider)
    if mode == "manual" and not explicit:
        explicit = (
            s.get("ytdlp_format") or runtime_config.snapshot().raw("YTDLP_FORMAT") or ""
        ).strip()

    # Older Pi 4 installs set the ARM muxed-only guard, limiting YouTube to
    # 360p. The Pi 4 selector enforces its own limits and supports split audio.
    if explicit:
        return explicit if _is_pi4(profile) else _arm_safe_if_needed(explicit, mode=mode, cap=cap)
    if _is_pi4(profile) and mode == "auto_profile":
        return _pi4_auto_format(provider, cap)

    out = _auto_provider_format(
        provider,
        cap,
        av1_allowed=_av1_allowed(profile),
        av1_hwdec=_verified_or(profile, "av1", _av1_hwdec(profile)),
        vp9_hwdec=_verified_or(profile, "vp9", None),
    )
    return _arm_safe_if_needed(out, mode=mode, cap=cap)
