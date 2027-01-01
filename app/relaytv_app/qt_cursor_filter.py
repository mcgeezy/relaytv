# SPDX-License-Identifier: GPL-3.0-only
"""Qt pointer monitoring shared by the shell and standalone WebEngine overlay."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QEvent, QObject


class _CursorActivityFilter(QObject):
    def __init__(
        self,
        *,
        persistent_hidden: bool,
        on_hide: Callable[[str], None],
        on_show: Callable[[str], None],
        on_synthetic_move: Callable[[], None] | None = None,
        on_input=None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._on_input = on_input
        self._persistent_hidden = bool(persistent_hidden)
        self._on_hide = on_hide
        self._on_show = on_show
        self._on_synthetic_move = on_synthetic_move

    def watch_windows(self, *widgets) -> None:
        # PySide tries to wrap *every* receiver before entering a Python app
        # filter. Private Chromium QObjects without RTTI crash that cast on
        # Linux (reproduced on 6.10 and 6.12). Observe the mapped QWindows
        # before Qt dispatches to child widgets, including WebEngine delegates.
        # windowHandle(), unlike winId(), never promotes a child to native.
        for widget in widgets:
            if widget is None:
                continue
            window = widget.windowHandle()
            if window is not None:
                window.installEventFilter(self)
            elif widget.isWindow():
                # A hidden top-level toast gets its QWindow on first show.
                widget.installEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802 (Qt naming)
        etype = event.type()
        if self._on_input and etype in (
            QEvent.MouseButtonPress, QEvent.MouseButtonRelease, QEvent.Wheel, QEvent.KeyPress,
        ) and event.spontaneous() and self._on_input(event):
            return True
        if etype == QEvent.Show and hasattr(obj, "windowHandle"):
            obj.removeEventFilter(self)
            self.watch_windows(obj)
        elif etype in (
            QEvent.MouseMove,
            QEvent.MouseButtonPress,
            QEvent.MouseButtonRelease,
            QEvent.Wheel,
        ):
            if not event.spontaneous():
                if etype == QEvent.MouseMove and self._on_synthetic_move:
                    self._on_synthetic_move()
                return False
            if self._persistent_hidden:
                self._on_hide(f"event:{int(etype)}")
            elif etype == QEvent.MouseMove:
                self._on_show(f"event:{int(etype)}")
        return False
