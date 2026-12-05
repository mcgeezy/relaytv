# SPDX-License-Identifier: GPL-3.0-only
"""RelayTV Qt shell prototype.

Runs a single Qt process that owns both:
- an embedded mpv playback surface
- a transparent WebEngine overlay
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import platform
from .config import (
    env_bool as _env_bool,
    env_choice as _env_choice,
    normalize_rtsp_transport as _normalize_rtsp_transport,
)
import re
import shlex
import signal
import socket
import sys
import time
from datetime import date, datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

try:
    import qrcode
except Exception:
    qrcode = None

try:
    from . import state as app_state
except Exception:
    app_state = None

from . import i18n
from .debug import get_logger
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
    optional_float as _optional_float,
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
    if "wayland" in qpa_platform or host_session == "wayland":
        return True
    arch = (platform.machine() or "").strip().lower()
    return arch in ("aarch64", "arm64", "armv7l", "armv6l")


def _embedded_web_overlay_enabled() -> bool:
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
    override = _env_choice("RELAYTV_QT_LIBMPV")
    if override is not None:
        return bool(override)
    arch = (platform.machine() or "").strip().lower()
    # ARM stays on the subprocess-mpv path: the QOpenGLWidget render loop
    # leaks one DRM sync_file fd per frame on Pi Mesa/XWayland stacks
    # (~60 fds/sec), exhausting the fd limit within minutes.
    return arch not in ("aarch64", "arm64", "armv7l", "armv6l")


def _native_overlay_toasts_enabled() -> bool:
    override = _env_choice("RELAYTV_QT_NATIVE_TOASTS")
    if override is not None:
        return bool(override)
    return False


def _native_idle_overlay_enabled() -> bool:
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
    override = _env_choice("RELAYTV_QT_CURSOR_AUTOHIDE")
    if override is not None:
        return bool(override)
    return True


def _cursor_mode() -> str:
    raw = (
        (os.getenv("RELAYTV_QT_CURSOR_MODE") or os.getenv("RELAYTV_CURSOR_MODE") or "")
        .strip()
        .lower()
    )
    if raw in ("hidden", "hide", "none", "blank", "off"):
        return "hidden"
    if raw in ("autohide", "auto-hide", "auto"):
        return "autohide"
    if raw in ("visible", "show", "on"):
        return "visible"

    # Backward compatibility for the older autohide-only switch.
    override = _env_choice("RELAYTV_QT_CURSOR_AUTOHIDE")
    if override is True:
        return "autohide"
    if override is False:
        return "visible"
    return "hidden"


def _cursor_autohide_timeout_ms(default: int = 2000) -> int:
    raw = (os.getenv("RELAYTV_QT_CURSOR_AUTOHIDE_MS") or "").strip()
    if not raw:
        raw = (os.getenv("RELAYTV_QT_CURSOR_HIDE_MS") or "").strip()
    if not raw:
        raw = (os.getenv("RELAYTV_QT_CURSOR_AUTOHIDE_SEC") or "").strip()
        if raw:
            try:
                return max(250, min(15000, int(float(raw) * 1000.0)))
            except Exception:
                return int(default)
    if not raw:
        return int(default)
    try:
        return max(250, min(15000, int(float(raw))))
    except Exception:
        return int(default)


def _cursor_hidden_refresh_ms(default: int = 1000) -> int:
    raw = (os.getenv("RELAYTV_QT_CURSOR_REFRESH_MS") or "").strip()
    if not raw:
        return int(default)
    try:
        return max(250, min(10000, int(float(raw))))
    except Exception:
        return int(default)


def _cursor_autohide_debug_enabled() -> bool:
    return _env_bool("RELAYTV_QT_CURSOR_DEBUG", False)


def _cursor_debug(msg: str) -> None:
    if _cursor_autohide_debug_enabled():
        _eprint(f"qt-shell cursor: {msg}")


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


def _native_idle_weather_signature(settings_payload: object) -> str:
    settings = settings_payload if isinstance(settings_payload, dict) else {}
    idle_panels = settings.get("idle_panels") if isinstance(settings, dict) else {}
    weather_panel = idle_panels.get("weather") if isinstance(idle_panels, dict) else {}
    weather = settings.get("weather") if isinstance(settings, dict) else {}
    weather = weather if isinstance(weather, dict) else {}
    enabled = bool(isinstance(weather_panel, dict) and weather_panel.get("enabled"))
    lat = str(weather.get("latitude") or "40.7128").strip()
    lon = str(weather.get("longitude") or "-74.0060").strip()
    units = str(weather.get("units") or "imperial").strip().lower()
    days = str(weather.get("forecast_days") or "7").strip()
    locale = _resolve_native_tv_locale(settings)
    clock_format = _resolve_native_tv_clock_format(settings)
    return f"{enabled}|{lat}|{lon}|{units}|{days}|{locale}|{clock_format}"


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
            on_rotate_log=_rotate_mpv_log_if_needed,
        )

    def _runtime_track_list(
        self, *, aid: int | None, path: str, read_node, refresh_sec: float | None = None
    ) -> list[dict[str, object]] | None:
        if refresh_sec is None:
            refresh_sec = max(
                1.0, float(os.getenv("RELAYTV_QT_TRACKLIST_REFRESH_SEC", "5.0") or "5.0")
            )
        return super()._runtime_track_list(
            aid=aid,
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


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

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
    args = ap.parse_args(argv)
    debug = _env_bool("RELAYTV_DEBUG") or _env_bool("MPV_DEBUG")
    qpa_platform = (os.getenv("QT_QPA_PLATFORM") or "").strip().lower()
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
            QEvent,
            QFileSystemWatcher,
            QObject,
            QTimer,
            Qt,
            QUrl,
            Signal,
        )
        from PySide6.QtGui import QCursor, QGuiApplication, QOpenGLContext, QPainter, QPixmap
        from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
        from PySide6.QtOpenGLWidgets import QOpenGLWidget
        from PySide6.QtWidgets import (
            QApplication,
            QFrame,
            QHBoxLayout,
            QLabel,
            QMainWindow,
            QSizePolicy,
            QVBoxLayout,
            QWidget,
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
            _eprint("qt-shell: disabling overlay; QtWebEngine unavailable:", e)
            overlay_enabled = False

    app = QApplication([sys.argv[0]])

    win = QMainWindow()
    win.setWindowTitle(args.window_title)
    win.setWindowFlags(Qt.FramelessWindowHint)

    native_toasts_enabled = (not headless_qpa) and _native_overlay_toasts_enabled()
    native_idle_enabled = (
        (not headless_qpa) and _native_idle_overlay_enabled() and (not overlay_enabled)
    )

    class _NativeToastLayer(QWidget):
        def __init__(self, parent: QWidget, *, overlay_url: str):
            super().__init__(parent)
            self._overlay_url = str(overlay_url or "")
            self._locale = _resolve_native_tv_locale()
            self._net = QNetworkAccessManager(self)
            self._toasts: list[QWidget] = []
            self._replies: set[object] = set()
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self.setLayoutDirection(Qt.LeftToRight)
            self.setStyleSheet("background: transparent;")
            self._layout = QVBoxLayout(self)
            self._layout.setContentsMargins(22, 22, 22, 22)
            self._layout.setSpacing(11)
            self._layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)

        def set_locale(self, locale_code: object) -> None:
            self._locale = _resolve_native_tv_locale({"locale": locale_code})

        def _position_name(self, payload: dict[str, object]) -> str:
            position = str(payload.get("position") or "top-left").strip().lower()
            allowed = {"top-left", "top-right", "bottom-left", "bottom-right", "top-center"}
            return position if position in allowed else "top-left"

        def _layout_alignment_for_position(self, position: str) -> int:
            pos = str(position or "top-left").strip().lower()
            vertical = Qt.AlignBottom if pos.startswith("bottom-") else Qt.AlignTop
            if pos.endswith("right"):
                horizontal = Qt.AlignRight
            elif pos.endswith("center"):
                horizontal = Qt.AlignHCenter
            else:
                horizontal = Qt.AlignLeft
            return vertical | horizontal

        def _insert_index_for_position(self, position: str) -> int:
            return self._layout.count() if str(position or "").startswith("bottom-") else 0

        def _icon_text(self, payload: dict[str, object]) -> str:
            icon = str(payload.get("icon") or "").strip().lower()
            if icon:
                return {
                    "share": "↗",
                    "check": "✓",
                    "warn": "!",
                    "camera": "📷",
                    "play": "▶",
                    "info": "i",
                }.get(icon, icon[:1])
            level = str(payload.get("level") or "info").strip().lower()
            return {"success": "✓", "warn": "!", "error": "!"}.get(level, "•")

        def _sanitize_image_url(self, raw_url: str) -> str:
            text = str(raw_url or "").strip()
            if not text:
                return ""
            lowered = text.lower()
            if lowered.startswith("data:image/"):
                return text
            if text.startswith("/") and not text.startswith("//"):
                return urljoin(self._overlay_url or "http://127.0.0.1:8787/x11/overlay", text)
            if lowered.startswith(("http://", "https://")):
                try:
                    target = urlsplit(text)
                    origin = urlsplit(self._overlay_url or "http://127.0.0.1:8787/x11/overlay")
                    if target.username or target.password:
                        return ""
                    target_scheme = (target.scheme or "").lower()
                    origin_scheme = (origin.scheme or "http").lower()
                    target_host = (target.hostname or "").lower()
                    origin_host = (origin.hostname or "").lower()
                    if not target_host or target_host != origin_host or target_scheme != origin_scheme:
                        return ""
                    target_port = target.port or (443 if target_scheme == "https" else 80)
                    origin_port = origin.port or (443 if origin_scheme == "https" else 80)
                    if target_port == origin_port:
                        return text
                except Exception:
                    return ""
            return ""

        def _apply_image_bytes(self, label: QLabel, data: bytes) -> None:
            if not data:
                return
            pix = QPixmap()
            if not pix.loadFromData(data):
                return
            scaled = pix.scaled(508, 286, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            label.setPixmap(scaled)
            label.show()

        def _finish_reply(self, reply, label: QLabel, timer: QTimer) -> None:
            try:
                timer.stop()
            except Exception:
                pass
            try:
                self._replies.discard(reply)
            except Exception:
                pass
            try:
                if reply.error():
                    reply.deleteLater()
                    return
                self._apply_image_bytes(label, bytes(reply.readAll()))
            except Exception:
                pass
            try:
                reply.deleteLater()
            except Exception:
                pass

        def _load_image(self, label: QLabel, raw_url: str) -> None:
            raw_text = str(raw_url or "").strip()
            if raw_text.startswith("/thumbs/"):
                try:
                    thumb_dir = (
                        os.getenv("RELAYTV_THUMB_DIR")
                        or os.getenv("BRAVECAST_THUMB_DIR")
                        or "/data/thumbs"
                    ).strip()
                    thumb_name = os.path.basename(raw_text)
                    if thumb_name and thumb_name not in (".", ".."):
                        thumb_path = os.path.join(thumb_dir, thumb_name)
                        if os.path.isfile(thumb_path):
                            with open(thumb_path, "rb") as fh:
                                self._apply_image_bytes(label, fh.read())
                            return
                except Exception:
                    pass
            safe_url = self._sanitize_image_url(raw_url)
            if not safe_url:
                return
            if safe_url.lower().startswith("data:image/"):
                if len(safe_url) > 2 * 1024 * 1024:
                    return
                try:
                    _, payload = safe_url.split(",", 1)
                    self._apply_image_bytes(label, base64.b64decode(payload))
                except Exception:
                    pass
                return
            req = QNetworkRequest(QUrl(safe_url))
            try:
                redirect_attr = getattr(QNetworkRequest.Attribute, "RedirectPolicyAttribute", None)
                manual_policy = getattr(
                    QNetworkRequest.RedirectPolicy, "ManualRedirectPolicy", None
                )
                if redirect_attr is not None and manual_policy is not None:
                    req.setAttribute(redirect_attr, manual_policy)
            except Exception:
                pass
            reply = self._net.get(req)
            timer = QTimer(reply)
            timer.setSingleShot(True)
            timer.timeout.connect(
                lambda r=reply: (self._replies.discard(r), r.abort(), r.deleteLater())
            )
            reply.finished.connect(
                lambda r=reply, image_label=label, t=timer: self._finish_reply(r, image_label, t)
            )
            self._replies.add(reply)
            timer.start(4000)

        def _remove_toast(self, widget: QWidget) -> None:
            try:
                if widget in self._toasts:
                    self._toasts.remove(widget)
            except RuntimeError:
                pass
            try:
                self._layout.removeWidget(widget)
            except RuntimeError:
                pass
            try:
                widget.hide()
            except RuntimeError:
                pass
            try:
                widget.deleteLater()
            except RuntimeError:
                pass
            if not self._toasts:
                self.hide()

        def clear_all(self) -> None:
            for widget in list(self._toasts):
                try:
                    self._layout.removeWidget(widget)
                except RuntimeError:
                    pass
                try:
                    widget.hide()
                except RuntimeError:
                    pass
                try:
                    widget.deleteLater()
                except RuntimeError:
                    pass
            self._toasts.clear()
            self.hide()

        def show_toast(self, payload: dict[str, object]) -> None:
            toast_locale = (
                _resolve_native_tv_locale({"locale": payload.get("locale")})
                if isinstance(payload, dict) and payload.get("locale")
                else (self._locale or _resolve_native_tv_locale())
            )
            title = str(payload.get("title") or "").strip()
            text = str(payload.get("text") or "").strip()
            if not text and title:
                text = title
                title = ""
            if not text and payload.get("image_url"):
                text = _native_toast_image_fallback(toast_locale)
            if not text:
                return
            position = self._position_name(payload)
            item_alignment = self._layout_alignment_for_position(position)
            self._layout.setAlignment(item_alignment)
            frame = QFrame(self)
            frame.setObjectName("qt-native-toast")
            frame.setMaximumWidth(560)
            frame.setLayoutDirection(
                Qt.RightToLeft if native_qt_is_rtl(toast_locale) else Qt.LeftToRight
            )
            frame.setStyleSheet(
                "QFrame#qt-native-toast{background:rgba(11,31,66,238);border:1px solid rgba(56,189,248,92);"
                "border-radius:24px;} QLabel{color:#f0f7ff;font-size:17px;}"
            )
            box = QVBoxLayout(frame)
            box.setContentsMargins(16, 14, 24, 14)
            box.setSpacing(10)
            top = QHBoxLayout()
            top.setSpacing(18)
            ico = QLabel(self._icon_text(payload), frame)
            ico.setFixedSize(64, 64)
            ico.setAlignment(Qt.AlignCenter)
            ico.setStyleSheet(
                "background:rgba(6,19,43,245);border:1px solid rgba(96,189,255,76);"
                "border-radius:16px;font-size:24px;color:#67e8f9;"
            )
            text_col = QVBoxLayout()
            text_col.setSpacing(4)
            if title:
                title_lbl = QLabel(title, frame)
                title_lbl.setWordWrap(True)
                title_lbl.setStyleSheet("color:#f0f7ff;font-size:20px;font-weight:600;")
                title_lbl.setTextInteractionFlags(Qt.NoTextInteraction)
                text_col.addWidget(title_lbl)
            msg = QLabel(text, frame)
            msg.setWordWrap(True)
            if title:
                msg.setStyleSheet("color:rgba(196,222,255,224);font-size:16px;")
            else:
                msg.setStyleSheet("color:#f0f7ff;font-size:19px;font-weight:600;")
            msg.setTextInteractionFlags(Qt.NoTextInteraction)
            text_col.addWidget(msg)
            image_url = str(payload.get("image_url") or "").strip()
            top.addWidget(ico, 0, Qt.AlignVCenter)
            top.addLayout(text_col, 1)
            box.addLayout(top)
            if image_url:
                img = QLabel(frame)
                img.setFixedHeight(286)
                img.setAlignment(Qt.AlignCenter)
                img.setStyleSheet(
                    "background:#061226;border:1px solid rgba(96,189,255,72);border-radius:16px;"
                )
                img.hide()
                box.addWidget(img)
                self._load_image(img, image_url)
            link_url = str(payload.get("link_url") or "").strip()
            if link_url:
                link = QLabel(str(payload.get("link_text") or link_url), frame)
                link.setWordWrap(True)
                link.setStyleSheet("color:#b9d6ff;font-size:14px;")
                box.addWidget(link)
            insert_at = self._insert_index_for_position(position)
            self._layout.insertWidget(insert_at, frame, 0, item_alignment)
            self._toasts.insert(insert_at, frame)
            while len(self._toasts) > 4:
                self._remove_toast(self._toasts[-1])
            self.show()
            self.raise_()
            ttl_sec = max(0.8, float(payload.get("duration") or 4.0))
            ttl_ms = min(30000, max(800, int(ttl_sec * 1000.0)))
            QTimer.singleShot(ttl_ms, lambda w=frame: self._remove_toast(w))

    class _NativeIdleLayer(QWidget):
        def __init__(
            self,
            parent: QWidget | None,
            *,
            overlay_url: str,
            on_locale_changed=None,
        ):
            super().__init__(parent)
            self._overlay_url = str(overlay_url or "")
            self._on_locale_changed = on_locale_changed
            self._locale = _resolve_native_tv_locale()
            self._clock_format = _resolve_native_tv_clock_format()
            self._net = QNetworkAccessManager(self)
            self._replies: set[object] = set()
            self._qr_target_url = ""
            self._qr_enabled = True
            self._qr_size = _native_idle_qr_size(None)
            self._device_name = _native_idle_device_name()
            self._logo_path = _native_idle_logo_path()
            self._last_settings_payload: dict[str, object] | None = None
            self._last_weather_payload: dict[str, object] | None = None
            self._weather_signature = ""
            self._weather_req_gen = 0
            self._last_logged_device_name: str | None = None
            self._last_logged_qr_settings: tuple[bool, int] | None = None
            self._last_logged_qr_target: str | None = None
            self._last_logged_qr_visible: tuple[bool, int] | None = None
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self.setStyleSheet("background: transparent;")

            root = QVBoxLayout(self)
            root.setContentsMargins(32, 28, 32, 24)
            root.setSpacing(18)

            top = QHBoxLayout()
            top.addStretch(1)
            self._logo_label = QLabel(self)
            self._logo_label.setAlignment(Qt.AlignCenter)
            self._logo_label.setMinimumSize(180, 72)
            self._logo_label.setStyleSheet(
                "background:transparent;color:rgba(238,245,255,0.94);font-size:24px;font-weight:700;"
            )
            top.addWidget(self._logo_label, 0, Qt.AlignCenter)
            top.addStretch(1)
            root.addLayout(top)
            self._apply_logo()

            stage = QHBoxLayout()
            stage.setSpacing(24)
            stage.addStretch(1)

            rail = QFrame(self)
            rail.setObjectName("qt-native-idle-rail")
            rail.setStyleSheet(
                "QFrame#qt-native-idle-rail{background:transparent;border:none;}"
                "QLabel{color:#eef4ff;}"
            )
            rail.setMaximumWidth(680)
            rail.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Maximum)
            rail_box = QVBoxLayout(rail)
            rail_box.setContentsMargins(28, 24, 28, 24)
            rail_box.setSpacing(18)

            hero_row = QHBoxLayout()
            hero_row.setSpacing(22)

            time_col = QVBoxLayout()
            time_col.setContentsMargins(0, 0, 0, 0)
            time_col.setSpacing(4)
            self._time_label = QLabel(rail)
            self._time_label.setAlignment(Qt.AlignLeading | Qt.AlignVCenter)
            self._time_label.setLayoutDirection(Qt.LeftToRight)
            self._time_label.setStyleSheet(
                "font-size:86px;font-weight:760;letter-spacing:-2px;color:rgba(240,247,255,0.98);"
            )
            self._time_label.setSizePolicy(QSizePolicy.MinimumExpanding, QSizePolicy.Fixed)
            self._date_label = QLabel(rail)
            self._date_label.setAlignment(Qt.AlignLeading | Qt.AlignVCenter)
            self._date_label.setWordWrap(True)
            self._date_label.setStyleSheet("font-size:28px;color:rgba(230,239,251,0.82);")
            self._date_label.setSizePolicy(QSizePolicy.MinimumExpanding, QSizePolicy.Preferred)
            time_col.addWidget(self._time_label)
            time_col.addWidget(self._date_label)
            time_col.addStretch(1)

            divider = QFrame(rail)
            divider.setFixedWidth(1)
            divider.setStyleSheet("background:rgba(220,234,255,0.24);border:none;")

            self._weather_frame = QFrame(rail)
            self._weather_frame.setObjectName("qt-native-idle-weather")
            self._weather_frame.setMinimumWidth(240)
            self._weather_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
            self._weather_frame.setStyleSheet(
                "QFrame#qt-native-idle-weather{background:transparent;border:none;}"
            )
            weather_box = QVBoxLayout(self._weather_frame)
            weather_box.setContentsMargins(0, 0, 0, 0)
            weather_box.setSpacing(6)
            self._weather_location = QLabel("", self._weather_frame)
            self._weather_location.setWordWrap(True)
            self._weather_location.setStyleSheet("font-size:13px;color:rgba(197,214,235,0.76);")
            self._weather_temp = QLabel("--", self._weather_frame)
            self._weather_temp.setLayoutDirection(Qt.LeftToRight)
            self._weather_temp.setStyleSheet(
                "font-size:58px;font-weight:780;letter-spacing:-2px;color:rgba(240,247,255,0.98);"
            )
            self._weather_summary = QLabel(
                i18n.t("tv.weather.weather_unavailable", locale=self._locale),
                self._weather_frame,
            )
            self._weather_summary.setWordWrap(True)
            self._weather_summary.setStyleSheet("font-size:18px;color:rgba(230,241,255,0.82);")
            self._weather_meta = QLabel("", self._weather_frame)
            self._weather_meta.setWordWrap(True)
            self._weather_meta.setStyleSheet("font-size:13px;color:rgba(220,233,255,0.88);")
            weather_box.addWidget(self._weather_location)
            weather_box.addSpacing(4)
            weather_box.addWidget(self._weather_temp)
            weather_box.addWidget(self._weather_summary)
            weather_box.addWidget(self._weather_meta)

            hero_row.addLayout(time_col, 1)
            hero_row.addWidget(divider)
            hero_row.addWidget(self._weather_frame, 1, Qt.AlignTop)
            hero_row.setAlignment(Qt.AlignTop)
            rail_box.addLayout(hero_row)

            self._forecast_frame = QFrame(rail)
            self._forecast_frame.setObjectName("qt-native-idle-forecast")
            self._forecast_frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
            self._forecast_frame.setStyleSheet(
                "QFrame#qt-native-idle-forecast{background:rgba(255,255,255,10);"
                "border:1px solid rgba(205,226,255,28);border-radius:20px;}"
            )
            forecast_box = QHBoxLayout(self._forecast_frame)
            forecast_box.setContentsMargins(14, 12, 14, 12)
            forecast_box.setSpacing(10)
            self._forecast_box = forecast_box
            rail_box.addWidget(self._forecast_frame)
            stage.addWidget(rail, 0, Qt.AlignRight | Qt.AlignTop)
            root.addLayout(stage)
            root.addStretch(1)

            footer = QHBoxLayout()
            footer.setSpacing(18)
            self._device_label = QLabel(self)
            self._device_label.setAlignment(Qt.AlignLeft | Qt.AlignBottom)
            self._device_label.setStyleSheet(
                "font-size:28px;font-weight:700;color:rgba(237,245,255,0.98);"
            )
            self._device_label.setText(self._device_name)
            self._device_label.setVisible(bool(self._device_name))
            footer.addWidget(self._device_label, 1, Qt.AlignLeft | Qt.AlignBottom)

            self._qr_wrap = QFrame(self)
            self._qr_wrap.setObjectName("qt-native-idle-qr-wrap")
            self._qr_wrap.setStyleSheet(
                "QFrame#qt-native-idle-qr-wrap{background:rgba(8,15,27,214);"
                "border:1px solid rgba(205,226,255,38);border-radius:16px;}"
            )
            qr_box = QVBoxLayout(self._qr_wrap)
            qr_box.setContentsMargins(10, 10, 10, 8)
            qr_box.setSpacing(8)
            self._qr_label = QLabel(self._qr_wrap)
            self._qr_label.setAlignment(Qt.AlignCenter)
            self._qr_label.setStyleSheet(
                "background:rgba(255,255,255,8); border:1px solid rgba(130,170,220,64); border-radius:14px;"
            )
            self._qr_caption = QLabel(self._qr_wrap)
            self._qr_caption.setAlignment(Qt.AlignCenter)
            self._qr_caption.setWordWrap(True)
            self._qr_caption.setLayoutDirection(Qt.LeftToRight)
            self._qr_caption.setStyleSheet("font-size:11px;color:rgba(214,229,255,0.78);")
            qr_box.addWidget(self._qr_label, 0, Qt.AlignCenter)
            qr_box.addWidget(self._qr_caption, 0, Qt.AlignCenter)
            footer.addWidget(self._qr_wrap, 0, Qt.AlignRight | Qt.AlignBottom)
            root.addLayout(footer)

            self._apply_layout_direction()
            self._clock = QTimer(self)
            self._clock.setInterval(1000)
            self._clock.timeout.connect(self._update_clock)
            self._clock.start()
            self._qr_refresh = QTimer(self)
            self._qr_refresh.setInterval(30000)
            self._qr_refresh.timeout.connect(self._refresh_qr)
            self._qr_refresh.start()
            self._weather_refresh = QTimer(self)
            self._weather_refresh.setInterval(180000)
            self._weather_refresh.timeout.connect(lambda: self._refresh_weather(force=True))
            self._weather_refresh.start()
            self._update_clock()
            self._apply_qr_visibility(False)
            self._apply_weather(None, None)
            QTimer.singleShot(0, self._refresh_qr)
            self.hide()

        def _apply_layout_direction(self) -> None:
            direction = Qt.RightToLeft if native_qt_is_rtl(self._locale) else Qt.LeftToRight
            self.setLayoutDirection(direction)
            self._device_label.setAlignment(Qt.AlignLeading | Qt.AlignBottom)
            if callable(self._on_locale_changed):
                try:
                    self._on_locale_changed(self._locale)
                except Exception:
                    pass

        def _apply_logo(self) -> None:
            pix = QPixmap(self._logo_path)
            if not pix.isNull():
                self._logo_label.setPixmap(
                    pix.scaled(220, 84, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
                self._logo_label.setText("")
                return
            self._logo_label.setPixmap(QPixmap())
            self._logo_label.setText("RelayTV")

        def _apply_qr_visibility(self, visible: bool) -> None:
            self._qr_wrap.setVisible(bool(visible))
            self._qr_label.setVisible(bool(visible))
            self._qr_caption.setVisible(bool(visible))

        def _api_url(self, path: str) -> str:
            return urljoin(self._overlay_url or "http://127.0.0.1:8787/x11/overlay", path)

        def _request_json(self, path: str, callback) -> None:
            self._request_json_url(self._api_url(path), callback)

        def _request_json_url(self, url: str, callback) -> None:
            reply = self._net.get(QNetworkRequest(QUrl(str(url or ""))))
            self._replies.add(reply)
            reply.finished.connect(lambda r=reply, cb=callback: self._finish_json_request(r, cb))

        def _finish_json_request(self, reply, callback) -> None:
            try:
                if reply.error():
                    callback(None)
                    return
                raw = bytes(reply.readAll())
                callback(json.loads(raw.decode("utf-8", errors="replace")))
            except Exception:
                callback(None)
            finally:
                try:
                    self._replies.discard(reply)
                except Exception:
                    pass
                try:
                    reply.deleteLater()
                except Exception:
                    pass

        def _refresh_qr(self) -> None:
            self._request_json("/settings", self._apply_settings)
            self._request_json("/x11/host_urls", self._on_host_urls_response)

        def _on_host_urls_response(self, payload: object) -> None:
            picked = _pick_public_idle_qr_url(payload)
            if picked:
                self._apply_host_urls({"public_urls": [picked]})
                return
            fallback_url = _derive_native_idle_public_ui_url(self._overlay_url)
            self._apply_host_urls({"public_urls": [fallback_url]} if fallback_url else {})

        def _apply_settings(self, payload: object) -> None:
            self._qr_enabled = _native_idle_qr_enabled(payload)
            if isinstance(payload, dict):
                prev_locale = self._locale
                prev_clock = self._clock_format
                self._last_settings_payload = dict(payload)
                self._locale = _resolve_native_tv_locale(payload)
                self._clock_format = _resolve_native_tv_clock_format(payload)
                self._apply_layout_direction()
                self._update_clock()
                self._qr_size = _native_idle_qr_size(payload.get("idle_qr_size"), self._qr_size)
                device_name = str(payload.get("device_name") or "").strip() or self._device_name
                self._device_name = device_name
                self._device_label.setText(device_name)
                self._device_label.setVisible(bool(device_name))
                if (
                    (self._locale != prev_locale or self._clock_format != prev_clock)
                    and self._last_weather_payload is not None
                ):
                    self._apply_weather(self._last_weather_payload, payload)
                self._refresh_weather(payload)
                eff_name = device_name or "-"
            else:
                if self._last_settings_payload is None:
                    self._locale = _resolve_native_tv_locale()
                    self._clock_format = _resolve_native_tv_clock_format()
                self._apply_layout_direction()
                self._update_clock()
                self._qr_size = _native_idle_qr_size(None, self._qr_size)
                self._device_label.setText(self._device_name)
                self._device_label.setVisible(bool(self._device_name))
                eff_name = self._device_name or "-"
            if eff_name != self._last_logged_device_name:
                self._last_logged_device_name = eff_name
                _eprint(f"qt-shell native-idle device-name={eff_name}")
            else:
                logger.debug("qt-shell native-idle device-name=%s", eff_name)
            qr_settings_key = (bool(self._qr_enabled), int(self._qr_size))
            if qr_settings_key != self._last_logged_qr_settings:
                self._last_logged_qr_settings = qr_settings_key
                _eprint(
                    f"qt-shell native-idle qr settings enabled={self._qr_enabled} size={self._qr_size}"
                )
            else:
                logger.debug(
                    "qt-shell native-idle qr settings enabled=%s size=%s",
                    self._qr_enabled,
                    self._qr_size,
                )
            try:
                self.layout().activate()
                self.updateGeometry()
                self.update()
            except Exception:
                pass
            self._refresh_qr_image()

        def _apply_host_urls(self, payload: object) -> None:
            self._qr_target_url = _pick_public_idle_qr_url(payload)
            target_display = self._qr_target_url or "-"
            if target_display != self._last_logged_qr_target:
                self._last_logged_qr_target = target_display
                _eprint(f"qt-shell native-idle qr target={target_display}")
            else:
                logger.debug("qt-shell native-idle qr target=%s", target_display)
            if (not self._qr_enabled) or (not self._qr_target_url):
                self._apply_qr_visibility(False)
                self._last_logged_qr_visible = (False, int(self._qr_size))
                return
            pix = self._render_qr_pixmap(self._qr_target_url, self._qr_size)
            if pix is None or pix.isNull():
                logger.debug("qt-shell native-idle qr render failed")
                self._apply_qr_visibility(False)
                self._last_logged_qr_visible = (False, int(self._qr_size))
                return
            self._qr_label.setPixmap(pix)
            self._qr_label.setFixedSize(self._qr_size, self._qr_size)
            self._qr_caption.setText(
                str(self._qr_target_url or "").replace("http://", "").replace("https://", "")
            )
            self._apply_qr_visibility(True)
            try:
                self.layout().activate()
                self.updateGeometry()
                self.update()
            except Exception:
                pass
            vis_key = (True, int(self._qr_size))
            if vis_key != self._last_logged_qr_visible:
                self._last_logged_qr_visible = vis_key
                _eprint(f"qt-shell native-idle qr visible size={self._qr_size}")
            else:
                logger.debug("qt-shell native-idle qr visible size=%s", self._qr_size)

        def _refresh_qr_image(self) -> None:
            self._apply_host_urls(
                {"public_urls": [self._qr_target_url]} if self._qr_target_url else {}
            )

        def _refresh_weather(
            self, settings_payload: object | None = None, *, force: bool = False
        ) -> None:
            payload = (
                settings_payload
                if isinstance(settings_payload, dict)
                else self._last_settings_payload
            )
            if not isinstance(payload, dict):
                self._apply_weather(None, None)
                return
            idle_panels = payload.get("idle_panels") if isinstance(payload, dict) else {}
            weather_panel = idle_panels.get("weather") if isinstance(idle_panels, dict) else {}
            if not (isinstance(weather_panel, dict) and weather_panel.get("enabled")):
                self._weather_req_gen += 1
                self._apply_weather(None, payload)
                return
            sig = _native_idle_weather_signature(payload)
            if (not force) and sig == self._weather_signature and self._weather_frame.isVisible():
                return
            self._weather_signature = sig
            self._weather_req_gen += 1
            req_gen = self._weather_req_gen

            def _on_weather(data: object, gen: int = req_gen, fallback_settings=dict(payload)):
                if gen != self._weather_req_gen:
                    return
                active_settings = (
                    self._last_settings_payload
                    if isinstance(self._last_settings_payload, dict)
                    else fallback_settings
                )
                self._apply_weather(data, active_settings)

            self._request_json("/idle/weather", _on_weather)

        def _apply_weather(self, payload: object, settings_payload: object | None) -> None:
            settings = settings_payload if isinstance(settings_payload, dict) else {}
            loc = _resolve_native_tv_locale(settings) if settings else self._locale
            idle_panels = settings.get("idle_panels") if isinstance(settings, dict) else {}
            weather_panel = idle_panels.get("weather") if isinstance(idle_panels, dict) else {}
            enabled = bool(isinstance(weather_panel, dict) and weather_panel.get("enabled"))
            layout_mode = _native_idle_weather_layout(settings)
            show_forecast = layout_mode != "minimal"
            if not enabled:
                self._weather_frame.setVisible(False)
                self._forecast_frame.setVisible(False)
                return
            weather = settings.get("weather") if isinstance(settings, dict) else {}
            weather = weather if isinstance(weather, dict) else {}
            default_loc_label = i18n.t("tv.weather.local_forecast", locale=loc)
            if (not isinstance(payload, dict)) or (not isinstance(payload.get("current"), dict)):
                location = str(weather.get("location_name") or "").strip() or default_loc_label
                self._weather_location.setText(location)
                self._weather_temp.setText("--")
                self._weather_summary.setText(
                    i18n.t("tv.weather.live_forecast_unavailable", locale=loc)
                )
                self._weather_meta.setText("")
                self._weather_location.setVisible(layout_mode != "minimal")
                self._weather_meta.setVisible(layout_mode != "minimal")
                self._weather_frame.setVisible(True)
                self._forecast_frame.setVisible(False)
                return
            self._last_weather_payload = dict(payload)
            current = payload.get("current") if isinstance(payload, dict) else {}
            current = current if isinstance(current, dict) else {}
            daily = payload.get("daily") if isinstance(payload, dict) else {}
            daily = daily if isinstance(daily, dict) else {}
            units = str(weather.get("units") or "imperial").strip().lower()
            unit_sym = "°C" if units == "metric" else "°F"
            wind_unit = "km/h" if units == "metric" else "mph"
            temp = _optional_float(current.get("temperature_2m"))
            feels = _optional_float(current.get("apparent_temperature"))
            wind = _optional_float(current.get("wind_speed_10m"))
            code = current.get("weather_code")
            location = str(weather.get("location_name") or "").strip() or default_loc_label
            self._weather_location.setText(location)
            self._weather_location.setVisible(layout_mode != "minimal")
            self._weather_temp.setText(
                f"{int(round(temp))}{unit_sym}" if temp is not None else "--"
            )
            self._weather_summary.setText(_native_idle_weather_code_label(code, locale=loc))
            meta_parts: list[str] = []
            if feels is not None:
                meta_parts.append(
                    i18n.t(
                        "tv.weather.feels_like",
                        locale=loc,
                        temp=f"{int(round(feels))}{unit_sym}",
                    )
                )
            if wind is not None:
                meta_parts.append(
                    i18n.t(
                        "tv.weather.wind",
                        locale=loc,
                        speed=int(round(wind)),
                        unit=wind_unit,
                    )
                )
            self._weather_meta.setText("  •  ".join(meta_parts))
            self._weather_meta.setVisible(layout_mode != "minimal")
            self._weather_frame.setVisible(True)
            if show_forecast:
                self._apply_weather_forecast(daily, units, unit_sym, wind_unit, locale=loc)
            else:
                self._forecast_frame.setVisible(False)
            try:
                self.layout().activate()
                self.updateGeometry()
                self.update()
            except Exception:
                pass

        def _apply_weather_forecast(
            self,
            daily: dict[str, object],
            units: str,
            unit_sym: str,
            wind_unit: str,
            *,
            locale: str | None = None,
        ) -> None:
            loc = str(locale or self._locale or i18n.DEFAULT_LOCALE)
            while self._forecast_box.count():
                item = self._forecast_box.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
            times = daily.get("time") if isinstance(daily, dict) else None
            times = times if isinstance(times, list) else []
            mins = daily.get("temperature_2m_min") if isinstance(daily, dict) else None
            mins = mins if isinstance(mins, list) else []
            maxs = daily.get("temperature_2m_max") if isinstance(daily, dict) else None
            maxs = maxs if isinstance(maxs, list) else []
            codes = daily.get("weather_code") if isinstance(daily, dict) else None
            codes = codes if isinstance(codes, list) else []
            rains = daily.get("precipitation_probability_max") if isinstance(daily, dict) else None
            rains = rains if isinstance(rains, list) else []
            winds = daily.get("wind_speed_10m_max") if isinstance(daily, dict) else None
            winds = winds if isinstance(winds, list) else []

            count = min(len(times), len(mins), len(maxs), len(codes), 4)
            if count <= 0:
                self._forecast_frame.setVisible(False)
                return
            for idx in range(count):
                col = QFrame(self._forecast_frame)
                col.setStyleSheet("background:transparent;border:none;")
                col_box = QVBoxLayout(col)
                col_box.setContentsMargins(0, 0, 0, 0)
                col_box.setSpacing(3)
                dow = QLabel(col)
                dow.setWordWrap(True)
                dow.setText(format_native_idle_weekday(times[idx], locale=loc))
                dow.setStyleSheet("font-size:13px;font-weight:700;color:rgba(238,245,255,0.92);")
                summary = QLabel(_native_idle_weather_code_label(codes[idx], locale=loc), col)
                summary.setWordWrap(True)
                summary.setStyleSheet("font-size:12px;color:rgba(226,237,251,0.74);")
                hi = _optional_float(maxs[idx])
                lo = _optional_float(mins[idx])
                rain = _optional_float(rains[idx]) if idx < len(rains) else None
                wind = _optional_float(winds[idx]) if idx < len(winds) else None
                range_label = QLabel(
                    f"{int(round(hi)) if hi is not None else '--'}{unit_sym}/"
                    f"{int(round(lo)) if lo is not None else '--'}{unit_sym}",
                    col,
                )
                range_label.setLayoutDirection(Qt.LeftToRight)
                range_label.setStyleSheet(
                    "font-size:14px;font-weight:700;color:rgba(243,248,255,0.98);"
                )
                details = []
                if rain is not None:
                    details.append(
                        i18n.t("tv.weather.rain_chance", locale=loc, percent=int(round(rain)))
                    )
                if wind is not None:
                    details.append(
                        i18n.t(
                            "tv.weather.wind",
                            locale=loc,
                            speed=int(round(wind)),
                            unit=wind_unit,
                        )
                    )
                meta = QLabel("  •  ".join(details), col)
                meta.setWordWrap(True)
                meta.setStyleSheet("font-size:11px;color:rgba(214,229,255,0.68);")
                col_box.addWidget(dow)
                col_box.addWidget(summary)
                col_box.addWidget(range_label)
                col_box.addWidget(meta)
                self._forecast_box.addWidget(col, 1)
            self._forecast_frame.setVisible(True)

        def _render_qr_pixmap(self, text: str, size: int) -> QPixmap | None:
            payload = str(text or "").strip()
            if (not payload) or qrcode is None:
                return None
            try:
                qr = qrcode.QRCode(
                    version=None,
                    error_correction=qrcode.constants.ERROR_CORRECT_M,
                    box_size=1,
                    border=2,
                )
                qr.add_data(payload)
                qr.make(fit=True)
                matrix = qr.get_matrix()
            except Exception:
                return None
            if not matrix:
                return None
            cells = len(matrix)
            if cells <= 0:
                return None
            pix = QPixmap(size, size)
            pix.fill(Qt.white)
            painter = QPainter(pix)
            try:
                painter.setRenderHint(QPainter.Antialiasing, False)
            except Exception:
                pass
            cell_px = max(1, size // cells)
            draw_size = cell_px * cells
            offset = max(0, (size - draw_size) // 2)
            for row_idx, row in enumerate(matrix):
                y = offset + (row_idx * cell_px)
                for col_idx, cell in enumerate(row):
                    if not cell:
                        continue
                    x = offset + (col_idx * cell_px)
                    painter.fillRect(x, y, cell_px, cell_px, Qt.black)
            painter.end()
            return pix

        def _update_clock(self) -> None:
            now = time.localtime()
            self._time_label.setText(
                format_native_idle_clock(
                    now,
                    locale=self._locale,
                    clock_format=self._clock_format,
                )
            )
            self._date_label.setText(format_native_idle_date(now, locale=self._locale))

        def set_idle_active(self, active: bool) -> None:
            if active:
                self._update_clock()
                self._request_json("/settings", self._apply_settings)
                self._refresh_weather(force=True)
                self.show()
                self.raise_()
                try:
                    self.activateWindow()
                except Exception:
                    pass
            else:
                self.hide()

    use_libmpv = _libmpv_enabled() and (not headless_qpa)
    libmpv_player: _QtLibMpvPlayer | None = None
    subprocess_engine: SubprocessMpvEngine | None = None

    class _LibMpvFrameBridge(QObject):
        frame_ready = Signal()

    class _LibMpvVideoWidget(QOpenGLWidget):
        def __init__(self, parent, player: _QtLibMpvPlayer):
            super().__init__(parent)
            self._player = player
            self.setObjectName("video-surface")
            self.setStyleSheet("background: #000;")
            self._render_error_logged = False
            self._frame_scheduled = False
            self._frame_bridge = _LibMpvFrameBridge(self)
            self._frame_bridge.frame_ready.connect(
                self._on_mpv_frame_ready, Qt.QueuedConnection
            )
            explicit_frame_ms = (os.getenv("RELAYTV_QT_LIBMPV_FRAME_MS") or "").strip()
            self._explicit_frame_timer = bool(explicit_frame_ms)
            self._render_timer = QTimer(self)
            self._render_timer.setInterval(max(10, int(float(explicit_frame_ms or "16"))))
            self._render_timer.timeout.connect(self.update)
            if self._explicit_frame_timer:
                self._render_timer.start()

        def _notify_mpv_frame_ready(self) -> None:
            if self._frame_scheduled:
                return
            self._frame_scheduled = True
            try:
                self._frame_bridge.frame_ready.emit()
            except Exception:
                self._frame_scheduled = False

        def _on_mpv_frame_ready(self) -> None:
            self._frame_scheduled = False
            try:
                self.update()
            except Exception:
                pass

        def _get_proc_address(self, name_ptr) -> int:
            try:
                if not name_ptr:
                    return 0
                name_bytes = b""
                if isinstance(name_ptr, (bytes, bytearray)):
                    name_bytes = bytes(name_ptr)
                elif isinstance(name_ptr, str):
                    name_bytes = name_ptr.encode("utf-8", errors="ignore")
                elif isinstance(name_ptr, int):
                    name_bytes = (
                        ctypes.cast(ctypes.c_void_p(name_ptr), ctypes.c_char_p).value or b""
                    )
                else:
                    name_bytes = ctypes.cast(name_ptr, ctypes.c_char_p).value or b""
                if not name_bytes:
                    return 0
                ctx = QOpenGLContext.currentContext()
                if ctx is None:
                    return 0
                addr = ctx.getProcAddress(name_bytes)
                if not addr:
                    # Some Qt builds expose an overload that takes str.
                    addr = ctx.getProcAddress(name_bytes.decode("utf-8", errors="ignore"))
                if addr is None:
                    return 0
                return int(addr)
            except Exception:
                return 0

        def initializeGL(self) -> None:  # noqa: N802
            try:
                self._player.init_render_context(
                    self._get_proc_address,
                    on_frame_ready=self._notify_mpv_frame_ready,
                )
                if (not self._explicit_frame_timer) and (not self._player.has_update_callback()):
                    self._render_timer.start()
            except Exception as exc:
                _eprint(f"qt-shell libmpv initializeGL failed: {exc}")

        def paintGL(self) -> None:  # noqa: N802
            try:
                # Always clear to opaque black first so idle/transition frames
                # never reveal the compositor/desktop through this surface.
                ctx = QOpenGLContext.currentContext()
                if ctx is not None:
                    f = ctx.functions()
                    f.glViewport(0, 0, int(self.width()), int(self.height()))
                    f.glClearColor(0.0, 0.0, 0.0, 1.0)
                    f.glClear(0x00004000)  # GL_COLOR_BUFFER_BIT
                if self._player.render_context_ready():
                    self._player.render(
                        fbo=int(self.defaultFramebufferObject()),
                        width=int(self.width()),
                        height=int(self.height()),
                    )
            except Exception as exc:
                if not self._render_error_logged:
                    _eprint(f"qt-shell libmpv paintGL failed: {exc}")
                    self._render_error_logged = True

        def closeEvent(self, event) -> None:  # noqa: N802
            try:
                self._render_timer.stop()
            except Exception:
                pass
            super().closeEvent(event)

    stream = (args.stream or "").strip()
    ipc_path = (args.ipc_path or "").strip()
    runtime_status_file = _qt_runtime_status_file()
    runtime_control_file = _qt_runtime_control_file()
    if ipc_path:
        try:
            if os.path.exists(ipc_path):
                os.remove(ipc_path)
        except Exception:
            pass
    if runtime_status_file:
        try:
            if os.path.exists(runtime_status_file):
                os.remove(runtime_status_file)
        except Exception:
            pass
    if runtime_control_file:
        try:
            if os.path.exists(runtime_control_file):
                os.remove(runtime_control_file)
        except Exception:
            pass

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
            video_widget = _LibMpvVideoWidget(win, libmpv_player)
        except Exception as exc:
            _eprint(f"qt-shell libmpv disabled, falling back to mpv subprocess: {exc}")
            use_libmpv = False
            libmpv_player = None
            video_widget = QWidget(win)
            video_widget.setObjectName("video-surface")
            video_widget.setStyleSheet("background: #000;")
            try:
                video_widget.setAttribute(Qt.WA_NativeWindow, True)
            except Exception:
                pass
    else:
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
    # Runtime layering behavior should follow the active Qt platform plugin.
    # If delegate forces xcb on a Wayland host, keep X11 overlay semantics.
    if qpa_platform in ("xcb", "x11") or qpa_platform.startswith("xcb:"):
        is_wayland = False
    elif qpa_platform:
        is_wayland = "wayland" in qpa_platform
    else:
        is_wayland = host_session_type == "wayland"
    use_wayland_window_flags = _prefer_wayland_window_flags(qpa_platform, host_session_type)
    overlay_toplevel_mode = (os.getenv("RELAYTV_QT_OVERLAY_TOPLEVEL") or "auto").strip().lower()
    force_toplevel = overlay_toplevel_mode in ("1", "true", "yes", "on")
    force_child = overlay_toplevel_mode in ("0", "false", "no", "off")
    use_toplevel_overlay = force_toplevel or (not force_child and not is_wayland)
    arch = (platform.machine() or "").strip().lower()
    # NUC/amd64 Wayland stacks are more likely to stall libmpv repaint when a
    # transparent top-level overlay is present; keep child-overlay there.
    # On Raspberry Pi/ARM, top-level overlay has been the more reliable path.
    libmpv_force_child_arch = arch in ("x86_64", "amd64")
    if (
        use_libmpv
        and libmpv_force_child_arch
        and use_toplevel_overlay
        and (not _env_bool("RELAYTV_QT_LIBMPV_TOPLEVEL_OVERLAY", False))
    ):
        # In libmpv mode, a full-screen transparent top-level overlay can cause
        # compositors to throttle/occlude the underlying GL surface, resulting in
        # audio-only playback and black video. Keep overlay in-window by default.
        use_toplevel_overlay = False
        if debug:
            _eprint(
                "qt-shell: libmpv forcing child overlay (set RELAYTV_QT_LIBMPV_TOPLEVEL_OVERLAY=1 to override)"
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
    overlay_last_rect = None
    overlay_load_deferred: list[callable] = []
    if overlay_enabled:
        if debug:
            mode = "toplevel" if use_toplevel_overlay else "child"
            render_mode = "software" if overlay_software_mode else "default"
            _eprint(
                f"qt-shell overlay mode={mode} render={render_mode} session={host_session_type or 'unknown'} qpa={qpa_platform or 'default'}"
            )

        if use_toplevel_overlay:
            # Keep overlay in a dedicated transparent top-level window.
            # On some X11/GPU stacks, native mpv rendering to the video widget can occlude
            # child widgets even when raised.
            overlay_win = QMainWindow()
            overlay_win.setWindowTitle("RelayTV Qt Overlay")
            # Wayland compositors can treat Qt.Tool as a transient that fails to
            # layer above fullscreen surfaces; prefer a regular top-level window.
            overlay_flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
            if use_wayland_window_flags:
                overlay_flags |= Qt.Window
            else:
                overlay_flags |= Qt.Tool
            if not use_wayland_window_flags:
                overlay_flags |= Qt.X11BypassWindowManagerHint
            overlay_win.setWindowFlags(overlay_flags)
            overlay_win.setAttribute(Qt.WA_TranslucentBackground, True)
            if not use_wayland_window_flags:
                overlay_win.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            overlay = QWebEngineView(overlay_win)  # type: ignore[operator]
        else:
            # Wayland-safe mode: use a child overlay to avoid compositor-specific
            # black/opaque behavior on transparent top-level windows.
            parent_widget = win if is_wayland else video_widget
            overlay_parent_is_main_window = bool(parent_widget is win)
            overlay = QWebEngineView(parent_widget)  # type: ignore[operator]
            if overlay_parent_is_main_window:
                overlay.setGeometry(win.rect())
            else:
                overlay.setGeometry(video_widget.rect())
            try:
                overlay.setAttribute(Qt.WA_AlwaysStackOnTop, True)
            except Exception:
                pass
            try:
                # Only subprocess mpv embeds a native child. With libmpv, keep
                # video and overlay in Qt's shared widget composition; native
                # siblings can cover the overlay after renderer recovery.
                if not use_libmpv:
                    overlay.setAttribute(Qt.WA_NativeWindow, True)
            except Exception:
                pass

        overlay.setAttribute(Qt.WA_TranslucentBackground, True)
        if not is_wayland:
            overlay.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        overlay.setStyleSheet("background: transparent;")
        overlay.page().setBackgroundColor(Qt.transparent)
        # Prevent stale idle/overlay UI by disabling persistent cache/profile state.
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
            # Never render Chromium's default "site can't be reached" page over video.
            settings.setAttribute(QWebEngineSettings.ErrorPageEnabled, False)  # type: ignore[union-attr]
        except Exception:
            pass
        _overlay_failures = {"n": 0}
        _overlay_placeholder = {"active": False}
        _overlay_blank_html = (
            "<!doctype html><html><head><meta charset='utf-8'/>"
            "<style>html,body{margin:0;width:100%;height:100%;background:transparent;overflow:hidden;}</style>"
            "</head><body></body></html>"
        )

        def _load_overlay() -> None:
            _overlay_placeholder["active"] = False
            target = _with_cache_buster(args.overlay_url)
            if debug:
                _eprint(f"qt-shell overlay load: {target}")
            overlay.setUrl(QUrl(target))

        def _show_overlay_placeholder() -> None:
            _overlay_placeholder["active"] = True
            try:
                overlay.setHtml(_overlay_blank_html, QUrl("about:blank"))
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
                    _layout_overlay()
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
            QTimer.singleShot(delay_ms, _load_overlay)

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
            QTimer.singleShot(1000, _load_overlay)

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
            QTimer.singleShot(1000, _load_overlay)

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

        if overlay_watchdog_active:
            overlay_watchdog = QTimer()
            overlay_watchdog.setInterval(overlay_watchdog_ms)
            overlay_watchdog.timeout.connect(_check_overlay_watchdog)
            overlay_watchdog.start()

        overlay.loadFinished.connect(_on_overlay_load_finished)
        if debug:
            overlay.loadStarted.connect(lambda: _eprint("qt-shell overlay loadStarted"))
        overlay_load_deferred.append(_load_overlay)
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
        native_toast_host = _NativeToastLayer(toast_parent, overlay_url=args.overlay_url)
        if native_toast_toplevel:
            toast_flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
            if use_wayland_window_flags:
                toast_flags |= Qt.Window
            else:
                toast_flags |= Qt.Tool | Qt.X11BypassWindowManagerHint
            native_toast_host.setWindowFlags(toast_flags)
            native_toast_host.setAttribute(Qt.WA_TranslucentBackground, True)
            if not use_wayland_window_flags:
                native_toast_host.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        native_toast_host.hide()

    if native_idle_enabled:
        native_idle_toplevel = _native_idle_overlay_use_toplevel(use_libmpv=use_libmpv)
        idle_parent = None if native_idle_toplevel else win
        native_idle_host = _NativeIdleLayer(
            idle_parent,
            overlay_url=args.overlay_url,
            on_locale_changed=(
                native_toast_host.set_locale if native_toast_host is not None else None
            ),
        )
        if native_idle_toplevel:
            idle_flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
            if use_wayland_window_flags:
                idle_flags |= Qt.Window
            else:
                idle_flags |= Qt.Tool | Qt.X11BypassWindowManagerHint
            native_idle_host.setWindowFlags(idle_flags)
            native_idle_host.setAttribute(Qt.WA_TranslucentBackground, True)
            if not use_wayland_window_flags:
                native_idle_host.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        native_idle_host.hide()

    def _layout_overlay() -> None:
        nonlocal overlay_last_rect
        # Keep overlay/toast layers exactly aligned with the visible player bounds.
        if overlay is None and native_toast_host is None and native_idle_host is None:
            return
        if overlay_win is not None:
            rect = win.frameGeometry()
            if overlay_last_rect != rect:
                overlay_win.setGeometry(rect)
                overlay_last_rect = rect
            if native_toast_host is not None:
                native_toast_host.setGeometry(overlay_win.rect())
                native_toast_host.raise_()
            return
        target_rect = win.rect() if overlay_parent_is_main_window else video_widget.rect()
        if overlay is not None:
            # Child-overlay mode: fit the video surface and keep highest z-order.
            overlay.setGeometry(target_rect)
            overlay.raise_()
        if native_toast_host is not None:
            if native_toast_toplevel:
                native_toast_host.setGeometry(win.frameGeometry())
            else:
                native_toast_host.setGeometry(target_rect)
            native_toast_host.raise_()
        if native_idle_host is not None:
            if native_idle_toplevel:
                native_idle_host.setGeometry(win.frameGeometry())
            else:
                native_idle_host.setGeometry(win.rect())
            if native_idle_host.isVisible():
                native_idle_host.raise_()

    def _playback_surface_active() -> bool:
        if libmpv_player is not None:
            try:
                snap = libmpv_player.runtime_snapshot()
                if not isinstance(snap, dict):
                    return False
                if snap.get("mpv_runtime_playback_active") is True:
                    return True
                # YouTube and other network-backed starts can briefly flap
                # playback_active false while a stream is already loaded.
                # Keep the playback surface visible until the loaded path is
                # fully cleared, otherwise the UI visibly falls back to idle
                # and then re-enters playback a moment later.
                path = str(snap.get("mpv_runtime_path") or "").strip()
                if path and snap.get("mpv_runtime_eof_reached") is not True:
                    if (
                        snap.get("mpv_runtime_stream_loaded") is True
                        or snap.get("mpv_runtime_playback_started") is True
                    ):
                        return True
                return False
            except Exception:
                return False
        if subprocess_engine is None or not subprocess_engine.is_running():
            return False
        # mpv runs --idle=yes, so process liveness alone does not imply
        # active playback; consult the IPC snapshot when available.
        snap = subprocess_engine.runtime_snapshot()
        if snap is None:
            return True
        if snap.get("mpv_runtime_playback_active") is True:
            return True
        path = str(snap.get("mpv_runtime_path") or "").strip()
        return bool(path) and snap.get("mpv_runtime_eof_reached") is not True

    def _sync_idle_visibility() -> None:
        if native_idle_host is None:
            return
        idle_active = not _playback_surface_active()
        if idle_active and native_toast_host is not None:
            native_toast_host.clear_all()
        native_idle_host.set_idle_active(idle_active)

    def _nudge_overlay_stack() -> None:
        try:
            if overlay_win is not None:
                overlay_win.raise_()
                if native_toast_host is not None:
                    native_toast_host.raise_()
                return
            if overlay is not None:
                overlay.raise_()
            if native_toast_host is not None:
                native_toast_host.raise_()
            if native_idle_host is not None and native_idle_host.isVisible():
                native_idle_host.raise_()
        except Exception:
            pass

    cursor_mode = _cursor_mode()
    cursor_management_enabled = (not headless_qpa) and cursor_mode in ("hidden", "autohide")
    cursor_persistent_hidden = cursor_management_enabled and cursor_mode == "hidden"
    cursor_autohide_enabled = cursor_management_enabled and cursor_mode == "autohide"
    cursor_autohide_timeout_ms = _cursor_autohide_timeout_ms()
    cursor_hidden_refresh_ms = _cursor_hidden_refresh_ms()
    cursor_hidden = False
    cursor_hide_timer = None
    cursor_force_hide_timer = None
    cursor_sweep_timer = None
    cursor_force_hide_remaining = 0
    cursor_widgets: list[QWidget] = []
    cursor_widget_ids: set[int] = set()
    _cursor_debug(
        "startup "
        f"mode={cursor_mode} enabled={cursor_management_enabled} "
        f"timeout_ms={cursor_autohide_timeout_ms} refresh_ms={cursor_hidden_refresh_ms} "
        f"headless={headless_qpa} qpa={qpa_platform or 'default'}"
    )

    def _set_mouse_tracking(widget: QWidget | None) -> None:
        if widget is None:
            return
        try:
            widget.setMouseTracking(True)
        except Exception:
            pass

    def _install_cursor_filter(widget: QWidget | None, filt: QObject | None) -> None:
        if widget is None or filt is None:
            return
        try:
            widget.installEventFilter(filt)
        except Exception:
            pass

    def _register_cursor_widget(widget: QWidget | None) -> None:
        if widget is None:
            return
        try:
            wid = id(widget)
            if wid in cursor_widget_ids:
                return
            cursor_widget_ids.add(wid)
            cursor_widgets.append(widget)
            _cursor_debug(
                f"register-widget class={widget.__class__.__name__} name={widget.objectName() or '-'}"
            )
        except Exception:
            pass

    def _register_cursor_widget_tree(widget: QWidget | None) -> None:
        if widget is None:
            return
        _register_cursor_widget(widget)
        try:
            for child in widget.findChildren(QWidget):
                _register_cursor_widget(child)
        except Exception:
            pass

    def _register_all_cursor_widgets() -> None:
        try:
            for widget in QApplication.allWidgets():
                _register_cursor_widget(widget)
        except Exception:
            pass

    def _live_cursor_windows() -> list[tuple[object, str]]:
        out: list[tuple[object, str]] = []
        seen: set[int] = set()
        for widget in list(cursor_widgets):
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
            label = f"{widget.__class__.__name__}:{widget.objectName() or '-'}"
            out.append((handle, label))
        try:
            for handle in QGuiApplication.topLevelWindows():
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

    def _set_app_blank_cursor() -> None:
        blank = QCursor(Qt.BlankCursor)
        try:
            if QApplication.overrideCursor() is None:
                app.setOverrideCursor(blank)
            else:
                app.changeOverrideCursor(blank)
        except Exception:
            try:
                app.setOverrideCursor(blank)
            except Exception:
                pass

    def _restore_app_cursor() -> None:
        try:
            for _ in range(8):
                if QApplication.overrideCursor() is None:
                    break
                app.restoreOverrideCursor()
        except Exception:
            try:
                app.restoreOverrideCursor()
            except Exception:
                pass

    def _show_cursor(reason: str = "activity") -> None:
        nonlocal cursor_hidden, cursor_force_hide_remaining
        if not cursor_management_enabled:
            return
        if cursor_persistent_hidden:
            _hide_cursor(reason=f"activity:{reason}")
            return
        try:
            if cursor_force_hide_timer is not None:
                cursor_force_hide_timer.stop()
            cursor_force_hide_remaining = 0
        except Exception:
            pass
        if cursor_hidden:
            _restore_app_cursor()
            for widget in cursor_widgets:
                try:
                    widget.unsetCursor()
                    _cursor_debug(
                        "unset-cursor "
                        f"reason={reason} class={widget.__class__.__name__} name={widget.objectName() or '-'}"
                    )
                except Exception:
                    _cursor_debug(
                        "unset-cursor-failed "
                        f"reason={reason} class={widget.__class__.__name__} "
                        f"name={widget.objectName() or '-'}"
                    )
            for window, owner in _live_cursor_windows():
                try:
                    window.unsetCursor()
                    _cursor_debug(
                        f"unset-window-cursor reason={reason} class={window.__class__.__name__} "
                        f"owner={owner}"
                    )
                except Exception as exc:
                    _cursor_debug(
                        f"unset-window-cursor-failed reason={reason} class={window.__class__.__name__} "
                        f"owner={owner} err={exc!r}"
                    )
            cursor_hidden = False
            _cursor_debug(f"show reason={reason} widgets={len(cursor_widgets)}")
        try:
            if cursor_hide_timer is not None:
                cursor_hide_timer.start(cursor_autohide_timeout_ms)
                _cursor_debug(
                    f"timer-start reason={reason} timeout_ms={cursor_autohide_timeout_ms}"
                )
        except Exception:
            pass

    def _hide_cursor(reason: str = "timer") -> None:
        nonlocal cursor_hidden, cursor_force_hide_remaining
        if not cursor_management_enabled:
            return
        try:
            _register_all_cursor_widgets()
            _set_app_blank_cursor()
            for widget in cursor_widgets:
                try:
                    widget.setCursor(QCursor(Qt.BlankCursor))
                    _cursor_debug(
                        "set-blank-cursor "
                        f"reason={reason} class={widget.__class__.__name__} name={widget.objectName() or '-'}"
                    )
                except Exception:
                    _cursor_debug(
                        "set-blank-cursor-failed "
                        f"reason={reason} class={widget.__class__.__name__} "
                        f"name={widget.objectName() or '-'}"
                    )
            for window, owner in _live_cursor_windows():
                try:
                    window.setCursor(QCursor(Qt.BlankCursor))
                    _cursor_debug(
                        f"set-blank-window-cursor reason={reason} class={window.__class__.__name__} "
                        f"owner={owner}"
                    )
                except Exception as exc:
                    _cursor_debug(
                        f"set-blank-window-cursor-failed reason={reason} class={window.__class__.__name__} "
                        f"owner={owner} err={exc!r}"
                    )
            if not cursor_hidden:
                _cursor_debug(f"hide reason={reason} widgets={len(cursor_widgets)}")
            else:
                _cursor_debug(f"rehide reason={reason} widgets={len(cursor_widgets)}")
            cursor_hidden = True
            try:
                if (
                    cursor_autohide_enabled
                    and is_wayland
                    and cursor_force_hide_timer is not None
                    and (reason != "refresh")
                ):
                    cursor_force_hide_remaining = 8
                    cursor_force_hide_timer.start()
                    _cursor_debug(
                        f"force-hide-timer-start interval_ms=750 remaining={cursor_force_hide_remaining}"
                    )
            except Exception:
                pass
        except Exception:
            _cursor_debug(f"hide-failed reason={reason}")

    def _force_hide_refresh() -> None:
        nonlocal cursor_force_hide_remaining
        if cursor_force_hide_remaining <= 0:
            try:
                if cursor_force_hide_timer is not None:
                    cursor_force_hide_timer.stop()
            except Exception:
                pass
            _cursor_debug("force-hide-timer-stop")
            return
        cursor_force_hide_remaining -= 1
        _hide_cursor(reason="refresh")
        if cursor_force_hide_remaining <= 0:
            try:
                if cursor_force_hide_timer is not None:
                    cursor_force_hide_timer.stop()
            except Exception:
                pass
            _cursor_debug("force-hide-timer-stop")

    class _ResizeFilter(QObject):
        def eventFilter(self, _obj, event):  # noqa: N802 (Qt naming)
            if event.type() == QEvent.Resize:
                _layout_overlay()
            return False

    class _CursorActivityFilter(QObject):
        def eventFilter(self, _obj, event):  # noqa: N802 (Qt naming)
            etype = event.type()
            if etype in (
                QEvent.MouseMove,
                QEvent.MouseButtonPress,
                QEvent.MouseButtonRelease,
                QEvent.Wheel,
            ):
                try:
                    if hasattr(event, "spontaneous") and (not bool(event.spontaneous())):
                        return False
                except Exception:
                    pass
                if cursor_persistent_hidden:
                    _hide_cursor(reason=f"event:{int(etype)}")
                else:
                    _show_cursor(reason=f"event:{int(etype)}")
            return False

    resize_filter = _ResizeFilter()
    video_widget.installEventFilter(resize_filter)
    win.installEventFilter(resize_filter)
    _register_cursor_widget_tree(win)
    _register_cursor_widget_tree(video_widget)
    _set_mouse_tracking(win)
    _set_mouse_tracking(video_widget)
    if overlay_win is not None:
        _register_cursor_widget_tree(overlay_win)
        _set_mouse_tracking(overlay_win)
    if native_idle_host is not None:
        _register_cursor_widget_tree(native_idle_host)
        _set_mouse_tracking(native_idle_host)
    if native_toast_host is not None:
        _register_cursor_widget_tree(native_toast_host)
        _set_mouse_tracking(native_toast_host)
    cursor_filter = None
    if cursor_management_enabled:
        cursor_hide_timer = QTimer()
        cursor_hide_timer.setSingleShot(True)
        cursor_hide_timer.timeout.connect(lambda: _hide_cursor(reason="timer"))
        cursor_force_hide_timer = QTimer()
        cursor_force_hide_timer.setInterval(750)
        cursor_force_hide_timer.timeout.connect(_force_hide_refresh)
        cursor_filter = _CursorActivityFilter()
        _install_cursor_filter(win, cursor_filter)
        _install_cursor_filter(video_widget, cursor_filter)
        _install_cursor_filter(overlay_win, cursor_filter)
        _install_cursor_filter(native_idle_host, cursor_filter)
        _install_cursor_filter(native_toast_host, cursor_filter)
        if overlay is not None:
            _register_cursor_widget_tree(overlay)
            _install_cursor_filter(overlay, cursor_filter)
        if cursor_persistent_hidden:
            cursor_sweep_timer = QTimer()
            cursor_sweep_timer.setInterval(cursor_hidden_refresh_ms)
            cursor_sweep_timer.timeout.connect(lambda: _hide_cursor(reason="sweep"))
            cursor_sweep_timer.start()

    if headless_qpa:
        # Offscreen/minimal platforms do not represent a real window stack.
        # Keep a small realized widget tree without fullscreen window semantics.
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
                overlay_win.activateWindow()
            except Exception:
                pass
    if overlay is not None and overlay_win is None:
        overlay.show()
        overlay.raise_()
    for fn in overlay_load_deferred:
        QTimer.singleShot(0, fn)
    _layout_overlay()
    _sync_idle_visibility()
    if cursor_management_enabled:
        QTimer.singleShot(0, lambda: _hide_cursor(reason="startup"))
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

    if use_libmpv and libmpv_player is not None and stream:
        initial_stream = stream
        initial_audio = args.audio or None
        initial_start = args.start
        initial_load_attempts = {"n": 0}

        def _load_initial_libmpv_stream() -> None:
            if libmpv_player is None:
                return
            initial_load_attempts["n"] += 1
            try:
                if not libmpv_player.render_context_ready():
                    if initial_load_attempts["n"] < 80:
                        QTimer.singleShot(50, _load_initial_libmpv_stream)
                        return
                    raise RuntimeError("libmpv render context not ready")
                libmpv_player.load_stream(initial_stream, initial_audio, initial_start)
                _sync_idle_visibility()
                _nudge_overlay_stack()
            except Exception as exc:
                _eprint(f"qt-shell libmpv initial load failed: {exc}")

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

    def _shutdown(*_a):
        nonlocal libmpv_player, subprocess_engine
        try:
            if subprocess_engine is not None:
                subprocess_engine.terminate()
        except Exception:
            pass
        try:
            if libmpv_player is not None:
                libmpv_player.terminate()
        except Exception:
            pass
        app.quit()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    active_engine = libmpv_player if libmpv_player is not None else subprocess_engine
    assert active_engine is not None

    def _on_stream_loaded() -> None:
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
        return runtime_controller.handle_control_file()

    def _write_runtime_status() -> None:
        if not runtime_status_file:
            return
        payload: dict[str, object] = {
            "runtime": "qt_shell_native",
            "alive": True,
            "qt_shell_pid": os.getpid(),
            "ts": time.time(),
            "control_file": runtime_control_file,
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
            payload.update(libmpv_player.runtime_snapshot())
        elif subprocess_engine is not None:
            if subprocess_engine.is_running():
                snap = subprocess_engine.runtime_snapshot()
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
                payload.update(subprocess_engine.idle_snapshot())
        _atomic_write_json(runtime_status_file, payload)

    def _tick() -> None:
        if subprocess_engine is not None and subprocess_engine.exited():
            app.quit()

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
        _tick()
        _handle_runtime_control()
        _sync_idle_visibility()
        _write_runtime_status()

    timer.timeout.connect(_heartbeat)
    timer.start(300)

    rc = app.exec()
    if runtime_status_file:
        try:
            if os.path.exists(runtime_status_file):
                os.remove(runtime_status_file)
        except Exception:
            pass
    _shutdown()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
