# SPDX-License-Identifier: GPL-3.0-only
"""Cursor settings shared by the server and its display processes."""

from collections.abc import Mapping
import os
from typing import Literal

Env = Mapping[str, str] | None


def _value(env: Env, key: str) -> str:
    return ((os.environ if env is None else env).get(key) or "").strip().lower()


def cursor_mode(env: Env = None) -> Literal["autohide", "hidden", "visible"]:
    for key in ("RELAYTV_QT_CURSOR_MODE", "RELAYTV_CURSOR_MODE"):
        mode = _value(env, key)
        if mode in ("hidden", "hide", "none", "blank", "off"):
            return "hidden"
        if mode in ("visible", "show", "on"):
            return "visible"
        if mode in ("autohide", "auto-hide", "auto"):
            return "autohide"
    if _value(env, "RELAYTV_QT_CURSOR_AUTOHIDE") in ("0", "false", "no", "off"):
        return "visible"
    return "autohide"


def _milliseconds(raw: str, default: int, maximum: int, scale: int = 1) -> int:
    try:
        value = int(float(raw) * scale) if raw else int(default)
    except (ValueError, OverflowError):
        value = int(default)
    return max(250, min(maximum, value))


def cursor_autohide_timeout_ms(env: Env = None, default: int = 3000) -> int:
    raw = _value(env, "RELAYTV_QT_CURSOR_AUTOHIDE_MS") or _value(env, "RELAYTV_QT_CURSOR_HIDE_MS")
    if raw:
        return _milliseconds(raw, default, 15000)
    return _milliseconds(_value(env, "RELAYTV_QT_CURSOR_AUTOHIDE_SEC"), default, 15000, 1000)


def cursor_hidden_refresh_ms(env: Env = None, default: int = 1000) -> int:
    return _milliseconds(_value(env, "RELAYTV_QT_CURSOR_REFRESH_MS"), default, 10000)


def dismiss_button_enabled(env: Env = None) -> bool:
    return cursor_mode(env) != "hidden"


def mpv_cursor_autohide_value(env: Env = None) -> str:
    mode = cursor_mode(env)
    if mode == "hidden":
        return "always"
    if mode == "visible":
        return "no"
    return str(cursor_autohide_timeout_ms(env))
