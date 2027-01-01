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
import math
import os
from pathlib import Path
import time
from typing import Callable
from urllib.parse import urljoin, urlsplit

from PySide6.QtCore import QEvent, QObject, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QGuiApplication, QOpenGLContext, QPainter, QPainterPath, QPixmap, QRegion
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSlider, QSizePolicy, QVBoxLayout, QWidget,
)

from . import i18n
from .qt_shell_engine import extract_dvr_status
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


def _configure_control_window(widget, use_wayland_window_flags):
    flags = (
        Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        | Qt.WindowDoesNotAcceptFocus
    )
    if not use_wayland_window_flags:
        flags |= Qt.X11BypassWindowManagerHint
    widget.setWindowFlags(flags)
    widget.setAttribute(Qt.WA_ShowWithoutActivating, True)
    widget.setAttribute(Qt.WA_TranslucentBackground, True)


class _DismissGLSurface(QOpenGLWidget):
    """GPU-composited disc so the red × stays above child QWebEngineView RHI layers.

    QtWebEngine's internal QQuickWidget sets WA_AlwaysStackOnTop for transparent
    pages, which composites after the regular QWidget backing store. A child
    QOpenGLWidget with WA_AlwaysStackOnTop composites after that QQuickWidget
    when raised, keeping the × visible over opaque idle pages while preserving
    QPushButton hit-testing and cursor behavior.
    """

    def __init__(self, button: QPushButton):
        super().__init__(button)
        self._button = button
        self.setAttribute(Qt.WA_AlwaysStackOnTop, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setGeometry(button.rect())

    def paintGL(self) -> None:  # noqa: N802
        try:
            ctx = QOpenGLContext.currentContext()
            if ctx is None or not ctx.isValid() or not self.isValid():
                raise RuntimeError("Invalid dismiss context")
            self._paint_disc(ctx)
        except Exception:
            # Retire the broken layer outside the current GL paint callback.
            QTimer.singleShot(0, self._button._fallback_surface)

    def _paint_disc(self, ctx):
        from PySide6.QtCore import QPointF, QRectF
        from PySide6.QtGui import QPen

        funcs = ctx.functions()
        funcs.glClearColor(0.0, 0.0, 0.0, 0.0)
        funcs.glClear(0x00004000)
        painter = QPainter(self)
        if not painter.isActive():
            raise RuntimeError("Dismiss painter unavailable")
        painter.setRenderHint(QPainter.Antialiasing)
        fill = QColor("#ef4444" if self._button.underMouse() else "#dc2626")
        painter.setPen(QPen(QColor(0, 0, 0, 150), 2.0))
        painter.setBrush(fill)
        painter.drawEllipse(QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0))
        painter.setPen(QPen(QColor("#ffffff"), 3.2, Qt.SolidLine, Qt.RoundCap))
        cx, cy, arm = self.width() / 2.0, self.height() / 2.0, 8.0
        painter.drawLine(QPointF(cx - arm, cy - arm), QPointF(cx + arm, cy + arm))
        painter.drawLine(QPointF(cx + arm, cy - arm), QPointF(cx - arm, cy + arm))
        painter.end()


