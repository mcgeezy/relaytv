# SPDX-License-Identifier: GPL-3.0-only
"""RelayTV Qt shell prototype.

Runs a single Qt process that owns both:
- an embedded mpv playback surface
- a transparent WebEngine overlay
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import json
import locale
import os
import platform
from .config import (
    env_bool as _env_bool,
    env_choice as _env_choice,
    normalize_rtsp_transport as _normalize_rtsp_transport,
    server_port,
)
import re
import shlex
import signal
import socket
import sys
import time
from datetime import date, datetime
from urllib.parse import (
    parse_qsl,
    urlencode,
    urljoin,  # noqa: F401
    urlsplit,
    urlunsplit,
)

try:
    import qrcode
except Exception:
    qrcode = None

try:
    from . import state as app_state
except Exception:
    app_state = None

from . import cursor_policy, i18n
from .debug import get_logger
from .display_inhibit import DisplayInhibitor, playing_video
from .drm_qt import enabled as _drm_qt_mode
from .qt_control_ipc import QtControlSocketServer, control_socket_path
from .state_schema import StateSchemaError, decode_state_envelope
from .qt_shell_engine import (
    LibMpvEngine,
    MPV_LOG_MAX_BYTES as _MPV_LOG_MAX_BYTES,  # noqa: F401
    QtRuntimeController,
    StagedMpvOptions,
    SubprocessMpvEngine,
    atomic_write_json as _atomic_write_json,
    build_mpv_args as _engine_build_mpv_args,
    dedupe_mpv_args as _dedupe_mpv_args,  # noqa: F401
    ensure_private_log_file as _ensure_private_log_file,
    format_loadfile_opt as _mpv_format_loadfile_opt,  # noqa: F401
    has_opt as _has_opt,  # noqa: F401
    optional_bool as _optional_bool,  # noqa: F401
    optional_float as _optional_float,  # noqa: F401
    optional_int as _optional_int,  # noqa: F401
    truncate_mpv_log as _truncate_mpv_log,
)


logger = get_logger("qt_shell")


def _eprint(*a: object) -> None:
    logger.info(" ".join(str(part) for part in a))


def _append_env_flags(name: str, flags: list[str]) -> None:
    current = (os.getenv(name) or "").strip()
    try:
        parts = shlex.split(current) if current else []
    except Exception:
        parts = current.split() if current else []
    changed = False
    for flag in flags:
        if flag not in parts:
            parts.append(flag)
            changed = True
    if changed or not current:
        os.environ[name] = " ".join(parts).strip()


def _overlay_software_mode_enabled() -> bool:
    override = _env_choice("RELAYTV_QT_OVERLAY_SOFTWARE")
    if override is not None:
        return bool(override)
    qpa_platform = (os.getenv("QT_QPA_PLATFORM") or "").strip().lower()
    host_session = (
        (os.getenv("RELAYTV_HOST_SESSION_TYPE") or os.getenv("XDG_SESSION_TYPE") or "")
        .strip()
        .lower()
    )
    if _drm_qt_mode() or "wayland" in qpa_platform or host_session == "wayland":
        return True
    arch = (platform.machine() or "").strip().lower()
    return arch in ("aarch64", "arm64", "armv7l", "armv6l")


def _embedded_web_overlay_enabled() -> bool:
    if _drm_qt_mode():
        return True
    override = _env_choice("RELAYTV_QT_OVERLAY_ENABLED")
    if override is not None:
        return bool(override)
    return True


def _overlay_watchdog_enabled() -> bool:
    override = _env_choice("RELAYTV_QT_OVERLAY_WATCHDOG")
    if override is not None:
        return bool(override)
    return True


def _overlay_max_rss_mb() -> float:
    raw = (os.getenv("RELAYTV_QT_OVERLAY_MAX_RSS_MB") or "").strip()
    if not raw:
        return 600.0
    try:
        val = float(raw)
        return max(100.0, val)
    except Exception:
        return 600.0


def _overlay_watchdog_interval_ms() -> int:
    raw = (os.getenv("RELAYTV_QT_OVERLAY_WATCHDOG_INTERVAL_MS") or "").strip()
    if not raw:
        return 15000
    try:
        val = int(raw)
        return max(2000, val)
    except Exception:
        return 15000


def _libmpv_enabled() -> bool:
    if _drm_qt_mode():
        return True
    override = _env_choice("RELAYTV_QT_LIBMPV")
    if override is not None:
        return bool(override)
    arch = (platform.machine() or "").strip().lower()
    # ARM stays on the subprocess-mpv path: the QOpenGLWidget render loop
    # leaks one DRM sync_file fd per frame on Pi Mesa/XWayland stacks
    # (~60 fds/sec), exhausting the fd limit within minutes.
    return arch not in ("aarch64", "arm64", "armv7l", "armv6l")


def _native_overlay_toasts_enabled() -> bool:
    if _drm_qt_mode():
        return False
    override = _env_choice("RELAYTV_QT_NATIVE_TOASTS")
    if override is not None:
        return bool(override)
    return False


def _native_idle_overlay_enabled() -> bool:
    if _drm_qt_mode():
        return False
    override = _env_choice("RELAYTV_QT_NATIVE_IDLE")
    if override is not None:
        return bool(override)
    return False


def _native_overlay_toasts_use_toplevel(*, use_libmpv: bool) -> bool:
    override = _env_choice("RELAYTV_QT_NATIVE_TOASTS_TOPLEVEL")
    if override is not None:
        return bool(override)
    machine = (platform.machine() or "").strip().lower()
    return (not use_libmpv) and machine in ("aarch64", "arm64")


def _native_idle_overlay_use_toplevel(*, use_libmpv: bool) -> bool:
    override = _env_choice("RELAYTV_QT_NATIVE_IDLE_TOPLEVEL")
    if override is not None:
        return bool(override)
    machine = (platform.machine() or "").strip().lower()
    return (not use_libmpv) and machine in ("aarch64", "arm64")


def _prefer_wayland_window_flags(qpa_platform: str, host_session_type: str) -> bool:
    qpa = str(qpa_platform or "").strip().lower()
    host = str(host_session_type or "").strip().lower()
    if qpa and qpa not in ("xcb", "x11") and "wayland" in qpa:
        return True
    # XWayland on a Wayland host still needs regular top-level window semantics
    # for fullscreen idle/toast/overlay surfaces to stay visible above desktop.
    return host == "wayland"


def _cursor_autohide_enabled() -> bool:
    return _cursor_mode() == "autohide"


def _cursor_mode() -> str:
    return cursor_policy.cursor_mode()


def _cursor_autohide_timeout_ms(default: int = 3000) -> int:
    return cursor_policy.cursor_autohide_timeout_ms(default=default)


def _cursor_hidden_refresh_ms(default: int = 1000) -> int:
    return cursor_policy.cursor_hidden_refresh_ms(default=default)


# _CursorActivityFilter encodes QEvent.MouseMove as its numeric Qt event type.
_CURSOR_MOUSE_MOVE_REASON = "event:5"
_CURSOR_REHIDE_COOLDOWN_SEC = 0.250


def _split_env_args(name: str) -> list[str]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError as e:
        _eprint(f"{name} parse error: {e}; raw={raw!r}")
        return []


def _qt_runtime_status_file() -> str:
    return (os.getenv("RELAYTV_QT_RUNTIME_STATUS_FILE") or "/tmp/relaytv-qt-runtime.json").strip()


def _qt_runtime_control_file() -> str:
    return (
        os.getenv("RELAYTV_QT_RUNTIME_CONTROL_FILE") or "/tmp/relaytv-qt-runtime-control.json"
    ).strip()


def _native_toast_thumb_dir() -> str:
    return (
        os.getenv("RELAYTV_THUMB_DIR")
        or os.getenv("BRAVECAST_THUMB_DIR")
        or "/data/thumbs"
    ).strip()


def _libmpv_frame_interval_ms() -> tuple[bool, int]:
    raw = (os.getenv("RELAYTV_QT_LIBMPV_FRAME_MS") or "").strip()
    try:
        ms = max(10, int(float(raw or "16")))
    except Exception:
        ms = 16
    return bool(raw), ms


def _native_idle_qr_size(value: object, default: int = 168) -> int:
    try:
        size = int(float(value))
    except Exception:
        size = int(default)
    return max(96, min(280, size))


def _native_idle_qr_enabled(settings: object) -> bool:
    if not isinstance(settings, dict):
        return True
    return settings.get("idle_qr_enabled") is not False


def _pick_public_idle_qr_url(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    urls: list[str] = []
    for key in ("public_urls", "urls"):
        raw = payload.get(key)
        if isinstance(raw, list):
            urls.extend(str(v or "").strip() for v in raw)
    for url in urls:
        text = str(url or "").strip()
        lowered = text.lower()
        if not text:
            continue
        if "127.0.0.1" in lowered or "localhost" in lowered:
            continue
        if lowered.startswith(("http://", "https://")):
            return text
    return ""


def _derive_native_idle_public_ui_url(overlay_url: str) -> str:
    try:
        parsed = urlsplit(str(overlay_url or "").strip())
        scheme = parsed.scheme or "http"
        port = int(parsed.port or 8787)
    except Exception:
        scheme = "http"
        port = 8787
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            ip = str(probe.getsockname()[0] or "").strip()
        finally:
            probe.close()
        if ip and not ip.startswith("127."):
            return f"{scheme}://{ip}:{port}/ui"
    except Exception:
        pass
    try:
        for _family, _stype, _proto, _canon, sockaddr in socket.getaddrinfo(
            socket.gethostname(), None, socket.AF_INET
        ):
            ip = str((sockaddr or [""])[0] or "").strip()
            if ip and not ip.startswith("127."):
                return f"{scheme}://{ip}:{port}/ui"
    except Exception:
        pass
    return ""


def _native_idle_device_name() -> str:
    try:
        if app_state is not None and hasattr(app_state, "get_settings"):
            settings = app_state.get_settings() or {}
            name = str(settings.get("device_name") or "").strip()
            if name:
                return name
    except Exception:
        pass
    for env_name in ("RELAYTV_DEVICE_NAME", "BRAVECAST_DEVICE_NAME", "DEVICE_NAME"):
        try:
            name = str(os.getenv(env_name) or "").strip()
            if name:
                return name
        except Exception:
            pass
    try:
        return str(socket.gethostname() or "").strip()
    except Exception:
        return ""


def _native_idle_logo_path() -> str:
    explicit_banner = (os.getenv("RELAYTV_BANNER_PATH") or "").strip()
    if explicit_banner and os.path.exists(explicit_banner):
        return explicit_banner
    explicit = (os.getenv("RELAYTV_LOGO_IMAGE") or "").strip()
    if explicit and os.path.exists(explicit):
        return explicit
    module_banner_png = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "static", "brand", "banner.png")
    )
    module_banner = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "static", "brand", "banner.svg")
    )
    module_logo = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "static", "brand", "logo.svg")
    )
    for path in (
        module_banner_png,
        "/app/relaytv_app/static/brand/banner.png",
        "/data/assets/banner.png",
        module_banner,
        "/app/relaytv_app/static/brand/banner.svg",
        "/data/assets/banner.svg",
        module_logo,
        "/app/relaytv_app/static/brand/logo.svg",
        "/data/assets/logo.svg",
    ):
        if path and os.path.exists(path):
            return path
    return module_logo


# CLDR fallback tables used only when PySide6.QtCore (QLocale) is unavailable in
# pure-Python headless test environments. Never calls POSIX locale.setlocale().
_FALLBACK_WEEKDAYS_LONG: dict[str, tuple[str, ...]] = {
    "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    "de": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
    "es": ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"),
    "fr": ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"),
    "pt": (
        "segunda-feira",
        "terça-feira",
        "quarta-feira",
        "quinta-feira",
        "sexta-feira",
        "sábado",
        "domingo",
    ),
    "ja": ("月曜日", "火曜日", "水曜日", "木曜日", "金曜日", "土曜日", "日曜日"),
    "pl": ("poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela"),
    "ar": ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"),
    "he": ("יום שני", "יום שלישי", "יום רביעי", "יום חמישי", "יום שישי", "יום שבת", "יום ראשון"),
}

_FALLBACK_WEEKDAYS_SHORT: dict[str, tuple[str, ...]] = {
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "de": ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"),
    "es": ("lun", "mar", "mié", "jue", "vie", "sáb", "dom"),
    "fr": ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."),
    "pt": ("seg.", "ter.", "qua.", "qui.", "sex.", "sáb.", "dom."),
    "ja": ("月", "火", "水", "木", "金", "土", "日"),
    "pl": ("pon.", "wt.", "śr.", "czw.", "pt.", "sob.", "niedz."),
    "ar": ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"),
    "he": ("יום ב׳", "יום ג׳", "יום ד׳", "יום ה׳", "יום ו׳", "שבת", "יום א׳"),
}

_FALLBACK_MONTHS_LONG: dict[str, tuple[str, ...]] = {
    "en": (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ),
    "de": (
        "Januar",
        "Februar",
        "März",
        "April",
        "Mai",
        "Juni",
        "Juli",
        "August",
        "September",
        "Oktober",
        "November",
        "Dezember",
    ),
    "es": (
        "enero",
        "febrero",
        "marzo",
        "abril",
        "mayo",
        "junio",
        "julio",
        "agosto",
        "septiembre",
        "octubre",
        "noviembre",
        "diciembre",
    ),
    "fr": (
        "janvier",
        "février",
        "mars",
        "avril",
        "mai",
        "juin",
        "juillet",
        "août",
        "septembre",
        "octobre",
        "novembre",
        "décembre",
    ),
    "pt": (
        "janeiro",
        "fevereiro",
        "março",
        "abril",
        "maio",
        "junho",
        "julho",
        "agosto",
        "setembro",
        "outubro",
        "novembro",
        "dezembro",
    ),
    "pl": (
        "stycznia",
        "lutego",
        "marca",
        "kwietnia",
        "maja",
        "czerwca",
        "lipca",
        "sierpnia",
        "września",
        "października",
        "listopada",
        "grudnia",
    ),
    "ar": (
        "يناير",
        "فبراير",
        "مارس",
        "أبريل",
        "مايو",
        "يونيو",
        "يوليو",
        "أغسطس",
        "سبتمبر",
        "أكتوبر",
        "نوفمبر",
        "ديسمبر",
    ),
    "he": (
        "ינואר",
        "פברואר",
        "מרץ",
        "אפריל",
        "מאי",
        "יוני",
        "יולי",
        "אוגוסט",
        "ספטמבר",
        "אוקטובר",
        "נובמבר",
        "דצמבר",
    ),
}

_FALLBACK_AM_PM: dict[str, tuple[str, str]] = {
    "en": ("AM", "PM"),
    "de": ("AM", "PM"),
    "es": ("a. m.", "p. m."),
    "fr": ("AM", "PM"),
    "pt": ("AM", "PM"),
    "ja": ("午前", "午後"),
    "pl": ("AM", "PM"),
    "ar": ("ص", "م"),
    "he": ("לפנה״צ", "אחה״צ"),
}

_QT_HERO_DATE_PATTERNS: dict[str, str] = {
    "en": "dddd, MMMM d",
    "de": "dddd, d. MMMM",
    "es": "dddd, d 'de' MMMM",
    "fr": "dddd d MMMM",
    "pt": "dddd, d 'de' MMMM",
    "ja": "M月d日(dddd)",
    "pl": "dddd, d MMMM",
    "ar": "dddd، d MMMM",
    "he": "dddd, d בMMMM",
}

_AUTO_12H_REGIONS = frozenset({"US", "CA", "AU", "NZ", "PH", "EG", "SA", "CO", "MX"})


def _qt_locale_classes():
    """Return ``(QLocale, QDate, QTime)`` when PySide6 is installed, else ``None``."""
    try:
        from PySide6.QtCore import QDate, QLocale, QTime

        return QLocale, QDate, QTime
    except Exception:
        return None


def _resolve_native_tv_locale(settings_payload: object = None) -> str:
    """Resolve the active TV locale tag for Qt surfaces without touching POSIX locale."""
    raw: object = None
    if isinstance(settings_payload, dict) and "locale" in settings_payload:
        raw = settings_payload.get("locale")
    elif app_state is not None and hasattr(app_state, "get_settings"):
        try:
            current = app_state.get_settings() or {}
            raw = current.get("locale")
        except Exception:
            raw = None
    norm = i18n.normalize_locale(raw, allow_auto=True, default=i18n.AUTO_LOCALE)
    if not norm or norm == i18n.AUTO_LOCALE:
        return i18n.DEFAULT_LOCALE
    if norm == i18n.PSEUDO_LOCALE:
        return i18n.PSEUDO_LOCALE if i18n.pseudo_locale_enabled() else i18n.DEFAULT_LOCALE
    return norm


def _resolve_native_tv_clock_format(settings_payload: object = None) -> str:
    """Resolve the active TV clock format (``auto`` | ``12h`` | ``24h``)."""
    raw: object = None
    if isinstance(settings_payload, dict) and "clock_format" in settings_payload:
        raw = settings_payload.get("clock_format")
    elif app_state is not None and hasattr(app_state, "get_settings"):
        try:
            current = app_state.get_settings() or {}
            raw = current.get("clock_format")
        except Exception:
            raw = None
    return i18n.normalize_clock_format(raw)


def _qt_locale_identifier(locale_code: object) -> tuple[str, str, str]:
    """Return ``(qt_underscore_name, base_lang, region)`` for ``locale_code``."""
    norm = i18n.normalize_locale(locale_code, allow_auto=True, default=i18n.DEFAULT_LOCALE)
    if not norm or norm in (i18n.AUTO_LOCALE, i18n.PSEUDO_LOCALE):
        norm = i18n.DEFAULT_LOCALE
    parts = norm.split("-")
    base = parts[0].lower()
    region = ""
    for sub in parts[1:]:
        if len(sub) == 2 and sub.isalpha():
            region = sub.upper()
            break
        if len(sub) == 3 and sub.isdigit():
            region = sub
            break
    if norm == "en":
        return "en_US", "en", "US"
    return norm.replace("-", "_"), base, region


def _coerce_datetime_parts(value: object = None) -> tuple[int, int, int, int, int, int, int]:
    """Extract ``(year, month, day, hour, minute, second, weekday_mon0)``."""
    if value is None:
        st = time.localtime()
        return st.tm_year, st.tm_mon, st.tm_mday, st.tm_hour, st.tm_min, st.tm_sec, st.tm_wday
    if isinstance(value, time.struct_time):
        return (
            value.tm_year,
            value.tm_mon,
            value.tm_mday,
            value.tm_hour,
            value.tm_min,
            value.tm_sec,
            value.tm_wday,
        )
    if isinstance(value, datetime):
        return (
            value.year,
            value.month,
            value.day,
            value.hour,
            value.minute,
            value.second,
            value.weekday(),
        )
    if isinstance(value, date):
        return value.year, value.month, value.day, 0, 0, 0, value.weekday()
    parsed = datetime.fromisoformat(str(value).strip())
    return (
        parsed.year,
        parsed.month,
        parsed.day,
        parsed.hour,
        parsed.minute,
        parsed.second,
        parsed.weekday(),
    )


def _strip_qt_year_from_format(pattern: str) -> str:
    """Strip year tokens and adjacent punctuation from a Qt date format string."""
    cleaned = re.sub(r"\s*(?:'[^']*'\s*)?y+(?:\s*'[^']*')?\s*", " ", str(pattern or ""))
    cleaned = re.sub(r"^[,\s./-]+|[,\s./-]+$", "", cleaned)
    cleaned = re.sub(r",\s*,", ",", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip() or "dddd, MMMM d"


def native_qt_is_rtl(locale: object) -> bool:
    """Return True when ``locale`` requires right-to-left Qt layout direction."""
    norm = i18n.normalize_locale(locale, allow_auto=True, default=i18n.DEFAULT_LOCALE)
    if not norm or norm in (i18n.AUTO_LOCALE, i18n.PSEUDO_LOCALE):
        return False
    return i18n.is_rtl(norm)


def format_native_idle_clock(
    dt: object = None,
    *,
    locale: object = i18n.DEFAULT_LOCALE,
    clock_format: object = "auto",
) -> str:
    """Format the TV idle clock using ``QLocale`` (or pure-Python CLDR fallback)."""
    _year, _month, _day, hour, minute, second, _wday = _coerce_datetime_parts(dt)
    fmt = i18n.normalize_clock_format(clock_format)
    qt_name, base, region = _qt_locale_identifier(locale)

    qt_classes = _qt_locale_classes()
    if qt_classes is not None:
        QLocale, _QDate, QTime = qt_classes
        qloc = QLocale(qt_name)
        qtime = QTime(hour, minute, second)
        if fmt == "24h":
            return qloc.toString(qtime, "HH:mm")
        if fmt == "12h":
            return qloc.toString(qtime, "h:mm AP")
        short_fmt = getattr(QLocale.FormatType, "ShortFormat", getattr(QLocale, "ShortFormat", 1))
        rendered = qloc.toString(qtime, short_fmt)
        if base == "en" and region in ("", "US") and rendered.startswith("0"):
            rendered = rendered[1:]
        return rendered

    use_12h = fmt == "12h" or (
        fmt == "auto"
        and (
            (base == "en" and region in ("", "US", "CA", "AU", "NZ", "PH"))
            or base == "ar"
            or region in _AUTO_12H_REGIONS
        )
        and region != "GB"
    )
    if not use_12h:
        return f"{hour:02d}:{minute:02d}"

    h12 = (hour % 12) or 12
    am_text, pm_text = _FALLBACK_AM_PM.get(base, ("AM", "PM"))
    period = pm_text if hour >= 12 else am_text
    if base == "ja":
        return f"{period}{h12}:{minute:02d}"
    return f"{h12}:{minute:02d} {period}"


def format_native_idle_date(
    dt: object = None,
    *,
    locale: object = i18n.DEFAULT_LOCALE,
) -> str:
    """Format the TV idle hero date using ``QLocale`` (or pure-Python CLDR fallback)."""
    year, month, day, _hour, _minute, _second, wday = _coerce_datetime_parts(dt)
    norm = i18n.normalize_locale(locale, allow_auto=True, default=i18n.DEFAULT_LOCALE)
    is_pseudo = norm == i18n.PSEUDO_LOCALE
    qt_name, base, region = _qt_locale_identifier(locale)

    qt_classes = _qt_locale_classes()
    if qt_classes is not None and not is_pseudo:
        QLocale, QDate, _QTime = qt_classes
        qloc = QLocale(qt_name)
        qdate = QDate(year, month, day)
        if base == "en" and region == "GB":
            pattern = "dddd, d MMMM"
        elif base in _QT_HERO_DATE_PATTERNS:
            pattern = _QT_HERO_DATE_PATTERNS[base]
        else:
            long_fmt = getattr(QLocale.FormatType, "LongFormat", getattr(QLocale, "LongFormat", 0))
            pattern = _strip_qt_year_from_format(qloc.dateFormat(long_fmt))
        return qloc.toString(qdate, pattern)

    weekdays = _FALLBACK_WEEKDAYS_LONG.get(base, _FALLBACK_WEEKDAYS_LONG["en"])
    weekday_name = weekdays[wday % 7]
    if base == "ja":
        rendered = f"{month}月{day}日({weekday_name})"
    else:
        months = _FALLBACK_MONTHS_LONG.get(base, _FALLBACK_MONTHS_LONG["en"])
        month_name = months[(month - 1) % 12]
        if base == "de":
            rendered = f"{weekday_name}, {day}. {month_name}"
        elif base in ("es", "pt"):
            rendered = f"{weekday_name}, {day} de {month_name}"
        elif base == "fr":
            rendered = f"{weekday_name} {day} {month_name}"
        elif base == "pl" or (base == "en" and region == "GB"):
            rendered = f"{weekday_name}, {day} {month_name}"
        elif base == "ar":
            rendered = f"{weekday_name}، {day} {month_name}"
        elif base == "he":
            rendered = f"{weekday_name}, {day} ב{month_name}"
        else:
            rendered = f"{weekday_name}, {month_name} {day}"
    return i18n.pseudo_localize(rendered) if is_pseudo else rendered


def format_native_idle_weekday(
    value: object,
    *,
    locale: object = i18n.DEFAULT_LOCALE,
) -> str:
    """Format a forecast day header (short weekday) without ``strftime('%a')``."""
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return "--"
    try:
        year, month, day, _hour, _minute, _second, wday = _coerce_datetime_parts(value)
    except Exception:
        return "--"
    norm = i18n.normalize_locale(locale, allow_auto=True, default=i18n.DEFAULT_LOCALE)
    is_pseudo = norm == i18n.PSEUDO_LOCALE
    qt_name, base, _region = _qt_locale_identifier(locale)

    qt_classes = _qt_locale_classes()
    if qt_classes is not None and not is_pseudo:
        QLocale, QDate, _QTime = qt_classes
        qloc = QLocale(qt_name)
        qdate = QDate(year, month, day)
        short_fmt = getattr(QLocale.FormatType, "ShortFormat", getattr(QLocale, "ShortFormat", 1))
        day_name = qloc.dayName(qdate.dayOfWeek(), short_fmt)
        return day_name or "--"

    short_days = _FALLBACK_WEEKDAYS_SHORT.get(base, _FALLBACK_WEEKDAYS_SHORT["en"])
    label = short_days[wday % 7]
    return i18n.pseudo_localize(label) if is_pseudo else label


def _native_toast_image_fallback(
    locale: object = i18n.DEFAULT_LOCALE,
    *,
    allow_pseudo: bool | None = None,
) -> str:
    """Return localized fallback text for image-only native Qt toasts."""
    return i18n.t("tv.toast.image_fallback", locale=str(locale or "en"), allow_pseudo=allow_pseudo)


def _native_idle_weather_code_label(
    code: object,
    *,
    locale: object = i18n.DEFAULT_LOCALE,
    allow_pseudo: bool | None = None,
) -> str:
    loc = str(locale or i18n.DEFAULT_LOCALE)
    try:
        value = int(float(code))
    except Exception:
        return i18n.t("tv.weather.weather_unavailable", locale=loc, allow_pseudo=allow_pseudo)
    if value < 0:
        return i18n.t("tv.weather.weather_unavailable", locale=loc, allow_pseudo=allow_pseudo)
    if value == 0:
        key = "tv.weather.clear"
    elif value in (1, 2):
        key = "tv.weather.partly_cloudy"
    elif value == 3:
        key = "tv.weather.overcast"
    elif value in (45, 48):
        key = "tv.weather.fog"
    elif value in (51, 53, 55, 56, 57):
        key = "tv.weather.drizzle"
    elif value in (61, 63, 65, 80, 81, 82):
        key = "tv.weather.rain"
    elif value in (66, 67):
        key = "tv.weather.freezing_rain"
    elif value in (71, 73, 75, 77, 85, 86):
        key = "tv.weather.snow"
    elif value in (95, 96, 99):
        key = "tv.weather.thunderstorm"
    else:
        key = "tv.weather.mixed"
    return i18n.t(key, locale=loc, allow_pseudo=allow_pseudo)


def _native_idle_weather_url(settings_payload: object) -> str:
    settings = settings_payload if isinstance(settings_payload, dict) else {}
    weather = settings.get("weather") if isinstance(settings, dict) else {}
    weather = weather if isinstance(weather, dict) else {}
    try:
        lat = float(weather.get("latitude"))
    except Exception:
        lat = 40.7128
    try:
        lon = float(weather.get("longitude"))
    except Exception:
        lon = -74.0060
    units = (
        "celsius" if str(weather.get("units") or "").strip().lower() == "metric" else "fahrenheit"
    )
    wind_units = "kmh" if units == "celsius" else "mph"
    forecast_days = 7
    try:
        requested_days = int(weather.get("forecast_days") or 7)
        if requested_days in (1, 3, 7):
            forecast_days = requested_days
    except Exception:
        pass
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "current": "temperature_2m,weather_code,is_day,apparent_temperature,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max",
        "temperature_unit": units,
        "wind_speed_unit": wind_units,
        "forecast_days": str(forecast_days),
    }
    return "https://api.open-meteo.com/v1/forecast?" + urlencode(params)


def _native_idle_forecast_key(settings_payload: object) -> str:
    settings = settings_payload if isinstance(settings_payload, dict) else {}
    idle_panels = settings.get("idle_panels") if isinstance(settings, dict) else {}
    weather_panel = idle_panels.get("weather") if isinstance(idle_panels, dict) else {}
    weather = settings.get("weather") if isinstance(settings, dict) else {}
    weather = weather if isinstance(weather, dict) else {}
    enabled = bool(isinstance(weather_panel, dict) and weather_panel.get("enabled"))
    lat = str(weather.get("latitude", "40.7128")).strip()
    lon = str(weather.get("longitude", "-74.0060")).strip()
    units = str(weather.get("units") or "imperial").strip().lower()
    days = str(weather.get("forecast_days") or "7").strip()
    return f"{enabled}|{lat}|{lon}|{units}|{days}"


def _native_idle_weather_signature(settings_payload: object) -> str:
    settings = settings_payload if isinstance(settings_payload, dict) else {}
    locale = _resolve_native_tv_locale(settings)
    clock_format = _resolve_native_tv_clock_format(settings)
    return f"{_native_idle_forecast_key(settings)}|{locale}|{clock_format}"


def _native_idle_weather_layout(settings_payload: object) -> str:
    settings = settings_payload if isinstance(settings_payload, dict) else {}
    idle_panels = settings.get("idle_panels") if isinstance(settings, dict) else {}
    weather_panel = idle_panels.get("weather") if isinstance(idle_panels, dict) else {}
    layout = (
        str(weather_panel.get("layout") or "split").strip().lower()
        if isinstance(weather_panel, dict)
        else "split"
    )
    return layout if layout in ("split", "minimal") else "split"


def _effective_mpv_log_path() -> str:
    """The log mpv is actually writing, including an operator's override.

    _build_mpv_args suppresses its own --log-file when one arrives through
    RELAYTV_QT_SHELL_MPV_ARGS or MPV_ARGS, so rotating the default path would
    leave the real log growing unbounded for the life of the idle player.
    """
    explicit = (os.getenv("MPV_LOG_FILE") or "").strip()
    if explicit:
        return explicit
    for name in ("RELAYTV_QT_SHELL_MPV_ARGS", "MPV_ARGS"):
        parts = _split_env_args(name)
        for index, token in enumerate(parts):
            if token.startswith("--log-file="):
                value = token.split("=", 1)[1].strip()
                if value:
                    return value
            elif token == "--log-file" and index + 1 < len(parts):
                value = parts[index + 1].strip()
                if value:
                    return value
    return "/tmp/mpv.log"


_mpv_log_last_check = 0.0


def _rotate_mpv_log_if_needed(reopen) -> None:
    """Keep the log bounded for the life of the player, not just at launch.

    mpv runs with --idle=yes and is reused across loadfile commands, so a check
    that only happens when the process starts never runs again on a device that
    stays up for weeks — and /tmp is tmpfs. Removing the file is not enough
    either: mpv holds the descriptor and keeps writing at its old offset, so the
    log-file option is re-set afterwards to make it reopen.
    """
    global _mpv_log_last_check
    now = time.time()
    if (now - _mpv_log_last_check) < 60.0:
        return
    _mpv_log_last_check = now
    path = _effective_mpv_log_path()
    if not _truncate_mpv_log(path):
        return
    try:
        reopen(path)
    except Exception:
        pass


def _build_mpv_args(
    stream: str,
    wid: int,
    audio: str | None = None,
    start_pos: float | None = None,
    ipc_path: str | None = None,
    audio_device: str | None = None,
    sub_lang: str | None = None,
    audio_lang: str | None = None,
    volume: float | None = None,
    ytdl_enabled: bool = True,
    ytdl_path: str | None = None,
    ytdl_format: str | None = None,
    ytdl_raw_options: str | None = None,
    user_agent: str | None = None,
    referrer: str | None = None,
    *,
    sub_off: bool = False,
    mute: bool | None = None,
) -> list[str]:
    debug = _env_bool("MPV_DEBUG") or _env_bool("RELAYTV_DEBUG")
    extra = _split_env_args("RELAYTV_QT_SHELL_MPV_ARGS")
    if not extra:
        extra = _split_env_args("MPV_ARGS")
    qpa_platform = (os.getenv("QT_QPA_PLATFORM") or "").strip().lower()
    x11_bridge_mode = qpa_platform in ("xcb", "x11") or qpa_platform.startswith("xcb:")
    return _engine_build_mpv_args(
        stream,
        wid,
        audio=audio,
        start_pos=start_pos,
        ipc_path=ipc_path,
        audio_device=audio_device,
        sub_lang=sub_lang,
        sub_off=sub_off,
        audio_lang=audio_lang,
        volume=volume,
        mute=mute,
        ytdl_enabled=ytdl_enabled,
        ytdl_path=ytdl_path,
        ytdl_format=ytdl_format,
        ytdl_raw_options=ytdl_raw_options,
        user_agent=user_agent,
        referrer=referrer,
        extra=extra,
        debug=debug,
        x11_bridge_mode=x11_bridge_mode,
        arm_fast_profile=_env_bool("RELAYTV_ARM_FAST_PROFILE", False),
        machine=(platform.machine() or ""),
        demuxer_max_back_bytes=(os.getenv("RELAYTV_DEMUXER_MAX_BACK_BYTES") or "").strip() or None,
        rtsp_transport=_normalize_rtsp_transport(os.getenv("RELAYTV_RTSP_TRANSPORT")),
        log_file=_effective_mpv_log_path(),
    )


def _with_cache_buster(url: str) -> str:
    """Append/replace a timestamp query parameter to force a fresh overlay fetch."""
    u = (url or "").strip()
    if not u:
        return u
    try:
        parts = urlsplit(u)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        q["ts"] = str(int(time.time() * 1000))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))
    except Exception:
        return u


class _QtLibMpvPlayer(LibMpvEngine):
    def __init__(self, *, debug: bool = False) -> None:
        super().__init__(
            debug=debug,
            require_render_context=_drm_qt_mode(),
            on_rotate_log=_rotate_mpv_log_if_needed,
        )

    def _runtime_track_list(
        self, *, aid: int | None, path: str, read_node, refresh_sec: float | None = None,
        sid: object = None, playlist_pos: int | None = None,
    ) -> list[dict[str, object]] | None:
        if refresh_sec is None:
            refresh_sec = max(
                1.0, float(os.getenv("RELAYTV_QT_TRACKLIST_REFRESH_SEC", "5.0") or "5.0")
            )
        return super()._runtime_track_list(
            aid=aid, sid=sid, playlist_pos=playlist_pos,
            path=path,
            read_node=read_node,
            refresh_sec=refresh_sec,
        )

    def runtime_snapshot(self) -> dict[str, object]:
        if getattr(self, "_on_rotate_log", None) is None:
            _rotate_mpv_log_if_needed(
                lambda p: (_ensure_private_log_file(p), self.set_property("log-file", p))
            )
        return super().runtime_snapshot()

    def start(
        self,
        *,
        stream: str,
        audio: str | None,
        start_pos: float | None,
        ipc_path: str | None,
        audio_device: str | None,
        sub_lang: str | None,
        audio_lang: str | None = None,
        sub_off: bool = False,
        volume: float | None,
        ytdl_enabled: bool,
        ytdl_path: str | None,
        ytdl_format: str | None,
        ytdl_raw_options: str | None,
        user_agent: str | None,
        referrer: str | None,
    ) -> None:
        extra = _split_env_args("RELAYTV_QT_SHELL_MPV_ARGS")
        if not extra:
            extra = _split_env_args("MPV_ARGS")
        super().start(
            stream=stream,
            audio=audio,
            start_pos=start_pos,
            ipc_path=ipc_path,
            audio_device=audio_device,
            sub_lang=sub_lang,
            audio_lang=audio_lang,
            sub_off=sub_off,
            volume=volume,
            ytdl_enabled=ytdl_enabled,
            ytdl_path=ytdl_path,
            ytdl_format=ytdl_format,
            ytdl_raw_options=ytdl_raw_options,
            user_agent=user_agent,
            referrer=referrer,
            log_file=_effective_mpv_log_path(),
            extra_args=extra,
            demuxer_max_back_bytes=(os.getenv("RELAYTV_DEMUXER_MAX_BACK_BYTES") or "").strip()
            or None,
            rtsp_transport=_normalize_rtsp_transport(os.getenv("RELAYTV_RTSP_TRANSPORT")),
            arm_fast_profile=_env_bool("RELAYTV_ARM_FAST_PROFILE", False),
            machine=(platform.machine() or ""),
        )
        # Initial media is loaded after QOpenGLWidget.initializeGL() creates the
        # render context. Loading before that can leave libmpv playing audio
        # without selecting/painting the video track on some Qt/OpenGL stacks.

    def render_context_ready(self) -> bool:
        return super().render_context_ready()


def _parse_cli_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="RelayTV Qt shell (experimental)")
    ap.add_argument("--stream", default="")
    ap.add_argument("--audio", default="")
    ap.add_argument("--start", type=float, default=None)
    ap.add_argument("--ipc-path", default=os.getenv("MPV_IPC_PATH", "/tmp/mpv.sock"))
    ap.add_argument("--audio-device", default="")
    ap.add_argument("--sub-lang", default="")
    ap.add_argument("--audio-lang", default="")
    ap.add_argument("--volume", type=float, default=None)
    ap.add_argument("--ytdl-enabled", default="1")
    ap.add_argument("--ytdl-path", default="")
    ap.add_argument("--ytdl-format", default="")
    ap.add_argument("--ytdl-raw-options", default="")
    ap.add_argument("--user-agent", default="")
    ap.add_argument("--referrer", default="")
    ap.add_argument(
        "--overlay-url",
        default=os.getenv("RELAYTV_QT_OVERLAY_URL", "http://127.0.0.1:8787/x11/overlay"),
    )
    ap.add_argument("--window-title", default="RelayTV Qt Shell")
    ap.add_argument("--dismiss-url", default="")
    ap.add_argument("--dismiss-token-file", default="")
    ap.add_argument("--control-token-file", default="")
    args = ap.parse_args(argv)
    # Never derive a capability destination from the configurable WebEngine URL.
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/x11/overlay/dismiss", args.dismiss_url)
    port = int(match[1]) if match else 0
    if not 1 <= port <= 65535:
        port = server_port()
    base = f"http://127.0.0.1:{port}/x11/overlay"
    args.dismiss_url = f"{base}/dismiss"
    args.playback_controls_url = f"{base}/playback_controls"
    args.playback_control_url = f"{base}/playback_control"
    return args


def _cleanup_stale_runtime_files(*paths: str) -> None:
    for path in paths:
        if not path:
            continue
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass


def _use_toplevel_overlay(*, is_wayland: bool, use_libmpv: bool, debug: bool) -> bool:
    # EGLFS composites the video and transparent WebEngine child in one window.
    if _drm_qt_mode():
        return False
    overlay_toplevel_mode = (os.getenv("RELAYTV_QT_OVERLAY_TOPLEVEL") or "auto").strip().lower()
    force_toplevel = overlay_toplevel_mode in ("1", "true", "yes", "on")
    force_child = overlay_toplevel_mode in ("0", "false", "no", "off")
    use_toplevel_overlay = force_toplevel or (not force_child and not is_wayland)
    arch = (platform.machine() or "").strip().lower()
    libmpv_force_child_arch = arch in ("x86_64", "amd64")
    if (
        use_libmpv
        and libmpv_force_child_arch
        and use_toplevel_overlay
        and (not _env_bool("RELAYTV_QT_LIBMPV_TOPLEVEL_OVERLAY", False))
    ):
        use_toplevel_overlay = False
        if debug:
            _eprint(
                "qt-shell: libmpv forcing child overlay (set RELAYTV_QT_LIBMPV_TOPLEVEL_OVERLAY=1 to override)"
            )
    return use_toplevel_overlay


def _configure_toplevel_overlay_window(
    widget,
    *,
    qt_ns,
    use_wayland_window_flags: bool,
) -> None:
    flags = qt_ns.FramelessWindowHint | qt_ns.WindowStaysOnTopHint | qt_ns.WindowDoesNotAcceptFocus
    if use_wayland_window_flags:
        flags |= qt_ns.Window
    else:
        flags |= qt_ns.Tool | qt_ns.X11BypassWindowManagerHint
    widget.setWindowFlags(flags)
    widget.setAttribute(qt_ns.WA_ShowWithoutActivating, True)
    widget.setAttribute(qt_ns.WA_TranslucentBackground, True)
    if not use_wayland_window_flags:
        widget.setAttribute(qt_ns.WA_TransparentForMouseEvents, True)
        # The widget attribute alone does not pass clicks to other X11 windows.
        widget.setWindowFlags(flags | qt_ns.WindowTransparentForInput)


def _configure_web_overlay(overlay, *, qt_ns, child: bool, use_libmpv: bool, is_wayland: bool):
    if child:
        overlay.setAttribute(qt_ns.WA_AlwaysStackOnTop, True)
        # Only subprocess mpv embeds a native child. With libmpv the view,
        # video and dismiss button must share a single widget composition.
        if not use_libmpv:
            overlay.setAttribute(qt_ns.WA_NativeWindow, True)
    overlay.setAttribute(qt_ns.WA_TranslucentBackground, True)
    if not is_wayland:
        overlay.setAttribute(qt_ns.WA_TransparentForMouseEvents, True)
    overlay.setStyleSheet("background: transparent;")
    overlay.page().setBackgroundColor(qt_ns.transparent)


def _attach_overlay_lifecycle(
    *,
    overlay,
    overlay_url: str,
    overlay_health: dict[str, object],
    overlay_max_rss: float,
    overlay_watchdog_active: bool,
    overlay_watchdog_ms: int,
    debug: bool,
    layout_overlay,
    qt_timer_cls,
    qurl_cls,
):
    _overlay_failures = {"n": 0}
    _overlay_placeholder = {"active": False}
    _overlay_blank_html = (
        "<!doctype html><html><head><meta charset='utf-8'/>"
        "<style>html,body{margin:0;width:100%;height:100%;background:transparent;overflow:hidden;}</style>"
        "</head><body></body></html>"
    )

    def _load_overlay() -> None:
        _overlay_placeholder["active"] = False
        target = _with_cache_buster(overlay_url)
        if debug:
            _eprint(f"qt-shell overlay load: {target}")
        overlay.setUrl(qurl_cls(target))

    def _show_overlay_placeholder() -> None:
        _overlay_placeholder["active"] = True
        try:
            overlay.setHtml(_overlay_blank_html, qurl_cls("about:blank"))
        except Exception:
            pass

    def _on_overlay_load_finished(ok: bool) -> None:
        if _overlay_placeholder["active"]:
            # Ignore successful load signals from our temporary blank page.
            return
        if debug:
            try:
                _eprint(f"qt-shell overlay loadFinished ok={ok} url={overlay.url().toString()}")
            except Exception:
                _eprint(f"qt-shell overlay loadFinished ok={ok}")
        # Startup race guard: if RelayTV HTTP server is not ready yet, retry
        # loading the overlay page with bounded exponential backoff.
        if ok:
            _overlay_failures["n"] = 0
            overlay_health["load_failures"] = 0
            overlay_health["load_ok"] = True
            overlay_health["last_load_ts"] = time.time()
            try:
                overlay.show()
                overlay.raise_()
                layout_overlay()
            except Exception:
                pass
            return
        overlay_health["load_ok"] = False
        overlay_health["last_error_ts"] = time.time()
        _show_overlay_placeholder()
        _overlay_failures["n"] = min(8, int(_overlay_failures["n"]) + 1)
        overlay_health["load_failures"] = int(_overlay_failures["n"])
        delay_ms = min(5000, 250 * (2 ** _overlay_failures["n"]))
        if debug:
            _eprint(f"qt-shell overlay retry in {delay_ms}ms")
        qt_timer_cls.singleShot(delay_ms, _load_overlay)

    def _get_renderer_rss_mb() -> float:
        try:
            page = overlay.page() if overlay else None
            pid = page.renderProcessPid() if page else 0
            if pid <= 0:
                return 0.0
            with open(f"/proc/{pid}/statm", "r") as f:
                pages = int(f.read().split()[1])
                return (pages * os.sysconf("SC_PAGE_SIZE")) / (1024 * 1024)
        except Exception:
            return 0.0

    def _recycle_overlay(reason: str) -> None:
        overlay_health["load_ok"] = False
        overlay_health["last_error_ts"] = time.time()
        overlay_health["recycles"] = int(overlay_health.get("recycles") or 0) + 1
        overlay_health["last_recycle_ts"] = time.time()
        overlay_health["last_recycle_reason"] = reason
        _eprint(f"qt-shell: recycling web overlay ({reason})")
        try:
            page = overlay.page() if overlay else None
            pid = page.renderProcessPid() if page else 0
            if pid > 0:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        _show_overlay_placeholder()
        qt_timer_cls.singleShot(1000, _load_overlay)

    def _on_overlay_render_process_terminated(status: object, exit_code: int) -> None:
        _eprint(
            f"qt-shell: web overlay renderer terminated status={status} code={exit_code}; reloading"
        )
        now_err = time.time()
        overlay_health["load_ok"] = False
        overlay_health["last_error_ts"] = now_err
        overlay_health["last_recycle_ts"] = now_err
        overlay_health["last_recycle_reason"] = f"renderer_terminated:{status}:{exit_code}"
        _show_overlay_placeholder()
        qt_timer_cls.singleShot(1000, _load_overlay)

    try:
        overlay.renderProcessTerminated.connect(_on_overlay_render_process_terminated)
    except Exception:
        pass

    _watchdog_state = {
        "pending_ping": False,
        "ping_sent_ts": 0.0,
        "consecutive_timeouts": 0,
    }

    def _on_heartbeat_response(_result: object) -> None:
        _watchdog_state["pending_ping"] = False
        _watchdog_state["consecutive_timeouts"] = 0
        overlay_health["heartbeat_ok"] = True
        overlay_health["last_heartbeat_ts"] = time.time()

    def _check_overlay_watchdog() -> None:
        if not overlay or _overlay_placeholder["active"] or not overlay_health.get("load_ok"):
            return

        rss = _get_renderer_rss_mb()
        overlay_health["renderer_rss_mb"] = round(rss, 1)
        if overlay_max_rss > 0 and rss > overlay_max_rss:
            _recycle_overlay(f"RSS limit exceeded: {rss:.1f}MB > {overlay_max_rss:.1f}MB")
            return

        now = time.time()
        if _watchdog_state["pending_ping"]:
            if (now - _watchdog_state["ping_sent_ts"]) >= 15.0:
                _watchdog_state["consecutive_timeouts"] += 1
                overlay_health["heartbeat_ok"] = False
                _eprint(
                    f"qt-shell: web overlay heartbeat timeout (count={_watchdog_state['consecutive_timeouts']})"
                )
                if _watchdog_state["consecutive_timeouts"] >= 2:
                    _watchdog_state["pending_ping"] = False
                    _watchdog_state["consecutive_timeouts"] = 0
                    _recycle_overlay("renderer unresponsive to JavaScript heartbeat")
                    return

        if not _watchdog_state["pending_ping"]:
            _watchdog_state["pending_ping"] = True
            _watchdog_state["ping_sent_ts"] = now
            try:
                overlay.page().runJavaScript("Date.now()", _on_heartbeat_response)
            except Exception:
                _watchdog_state["pending_ping"] = False

    overlay_watchdog = None
    if overlay_watchdog_active:
        overlay_watchdog = qt_timer_cls()
        overlay_watchdog.setInterval(overlay_watchdog_ms)
        overlay_watchdog.timeout.connect(_check_overlay_watchdog)
        overlay_watchdog.start()

    overlay.loadFinished.connect(_on_overlay_load_finished)
    if debug:
        overlay.loadStarted.connect(lambda: _eprint("qt-shell overlay loadStarted"))
    return _load_overlay, overlay_watchdog


# Visibility and status are separate consumers of the same heartbeat.
_heartbeat_samples: ContextVar[dict | None] = ContextVar("heartbeat_samples", default=None)


def _runtime_sample(engine):
    samples = _heartbeat_samples.get()
    if samples is None:
        return engine.runtime_snapshot()
    if id(engine) not in samples:
        samples[id(engine)] = engine.runtime_snapshot()
    return samples[id(engine)]


def _publish_heartbeat(sync_visibility, write_status) -> None:
    token = _heartbeat_samples.set({})
    try:
        sync_visibility()
        write_status()
    finally:
        _heartbeat_samples.reset(token)


class _RuntimeStatusWriter:
    def __init__(self, path):
        self.path = path
        self.last_idle = None
        self.written_at = 0.0

    def write(self, payload):
        now = time.monotonic()
        idle = None
        if not any(payload.get(key) for key in (
            "mpv_runtime_playback_active", "mpv_runtime_stream_loaded", "mpv_runtime_path",
        )):
            idle = payload.copy()
            idle.pop("ts", None)
            # Three 300ms ticks keep even the 1s freshness window covered.
            if idle == self.last_idle and now - self.written_at < 0.85:
                return
        _atomic_write_json(self.path, payload)
        self.last_idle = idle
        self.written_at = now


def _libmpv_surface_active(snap: dict) -> bool:
    # Paused and loading streams can report core-idle while still owning the
    # surface. EOF or a cleared path ends that ownership.
    if snap.get("mpv_runtime_playback_active") is True:
        return True
    return bool(
        str(snap.get("mpv_runtime_path") or "").strip()
        and snap.get("mpv_runtime_eof_reached") is not True
        and (snap.get("mpv_runtime_stream_loaded") or snap.get("mpv_runtime_playback_started"))
    )


def _playback_surface_active(
    libmpv_player: _QtLibMpvPlayer | None,
    subprocess_engine: SubprocessMpvEngine | None,
) -> bool:
    if libmpv_player is not None:
        try:
            snap = _runtime_sample(libmpv_player)
            return isinstance(snap, dict) and _libmpv_surface_active(snap)
        except Exception:
            return False
    if subprocess_engine is None or not subprocess_engine.is_running():
        return False
    # mpv runs --idle=yes, so process liveness alone does not imply
    # active playback; consult the IPC snapshot when available.
    snap = _runtime_sample(subprocess_engine)
    if snap is None:
        return True
    if snap.get("mpv_runtime_playback_active") is True:
        return True
    path = str(snap.get("mpv_runtime_path") or "").strip()
    return bool(path) and snap.get("mpv_runtime_eof_reached") is not True


def _video_controls_eligible(sample):
    """A paused, loaded video can be core-idle. Loading and audio art cannot qualify."""
    paused = sample.get("mpv_runtime_paused") is True
    return bool(
        str(sample.get("mpv_runtime_path") or "").strip()
        and sample.get("mpv_runtime_initialized") is not False
        and sample.get("mpv_runtime_stream_loaded")
        and not sample.get("mpv_runtime_eof_reached")
        and not sample.get("mpv_runtime_error")
        and not sample.get("mpv_runtime_hang_recovered")
        and not sample.get("qt_native_idle_visible")
        and sample.get("alive") is not False
        and (paused or sample.get("mpv_runtime_playback_started"))
        and any(
            isinstance(track, dict) and track.get("type") == "video"
            and track.get("selected") and not track.get("albumart")
            for track in sample.get("mpv_runtime_track_list") or ()
        )
    )


def _attach_controls_clearance(controls, toast, overlay):
    def apply(pixels):
        if toast is not None:
            toast.set_controls_clearance(pixels)
        if overlay is not None:
            overlay.page().runJavaScript(f"window.relaySetControlsClearance?.({int(pixels)})")

    controls.clearance_changed.connect(apply)
    if overlay is not None:
        overlay.loadFinished.connect(
            lambda ok: ok and apply(controls.height() + controls.MARGIN if controls.isVisible() else 0)
        )


class _DismissDisplay:
    """Track the surfaces that can be dismissed without querying mpv on motion."""

    def __init__(self, *, drm_qt: bool, stream: str):
        self.drm_qt = drm_qt
        self.dashboard = _env_bool("RELAYTV_IDLE_DASHBOARD_ENABLED", True)
        self.playing = bool(stream)
        self.button = None
        self.controls = None
        self.video = False

    def bind_controls(self, controls):
        self.controls = controls
        self.button.clicked.connect(controls.hide)

    def eligible(self) -> bool:
        return not self.drm_qt or self.dashboard or self.playing

    def apply_settings(self, settings) -> None:
        enabled = settings.get("idle_dashboard_enabled", self.dashboard)
        if enabled and not self.dashboard:
            self.button.rearm()
        self.dashboard = enabled
        locale = _resolve_native_tv_locale(settings)
        self.button.set_locale(locale)
        if self.controls is not None:
            self.controls.set_locale(locale)
        if not self.eligible():
            self.button.hide()

    def stream_loaded(self) -> None:
        if self.controls is not None:
            self.video = False
            self.controls.hide()
        self.playing = True
        if self.button is not None:
            self.button.rearm()

    def sample(self, payload) -> None:
        if self.controls is not None:
            self.video = _video_controls_eligible(payload)
            if not self.video or not self.button.available():
                self.controls.hide()
            self.controls.sample(payload)
        if not self.drm_qt or self.button is None or "mpv_runtime_playback_active" not in payload:
            return
        active = _libmpv_surface_active(payload)
        if active and not self.playing:
            self.button.rearm()
        self.playing = active
        if not self.eligible() and self.button.isVisible():
            self.button.hide()

    def sync_stack(self) -> None:
        if self.button is not None:
            self.button.sync_stack()
        if self.controls is not None:
            self.controls.sync_stack()


def _watch_display_settings(watcher, apply) -> None:
    """Read the shell's local settings without modifying the server's state store."""
    path = os.path.abspath(app_state._state_path(app_state.SETTINGS_STATE_FILE))
    directory = os.path.dirname(path)

    def refresh(*_args):
        # Atomic replacements remove the file watch. Only watch the whole
        # directory while waiting for the first settings file to appear.
        if path not in watcher.files():
            if directory not in watcher.directories():
                watcher.addPath(directory)
            if not watcher.addPath(path):
                return
        if directory in watcher.directories():
            watcher.removePath(directory)
        try:
            with open(path, encoding="utf-8") as source:
                settings = decode_state_envelope("settings", json.load(source)).payload
        except (OSError, ValueError, StateSchemaError):
            return
        apply(settings)

    watcher.fileChanged.connect(refresh)
    watcher.directoryChanged.connect(refresh)
    refresh()


def _make_overlay_stack(
    *, win, video_widget, overlay, overlay_win, overlay_parent_is_main_window,
    native_idle_host, native_idle_toplevel, native_toast_host, native_toast_toplevel,
    dismiss,
):
    last_rect = None

    def _nudge_overlay_stack() -> None:
        try:
            if overlay_win is not None:
                overlay_win.raise_()
            elif overlay is not None:
                overlay.raise_()
            if native_toast_host is not None:
                native_toast_host.raise_()
            if native_idle_host is not None and native_idle_host.isVisible():
                native_idle_host.raise_()
        except RuntimeError:
            # The renderer may be recycling during a periodic repair.
            pass
        finally:
            dismiss.sync_stack()

    def _layout_overlay() -> None:
        nonlocal last_rect
        if overlay_win is not None:
            rect = win.frameGeometry()
            if last_rect != rect:
                overlay_win.setGeometry(rect)
                last_rect = rect
            target = overlay_win.rect()
        else:
            target = win.rect() if overlay_parent_is_main_window else video_widget.rect()
            if overlay is not None:
                overlay.setGeometry(target)
        if native_toast_host is not None:
            native_toast_host.setGeometry(win.frameGeometry() if native_toast_toplevel else target)
        if native_idle_host is not None:
            native_idle_host.setGeometry(win.frameGeometry() if native_idle_toplevel else win.rect())
        _nudge_overlay_stack()

    return _layout_overlay, _nudge_overlay_stack


def _setup_cursor_management(
    *,
    app,
    win,
    video_widget,
    overlay_win,
    overlay,
    native_idle_host,
    native_toast_host,
    headless_qpa: bool,
    qpa_platform: str,
    is_wayland: bool,
    layout_overlay,
    qt_ns,
    qapp_cls,
    qgui_cls,
    qcursor_cls,
    qwidget_cls,
    qtimer_cls,
    resize_filter_cls,
    cursor_filter_cls,
    dismiss_button=None,
    controls=None,
    use_libmpv: bool = True,
) -> dict[str, object]:
    cursor_mode = _cursor_mode()
    cursor_management_enabled = not headless_qpa
    cursor_persistent_hidden = cursor_management_enabled and cursor_mode == "hidden"
    cursor_autohide_enabled = cursor_management_enabled and cursor_mode == "autohide"
    cursor_autohide_timeout_ms = _cursor_autohide_timeout_ms()
    cursor_hidden_refresh_ms = _cursor_hidden_refresh_ms()
    blank = qcursor_cls(qt_ns.BlankCursor) if cursor_persistent_hidden or cursor_autohide_enabled else None
    debug = _env_bool("RELAYTV_QT_CURSOR_DEBUG", False)
    last_hide = 0.0
    cursor_hidden = False
    cursor_hide_timer = None
    cursor_force_hide_timer = None
    cursor_sweep_timer = None
    cursor_force_hide_remaining = 0
    pointer_timer = None
    pointer_position = None
    closed = False

    def _cursor_debug(msg: str) -> None:
        if debug:
            _eprint(f"qt-shell cursor: {msg}")

    _cursor_debug(
        "startup "
        f"mode={cursor_mode} enabled={cursor_management_enabled} "
        f"timeout_ms={cursor_autohide_timeout_ms} refresh_ms={cursor_hidden_refresh_ms} "
        f"headless={headless_qpa} qpa={qpa_platform or 'default'}"
    )

    def _set_mouse_tracking(widget) -> None:
        if widget is None:
            return
        try:
            widget.setMouseTracking(True)
        except Exception:
            pass

    def _live_cursor_widgets() -> list:
        # Queried on demand: holding our own references would keep every
        # ephemeral toast/weather widget's wrapper alive forever.
        QApplication = qapp_cls
        try:
            return list(QApplication.allWidgets())
        except Exception:
            return []

    def _live_cursor_windows(widgets: list) -> list[tuple[object, str]]:
        out: list[tuple[object, str]] = []
        seen: set[int] = set()
        for widget in widgets:
            try:
                handle = widget.windowHandle()
            except Exception:
                handle = None
            if handle is None:
                continue
            try:
                hid = id(handle)
            except Exception:
                continue
            if hid in seen:
                continue
            seen.add(hid)
            label = f"{widget.__class__.__name__}:{widget.objectName() or '-'}" if debug else ""
            out.append((handle, label))
        try:
            for handle in qgui_cls.topLevelWindows():
                try:
                    hid = id(handle)
                except Exception:
                    continue
                if hid in seen:
                    continue
                seen.add(hid)
                out.append((handle, "top-level"))
            _cursor_debug(f"live-window-scan count={len(out)}")
        except Exception as exc:
            _cursor_debug(f"live-window-scan-failed err={exc!r}")
        return out

    def _blank_on_top() -> bool:
        current = qapp_cls.overrideCursor()
        return current is not None and current.shape() == qt_ns.BlankCursor

    def _set_app_blank_cursor() -> None:
        nonlocal cursor_hidden
        if not cursor_hidden:
            app.setOverrideCursor(blank)
            cursor_hidden = True
        elif _blank_on_top():
            app.changeOverrideCursor(blank)

    def _restore_app_cursor() -> None:
        nonlocal cursor_hidden
        if cursor_hidden and _blank_on_top():
            app.restoreOverrideCursor()
            cursor_hidden = False

    def _sweep_persistent_cursor(reason: str) -> int:
        # Only permanent hiding needs to overwrite individual native cursors.
        # Autohide uses the application override so widget cursors survive intact.
        widgets = _live_cursor_widgets()
        for widget in widgets:
            try:
                widget.setCursor(blank)
            except Exception as exc:
                _cursor_debug(f"set-blank-cursor-failed reason={reason} err={exc!r}")
        for window, owner in _live_cursor_windows(widgets):
            try:
                window.setCursor(blank)
            except Exception as exc:
                _cursor_debug(f"set-blank-window-cursor-failed reason={reason} owner={owner} err={exc!r}")
        return len(widgets)

    def _show_cursor(reason: str = "activity") -> None:
        nonlocal cursor_force_hide_remaining
        if closed or not cursor_management_enabled:
            return
        if cursor_persistent_hidden:
            _hide_cursor(reason=f"activity:{reason}")
            return
        cursor_force_hide_remaining = 0
        if cursor_force_hide_timer is not None:
            cursor_force_hide_timer.stop()
        _restore_app_cursor()
        if dismiss_button is not None and not dismiss_button.isVisible():
            dismiss_button.reveal()
            if overlay is not None and dismiss_button.isWindow() and dismiss_button.isVisible():
                cursor_filter.watch_windows(dismiss_button)
        if controls is not None and not controls.isVisible():
            controls.reveal()
            if overlay is not None and controls.isWindow() and controls.isVisible():
                cursor_filter.watch_windows(controls)
        _restart_timeout()

    def _restart_timeout():
        if closed or cursor_hide_timer is None:
            return
        timeout = cursor_autohide_timeout_ms
        if controls is not None and controls.isVisible():
            timeout = controls.activity_timeout(timeout, qcursor_cls.pos())
        if timeout:
            cursor_hide_timer.start(timeout)
        else:
            cursor_hide_timer.stop()

    def _on_input(event):
        if closed or controls is None or not controls.isVisible():
            return False
        from PySide6.QtCore import QEvent

        if event.type() == QEvent.KeyPress:
            if event.key() == qt_ns.Key_Escape and controls.drawer_kind:
                controls.close_drawer()
                return True
            return False
        point = event.globalPosition().toPoint()
        if controls.rect().contains(controls.mapFromGlobal(point)):
            _restart_timeout()
        elif event.type() == QEvent.MouseButtonPress:
            controls.close_drawer()
        return False

    def _hide_cursor(reason: str = "timer") -> None:
        nonlocal cursor_force_hide_remaining, last_hide
        if closed or not cursor_management_enabled:
            return
        if controls is not None:
            if reason == "timer" and controls.slider.isSliderDown():
                return
            controls.hide()
        if dismiss_button is not None:
            dismiss_button.hide()
        if cursor_mode == "visible":
            return
        if (
            cursor_persistent_hidden
            and cursor_hidden
            and reason == _CURSOR_MOUSE_MOVE_REASON
            and time.monotonic() - last_hide < _CURSOR_REHIDE_COOLDOWN_SEC
        ):
            return
        _set_app_blank_cursor()
        if cursor_persistent_hidden:
            count = _sweep_persistent_cursor(reason)
            _cursor_debug(f"hide reason={reason} widgets={count}")
            last_hide = time.monotonic()
        if cursor_force_hide_timer is not None and reason != "refresh":
            cursor_force_hide_remaining = 8
            cursor_force_hide_timer.start()

    def _force_hide_refresh() -> None:
        nonlocal cursor_force_hide_remaining
        if closed or cursor_force_hide_remaining <= 0:
            return
        cursor_force_hide_remaining -= 1
        _hide_cursor(reason="refresh")
        if cursor_force_hide_remaining <= 0:
            cursor_force_hide_timer.stop()

    def _foreground() -> bool:
        return not closed and win.isVisible() and not win.isMinimized() and win.isActiveWindow()

    def _reset_pointer() -> None:
        nonlocal pointer_position
        if pointer_timer is not None:
            pointer_position = qcursor_cls.pos() if _foreground() else None

    def _sample_pointer() -> None:
        # Some X servers deliver motion exclusively to mpv's native child.
        previous = pointer_position
        _reset_pointer()
        if pointer_position is None:
            pointer_timer.stop()
        elif (
            previous is not None
            and previous != pointer_position
            and win.frameGeometry().contains(pointer_position)
        ):
            _show_cursor("x11-motion")

    def _layout() -> None:
        layout_overlay()
        if pointer_timer is not None:
            _reset_pointer()
            if pointer_position is None:
                pointer_timer.stop()
            else:
                pointer_timer.start()

    def _shutdown() -> None:
        nonlocal closed
        closed = True
        if controls is not None:
            controls.hide()
        for timer in (cursor_hide_timer, cursor_force_hide_timer, cursor_sweep_timer, pointer_timer):
            if timer is not None:
                timer.stop()
        if cursor_filter is not None and overlay is None:
            app.removeEventFilter(cursor_filter)
        _restore_app_cursor()

    resize_filter = resize_filter_cls(_layout, parent=win)
    video_widget.installEventFilter(resize_filter)
    win.installEventFilter(resize_filter)
    for widget in (
        win, video_widget, overlay, overlay_win, native_idle_host, native_toast_host, dismiss_button, controls,
    ):
        _set_mouse_tracking(widget)
    cursor_filter = None
    if cursor_management_enabled:
        if not cursor_persistent_hidden:
            cursor_hide_timer = qtimer_cls(win)
            cursor_hide_timer.setSingleShot(True)
            cursor_hide_timer.timeout.connect(lambda: _hide_cursor(reason="timer"))
            if not use_libmpv and not is_wayland:
                pointer_timer = qtimer_cls(win)
                pointer_timer.setInterval(120)
                pointer_timer.timeout.connect(_sample_pointer)
        if cursor_autohide_enabled and is_wayland:
            cursor_force_hide_timer = qtimer_cls(win)
            cursor_force_hide_timer.setInterval(750)
            cursor_force_hide_timer.timeout.connect(_force_hide_refresh)
        if controls is not None:
            controls.interaction_changed.connect(_restart_timeout)
        cursor_filter = cursor_filter_cls(
            persistent_hidden=cursor_persistent_hidden,
            on_hide=_hide_cursor,
            on_show=_show_cursor,
            on_synthetic_move=_reset_pointer,
            on_input=_on_input if controls is not None else None,
            parent=win,
        )
        if overlay is None:
            app.installEventFilter(cursor_filter)
        else:
            # WebEngine needs the window-level equivalent (see watch_windows).
            qtimer_cls.singleShot(
                0, lambda: cursor_filter.watch_windows(
                    win, video_widget, overlay_win, overlay, native_toast_host, native_idle_host, controls,
                ),
            )
        if cursor_persistent_hidden:
            cursor_sweep_timer = qtimer_cls(win)
            cursor_sweep_timer.setInterval(cursor_hidden_refresh_ms)
            cursor_sweep_timer.timeout.connect(lambda: _hide_cursor(reason="sweep"))
            cursor_sweep_timer.start()

    return {
        "enabled": cursor_management_enabled,
        "hide_cursor": _hide_cursor,
        "resize_filter": resize_filter,
        "cursor_filter": cursor_filter,
        "shutdown": _shutdown,
        "pointer_timer": pointer_timer,
        "timers": (cursor_hide_timer, cursor_force_hide_timer, cursor_sweep_timer),
    }


@contextmanager
def _install_shutdown_signals(on_shutdown, *, notifier_cls, timer_cls):
    """Run ``on_shutdown`` from the Qt event loop on SIGTERM/SIGINT.

    Shutdown takes the control socket queue lock and frees GL resources, so it
    must never run inside a signal handler that may have interrupted either.
    Restore the previous handlers and wakeup fd before closing the sockets.
    """
    signals = (signal.SIGTERM, signal.SIGINT)
    received: list[int] = []

    def _record(signum, _frame=None) -> None:
        received.append(int(signum))

    with ExitStack() as stack:
        try:
            rsock, wsock = socket.socketpair()
            stack.callback(rsock.close)
            stack.callback(wsock.close)
            rsock.setblocking(False)
            wsock.setblocking(False)
            previous_fd = signal.set_wakeup_fd(wsock.fileno(), warn_on_full_buffer=False)
            stack.callback(signal.set_wakeup_fd, previous_fd)
            notifier = notifier_cls(rsock.fileno(), notifier_cls.Type.Read)

            def _on_wakeup(*_a) -> None:
                # Entering Python here also runs any pending _record handler.
                try:
                    data = rsock.recv(4096)
                except OSError:
                    data = b""
                if received or any(int(sig) in data for sig in signals):
                    received.clear()
                    on_shutdown()

            notifier.activated.connect(_on_wakeup)
            stack.callback(notifier.setEnabled, False)
            source = notifier
        except Exception as exc:
            logger.warning("qt_shell_signal_wakeup_unavailable error=%s", exc)
            stack.close()
            # Fallback: the handler only records; a timer acts on it in the loop.
            timer = timer_cls()

            def _poll() -> None:
                if received:
                    received.clear()
                    on_shutdown()

            timer.timeout.connect(_poll)
            timer.start(200)
            stack.callback(timer.stop)
            source = timer
        for sig in signals:
            previous = signal.signal(sig, _record)
            stack.callback(signal.signal, sig, previous)
        yield source


def _make_idle_visibility_sync(native_idle_host, native_toast_host, playback_active):
    """Share one transition guard across startup, control events and heartbeats."""
    last_idle_active: bool | None = None

    def _sync_idle_visibility() -> None:
        nonlocal last_idle_active
        if native_idle_host is None:
            return
        idle_active = not playback_active()
        if idle_active == last_idle_active:
            # A standalone window can be closed independently of playback.
            if native_idle_host.isVisible() != idle_active:
                native_idle_host.set_idle_active(idle_active)
            return
        if idle_active and native_toast_host is not None:
            native_toast_host.clear_all()
        native_idle_host.set_idle_active(idle_active)
        last_idle_active = idle_active

    return _sync_idle_visibility


def _make_socket_control_dispatcher(
    runtime_controller: QtRuntimeController,
    *,
    sync_idle_visibility,
    write_runtime_status,
    native_idle_host=None,
):
    """Build the socket control dispatch handler with guarded post-hooks.

    Post-hooks run after the command has already mutated the engine; errors in
    UI/status bookkeeping must never turn a successful ack into ``ok=False``.
    """

    def _dispatch_socket_control(payload: dict[str, object]) -> dict[str, object]:
        # Already on the Qt thread. This UI-only notification must leave
        # the playback command acknowledgement and visibility state alone.
        if payload.get("action") == "refresh_idle_settings":
            if native_idle_host is not None and native_idle_host.isVisible():
                native_idle_host.refresh_settings()
            return {"ok": True}
        ack = runtime_controller.handle_control_request(payload)
        try:
            sync_idle_visibility()
        except Exception as exc:
            logger.warning("qt_shell_socket_post_sync_idle_failed error=%s", exc)
        try:
            write_runtime_status()
        except Exception as exc:
            logger.warning("qt_shell_socket_post_write_status_failed error=%s", exc)
        return ack

    return _dispatch_socket_control


def _build_runtime_status_payload(
    *,
    runtime_control_file: str,
    control_state: dict[str, object],
    overlay_health: dict[str, object],
    overlay,
    native_idle_host,
    libmpv_player: _QtLibMpvPlayer | None,
    subprocess_engine: SubprocessMpvEngine | None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "runtime": "qt_shell_native",
        "alive": True,
        "qt_shell_pid": os.getpid(),
        "ts": time.time(),
        "control_file": runtime_control_file,
        "playback_instance": control_state.get("playback_instance"),
        "last_control_action": str(control_state.get("last_action") or ""),
        "last_control_request_id": str(control_state.get("last_request_id") or ""),
        "last_control_handled": control_state.get("last_handled"),
        "last_control_ok": control_state.get("last_ok"),
        "last_control_error": str(control_state.get("last_error") or ""),
        "qt_overlay_enabled": bool(overlay_health.get("enabled")),
        "qt_overlay_software_mode": bool(overlay_health.get("software_mode")),
        "qt_overlay_load_ok": overlay_health.get("load_ok"),
        "qt_overlay_load_failures": int(overlay_health.get("load_failures") or 0),
        "qt_overlay_last_load_ts": float(overlay_health.get("last_load_ts") or 0.0),
        "qt_overlay_last_error_ts": float(overlay_health.get("last_error_ts") or 0.0),
        "qt_overlay_watchdog_enabled": bool(overlay_health.get("watchdog_enabled")),
        "qt_overlay_heartbeat_ok": overlay_health.get("heartbeat_ok"),
        "qt_overlay_recycles": int(overlay_health.get("recycles") or 0),
        "qt_overlay_last_recycle_ts": float(overlay_health.get("last_recycle_ts") or 0.0),
        "qt_overlay_last_recycle_reason": str(overlay_health.get("last_recycle_reason") or ""),
        "qt_overlay_renderer_rss_mb": float(overlay_health.get("renderer_rss_mb") or 0.0),
        "qt_overlay_visible": bool(overlay is not None and overlay.isVisible()),
        "qt_native_idle_enabled": bool(native_idle_host is not None),
        "qt_native_idle_visible": bool(
            native_idle_host is not None and native_idle_host.isVisible()
        ),
    }
    if libmpv_player is not None:
        payload.update(_runtime_sample(libmpv_player))
    elif subprocess_engine is not None:
        if subprocess_engine.is_running():
            snap = _runtime_sample(subprocess_engine)
            if snap is not None:
                payload.update(snap)
            else:
                # IPC can lag during mpv startup; keep the conservative
                # "active" claim so launch isn't misread as idle.
                payload.update(
                    {
                        "mpv_runtime_initialized": True,
                        "mpv_runtime_playback_active": True,
                        "mpv_runtime_sample_detail": "subprocess_runtime_no_native_snapshot",
                    }
                )
        else:
            # A hang-killed mpv must not read as an idle (explicitly ended)
            # player, or auto-next would advance past the failed item.
            payload.update(subprocess_engine.hang_snapshot() or subprocess_engine.idle_snapshot())
    return payload


def _subprocess_engine_tick(subprocess_engine: SubprocessMpvEngine | None) -> bool:
    """Run the subprocess mpv watchdog; return True when the shell should quit.

    An mpv that exits on its own ends the shell, as before. An mpv the hang
    watchdog killed does not: the shell stays up to report the hang and to
    take the recovery ``load_stream``.
    """
    if subprocess_engine is None:
        return False
    try:
        subprocess_engine.check_ipc_health()
    except Exception as exc:
        logger.warning("qt_shell_mpv_hang_watchdog_failed error=%s", exc)
    return subprocess_engine.exited()


class _DrmQtRenderWatchdog:
    """Keep an advancing mpv clock from masking a stalled Qt render loop."""

    def __init__(self, player: _QtLibMpvPlayer, widget) -> None:
        self.player = player
        self.widget = widget
        self._had_video = False
        self._had_stream = False
        self._last_frame = None
        self._since = 0.0
        self._position = 0.0

    def check(self, snapshot: dict[str, object]) -> str:
        if self.widget.render_failed:
            return "OpenGL video surface failed to initialize or paint"
        if not self.widget.isValid():
            return "Qt OpenGL widget is invalid"
        if not self.player.render_context_ready():
            return "libmpv render context unavailable"
        # A stopped libmpv VO sends no further frames. Repaint the backing
        # framebuffer once so hiding the dashboard cannot reveal the last video.
        repaint = False
        if "mpv_runtime_playback_active" in snapshot:
            loaded = _libmpv_surface_active(snapshot)
            repaint = self._had_stream and not loaded
            self._had_stream = loaded
        if "mpv_runtime_current_vo" in snapshot:
            active = bool(snapshot["mpv_runtime_current_vo"])
            repaint |= self._had_video and not active
            self._had_video = active
        if repaint:
            self.widget.update()
        snapshot["mpv_runtime_rendered_frames"] = self.player.rendered_frames
        position = _optional_float(snapshot.get("mpv_runtime_time_pos"))
        if not playing_video(snapshot) or position is None:
            self._last_frame = None
            return ""
        frame = (snapshot.get("mpv_runtime_path"), self.player.rendered_frames)
        now = time.monotonic()
        if frame != self._last_frame or position < self._position:
            self._last_frame = frame
            self._since = now
            self._position = position
        else:
            # Recover a missed update callback without polling the FBO at idle.
            self.widget.update()
            if now - self._since >= 5.0 and position > self._position:
                return "video clock advanced without a rendered frame for 5s"
        return ""


def _screen_mode(window) -> str:
    screen = window.screen()
    if screen is None:
        return ""
    size = screen.size()
    ratio = screen.devicePixelRatio()
    return f"{round(size.width() * ratio)}x{round(size.height() * ratio)}"


def main(argv: list[str] | None = None) -> int:
    if __name__ == "__main__":
        sys.modules.setdefault("relaytv_app.qt_shell_app", sys.modules[__name__])
    argv = list(sys.argv[1:] if argv is None else argv)
    args = _parse_cli_args(argv)
    debug = _env_bool("RELAYTV_DEBUG") or _env_bool("MPV_DEBUG")
    qpa_platform = (os.getenv("QT_QPA_PLATFORM") or "").strip().lower()
    drm_qt = _drm_qt_mode()
    if drm_qt and qpa_platform.partition(":")[0] != "eglfs":
        _eprint("qt-shell drm-qt requires QT_QPA_PLATFORM=eglfs")
        return 2
    headless_qpa = qpa_platform in ("offscreen", "vnc", "minimal")
    overlay_enabled = _embedded_web_overlay_enabled()
    if headless_qpa and not _env_bool("RELAYTV_QT_OVERLAY_HEADLESS", False):
        overlay_enabled = False
    overlay_software_mode = overlay_enabled and _overlay_software_mode_enabled()
    if overlay_software_mode:
        _append_env_flags(
            "QTWEBENGINE_CHROMIUM_FLAGS",
            [
                "--disable-gpu",
                "--disable-gpu-compositing",
                "--disable-gpu-rasterization",
                "--disable-zero-copy",
            ],
        )

    try:
        from PySide6.QtCore import (
            QFileSystemWatcher,
            QObject,
            QProcess,
            QSocketNotifier,
            QTimer,
            Qt,
            QUrl,
            Signal,
        )
        from PySide6.QtGui import QCursor, QGuiApplication
        from PySide6.QtWidgets import QApplication, QMainWindow, QWidget
        from .qt_shell_widgets import (
            _CursorActivityFilter,
            _DismissButton,
            _PlaybackControlsBar,
            _LibMpvVideoWidget,
            _NativeIdleLayer,
            _NativeToastLayer,
            _ResizeFilter,
        )
    except Exception as e:
        _eprint("RelayTV Qt shell requires PySide6.")
        _eprint("Install with: pip install 'relaytv[qt]' or pip install PySide6")
        _eprint("Error:", e)
        return 2

    QWebEngineView = None
    QWebEngineProfile = None
    QWebEngineSettings = None
    if overlay_enabled:
        try:
            from PySide6.QtWebEngineWidgets import QWebEngineView  # type: ignore[assignment]
            from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEngineSettings  # type: ignore[assignment]
        except Exception as e:
            if drm_qt:
                _eprint("qt-shell drm-qt requires QtWebEngine:", e)
                return 2
            _eprint("qt-shell: disabling overlay; QtWebEngine unavailable:", e)
            overlay_enabled = False

    app = QApplication([sys.argv[0]])
    # QApplication adopts the user's locale; libmpv refuses a non-C LC_NUMERIC.
    locale.setlocale(locale.LC_NUMERIC, "C")

    win = QMainWindow()
    win.setWindowTitle(args.window_title)
    win.setWindowFlags(Qt.FramelessWindowHint)

    native_toasts_enabled = (not headless_qpa) and _native_overlay_toasts_enabled()
    native_idle_enabled = (
        (not headless_qpa) and _native_idle_overlay_enabled() and (not overlay_enabled)
    )

    use_libmpv = _libmpv_enabled() and (not headless_qpa)
    libmpv_player: _QtLibMpvPlayer | None = None
    subprocess_engine: SubprocessMpvEngine | None = None

    stream = (args.stream or "").strip()
    ipc_path = (args.ipc_path or "").strip()
    runtime_status_file = _qt_runtime_status_file()
    status_writer = _RuntimeStatusWriter(runtime_status_file)
    runtime_control_file = _qt_runtime_control_file()
    _cleanup_stale_runtime_files(
        ipc_path,
        runtime_status_file,
        runtime_control_file,
        control_socket_path(runtime_control_file),
    )

    if use_libmpv:
        try:
            libmpv_player = _QtLibMpvPlayer(debug=debug)
            libmpv_player.start(
                stream=stream,
                audio=((args.audio or "").strip() or None),
                start_pos=args.start,
                ipc_path=(ipc_path or None),
                audio_device=((args.audio_device or "").strip() or None),
                sub_lang=((args.sub_lang or "").strip() or None),
                audio_lang=((args.audio_lang or "").strip() or None),
                volume=args.volume,
                ytdl_enabled=(
                    (args.ytdl_enabled or "1").strip().lower() in ("1", "true", "yes", "on")
                ),
                ytdl_path=((args.ytdl_path or "").strip() or None),
                ytdl_format=((args.ytdl_format or "").strip() or None),
                ytdl_raw_options=((args.ytdl_raw_options or "").strip() or None),
                user_agent=((args.user_agent or "").strip() or None),
                referrer=((args.referrer or "").strip() or None),
            )
            if debug:
                _eprint("qt-shell libmpv engine active")
            video_widget: QWidget = _LibMpvVideoWidget(win, libmpv_player)
        except Exception as exc:
            if libmpv_player is not None:
                libmpv_player.terminate()
            if drm_qt:
                _eprint(f"qt-shell drm-qt requires embedded libmpv: {exc}")
                return 3
            _eprint(f"qt-shell libmpv disabled, falling back to mpv subprocess: {exc}")
            use_libmpv = False
            libmpv_player = None
    if not use_libmpv:
        video_widget = QWidget(win)
        video_widget.setObjectName("video-surface")
        video_widget.setStyleSheet("background: #000;")
        # mpv --wid embedding on X11/XWayland needs a native child window ID.
        try:
            video_widget.setAttribute(Qt.WA_NativeWindow, True)
        except Exception:
            pass

    win.setCentralWidget(video_widget)

    host_session_type = (
        (os.getenv("RELAYTV_HOST_SESSION_TYPE") or os.getenv("XDG_SESSION_TYPE") or "")
        .strip()
        .lower()
    )
    if qpa_platform in ("xcb", "x11") or qpa_platform.startswith("xcb:"):
        is_wayland = False
    elif qpa_platform:
        is_wayland = "wayland" in qpa_platform
    else:
        is_wayland = host_session_type == "wayland"
    use_wayland_window_flags = _prefer_wayland_window_flags(qpa_platform, host_session_type)
    use_toplevel_overlay = _use_toplevel_overlay(
        is_wayland=is_wayland, use_libmpv=use_libmpv, debug=debug
    )

    overlay_win: QMainWindow | None = None
    overlay: QWebEngineView | None = None
    native_toast_host: _NativeToastLayer | None = None
    native_idle_host: _NativeIdleLayer | None = None
    overlay_watchdog_active = overlay_enabled and _overlay_watchdog_enabled()
    overlay_max_rss = _overlay_max_rss_mb()
    overlay_watchdog_ms = _overlay_watchdog_interval_ms()
    overlay_health: dict[str, object] = {
        "enabled": bool(overlay_enabled),
        "software_mode": bool(overlay_software_mode),
        "load_ok": None,
        "load_failures": 0,
        "last_load_ts": 0.0,
        "last_error_ts": 0.0,
        "watchdog_enabled": bool(overlay_watchdog_active),
        "heartbeat_ok": None,
        "last_heartbeat_ts": 0.0,
        "recycles": 0,
        "last_recycle_ts": 0.0,
        "last_recycle_reason": "",
        "renderer_rss_mb": 0.0,
    }
    native_toast_toplevel = False
    native_idle_toplevel = False
    overlay_parent_is_main_window = False
    overlay_raise_timer = None
    overlay_watchdog_timer = None
    dismiss = _DismissDisplay(drm_qt=drm_qt, stream=stream)

    if overlay_enabled:
        if debug:
            mode = "toplevel" if use_toplevel_overlay else "child"
            render_mode = "software" if overlay_software_mode else "default"
            _eprint(
                f"qt-shell overlay mode={mode} render={render_mode} session={host_session_type or 'unknown'} qpa={qpa_platform or 'default'}"
            )

        if use_toplevel_overlay:
            overlay_win = QMainWindow()
            overlay_win.setWindowTitle("RelayTV Qt Overlay")
            _configure_toplevel_overlay_window(
                overlay_win,
                qt_ns=Qt,
                use_wayland_window_flags=use_wayland_window_flags,
            )
            overlay = QWebEngineView(overlay_win)  # type: ignore[operator]
        else:
            parent_widget = win if is_wayland else video_widget
            overlay_parent_is_main_window = bool(parent_widget is win)
            overlay = QWebEngineView(parent_widget)  # type: ignore[operator]
            overlay.setGeometry(win.rect() if overlay_parent_is_main_window else video_widget.rect())

        _configure_web_overlay(
            overlay, qt_ns=Qt, child=overlay_win is None, use_libmpv=use_libmpv, is_wayland=is_wayland,
        )
        try:
            prof = overlay.page().profile()
            prof.setHttpCacheType(QWebEngineProfile.NoCache)  # type: ignore[union-attr]
            prof.setPersistentCookiesPolicy(QWebEngineProfile.NoPersistentCookies)  # type: ignore[union-attr]
        except Exception:
            pass
        try:
            settings = overlay.settings()
            settings.setAttribute(QWebEngineSettings.JavascriptEnabled, True)  # type: ignore[union-attr]
            settings.setAttribute(QWebEngineSettings.LocalStorageEnabled, False)  # type: ignore[union-attr]
            settings.setAttribute(QWebEngineSettings.ErrorPageEnabled, False)  # type: ignore[union-attr]
        except Exception:
            pass

        if overlay_win is not None:
            overlay_win.setCentralWidget(overlay)

    if native_toasts_enabled:
        native_toast_toplevel = overlay_win is None and _native_overlay_toasts_use_toplevel(
            use_libmpv=use_libmpv
        )
        toast_parent = (
            None
            if native_toast_toplevel
            else (
                overlay_win
                if overlay_win is not None
                else (win if overlay_parent_is_main_window else video_widget)
            )
        )
        native_toast_host = _NativeToastLayer(
            toast_parent, overlay_url=args.overlay_url, on_raised=dismiss.sync_stack,
        )
        if native_toast_toplevel:
            _configure_toplevel_overlay_window(
                native_toast_host,
                qt_ns=Qt,
                use_wayland_window_flags=use_wayland_window_flags,
            )
        native_toast_host.hide()

    if native_idle_enabled:
        native_idle_toplevel = _native_idle_overlay_use_toplevel(use_libmpv=use_libmpv)
        idle_parent = None if native_idle_toplevel else win
        native_idle_host = _NativeIdleLayer(
            idle_parent,
            overlay_url=args.overlay_url,
            on_raised=dismiss.sync_stack,
            on_locale_changed=(
                native_toast_host.set_locale if native_toast_host is not None else None
            ),
        )
        if native_idle_toplevel:
            _configure_toplevel_overlay_window(
                native_idle_host,
                qt_ns=Qt,
                use_wayland_window_flags=use_wayland_window_flags,
            )
        native_idle_host.hide()

    if not headless_qpa and cursor_policy.dismiss_button_enabled():
        tool_window = (
            not drm_qt and not is_wayland
            and (not use_libmpv or overlay_win is not None or native_idle_toplevel)
        )
        dismiss.button = _DismissButton(
            win, tool_window=tool_window, use_wayland_window_flags=use_wayland_window_flags,
            url=args.dismiss_url, token_file=args.dismiss_token_file, eligible=dismiss.eligible,
            gl_overlay=bool(not tool_window and overlay is not None and overlay_win is None),
        )
        if args.control_token_file:
            controls = _PlaybackControlsBar(
                win, tool_window=tool_window, use_wayland_window_flags=use_wayland_window_flags,
                snapshot_url=args.playback_controls_url, action_url=args.playback_control_url,
                token_file=args.control_token_file,
                eligible=lambda: dismiss.video and dismiss.button.available(),
            )
            dismiss.bind_controls(controls)
            _attach_controls_clearance(controls, native_toast_host, overlay)
        if app_state is not None:
            settings_watcher = QFileSystemWatcher(win)
            _watch_display_settings(settings_watcher, dismiss.apply_settings)

    _sync_idle_visibility = _make_idle_visibility_sync(
        native_idle_host,
        native_toast_host,
        lambda: _playback_surface_active(libmpv_player, subprocess_engine),
    )

    _layout_overlay, _nudge_overlay_stack = _make_overlay_stack(
        win=win, video_widget=video_widget, overlay=overlay, overlay_win=overlay_win,
        overlay_parent_is_main_window=overlay_parent_is_main_window,
        native_idle_host=native_idle_host, native_idle_toplevel=native_idle_toplevel,
        native_toast_host=native_toast_host, native_toast_toplevel=native_toast_toplevel,
        dismiss=dismiss,
    )
    if overlay is not None:
        load_overlay_fn, overlay_watchdog_timer = _attach_overlay_lifecycle(
            overlay=overlay, overlay_url=args.overlay_url, overlay_health=overlay_health,
            overlay_max_rss=overlay_max_rss, overlay_watchdog_active=overlay_watchdog_active,
            overlay_watchdog_ms=overlay_watchdog_ms, debug=debug, layout_overlay=_layout_overlay,
            qt_timer_cls=QTimer, qurl_cls=QUrl,
        )

    cursor_state = _setup_cursor_management(
        app=app,
        win=win,
        video_widget=video_widget,
        overlay_win=overlay_win,
        overlay=overlay,
        native_idle_host=native_idle_host,
        native_toast_host=native_toast_host,
        headless_qpa=headless_qpa,
        qpa_platform=qpa_platform,
        is_wayland=is_wayland,
        layout_overlay=_layout_overlay,
        qt_ns=Qt,
        qapp_cls=QApplication,
        qgui_cls=QGuiApplication,
        qcursor_cls=QCursor,
        qwidget_cls=QWidget,
        qtimer_cls=QTimer,
        resize_filter_cls=_ResizeFilter,
        cursor_filter_cls=_CursorActivityFilter,
        dismiss_button=dismiss.button,
        controls=dismiss.controls,
        use_libmpv=use_libmpv,
    )

    if cursor_state["enabled"]:
        cursor_state["hide_cursor"](reason="startup")
    if headless_qpa:
        win.resize(1280, 720)
        win.show()
    else:
        win.showFullScreen()
        try:
            win.raise_()
            win.activateWindow()
        except Exception:
            pass
        if overlay_win is not None:
            try:
                if is_wayland and win.windowHandle() and overlay_win.windowHandle():
                    overlay_win.windowHandle().setTransientParent(win.windowHandle())
                    overlay_win.setScreen(win.windowHandle().screen())
            except Exception:
                pass
            overlay_win.showFullScreen()
            try:
                overlay_win.raise_()
            except Exception:
                pass
    if overlay is not None and overlay_win is None:
        overlay.show()
        overlay.raise_()
    if overlay is not None:
        QTimer.singleShot(0, load_overlay_fn)
    _layout_overlay()
    _sync_idle_visibility()
    if overlay is not None and (not headless_qpa):
        try:
            overlay_raise_timer = QTimer()
            overlay_raise_timer.setInterval(900)
            overlay_raise_timer.timeout.connect(_nudge_overlay_stack)
            overlay_raise_timer.start()
        except Exception:
            overlay_raise_timer = None
    try:
        # Ensure native widgets are realized/mapped before passing --wid to mpv.
        app.processEvents()
    except Exception:
        pass

    # winId() creates a native child as a side effect. libmpv renders into a
    # QOpenGLWidget FBO and must stay in Qt's composition, not a native window.
    wid = 0 if use_libmpv else int(video_widget.winId())

    render_watchdog = None
    if drm_qt:
        # Even the idle shell accepts load_stream via IPC. Verify GL before
        # opening the control socket or publishing the first healthy snapshot.
        render_watchdog = _DrmQtRenderWatchdog(libmpv_player, video_widget)
        if error := render_watchdog.check({}):
            _eprint(f"qt-shell drm-qt: {error}")
            video_widget.release_render_context()
            libmpv_player.terminate()
            return 3

    if use_libmpv and libmpv_player is not None and stream:
        initial_load_attempts = 0

        def _load_initial_libmpv_stream() -> None:
            nonlocal initial_load_attempts
            initial_load_attempts += 1
            try:
                if not libmpv_player.render_context_ready():
                    if initial_load_attempts < 80:
                        QTimer.singleShot(50, _load_initial_libmpv_stream)
                        return
                    raise RuntimeError("libmpv render context not ready")
                libmpv_player.load_stream(stream, args.audio or None, args.start)
                _sync_idle_visibility()
                _nudge_overlay_stack()
            except Exception as exc:
                _eprint(f"qt-shell libmpv initial load failed: {exc}")
                if drm_qt:
                    app.exit(3)

        QTimer.singleShot(0, _load_initial_libmpv_stream)

    if not use_libmpv:
        subproc_extra = _split_env_args("RELAYTV_QT_SHELL_MPV_ARGS")
        if not subproc_extra:
            subproc_extra = _split_env_args("MPV_ARGS")
        x11_bridge_mode = qpa_platform in ("xcb", "x11") or qpa_platform.startswith("xcb:")
        subproc_staged = StagedMpvOptions(
            volume=args.volume,
            audio_device=((args.audio_device or "").strip() or None),
            audio_lang=((args.audio_lang or "").strip() or None),
            sub_lang=((args.sub_lang or "").strip() or None),
            user_agent=((args.user_agent or "").strip() or None),
            referrer=((args.referrer or "").strip() or None),
            ytdl_enabled=((args.ytdl_enabled or "1").strip().lower() in ("1", "true", "yes", "on")),
            ytdl_path=((args.ytdl_path or "").strip() or None),
            ytdl_format=((args.ytdl_format or "").strip() or None),
            ytdl_raw_options=((args.ytdl_raw_options or "").strip() or None),
            log_file=_effective_mpv_log_path(),
        )
        subprocess_engine = SubprocessMpvEngine(
            wid=wid,
            ipc_path=ipc_path,
            staged=subproc_staged,
            extra_args=subproc_extra,
            debug=debug,
            x11_bridge_mode=x11_bridge_mode,
            arm_fast_profile=_env_bool("RELAYTV_ARM_FAST_PROFILE", False),
            machine=(platform.machine() or ""),
            demuxer_max_back_bytes=(os.getenv("RELAYTV_DEMUXER_MAX_BACK_BYTES") or "").strip()
            or None,
            rtsp_transport=_normalize_rtsp_transport(os.getenv("RELAYTV_RTSP_TRANSPORT")),
            log_file=_effective_mpv_log_path(),
            track_list_refresh_sec=max(
                1.0, float(os.getenv("RELAYTV_QT_TRACKLIST_REFRESH_SEC", "5.0") or "5.0")
            ),
            on_process_events=app.processEvents,
            on_rotate_log=_rotate_mpv_log_if_needed,
        )
        if stream:
            try:
                subprocess_engine.spawn(stream, (args.audio or None), args.start)
            except Exception as e:
                _eprint("Failed to start embedded mpv:", e)
                return 3

    inhibitor = None
    if not headless_qpa and not drm_qt:
        helper = QProcess(app)
        helper.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedErrorChannel)
        inhibitor = DisplayInhibitor(helper)

    control_socket_server: QtControlSocketServer | None = None
    control_socket_bridge = None
    shutting_down = False

    def _shutdown(*_a):
        nonlocal shutting_down, inhibitor
        if shutting_down:
            return
        shutting_down = True
        timer.stop()
        if cursor_state["enabled"]:
            cursor_state["shutdown"]()
        if inhibitor is not None:
            try:
                inhibitor.shutdown()
            except Exception:
                pass
            inhibitor = None
        try:
            if control_socket_server is not None:
                control_socket_server.stop()
        except Exception:
            pass
        try:
            if subprocess_engine is not None:
                subprocess_engine.terminate()
        except Exception:
            pass
        try:
            # The render context must be freed, with GL current, before mpv.
            release = getattr(video_widget, "release_render_context", None)
            if callable(release):
                release()
        except Exception:
            pass
        try:
            if libmpv_player is not None:
                libmpv_player.terminate()
        except Exception:
            pass
        app.quit()

    active_engine = libmpv_player if libmpv_player is not None else subprocess_engine
    assert active_engine is not None

    def _on_stream_loaded() -> None:
        dismiss.stream_loaded()
        _sync_idle_visibility()
        _nudge_overlay_stack()

    runtime_controller = QtRuntimeController(
        control_file=runtime_control_file,
        engine=active_engine,
        on_overlay_toast=(native_toast_host.show_toast if native_toast_host is not None else None),
        on_stream_loaded=_on_stream_loaded,
    )
    control_state = runtime_controller.control_state

    def _handle_runtime_control() -> bool:
        return not shutting_down and runtime_controller.handle_control_file()

    def _write_runtime_status() -> None:
        if shutting_down or not (runtime_status_file or inhibitor or render_watchdog or dismiss.controls):
            return
        payload = _build_runtime_status_payload(
            runtime_control_file=runtime_control_file,
            control_state=control_state,
            overlay_health=overlay_health,
            overlay=overlay,
            native_idle_host=native_idle_host,
            libmpv_player=libmpv_player,
            subprocess_engine=subprocess_engine,
        )
        payload["qt_screen_mode"] = _screen_mode(win) if drm_qt else ""
        dismiss.sample(payload)
        if render_watchdog is not None and (error := render_watchdog.check(payload)):
            _eprint(f"qt-shell drm-qt: {error}")
            app.exit(3)
            return
        if inhibitor is not None:
            inhibitor.update(payload)
        if runtime_status_file:
            status_writer.write(payload)

    if runtime_control_file:
        try:
            dispatch_socket_control = _make_socket_control_dispatcher(
                runtime_controller,
                sync_idle_visibility=_sync_idle_visibility,
                write_runtime_status=_write_runtime_status,
                native_idle_host=native_idle_host,
            )

            schedule_main_thread = None
            try:
                class _ControlSocketBridge(QObject):
                    wake = Signal()

                control_socket_bridge = _ControlSocketBridge()
                queued_conn = getattr(Qt, "QueuedConnection", None)
                if queued_conn is None:
                    raise RuntimeError("Qt.QueuedConnection unavailable")
                control_socket_bridge.wake.connect(
                    lambda: (
                        control_socket_server.drain_pending()
                        if control_socket_server is not None
                        else 0
                    ),
                    queued_conn,
                )
                schedule_main_thread = lambda _fn: control_socket_bridge.wake.emit()  # noqa: E731
            except Exception as bridge_exc:
                control_socket_bridge = None
                schedule_main_thread = None
                if debug:
                    _eprint(
                        "qt-shell control socket wake bridge unavailable, "
                        f"using control file fallback: {bridge_exc}"
                    )

            if schedule_main_thread is not None:
                control_socket_server = QtControlSocketServer(
                    control_file=runtime_control_file,
                    dispatch_fn=dispatch_socket_control,
                    schedule_main_thread=schedule_main_thread,
                )
                control_socket_server.start()
        except Exception as exc:
            if debug:
                _eprint(f"qt-shell control socket unavailable, using control file fallback: {exc}")
            if control_socket_server is not None:
                try:
                    control_socket_server.stop()
                except Exception:
                    pass
            control_socket_server = None

    control_watcher: QFileSystemWatcher | None = None
    if runtime_control_file:
        try:
            control_dir = os.path.dirname(os.path.abspath(runtime_control_file)) or "."
            os.makedirs(control_dir, exist_ok=True)
            control_watcher = QFileSystemWatcher()
            control_watcher.addPath(control_dir)
            if os.path.exists(runtime_control_file):
                control_watcher.addPath(runtime_control_file)

            def _on_control_fs_event(_path: str = "") -> None:
                if (
                    control_watcher is not None
                    and runtime_control_file
                    and os.path.exists(runtime_control_file)
                ):
                    try:
                        if runtime_control_file not in control_watcher.files():
                            control_watcher.addPath(runtime_control_file)
                    except Exception:
                        pass
                if _handle_runtime_control():
                    _sync_idle_visibility()
                    _write_runtime_status()

            control_watcher.directoryChanged.connect(_on_control_fs_event)
            control_watcher.fileChanged.connect(_on_control_fs_event)
        except Exception as exc:
            if debug:
                _eprint(f"qt-shell control watcher unavailable, falling back to timer: {exc}")
            control_watcher = None

    timer = QTimer()

    def _heartbeat() -> None:
        if _subprocess_engine_tick(subprocess_engine):
            app.quit()
        _handle_runtime_control()
        _publish_heartbeat(_sync_idle_visibility, _write_runtime_status)

    timer.timeout.connect(_heartbeat)
    timer.start(300)

    with _install_shutdown_signals(_shutdown, notifier_cls=QSocketNotifier, timer_cls=QTimer):
        try:
            rc = app.exec()
        finally:
            _cleanup_stale_runtime_files(runtime_status_file)
            _shutdown()
    _ = (
        overlay_raise_timer,
        overlay_watchdog_timer,
        cursor_state,
        control_socket_server,
        control_socket_bridge,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
