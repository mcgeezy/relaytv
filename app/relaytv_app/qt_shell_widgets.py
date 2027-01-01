# SPDX-License-Identifier: GPL-3.0-only
"""PySide6 widget and event-filter classes for the RelayTV Qt shell.

Imported lazily inside ``qt_shell_app.main()`` after Chromium GPU flags are
configured, so ``qt_shell_app`` remains importable on headless systems without
PySide6 and without prematurely loading QtWebEngine.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
from pathlib import Path
import time
from typing import Callable
from urllib.parse import urljoin, urlsplit

from PySide6.QtCore import QEvent, QObject, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QOpenGLContext, QPainter, QPixmap, QRegion
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from . import i18n
from .qt_cursor_filter import _CursorActivityFilter
from .qt_shell_app import (
    _QtLibMpvPlayer,
    _derive_native_idle_public_ui_url,
    _eprint,
    _libmpv_frame_interval_ms,
    _native_idle_device_name,
    _native_idle_forecast_key,
    _native_idle_logo_path,
    _native_idle_qr_enabled,
    _native_idle_qr_size,
    _native_idle_weather_code_label,
    _native_idle_weather_layout,
    _native_idle_weather_signature,
    _native_toast_image_fallback,
    _native_toast_thumb_dir,
    _optional_float,
    _pick_public_idle_qr_url,
    _resolve_native_tv_clock_format,
    _resolve_native_tv_locale,
    format_native_idle_clock,
    format_native_idle_date,
    format_native_idle_weekday,
    logger,
    native_qt_is_rtl,
    qrcode,
)


class _DismissButton(QPushButton):
    """A composited child, or a small non-activating window above native X11 surfaces."""

    def __init__(
        self, win, *, tool_window: bool, use_wayland_window_flags: bool,
        url: str, token_file: str, eligible: Callable[[], bool],
    ):
        super().__init__("×", win)
        self._win = win
        self._eligible = eligible
        self._url = url
        self._token_file = token_file
        self._pending = False
        self._dismissed = False
        self._generation = 0
        self._net = QNetworkAccessManager(self)
        self._net.setProxy(QNetworkProxy(QNetworkProxy.NoProxy))
        if tool_window:
            flags = (
                Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                | Qt.WindowDoesNotAcceptFocus
            )
            if not use_wayland_window_flags:
                flags |= Qt.X11BypassWindowManagerHint
            self.setWindowFlags(flags)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
            self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(50, 50)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet(
            "QPushButton { color:white; background:#dc2626; border:2px solid rgba(0,0,0,150);"
            "border-radius:25px; font-size:36px; font-weight:bold; padding:0; }"
            "QPushButton:hover { background:#ef4444; }"
        )
        self.set_locale(_resolve_native_tv_locale())
        self.clicked.connect(self._dismiss)
        self.hide()

    def set_locale(self, locale_code: str) -> None:
        key = "tv.idle.dismiss_screen"
        text = i18n.t(key, locale=locale_code)
        if not text or text == key:
            text = "Close and disable idle screen"
        self.setToolTip(text)
        self.setAccessibleName(text)

    def rearm(self) -> None:
        # A new stream/dashboard can arrive before the old POST completes.
        self._generation += 1
        self._dismissed = False

    def _can_show(self) -> bool:
        return (
            not self._pending and not self._dismissed and self._eligible()
            and self._win.isVisible() and not self._win.isMinimized()
            # Some XWayland WMs transfer focus to the tool on mouse press.
            and (not self.isWindow() or self._win.isActiveWindow() or self.isActiveWindow())
        )

    def _mask_tool_window(self) -> None:
        if self.isWindow():
            # Bare X11 has no compositor to blend the transparent corners.
            self.setMask(QRegion(self.rect(), QRegion.Ellipse))

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._mask_tool_window()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._mask_tool_window()

    def reveal(self) -> None:
        if not self.isVisible() and self._can_show():
            self._position()
            self.show()
            self.raise_()

    def _position(self) -> None:
        rect = self._win.frameGeometry() if self.isWindow() else self._win.rect()
        self.move(rect.x() + rect.width() - self.width() - 20, rect.y() + 20)

    def sync_stack(self) -> None:
        if self.isHidden():
            return
        if not self._can_show():
            self.hide()
            return
        self._position()
        self.raise_()

    def _dismiss(self) -> None:
        if not self.isVisible() or not self._can_show():
            return
        self.hide()
        request = QNetworkRequest(QUrl(self._url))
        request.setAttribute(
            QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.ManualRedirectPolicy,
        )
        request.setTransferTimeout(4000)
        request.setRawHeader(b"Content-Type", b"application/json")
        if self._token_file:
            try:
                token = Path(self._token_file).read_bytes().strip()
            except OSError:
                return
            if not token or b"\r" in token or b"\n" in token:
                return
            request.setRawHeader(b"X-RelayTV-Dismiss-Token", token)
        generation = self._generation
        self._pending = True
        reply = self._net.post(request, b"{}")

        def finished():
            self._pending = False
            status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
            self._dismissed = (
                self._generation == generation
                and reply.error() == reply.NetworkError.NoError
                and 200 <= (status or 0) < 300
            )
            reply.deleteLater()

        reply.finished.connect(finished)


class _NativeToastLayer(QWidget):
    def __init__(self, parent: QWidget | None, *, overlay_url: str, on_raised=None):
        super().__init__(parent)
        self._on_raised = on_raised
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
            if reply.error() != reply.NetworkError.NoError:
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
                thumb_dir = _native_toast_thumb_dir()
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
            manual_policy = getattr(QNetworkRequest.RedirectPolicy, "ManualRedirectPolicy", None)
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
        if self._on_raised:
            self._on_raised()
        ttl_sec = max(0.8, float(payload.get("duration") or 4.0))
        ttl_ms = min(30000, max(800, int(ttl_sec * 1000.0)))
        QTimer.singleShot(ttl_ms, lambda w=frame: self._remove_toast(w))


_NATIVE_IDLE_REQUEST_TIMEOUT_MS = 8000


class _NativeIdleLayer(QWidget):
    def __init__(
        self,
        parent: QWidget | None,
        *,
        overlay_url: str,
        on_locale_changed=None,
        on_raised=None,
    ):
        super().__init__(parent)
        self._on_raised = on_raised
        self._overlay_url = str(overlay_url or "")
        self._idle_active: bool | None = None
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
        self._last_forecast_key = ""
        self._weather_signature = ""
        self._pending_weather_signature = ""
        self._settings_pending = False
        self._settings_req_gen = 0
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
            "background:rgba(255,255,255,8); border:1px solid rgba(130,170,220,64);"
            " border-radius:14px;"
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
        self._weather_refresh = QTimer(self)
        self._weather_refresh.setInterval(180000)
        self._weather_refresh.timeout.connect(lambda: self._refresh_weather(force=True))
        self._update_clock()
        self._apply_qr_visibility(False)
        self._apply_weather(None, None)
        self.hide()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._qr_refresh.start()
        self._weather_refresh.start()

    def hideEvent(self, event) -> None:
        # Nothing on this layer is visible, so stop polling the backend.
        self._qr_refresh.stop()
        self._weather_refresh.stop()
        super().hideEvent(event)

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
        # Parented to the reply, so it dies with it. abort() emits finished.
        abort_timer = QTimer(reply)
        abort_timer.setSingleShot(True)
        abort_timer.timeout.connect(reply.abort)
        reply.finished.connect(abort_timer.stop)
        abort_timer.start(_NATIVE_IDLE_REQUEST_TIMEOUT_MS)

    def _finish_json_request(self, reply, callback) -> None:
        try:
            if reply.error() != reply.NetworkError.NoError:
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

    def refresh_settings(self, *, idle_entry: bool = False) -> None:
        # A pre-save timer reply must not roll back a newer socket refresh.
        self._settings_pending = True
        self._settings_req_gen += 1
        generation = self._settings_req_gen

        def on_settings(payload):
            if generation != self._settings_req_gen:
                return
            self._settings_pending = False
            if not self.isVisible():
                return
            if not isinstance(payload, dict) and self._last_settings_payload is not None:
                if idle_entry:
                    self._refresh_weather(force=True)
                return
            self._apply_settings(payload)

        self._request_json("/settings", on_settings)

    def _refresh_qr(self, *, idle_entry: bool = False) -> None:
        # Only an entry or a newer save can supersede an outstanding GET.
        if idle_entry or not self._settings_pending:
            self.refresh_settings(idle_entry=idle_entry)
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
            previous = self._last_settings_payload or {}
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
            self._refresh_weather(
                payload,
                redraw=any(previous.get(k) != payload.get(k) for k in ("weather", "idle_panels")),
            )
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
        self, settings_payload: object | None = None, *, force: bool = False, redraw: bool = False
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
            self._pending_weather_signature = self._weather_signature = ""
            self._apply_weather(None, payload)
            return
        sig = _native_idle_weather_signature(payload)
        if sig == self._pending_weather_signature:
            return
        if not force and sig == self._weather_signature and self._weather_frame.isVisible():
            # A new location label or panel layout needs no new forecast.
            if redraw:
                self._apply_weather(self._last_weather_payload, payload)
            return
        if sig != self._weather_signature:
            self._weather_signature = ""
            # Translate the current forecast immediately on locale changes.
            # A new location or unit system needs its own measurements.
            compatible = self._last_forecast_key == _native_idle_forecast_key(payload)
            self._apply_weather(self._last_weather_payload if compatible else None, payload)
        self._pending_weather_signature = sig
        self._weather_req_gen += 1
        req_gen = self._weather_req_gen

        def _on_weather(data: object, gen: int = req_gen, fallback_settings=dict(payload)):
            if gen != self._weather_req_gen:
                return
            self._pending_weather_signature = ""
            if not self.isVisible():
                return
            self._weather_signature = sig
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
            self._last_weather_payload = None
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
        self._last_forecast_key = _native_idle_forecast_key(settings)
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
        if active == self._idle_active and active == self.isVisible():
            return
        self._idle_active = active
        if active:
            self._update_clock()
            # Let the settings reply refresh weather once, even after a long
            # playback with the same settings and a still-populated panel.
            self._weather_req_gen += 1
            self._pending_weather_signature = self._weather_signature = ""
            self.show()
            self._refresh_qr(idle_entry=True)
            self.raise_()
            if self._on_raised:
                self._on_raised()
        else:
            self.hide()


class _LibMpvFrameBridge(QObject):
    frame_ready = Signal()


class _LibMpvVideoWidget(QOpenGLWidget):
    def __init__(self, parent: QWidget | None, player: _QtLibMpvPlayer):
        super().__init__(parent)
        self._player = player
        self.setObjectName("video-surface")
        self.setStyleSheet("background: #000;")
        if getattr(player, "require_render_context", False):
            # paintGL clears the whole FBO. Suppress Qt's extra invalidation,
            # which hits GL_INVALID_ENUM on EGLFS after libmpv unbinds it.
            self.setUpdateBehavior(QOpenGLWidget.UpdateBehavior.PartialUpdate)
        self.render_failed = False
        self._frame_scheduled = False
        self._frame_bridge = _LibMpvFrameBridge(self)
        self._frame_bridge.frame_ready.connect(
            self._on_mpv_frame_ready, Qt.QueuedConnection
        )
        self._explicit_frame_timer, frame_ms = _libmpv_frame_interval_ms()
        self._render_timer = QTimer(self)
        self._render_timer.setInterval(frame_ms)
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

    def release_render_context(self) -> None:
        """Free the mpv render context with this widget's GL context current."""
        release = getattr(self._player, "release_render_context", None)
        if not callable(release) or not self._player.render_context_ready():
            return
        current = False
        try:
            self.makeCurrent()
            current = True
        except Exception as exc:
            _eprint(f"qt-shell libmpv makeCurrent failed: {exc}")
        try:
            release()
        finally:
            if current:
                try:
                    self.doneCurrent()
                except Exception:
                    pass

    def initializeGL(self) -> None:  # noqa: N802
        self.render_failed = False
        try:
            # Runs once per GL context, so a recreated context re-hooks itself.
            self.context().aboutToBeDestroyed.connect(self.release_render_context)
        except Exception as exc:
            _eprint(f"qt-shell libmpv context teardown hook failed: {exc}")
        try:
            self._player.init_render_context(
                self._get_proc_address,
                on_frame_ready=self._notify_mpv_frame_ready,
            )
            if (not self._explicit_frame_timer) and (not self._player.has_update_callback()):
                self._render_timer.start()
        except Exception as exc:
            self.render_failed = True
            _eprint(f"qt-shell libmpv initializeGL failed: {exc}")

    def paintGL(self) -> None:  # noqa: N802
        try:
            # Always clear to opaque black first so idle/transition frames
            # never reveal the compositor/desktop through this surface.
            # The default FBO is sized in device pixels, not logical ones.
            try:
                ratio = max(1.0, float(self.devicePixelRatioF() or 1.0))
            except Exception:
                ratio = 1.0
            width = int(round(self.width() * ratio))
            height = int(round(self.height() * ratio))
            ctx = QOpenGLContext.currentContext()
            fbo = int(self.defaultFramebufferObject())
            if ctx is None or not fbo:
                raise RuntimeError("missing Qt OpenGL context or framebuffer")
            f = ctx.functions()
            f.glViewport(0, 0, width, height)
            f.glClearColor(0.0, 0.0, 0.0, 1.0)
            f.glClear(0x00004000)  # GL_COLOR_BUFFER_BIT
            if self._player.render_context_ready():
                self._player.render(
                    fbo=fbo,
                    width=width,
                    height=height,
                )
        except Exception as exc:
            if not self.render_failed:
                _eprint(f"qt-shell libmpv paintGL failed: {exc}")
                self.render_failed = True

    def closeEvent(self, event) -> None:  # noqa: N802
        try:
            self._render_timer.stop()
        except Exception:
            pass
        try:
            self.release_render_context()
        except Exception as exc:
            _eprint(f"qt-shell libmpv render context release failed: {exc}")
        super().closeEvent(event)


class _ResizeFilter(QObject):
    def __init__(self, on_resize: Callable[[], None], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._on_resize = on_resize

    def eventFilter(self, _obj, event):  # noqa: N802 (Qt naming)
        if event.type() in (
            QEvent.Resize, QEvent.Move, QEvent.Show, QEvent.Hide, QEvent.WindowStateChange,
            QEvent.WindowActivate, QEvent.WindowDeactivate, QEvent.ScreenChangeInternal,
        ):
            self._on_resize()
        return False


NativeToastLayer = _NativeToastLayer
NativeIdleLayer = _NativeIdleLayer
LibMpvFrameBridge = _LibMpvFrameBridge
LibMpvVideoWidget = _LibMpvVideoWidget
ResizeFilter = _ResizeFilter
CursorActivityFilter = _CursorActivityFilter