class _DismissButton(QPushButton):
    """A composited child, or a small non-activating window above native X11 surfaces."""

    def __init__(
        self, win, *, tool_window: bool, use_wayland_window_flags: bool,
        url: str, token_file: str, eligible: Callable[[], bool],
        gl_overlay: bool = False,
    ):
        super().__init__("×", win)
        self._win = win
        self._eligible = eligible
        self._url = url
        self._token_file = token_file
        self._pending = False
        self._dismissed = False
        self._generation = 0
        self._surface: _DismissGLSurface | None = None
        self._net = QNetworkAccessManager(self)
        self._net.setProxy(QNetworkProxy(QNetworkProxy.NoProxy))
        if tool_window:
            _configure_control_window(self, use_wayland_window_flags)
        self.setFixedSize(50, 50)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        # Always paint the native button underneath. A failed context may
        # prevent initializeGL and paintGL from being called at all.
        self.setStyleSheet(
            "QPushButton { color:white; background:#dc2626; border:2px solid rgba(0,0,0,150);"
            "border-radius:25px; font-size:36px; font-weight:bold; padding:0; }"
            "QPushButton:hover { background:#ef4444; }"
        )
        if gl_overlay and not tool_window:
            self._surface = _DismissGLSurface(self)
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

    def available(self):
        return not self._pending and not self._dismissed

    def _can_show(self) -> bool:
        return (
            self.available() and self._eligible()
            and self._win.isVisible() and not self._win.isMinimized()
            # Some XWayland WMs transfer focus to the tool on mouse press.
            and (not self.isWindow() or self._win.isActiveWindow() or self.isActiveWindow())
        )

    def _mask_tool_window(self) -> None:
        if self.isWindow():
            # Bare X11 has no compositor to blend the transparent corners.
            self.setMask(QRegion(self.rect(), QRegion.Ellipse))

    def _check_surface(self):
        # Qt can skip paintGL altogether when context creation fails.
        if self.isVisible() and self._surface is not None and not self._surface.isValid():
            self._fallback_surface()

    def _fallback_surface(self):
        if self._surface is None:
            return
        surface, self._surface = self._surface, None
        surface.hide()
        # WebEngine's opaque RHI layer can obscure even a raised backing
        # store button. On X11 use the same non-activating tool as native mpv.
        if QGuiApplication.platformName() == "xcb":
            visible = self.isVisible()
            _configure_control_window(self, False)
            if visible:
                self.reveal()
        self.update()

    def _sync_gl_surface(self) -> None:
        if self._surface is not None:
            try:
                self._surface.setGeometry(self.rect())
                self._surface.raise_()
                self._surface.update()
                self._win.update()
            except RuntimeError:
                pass

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._mask_tool_window()
        if self._surface is not None:
            self._surface.setGeometry(self.rect())

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._mask_tool_window()
        self._sync_gl_surface()
        if self._surface is not None:
            QTimer.singleShot(100, self._check_surface)

    def hideEvent(self, event):  # noqa: N802
        super().hideEvent(event)
        if self._surface is not None:
            try:
                self._win.update()
            except RuntimeError:
                pass

    def enterEvent(self, event):  # noqa: N802
        super().enterEvent(event)
        if self._surface is not None:
            self._surface.update()

    def leaveEvent(self, event):  # noqa: N802
        super().leaveEvent(event)
        if self._surface is not None:
            self._surface.update()

    def reveal(self) -> None:
        if not self.isVisible() and self._can_show():
            self._position()
            self.show()
            self.raise_()
            self._sync_gl_surface()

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
        self._sync_gl_surface()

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


def _seconds(value):
    number = _optional_float(value)
    return number if number is not None and math.isfinite(number) else 0.0


def _timestamp(seconds):
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}:" if hours else "") + f"{minutes:02}:{seconds:02}"


class _SeekSlider(QSlider):
    """Thin monochromatic/cyan seek bar that expands smoothly on hover or drag."""

    cancelled = Signal()

    def __init__(self, parent):
        super().__init__(Qt.Horizontal, parent)
        self.setRange(0, 10000)
        self.setFixedHeight(26)
        self.setMouseTracking(True)
        self._hovered = False
        self._expand = 0.0
        self._expand_target = 0.0
        self._expand_timer = QTimer(self)
        self._expand_timer.setInterval(16)
        self._expand_timer.timeout.connect(self._step_expand)

    def _set_expand_target(self, target: float) -> None:
        self._expand_target = 1.0 if target else 0.0
        if abs(self._expand - self._expand_target) < 0.01:
            self._expand = self._expand_target
            self._expand_timer.stop()
            self.update()
            return
        if not self._expand_timer.isActive():
            self._expand_timer.start()

    def _step_expand(self) -> None:
        delta = self._expand_target - self._expand
        if abs(delta) <= 0.18:
            self._expand = self._expand_target
            self._expand_timer.stop()
        else:
            self._expand += delta * 0.35
        self.update()

    def _sync_hover_expand(self) -> None:
        self._set_expand_target(1.0 if (self._hovered or self.isSliderDown()) else 0.0)

    def enterEvent(self, event):  # noqa: N802
        self._hovered = True
        self._sync_hover_expand()
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._hovered = False
        self._sync_hover_expand()
        super().leaveEvent(event)

    def hideEvent(self, event):  # noqa: N802
        self._hovered = False
        self._expand = 0.0
        self._expand_target = 0.0
        self._expand_timer.stop()
        super().hideEvent(event)

    def _move(self, event):
        fraction = (event.position().x() - 8) / max(1, self.width() - 16)
        self.setSliderPosition(round(self.maximum() * fraction))
        event.accept()

    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.setSliderDown(True)
            self._sync_hover_expand()
            self._move(event)

    def mouseMoveEvent(self, event):  # noqa: N802
        if self.isSliderDown():
            self._move(event)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if self.isSliderDown() and event.button() == Qt.LeftButton:
            self._move(event)
            self.setSliderDown(False)
            self._sync_hover_expand()

    def wheelEvent(self, event):  # noqa: N802
        event.accept()

    def event(self, event):
        if event.type() == QEvent.UngrabMouse and self.isSliderDown():
            self.cancelled.emit()
        return super().event(event)

    def paintEvent(self, event):  # noqa: N802
        from PySide6.QtCore import QRectF

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        margin = 8.0
        track_w = max(1.0, float(self.width()) - margin * 2.0)
        cy = float(self.height()) / 2.0
        expand = 1.0 if self.isSliderDown() else self._expand
        track_h = 4.0 + 3.5 * expand
        knob_r = 5.5 + 2.5 * expand
        radius = track_h / 2.0
        maximum = max(1, self.maximum())
        fraction = max(0.0, min(1.0, float(self.sliderPosition()) / float(maximum)))
        knob_x = margin + track_w * fraction

        painter.setPen(Qt.NoPen)
        # Unfilled track
        painter.setBrush(QColor(255, 255, 255, 64 if self.isEnabled() else 36))
        painter.drawRoundedRect(QRectF(margin, cy - radius, track_w, track_h), radius, radius)

        # Played progress — RelayTV cyan reserved exclusively for playback progress
        fill_w = max(0.0, knob_x - margin)
        if fill_w > 0.0:
            painter.setBrush(QColor("#38bdf8") if self.isEnabled() else QColor(255, 255, 255, 72))
            painter.drawRoundedRect(QRectF(margin, cy - radius, fill_w, track_h), radius, radius)

        # Monochromatic white handle knob
        if self.isEnabled():
            if expand > 0.05:
                painter.setBrush(QColor(255, 255, 255, int(46 * expand)))
                painter.drawEllipse(
                    QRectF(knob_x - (knob_r + 3.0), cy - (knob_r + 3.0), (knob_r + 3.0) * 2, (knob_r + 3.0) * 2)
                )
            painter.setBrush(QColor("#ffffff"))
            painter.drawEllipse(QRectF(knob_x - knob_r, cy - knob_r, knob_r * 2, knob_r * 2))
        painter.end()


class _TransportIcon(QPushButton):
    """Draw crisp white monochromatic media symbols, independent of emoji fonts."""

    symbol = ""

    def paintEvent(self, event):  # noqa: N802
        super().paintEvent(event)
        if not self.symbol:
            return
        from PySide6.QtCore import QRectF
        from PySide6.QtGui import QFont, QPen

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.translate(self.width() / 2.0, self.height() / 2.0)
        white = QColor("#ffffff")
        if not self.isEnabled():
            painter.setOpacity(0.38)

        if self.symbol == "pause":
            painter.setPen(Qt.NoPen)
            painter.setBrush(white)
            for x in (-7.5, 2.5):
                painter.drawRoundedRect(QRectF(x, -11.0, 5.0, 22.0), 1.6, 1.6)
        elif self.symbol == "play":
            painter.setPen(Qt.NoPen)
            painter.setBrush(white)
            path = QPainterPath()
            path.moveTo(-7.0, -11.0)
            path.lineTo(10.0, 0.0)
            path.lineTo(-7.0, 11.0)
            path.closeSubpath()
            painter.drawPath(path)
        elif self.symbol == "next":
            painter.setPen(Qt.NoPen)
            painter.setBrush(white)
            path = QPainterPath()
            path.moveTo(-9.0, -8.5)
            path.lineTo(4.0, 0.0)
            path.lineTo(-9.0, 8.5)
            path.closeSubpath()
            painter.drawPath(path)
            painter.drawRoundedRect(QRectF(6.0, -8.5, 3.0, 17.0), 1.0, 1.0)
        elif self.symbol in ("back10", "forward10"):
            r = 12.0
            pen = QPen(white, 1.9, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            rect = QRectF(-r, -r, r * 2.0, r * 2.0)
            if self.symbol == "back10":
                # Open top-left gap, arrow pointing counter-clockwise at top
                painter.drawArc(rect, 92 * 16, -295 * 16)
                arrow = QPainterPath()
                arrow.moveTo(-0.5, -r - 3.6)
                arrow.lineTo(-5.2, -r + 0.2)
                arrow.lineTo(0.2, -r + 3.6)
                painter.drawPath(arrow)
            else:
                # Open top-right gap, arrow pointing clockwise at top
                painter.drawArc(rect, 88 * 16, 295 * 16)
                arrow = QPainterPath()
                arrow.moveTo(0.5, -r - 3.6)
                arrow.lineTo(5.2, -r + 0.2)
                arrow.lineTo(-0.2, -r + 3.6)
                painter.drawPath(arrow)
            font = QFont(self.font())
            font.setPixelSize(10)
            font.setWeight(QFont.DemiBold)
            painter.setFont(font)
            painter.setPen(white)
            painter.drawText(QRectF(-10.0, -6.5, 20.0, 15.0), Qt.AlignCenter, "10")
        elif self.symbol == "audio":
            painter.setPen(Qt.NoPen)
            painter.setBrush(white)
            cone = QPainterPath()
            cone.moveTo(-10.5, -3.5)
            cone.lineTo(-6.0, -3.5)
            cone.lineTo(-1.0, -8.0)
            cone.lineTo(-1.0, 8.0)
            cone.lineTo(-6.0, 3.5)
            cone.lineTo(-10.5, 3.5)
            cone.closeSubpath()
            painter.drawPath(cone)
            wave_pen = QPen(white, 1.8, Qt.SolidLine, Qt.RoundCap)
            painter.setPen(wave_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawArc(QRectF(-3.5, -5.0, 9.0, 10.0), -48 * 16, 96 * 16)
            painter.drawArc(QRectF(-1.5, -8.0, 12.5, 16.0), -50 * 16, 100 * 16)
        elif self.symbol == "subtitle":
            box = QRectF(-14.5, -10.5, 29.0, 21.0)
            active = self.isChecked()
            if active:
                painter.setPen(Qt.NoPen)
                painter.setBrush(white)
                painter.drawRoundedRect(box, 4.5, 4.5)
                text_color = QColor(20, 22, 26)
            else:
                painter.setPen(QPen(white, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                painter.setBrush(Qt.NoBrush)
                painter.drawRoundedRect(box, 4.5, 4.5)
                text_color = white
            font = QFont(self.font())
            font.setPixelSize(11)
            font.setWeight(QFont.Bold)
            painter.setFont(font)
            painter.setPen(text_color)
            painter.drawText(box, Qt.AlignCenter, "CC")
        painter.end()


class _PlaybackControlsBar(QFrame):
    """Bottom-anchored dock. Only the server supplies actionable track IDs."""

    clearance_changed = Signal(int)
    interaction_changed = Signal()
    MARGIN = 24

    def __init__(self, win, *, tool_window, use_wayland_window_flags, snapshot_url,
                 action_url, token_file, eligible):
        from .qt_playback_client import PlaybackClient

        super().__init__(win)
        self._win = win
        self._eligible = eligible
        self.client = PlaybackClient(self, snapshot_url, action_url, token_file)
        self._poll = QTimer(self)
        self._poll.setInterval(1500)
        self._poll.timeout.connect(self.refresh)
        self.local = {}
        self.snapshot = {}
        self.generation = None
        self._discovery_attempts = 0
        self._pending_next = None
        self._pending_pause = None
        self._pause_deadline = 0
        self._paused = False
        self._drag = None
        self._bounds = (0, 0, False)
        self.drawer_kind = None
        self._rows = None
        self._clearance = 0
        self._compact = False
        if tool_window:
            _configure_control_window(self, use_wayland_window_flags)
        self.setObjectName("dock")
        self.setStyleSheet("""
            QFrame#dock {
                background: qlineargradient(
                    x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(36, 39, 44, 178),
                    stop:0.45 rgba(22, 24, 28, 192),
                    stop:1 rgba(14, 16, 20, 210)
                );
                border: 1px solid rgba(255, 255, 255, 40);
                border-radius: 20px;
            }
            QLabel, QPushButton {
                color: rgba(255, 255, 255, 242);
                background: transparent;
                border: 0;
                font-size: 14px;
                font-weight: 500;
            }
            QLabel { font-size: 14px; font-weight: 500; }
            QPushButton { border-radius: 18px; padding: 0; }
            QPushButton:hover { background: rgba(255, 255, 255, 24); }
            QPushButton:pressed { background: rgba(255, 255, 255, 40); }
            QPushButton:checked { background: rgba(255, 255, 255, 26); color: #ffffff; }
            QPushButton:disabled { color: rgba(255, 255, 255, 90); }
            QPushButton#primary { background: transparent; border: 0; border-radius: 22px; }
            QPushButton#primary:hover { background: rgba(255, 255, 255, 24); }
            QPushButton#primary:pressed { background: rgba(255, 255, 255, 40); }
            QPushButton#subtitleBtn:checked { background: transparent; }
            QPushButton#subtitleBtn:checked:hover { background: rgba(255, 255, 255, 24); }
            QPushButton#live {
                color: #ffffff;
                background: rgba(255, 255, 255, 24);
                border: 1px solid rgba(255, 255, 255, 36);
                border-radius: 12px;
                padding: 0 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#live:hover { background: rgba(255, 255, 255, 40); }
            QPushButton#live:disabled {
                color: rgba(255, 255, 255, 224);
                background: rgba(255, 255, 255, 20);
            }
            QScrollArea, QScrollArea QWidget { background: transparent; border: 0; }
            QScrollBar:vertical { background: transparent; width: 6px; }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 72);
                border-radius: 3px;
                min-height: 20px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 12, 18, 12)
        layout.setSpacing(6)
        self.drawer = QFrame(self)
        drawer_layout = QVBoxLayout(self.drawer)
        drawer_layout.setContentsMargins(0, 0, 0, 4)
        self.scroll = QScrollArea(self.drawer)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        drawer_layout.addWidget(self.scroll)
        self.drawer.hide()
        layout.addWidget(self.drawer)

        self.timeline = QWidget(self)
        self.timeline.setLayoutDirection(Qt.LeftToRight)
        seek = QHBoxLayout(self.timeline)
        seek.setContentsMargins(0, 0, 0, 0)
        seek.setSpacing(12)
        self.elapsed = QLabel()
        self.duration = QLabel()
        self.slider = _SeekSlider(self.timeline)
        self.slider.sliderPressed.connect(self._begin_drag)
        self.slider.sliderMoved.connect(self._preview)
        self.slider.sliderReleased.connect(self._release)
        self.slider.cancelled.connect(self.hide)
        self.live = QPushButton()
        self.live.setObjectName("live")
        self.live.setFixedHeight(26)
        self.live.clicked.connect(lambda: self.send("live"))
        seek.addWidget(self.elapsed)
        seek.addWidget(self.slider, 1)
        seek.addWidget(self.duration)
        seek.addWidget(self.live)
        layout.addWidget(self.timeline)

        self.transport = QHBoxLayout()
        self.transport.setContentsMargins(0, 0, 0, 0)
        self.transport.setSpacing(0)
        layout.addLayout(self.transport)

        self._left_balance = QWidget(self)
        self._left_balance.setFixedWidth(0)
        self._center_box = QHBoxLayout()
        self._center_box.setContentsMargins(0, 0, 0, 0)
        self._center_box.setSpacing(18)
        self._right_box = QHBoxLayout()
        self._right_box.setContentsMargins(0, 0, 0, 0)
        self._right_box.setSpacing(8)

        self.back = _TransportIcon()
        self.back.symbol = "back10"
        self.play = _TransportIcon()
        self.play.setObjectName("primary")
        self.forward = _TransportIcon()
        self.forward.symbol = "forward10"
        self.next = _TransportIcon()
        self.next.symbol = "next"
        self.audio = _TransportIcon()
        self.audio.symbol = "audio"
        self.subtitles = _TransportIcon()
        self.subtitles.symbol = "subtitle"
        self.subtitles.setObjectName("subtitleBtn")
        self.audio.setCheckable(True)
        self.subtitles.setCheckable(True)
        self.back.clicked.connect(lambda: self.send("seek", sec=-10))
        self.forward.clicked.connect(lambda: self.send("seek", sec=10))
        self.play.clicked.connect(lambda: self.send("toggle_pause", paused=not self._paused))
        self.next.clicked.connect(lambda: self.send("next"))
        self.audio.clicked.connect(lambda: self.toggle_drawer("audio"))
        self.subtitles.clicked.connect(lambda: self.toggle_drawer("subtitle"))

        for button in (self.back, self.play, self.forward, self.next):
            self._center_box.addWidget(button)
        for button in (self.audio, self.subtitles):
            self._right_box.addWidget(button)

        self.transport.addWidget(self._left_balance)
        self.transport.addStretch(1)
        self.transport.addLayout(self._center_box)
        self.transport.addStretch(1)
        self.transport.addLayout(self._right_box)

        self.back.setFixedSize(40, 40)
        self.play.setFixedSize(44, 44)
        self.forward.setFixedSize(40, 40)
        self.next.setFixedSize(40, 40)
        self.audio.setFixedSize(38, 38)
        self.subtitles.setFixedSize(42, 38)

        for child in [self, *self.findChildren(QWidget)]:
            child.setFocusPolicy(Qt.NoFocus)
            child.setMouseTracking(True)
            if isinstance(child, (QPushButton, QSlider)) or child is self.scroll.verticalScrollBar():
                child.setCursor(Qt.PointingHandCursor)
        self.set_locale(_resolve_native_tv_locale())
        self.hide()

    def _t(self, key, **values):
        return i18n.t(key, locale=self._locale, **values)

    def set_locale(self, locale_code):
        self._locale = locale_code
        self.setLayoutDirection(Qt.RightToLeft if native_qt_is_rtl(locale_code) else Qt.LeftToRight)
        self.back.setText("")
        self.forward.setText("")
        self.back.setToolTip(self._t("remote.back_10_seconds"))
        self.forward.setToolTip(self._t("remote.forward_10_seconds"))
        self.back.setAccessibleName(self._t("remote.back_10_seconds"))
        self.forward.setAccessibleName(self._t("remote.forward_10_seconds"))
        self.slider.setAccessibleName(self._t("remote.drag_to_seek_or_tap"))
        self.next.setToolTip(self._t("remote.next"))
        self.next.setAccessibleName(self._t("remote.next"))
        self.play.symbol = ""
        self.play.setToolTip(self._t("remote.play_or_pause"))
        self.play.setAccessibleDescription(self._t("remote.play_or_pause"))
        self.live.setAccessibleName(self._t("remote.return_to_live"))
        self.audio.setToolTip(self._t("remote.audio"))
        self.audio.setAccessibleName(self._t("remote.audio"))
        self.subtitles.setToolTip(self._t("remote.subtitles"))
        self.subtitles.setAccessibleName(self._t("remote.subtitles"))
        self._rows = None
        self._labels()
        if self.isVisible():
            self._render()

    def _labels(self):
        self._center_box.setSpacing(4 if self._compact else 18)
        self._right_box.setSpacing(4 if self._compact else 8)
        btn_size = 34 if self._compact else 40
        for button in (self.back, self.forward, self.next):
            button.setFixedSize(btn_size, btn_size)
        self.play.setFixedSize(38 if self._compact else 44, 38 if self._compact else 44)
        self.audio.setFixedSize(34 if self._compact else 38, 34 if self._compact else 38)
        self.subtitles.setFixedSize(38 if self._compact else 42, 34 if self._compact else 38)
        self._sync_center_balance()

    def _sync_center_balance(self):
        if self._compact:
            self._left_balance.setFixedWidth(0)
            return
        visible_right = [b for b in (self.audio, self.subtitles) if not b.isHidden()]
        right_w = sum(b.width() for b in visible_right)
        if len(visible_right) > 1:
            right_w += self._right_box.spacing() * (len(visible_right) - 1)
        self._left_balance.setFixedWidth(right_w)

    def _mask(self):
        if self.isWindow():
            path = QPainterPath()
            path.addRoundedRect(0, 0, self.width(), self.height(), 20, 20)
            self.setMask(QRegion(path.toFillPolygon().toPolygon()))

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._mask()
        self._compact = self.width() < 480
        self._labels()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._mask()
        self._set_clearance(self.height() + self.MARGIN)

    def _set_clearance(self, value):
        if value != self._clearance:
            self._clearance = value
            self.clearance_changed.emit(value)

    def hideEvent(self, event):  # noqa: N802
        self._poll.stop()
        was_dragging = self._drag is not None
        self.client.cancel()
        self._discovery_attempts = 0
        self._drag = None
        self.slider.setSliderDown(False)
        self.drawer_kind = None
        self.drawer.hide()
        self.generation = None
        self.snapshot = {}
        self._pending_pause = None
        self._set_clearance(0)
        if was_dragging:
            # Cancellation must not leave the cursor and dismiss affordance pinned.
            self.interaction_changed.emit()
        super().hideEvent(event)

    def _position(self):
        rect = self._win.frameGeometry() if self.isWindow() else self._win.rect()
        width = min(rect.width(), max(280, min(780, rect.width() - 48)))
        extra = 0
        if self.drawer_kind:
            cap = min(220, max(120, int(rect.height() * 0.32)), max(36, rect.height() - 150))
            height = min(cap, self.scroll.widget().sizeHint().height())
            self.drawer.setFixedHeight(height)
            extra = height + 6
        self.setFixedSize(width, 102 + extra)
        self.move(rect.x() + (rect.width() - width) // 2,
                  rect.y() + rect.height() - self.height() - self.MARGIN)
        if self.isVisible():
            self._set_clearance(self.height() + self.MARGIN)

    def _can_show(self):
        return (self.local and self._eligible() and self._win.isVisible()
                and not self._win.isMinimized()
                and (not self.isWindow() or self._win.isActiveWindow() or self.isActiveWindow()))

    def event(self, event):
        # A Wayland surface can receive pointer motion without keyboard focus.
        # Cancel on focus loss, but allow later motion over a composited child.
        if event.type() == QEvent.WindowDeactivate and self.isVisible():
            self.hide()
        return super().event(event)

    def sync_stack(self):
        if not self.isHidden():
            if not self._can_show():
                self.hide()
                return
            self._position()
            self.raise_()

    def reveal(self):
        if self.isVisible() or not self._can_show():
            return
        # Only the server knows whether these are source tracks or a converted output.
        self.snapshot = {}
        self._render()
        self._position()
        self.show()
        self.raise_()
        self._poll.start()
        self.refresh()

    def sample(self, payload):
        if self.isVisible() and any(
            payload.get(key) != self.local.get(key)
            for key in ("mpv_runtime_path", "mpv_runtime_playlist_pos")
        ):
            self.hide()
        self.local = payload
        if self.isVisible():
            self._clock()

    def refresh(self, discover=False):
        if not self.isVisible():
            return

        def received(status, data):
            self._received(status, data, discovery=discover)

        if self.client.request(received, discover=discover) and discover:
            self._discovery_attempts += 1
            self._populate()

    def _received(self, status, data, *, discovery=False):
        if not self.isVisible():
            return
        if status == 409:
            # The poll timer supplies the next sample even during rapid
            # replacements. Never enter an immediate GET/409 loop.
            self._resync(immediate=False)
            return
        if not data.get("ok") or not data.get("playback_generation"):
            self._populate()
            return
        if not data.get("playing") or not data.get("has_video"):
            self.hide()
            return
        if self.generation and self.generation != data["playback_generation"]:
            self.hide()
            return
        self.generation = data["playback_generation"]
        self.snapshot = data
        self._render()
        # Retry on a later ordinary poll, at most twice per reveal. A
        # completed discovery that is still incomplete must not recurse.
        if not discovery and data.get("needs_discovery") and self._discovery_attempts < 2:
            self.refresh(discover=True)

    def _resync(self, *, immediate=True):
        self.generation = None
        self._pending_pause = None
        self._drag = None
        self.slider.setSliderDown(False)
        self.close_drawer()
        self.interaction_changed.emit()
        self._render()
        if immediate:
            self.refresh()

    def send(self, action, **params):
        if not self.isVisible() or not self.generation or self.client.action:
            return
        if action == "next" and self._pending_next == self.generation:
            return
        generation = self.generation
        body = dict(action=action, playback_generation=generation, **params)

        def finished(status, data):
            if not self.isVisible() or generation != self.generation:
                return
            if (status == 409 or not data.get("ok") or data.get("action") != action
                    or not data.get("playback_generation")):
                self._resync()
                return
            if action == "next" and data.get("ack_observed") is False:
                self._pending_next = generation
            if data.get("playback_generation") != generation:
                self.hide()
                return
            self._render()
            self.refresh()

        if self.client.request(finished, body=body):
            if action == "toggle_pause":
                # control_pending is a target, not confirmation. Wait for
                # engine telemetry, even if the HTTP response arrives first.
                self._pending_pause = params["paused"]
                self._pause_deadline = time.monotonic() + 5
            self._render()

    def _render(self):
        ready = bool(self.generation and not self.client.action)
        self.next.setEnabled(
            ready and self._pending_next != self.generation and bool(self.snapshot.get("has_next"))
        )
        self.audio.setVisible(self.snapshot.get("audio_count", 0) >= 2)
        self.subtitles.setVisible(self.snapshot.get("subtitle_count", 0) >= 1)
        for button, kind in ((self.audio, "audio"), (self.subtitles, "subtitle")):
            button.setEnabled(ready)
            if self.drawer_kind == kind and button.isHidden():
                self.close_drawer()
        self._sync_center_balance()
        self._populate()
        self._clock()

    def _clock(self):
        data = self.snapshot
        local = self.local
        ready = bool(self.generation and not self.client.action)
        paused = local.get("mpv_runtime_paused")
        if paused is None:
            paused = data.get("paused", False)
        if paused == self._pending_pause or time.monotonic() >= self._pause_deadline:
            self._pending_pause = None
        self._paused = paused if self._pending_pause is None else self._pending_pause
        symbol = "play" if self._paused else "pause"
        if self.play.symbol != symbol:
            self.play.symbol = symbol
            self.play.setAccessibleName(self._t("remote." + symbol))
            self.play.update()
        self.play.setEnabled(ready and self._pending_pause is None)
        if self._drag:
            return
        pos = local.get("mpv_runtime_time_pos")
        duration = local.get("mpv_runtime_duration")
        if pos is None:
            pos = data.get("position")
        elif data.get("clock_projected"):
            pos = _seconds(pos) + _seconds(data.get("clock_offset"))
        if duration is None or data.get("clock_projected"):
            duration = data.get("duration")
        pos, duration = _seconds(pos), _seconds(duration)
        rtsp = str(local.get("mpv_runtime_path")).lower().startswith("rtsp:")
        live = data.get("live", rtsp or duration <= 0)
        dvr = data.get("dvr") or {}
        cache = local.get("mpv_runtime_demuxer_cache_state")
        if live and not rtsp and cache is not None and (dvr or not self.generation):
            dvr = extract_dvr_status(cache, pos=pos, is_live=True)
        start = _seconds(dvr.get("buffer_start")) if live else 0
        end = _seconds(dvr.get("live_edge")) if live else duration
        if live:
            start_value = _optional_float(dvr.get("buffer_start"))
            seekable = (dvr.get("seekable") and start_value is not None
                        and math.isfinite(start_value) and not rtsp)
        else:
            seekable = data.get("seekable")
            if data.get("clock_projected") and duration > 0:
                pos = min(pos, duration)
        enabled = bool(ready and seekable and end > start >= 0)
        self._bounds = (start, end, live)
        self.slider.setEnabled(enabled)
        fraction = (pos - start) / (end - start) if end > start else 0
        self.slider.setValue(round(self.slider.maximum() * max(0, min(1, fraction))))
        self.duration.setVisible(not live)
        self.duration.setText(_timestamp(duration) if duration > 0 else "--:--")
        self.live.setVisible(live)
        self.live.setEnabled(enabled)
        self.live.setCursor(Qt.PointingHandCursor if enabled else Qt.ArrowCursor)
        self._elapsed(pos)
        for button in (self.back, self.forward):
            button.setEnabled(ready and bool(data.get("can_skip_relative")) and (not live or enabled))

    def _elapsed(self, pos):
        self.elapsed.setText(_timestamp(pos))
        _, end, live = self._bounds
        self.slider.setAccessibleDescription(
            f"{_timestamp(pos)} / {_timestamp(end) if end > 0 else '--:--'}"
        )
        if live:
            delay = end - pos
            self.live.setText(self._t("remote.live_behind", time=_timestamp(delay))
                              if delay >= 5 and self.live.isEnabled() else self._t("remote.live_badge"))

    def _begin_drag(self):
        self._drag = self._bounds
        self.interaction_changed.emit()

    def _target(self, value):
        start, end, _ = self._drag
        return start + (end - start) * value / self.slider.maximum()

    def _preview(self, value):
        if self._drag:
            self._elapsed(self._target(value))

    def _release(self):
        if not self._drag:
            return
        value = self.slider.sliderPosition()
        target = self._target(value)
        live = self._drag[2] and value >= 0.98 * self.slider.maximum()
        self._drag = None
        if live:
            self.send("live")
        else:
            self.send("seek_abs", sec=target)
        self.interaction_changed.emit()

    def toggle_drawer(self, kind):
        if self.drawer_kind == kind:
            self.close_drawer()
            return
        self.drawer_kind = kind
        if self.snapshot.get("needs_discovery"):
            self.refresh(discover=True)
        self._populate()
        self.drawer.show()
        self._position()
        self.interaction_changed.emit()

    def close_drawer(self):
        if self.drawer_kind:
            self.drawer_kind = None
            self.drawer.hide()
            self._populate()
            self._position()
            self.interaction_changed.emit()

    def _populate(self):
        kind = self.drawer_kind
        self.audio.setChecked(kind == "audio")
        self.subtitles.setChecked(kind == "subtitle" or self.snapshot.get("subtitle_state") == "active")
        if not kind:
            self._rows = None
            return
        rows = self.snapshot.get(kind + "_tracks", [])
        loading = self.client.discovering
        signature = (kind, rows, loading)
        if self._rows == signature:
            return
        self._rows = signature
        content = QWidget()
        content.setLayoutDirection(self.layoutDirection())
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        if loading:
            layout.addWidget(QLabel(self._t("common.loading")))
        else:
            for row in rows:
                label = row["label"]
                if row.get("is_off"):
                    label = self._t("common.off")
                elif label.startswith("Track #"):
                    label = label.replace("Track", self._t("tracks.unknown_language"), 1)
                if row.get("default"):
                    label += " · " + self._t("tracks.default")
                button = _TrackRow(label, row.get("selected"), content)
                button.clicked.connect(lambda checked=False, r=row: self._select(r))
                layout.addWidget(button)
        self.scroll.setWidget(content)
        if self.isVisible():
            self._position()

    def _select(self, row):
        action = "select_" + self.drawer_kind
        self.close_drawer()
        if row.get("is_off"):
            self.send(action, off=True)
        else:
            self.send(action, track_id=row["id"])

    def activity_timeout(self, normal, point):
        if self._drag:
            return 0
        if self.drawer_kind:
            return max(normal, 10000)
        if self.rect().contains(self.mapFromGlobal(point)):
            return max(normal, 5000)
        return normal

    def wheelEvent(self, event):  # noqa: N802
        event.accept()


class _TrackRow(QPushButton):
    def __init__(self, label, active, parent):
        super().__init__(parent)
        self._label = ("✓  " if active else "    ") + label
        self.setAccessibleName(label)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setFixedHeight(36)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setCheckable(True)
        self.setChecked(bool(active))
        align = "right" if parent.isRightToLeft() else "left"
        weight = "600" if active else "400"
        self.setStyleSheet(
            f"text-align:{align}; padding:0 12px; border-radius:10px; font-weight:{weight};"
        )

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        text = self.fontMetrics().elidedText(self._label, Qt.ElideRight, max(1, self.width() - 24))
        # QPushButton treats ampersands as mnemonic markers, never as HTML.
        self.setText(text.replace("&", "&&"))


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

    def set_controls_clearance(self, pixels):
        self._layout.setContentsMargins(22, 22, 22, 22 + pixels)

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
