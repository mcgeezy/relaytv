# SPDX-License-Identifier: GPL-3.0-only
"""Native Qt shell modes, libmpv/subprocess handoff, cursor hiding, overlay watchdog, and supervisor."""

import threading
import pytest
from relaytv_app import player
from relaytv_app import qt_shell_app
from relaytv_app import routes
from relaytv_app.routes import _notification_capabilities
from relaytv_app.routes import _overlay_prefers_native_qt_toast
from relaytv_app.qt_shell_app import _cursor_autohide_timeout_ms, _cursor_hidden_refresh_ms, _parse_cli_args
from relaytv_app.qt_shell_app import _cursor_mode
from relaytv_app.qt_shell_app import _embedded_web_overlay_enabled
from relaytv_app.qt_shell_app import _libmpv_enabled
from relaytv_app.qt_shell_app import _native_idle_overlay_enabled
from relaytv_app.qt_shell_app import _native_overlay_toasts_enabled
from relaytv_app.qt_shell_app import _overlay_software_mode_enabled
from relaytv_app.qt_shell_app import _native_idle_weather_layout
from relaytv_app.qt_shell_app import _overlay_watchdog_enabled
from relaytv_app.qt_shell_app import _overlay_max_rss_mb
from relaytv_app.qt_shell_app import _overlay_watchdog_interval_ms
from smoke_support import ROOT_DIR

pytestmark = pytest.mark.native


def test_native_idle_weather_layout_normalizes_to_supported_values() -> None:
    assert _native_idle_weather_layout({}) == "split"
    assert (
        _native_idle_weather_layout({"idle_panels": {"weather": {"layout": "minimal"}}})
        == "minimal"
    )
    assert (
        _native_idle_weather_layout({"idle_panels": {"weather": {"layout": "hourly"}}}) == "split"
    )
    assert (
        _native_idle_weather_layout({"idle_panels": {"weather": {"layout": "unexpected"}}})
        == "split"
    )


def test_qt_idle_defaults_prefer_browser_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_ENABLED", raising=False)
    monkeypatch.delenv("RELAYTV_QT_NATIVE_IDLE", raising=False)

    assert _embedded_web_overlay_enabled() is True
    assert _native_idle_overlay_enabled() is False


def test_qt_runtime_defaults_prefer_libmpv_and_overlay_toasts_on_x86(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAYTV_QT_LIBMPV", raising=False)
    monkeypatch.delenv("RELAYTV_QT_NATIVE_TOASTS", raising=False)
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_SOFTWARE", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("RELAYTV_HOST_SESSION_TYPE", raising=False)
    monkeypatch.setattr("relaytv_app.qt_shell_app.platform.machine", lambda: "x86_64")

    assert _libmpv_enabled() is True
    assert _native_overlay_toasts_enabled() is False
    assert _overlay_software_mode_enabled() is False


def test_qt_overlay_software_mode_defaults_on_for_wayland(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_SOFTWARE", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "wayland")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setattr("relaytv_app.qt_shell_app.platform.machine", lambda: "x86_64")

    assert _overlay_software_mode_enabled() is True


def test_qt_overlay_software_mode_defaults_on_for_pi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_SOFTWARE", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setattr("relaytv_app.qt_shell_app.platform.machine", lambda: "aarch64")

    assert _overlay_software_mode_enabled() is True


def test_qt_cursor_defaults_to_autohide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_QT_CURSOR_MODE", raising=False)
    monkeypatch.delenv("RELAYTV_CURSOR_MODE", raising=False)
    monkeypatch.delenv("RELAYTV_QT_CURSOR_AUTOHIDE", raising=False)
    monkeypatch.delenv("RELAYTV_QT_CURSOR_REFRESH_MS", raising=False)

    for key in ("RELAYTV_QT_CURSOR_AUTOHIDE_MS", "RELAYTV_QT_CURSOR_HIDE_MS", "RELAYTV_QT_CURSOR_AUTOHIDE_SEC"):
        monkeypatch.delenv(key, raising=False)
    assert _cursor_mode() == "autohide"
    assert _cursor_autohide_timeout_ms() == 3000
    assert _cursor_hidden_refresh_ms() == 1000


def test_qt_cursor_mode_supports_autohide_and_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "hidden")
    assert _cursor_mode() == "hidden"
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "autohide")
    assert _cursor_mode() == "autohide"

    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "visible")
    assert _cursor_mode() == "visible"

    monkeypatch.delenv("RELAYTV_QT_CURSOR_MODE", raising=False)
    monkeypatch.setenv("RELAYTV_QT_CURSOR_AUTOHIDE", "1")
    assert _cursor_mode() == "autohide"

    monkeypatch.setenv("RELAYTV_QT_CURSOR_AUTOHIDE", "0")
    assert _cursor_mode() == "visible"


@pytest.mark.parametrize("url", [
    "", "http://other:8888/x11/overlay/dismiss", "http://127.0.0.1:8888@other/x11/overlay/dismiss",
    "http://127.0.0.1:99999/x11/overlay/dismiss", "http://127.0.0.1:8787/elsewhere",
])
def test_dismiss_destination_is_independent_of_overlay(monkeypatch, url):
    monkeypatch.setenv("RELAYTV_PORT", "9123")
    args = _parse_cli_args(["--overlay-url=https://remote:8888", f"--dismiss-url={url}"])
    assert args.dismiss_url == "http://127.0.0.1:9123/x11/overlay/dismiss"
    assert args.playback_controls_url == "http://127.0.0.1:9123/x11/overlay/playback_controls"
    assert args.playback_control_url == "http://127.0.0.1:9123/x11/overlay/playback_control"
    assert args.control_token_file == ""
    trusted = "http://127.0.0.1:9393/x11/overlay/dismiss"
    args = _parse_cli_args([
        f"--dismiss-url={trusted}", "--dismiss-token-file=/private/token",
        "--control-token-file=/private/control",
    ])
    assert args.control_token_file == "/private/control"
    assert args.playback_controls_url == "http://127.0.0.1:9393/x11/overlay/playback_controls"
    assert args.playback_control_url == "http://127.0.0.1:9393/x11/overlay/playback_control"
    assert args.dismiss_url == trusted and args.dismiss_token_file == "/private/token"


def test_qt_overlay_watchdog_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_WATCHDOG", raising=False)
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_MAX_RSS_MB", raising=False)
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_WATCHDOG_INTERVAL_MS", raising=False)

    assert _overlay_watchdog_enabled() is True
    assert _overlay_max_rss_mb() == 600.0
    assert _overlay_watchdog_interval_ms() == 15000


def test_qt_overlay_watchdog_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_WATCHDOG", "0")
    assert _overlay_watchdog_enabled() is False

    monkeypatch.setenv("RELAYTV_QT_OVERLAY_WATCHDOG", "1")
    assert _overlay_watchdog_enabled() is True

    monkeypatch.setenv("RELAYTV_QT_OVERLAY_MAX_RSS_MB", "850.5")
    assert _overlay_max_rss_mb() == 850.5

    monkeypatch.setenv("RELAYTV_QT_OVERLAY_WATCHDOG_INTERVAL_MS", "5000")
    assert _overlay_watchdog_interval_ms() == 5000


def test_qt_overlay_watchdog_implementation_guards() -> None:
    text = (ROOT_DIR / "app/relaytv_app/qt_shell_app.py").read_text()

    assert "overlay.renderProcessTerminated.connect(_on_overlay_render_process_terminated)" in text
    assert "def _recycle_overlay(" in text
    assert "def _check_overlay_watchdog(" in text
    assert 'overlay.page().runJavaScript("Date.now()", _on_heartbeat_response)' in text
    assert '"qt_overlay_watchdog_enabled": bool(overlay_health.get("watchdog_enabled"))' in text
    assert '"qt_overlay_heartbeat_ok": overlay_health.get("heartbeat_ok")' in text
    assert (
        '"qt_overlay_renderer_rss_mb": float(overlay_health.get("renderer_rss_mb") or 0.0)' in text
    )


def test_qt_runtime_defaults_disable_libmpv_on_pi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_QT_LIBMPV", raising=False)
    monkeypatch.setattr("relaytv_app.qt_shell_app.platform.machine", lambda: "aarch64")

    assert _libmpv_enabled() is False


def test_pi_qt_mpv_args_do_not_use_fast_profile_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_ARM_FAST_PROFILE", raising=False)
    monkeypatch.delenv("RELAYTV_QT_SHELL_MPV_ARGS", raising=False)
    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.setattr("relaytv_app.qt_shell_app.platform.machine", lambda: "aarch64")

    args = qt_shell_app._build_mpv_args("https://example.com/video.mp4", 123)

    assert "--profile=fast" not in args


def test_qt_subprocess_mpv_args_keep_player_alive_after_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAYTV_QT_SHELL_MPV_ARGS", raising=False)
    monkeypatch.delenv("MPV_ARGS", raising=False)

    args = qt_shell_app._build_mpv_args("https://example.com/video.mp4", 123)

    # mpv must survive `stop`/EOF so the Qt shell heartbeat (which quits when
    # the mpv child dies) keeps the shell alive for the idle surface.
    assert "--idle=yes" in args


def test_pi_qt_mpv_args_allow_explicit_fast_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAYTV_ARM_FAST_PROFILE", "1")
    monkeypatch.delenv("RELAYTV_QT_SHELL_MPV_ARGS", raising=False)
    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.setattr("relaytv_app.qt_shell_app.platform.machine", lambda: "aarch64")

    args = qt_shell_app._build_mpv_args("https://example.com/video.mp4", 123)

    assert "--profile=fast" in args


def test_qt_libmpv_initial_stream_waits_for_render_context() -> None:
    text = (ROOT_DIR / "app/relaytv_app/qt_shell_app.py").read_text()

    assert "Initial media is loaded after QOpenGLWidget.initializeGL() creates the" in text
    assert "def render_context_ready(self) -> bool:" in text
    assert "if not libmpv_player.render_context_ready():" in text
    assert "QTimer.singleShot(50, _load_initial_libmpv_stream)" in text
    assert 'self.load_stream((stream or "").strip()' not in text


def test_is_playing_ignores_idle_qt_socket_with_stale_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player.os.path, "exists", lambda path: True)
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props: {
            "core-idle": True,
            "eof-reached": False,
            "path": "https://example.com/stale.m3u8",
        },
    )
    monkeypatch.setattr(player, "_qt_runtime_active", lambda require_active_session=True: False)

    assert player._is_playing() is False


def test_qt_toasts_follow_overlay_by_default_on_pi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYTV_QT_NATIVE_TOASTS", raising=False)
    monkeypatch.delenv("RELAYTV_QT_OVERLAY_ENABLED", raising=False)
    monkeypatch.setattr("relaytv_app.routes._qt_shell_runtime_running", lambda: True)
    monkeypatch.setattr(
        "relaytv_app.routes.video_profile.get_profile", lambda: {"decode_profile": "arm_safe"}
    )

    assert _overlay_prefers_native_qt_toast() is False


def test_qt_external_mpv_args_keep_grouped_file_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 75})
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")
    monkeypatch.setattr(player, "_x11_mode_active", lambda selected_mode=None: False)
    monkeypatch.setattr(player, "_x11_overlay_enabled", lambda: False)
    monkeypatch.setattr(player, "_provider_hint_for_stream", lambda *_a, **_k: "generic")
    monkeypatch.setattr(player, "_should_force_ytdl_off", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "")

    args = player._build_qt_external_mpv_args(
        "https://example.com/video.mp4", "https://example.com/audio.m4a", start_pos=42.5
    )

    # The grouped per-file spec must stay intact and the media URL must appear
    # exactly once (not duplicated by an unclosed --{ group).
    assert args[-1] == "--}"
    assert args.count("https://example.com/video.mp4") == 1
    assert args[args.index("--{") :] == [
        "--{",
        "--audio-file=https://example.com/audio.m4a",
        "--start=42.5",
        "https://example.com/video.mp4",
        "--}",
    ]

    plain = player._build_qt_external_mpv_args("https://example.com/video.mp4", None)
    assert "--{" not in plain
    assert plain[-1] == "https://example.com/video.mp4"


def test_qt_subprocess_mpv_args_scope_audio_and_start_to_first_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAYTV_QT_SHELL_MPV_ARGS", raising=False)
    monkeypatch.delenv("MPV_ARGS", raising=False)

    args = qt_shell_app._build_mpv_args(
        "https://example.com/video.mp4",
        123,
        audio="https://example.com/audio.m4a",
        start_pos=12.0,
    )

    # The Pi's --idle=yes subprocess is reused across queue items via
    # `loadfile ... replace`; file-scoped options must not leak into later loads.
    assert args[args.index("--{") :] == [
        "--{",
        "--audio-file=https://example.com/audio.m4a",
        "--start=12",
        "https://example.com/video.mp4",
        "--}",
    ]

    plain = qt_shell_app._build_mpv_args("https://example.com/video.mp4", 123)
    assert plain[-1] == "https://example.com/video.mp4"
    assert "--{" not in plain


def test_startup_session_restore_waits_for_ready_qt_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(
        player.state, "NOW_PLAYING", {"url": "https://example.com/resume.mp4"}, raising=False
    )
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_display_stable", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: False)

    assert player._startup_session_restore_waiting_for_qt_runtime() is True

    monkeypatch.setattr(player, "_qt_shell_display_stable", lambda: True)
    assert player._startup_session_restore_waiting_for_qt_runtime() is True

    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda max_age_sec=3.0: {
            "freshness": "fresh",
            "alive": True,
            "qt_overlay_enabled": True,
            "qt_overlay_load_ok": True,
            "control_file": "/tmp/relaytv-qt-runtime-control.json",
        },
    )
    assert player._startup_session_restore_waiting_for_qt_runtime() is False


def test_startup_session_restore_does_not_wait_without_pending_qt_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player, "_qt_shell_display_stable", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)

    assert player._startup_session_restore_waiting_for_qt_runtime() is False

    monkeypatch.setattr(player.state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(
        player.state, "NOW_PLAYING", {"url": "https://example.com/resume.mp4"}, raising=False
    )
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    assert player._startup_session_restore_waiting_for_qt_runtime() is False


def test_seek_routes_use_time_pos_setter_for_qt_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    marked: list[float] = []
    mpv_commands: list[list[object]] = []
    set_calls: list[tuple[str, float]] = []

    monkeypatch.setattr(routes.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(
        routes.player,
        "_mark_playback_transition",
        lambda sec=None: marked.append(float(sec or 0.0)),
    )
    monkeypatch.setattr(routes.player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
    monkeypatch.setattr(
        routes.player, "mpv_get_many", lambda props: {"time-pos": 90.0, "duration": 120.0}
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_set_result",
        lambda prop, value: (
            set_calls.append((prop, float(value))) or {"error": "success", "request_id": "seek-set"}
        ),
    )
    monkeypatch.setattr(
        routes.player,
        "mpv_command",
        lambda cmd: mpv_commands.append(list(cmd)) or {"error": "success"},
    )

    seek_resp = routes.seek(routes.SeekReq(sec=30))
    seek_abs_resp = routes.seek_abs(routes.SeekAbsReq(sec=200))

    assert seek_resp["ok"] is True
    assert seek_abs_resp["ok"] is True
    assert marked == [6.0, 6.0]
    assert set_calls == [("time-pos", 120.0), ("time-pos", 120.0)]
    assert mpv_commands == []


def test_qt_runtime_seek_uses_extended_ack_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[float | None] = []

    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: True)
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_command",
        lambda cmd: {"error": "success", "request_id": "seek-ok"},
    )

    def fake_finalize(result, *, timeout_sec=None):
        captured.append(timeout_sec)
        return {
            "error": "success",
            "request_id": "seek-ok",
            "ack_observed": True,
            "ack_reason": "control_acknowledged",
        }

    monkeypatch.setattr(player, "_qt_shell_runtime_finalize_control_result", fake_finalize)

    result = player.mpv_command(["seek", 180.0, "absolute"])

    assert result["error"] == "success"
    assert captured == [3.5]


def test_qt_runtime_serializes_the_control_file_until_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    first_waiting_for_ack = threading.Event()
    release_first_ack = threading.Event()
    second_command_published = threading.Event()
    command_calls: list[list[object]] = []
    results: list[dict[str, object]] = []
    errors: list[BaseException] = []

    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: True)

    def fake_command(cmd: list[object]) -> dict[str, object]:
        command_calls.append(list(cmd))
        request_id = f"control-{len(command_calls)}"
        if request_id == "control-2":
            second_command_published.set()
        return {"error": "success", "request_id": request_id}

    def fake_finalize(result: dict[str, object], *, timeout_sec=None) -> dict[str, object]:
        if result["request_id"] == "control-1":
            first_waiting_for_ack.set()
            if not release_first_ack.wait(2.0):
                raise TimeoutError("test did not release first acknowledgement")
        return {**result, "ack_observed": True, "ack_reason": "control_acknowledged"}

    def send_volume(value: int) -> None:
        try:
            results.append(player.mpv_command(["set_property", "volume", value]))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(player, "_qt_shell_runtime_command", fake_command)
    monkeypatch.setattr(player, "_qt_shell_runtime_finalize_control_result", fake_finalize)

    first = threading.Thread(target=send_volume, args=(20,))
    second = threading.Thread(target=send_volume, args=(80,))
    first.start()
    assert first_waiting_for_ack.wait(1.0)
    second.start()
    try:
        assert not second_command_published.wait(0.2)
        assert command_calls == [["set_property", "volume", 20]]
    finally:
        release_first_ack.set()
        first.join(2.0)
        second.join(2.0)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert command_calls == [
        ["set_property", "volume", 20],
        ["set_property", "volume", 80],
    ]
    assert [result["request_id"] for result in results] == ["control-1", "control-2"]


def test_qt_toast_override_can_force_native_toasts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAYTV_QT_NATIVE_TOASTS", "1")
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_ENABLED", "1")
    monkeypatch.setattr("relaytv_app.routes._qt_shell_runtime_running", lambda: True)

    assert _overlay_prefers_native_qt_toast() is True


def test_notification_capabilities_expose_native_qt_deprecation_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RELAYTV_QT_NATIVE_IDLE", raising=False)
    monkeypatch.delenv("RELAYTV_QT_NATIVE_TOASTS", raising=False)
    monkeypatch.setattr("relaytv_app.routes._qt_shell_runtime_running", lambda: True)

    caps = _notification_capabilities()

    assert caps["native_qt_idle_deprecated"] is True
    assert caps["native_qt_idle_status"] == "override_only"
    assert caps["native_qt_idle_override_enabled"] is False
    assert caps["native_qt_toasts_deprecated"] is True
    assert caps["native_qt_toasts_status"] == "override_only"
    assert caps["native_qt_toasts_override_enabled"] is False


def test_qt_shell_supervisor_repairs_stale_idle_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **_: {"selected": True, "available": False, "freshness": "stale", "alive": False},
    )
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: calls.append("stop_shell"))
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda force=False: calls.append(f"ensure:{force}")
    )

    assert player._qt_shell_supervisor_tick() is True

    supervisor = player.qt_shell_supervisor_state()
    assert calls == ["stop_shell", "ensure:True"]
    assert supervisor["last_action"] == "restarted_idle_shell"
    assert supervisor["last_reason"] == "idle_telemetry_stale"


def test_qt_shell_supervisor_repairs_idle_overlay_load_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **_: {
            "selected": True,
            "available": True,
            "freshness": "fresh",
            "alive": True,
            "qt_overlay_enabled": True,
            "qt_overlay_load_ok": False,
        },
    )
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: calls.append("stop_shell"))
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda force=False: calls.append(f"ensure:{force}")
    )

    assert player._qt_shell_supervisor_tick() is True

    supervisor = player.qt_shell_supervisor_state()
    assert calls == ["stop_shell", "ensure:True"]
    assert supervisor["last_action"] == "restarted_idle_shell"
    assert supervisor["last_reason"] == "idle_overlay_load_failed"


def test_ensure_qt_shell_idle_waits_for_boot_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_has_x11_display", lambda: False)
    monkeypatch.setattr(player, "_has_wayland_display", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_boot_grace_remaining", lambda: 30.0)
    monkeypatch.setattr(player, "_start_qt_shell", lambda *args, **kwargs: calls.append("start"))

    player.ensure_qt_shell_idle()

    assert calls == []
    assert player.qt_shell_supervisor_state()["display_ready"] is False


def test_ensure_qt_shell_idle_starts_after_boot_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_has_x11_display", lambda: False)
    monkeypatch.setattr(player, "_has_wayland_display", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_boot_grace_remaining", lambda: 0.0)
    monkeypatch.setattr(player, "_start_qt_shell", lambda *args, **kwargs: calls.append("start"))

    player.ensure_qt_shell_idle()

    assert calls == ["start"]


def test_qt_shell_supervisor_recovers_active_audio_without_video(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []
    now = {
        "url": "https://jellyfin.example/items/1/stream",
        "title": "Movie",
        "stream": "https://jellyfin.example/resolved/video.m3u8",
        "audio": "https://jellyfin.example/resolved/audio.m4a",
        "started": player.time.time() - 30,
        "resume_pos": 12.0,
    }

    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_VIDEO_GRACE_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **_: {"selected": True, "available": True, "freshness": "fresh", "alive": True},
    )
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_output_state",
        lambda max_age_sec=2.0: {
            "path": "https://jellyfin.example/resolved/video.m3u8",
            "current_vo": "",
            "current_ao": "pulse",
            "aid": 1,
            "playback_active": True,
            "stream_loaded": True,
            "playback_started": True,
            "sample_detail": "",
        },
    )
    monkeypatch.setattr(player, "mpv_get", lambda prop: 42.5 if prop == "time-pos" else False)

    def fake_start_mpv(stream: str, audio_url: str | None = None, start_pos: float | None = None):
        calls.append(("start_mpv", {"stream": stream, "audio": audio_url, "start_pos": start_pos}))

    def fake_set_now_playing(payload: dict):
        player.state.NOW_PLAYING = dict(payload)
        calls.append(("now", dict(payload)))

    monkeypatch.setattr(player, "start_mpv", fake_start_mpv)
    monkeypatch.setattr(player.state, "set_now_playing", fake_set_now_playing)
    monkeypatch.setattr(
        player.state, "set_session_state", lambda value: calls.append(("state", value))
    )
    monkeypatch.setattr(
        player.state, "set_session_position", lambda value: calls.append(("position", value))
    )

    assert player._qt_shell_supervisor_tick() is True

    supervisor = player.qt_shell_supervisor_state()
    assert calls[0] == (
        "start_mpv",
        {
            "stream": "https://jellyfin.example/resolved/video.m3u8",
            "audio": "https://jellyfin.example/resolved/audio.m4a",
            "start_pos": 42.5,
        },
    )
    assert player.state.NOW_PLAYING["mode"] == "supervisor_recover"
    assert player.state.NOW_PLAYING["resume_pos"] == 42.5
    assert supervisor["last_action"] == "restarted_active_playback"
    assert supervisor["last_reason"] == "active_audio_without_video"


def test_stop_playback_keep_qt_shell_clears_mpv_playlist_before_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(
        player, "_persist_runtime_volume_before_stop", lambda: calls.append("persist_volume")
    )
    monkeypatch.setattr(
        player, "_clear_mpv_playlist_before_current", lambda: calls.append("clear_before")
    )
    monkeypatch.setattr(
        player, "_clear_mpv_playlist_after_current", lambda: calls.append("clear_after")
    )
    monkeypatch.setattr(
        player, "mpv_command", lambda cmd: calls.append(list(cmd)) or {"error": "success"}
    )
    monkeypatch.setattr(player, "_reset_mpv_up_next_state", lambda: calls.append("reset_up_next"))
    monkeypatch.setattr(
        player, "_mpv_cache_update", lambda payload: calls.append(("cache", dict(payload)))
    )

    assert player.stop_playback_keep_qt_shell() is True

    assert calls[:5] == [
        "persist_volume",
        ["playlist-clear"],
        "clear_before",
        "clear_after",
        ["stop"],
    ]
    assert "reset_up_next" in calls
    assert any(isinstance(call, tuple) and call[0] == "cache" for call in calls)


def test_idle_qt_shell_can_be_reused_for_stream_load(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_snapshot",
        lambda max_age_sec=3.0: {
            "control_file": "/tmp/relaytv-qt-runtime-control.json",
            "mpv_runtime_core_idle": True,
            "mpv_runtime_playback_active": False,
            "mpv_runtime_stream_loaded": False,
            "mpv_runtime_playback_started": False,
            "mpv_runtime_error": "",
            "mpv_runtime_sample_detail": "heartbeat",
        },
    )
    monkeypatch.setattr(player, "_qt_runtime_active", lambda require_active_session=False: False)
    monkeypatch.setattr(player.os.path, "exists", lambda path: False)

    def fake_load(stream_url: str, audio_url: str | None = None):
        observed["load"] = {"stream": stream_url, "audio": audio_url}
        return {"error": "success"}

    monkeypatch.setattr(player, "_qt_shell_runtime_load_stream", fake_load)
    monkeypatch.setattr(
        player, "_reset_mpv_up_next_state", lambda: observed.setdefault("reset", True)
    )

    assert (
        player._load_stream_in_existing_mpv(
            "https://example.com/stream.m3u8",
            audio_url="https://example.com/audio.m4a",
        )
        is True
    )
    assert observed["load"] == {
        "stream": "https://example.com/stream.m3u8",
        "audio": "https://example.com/audio.m4a",
    }
    assert observed["reset"] is True


def test_idle_qt_shell_can_be_reused_for_video_only_stream_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_snapshot",
        lambda max_age_sec=3.0: {
            "alive": True,
            "control_file": "/tmp/relaytv-qt-runtime-control.json",
            "mpv_runtime_core_idle": True,
            "mpv_runtime_playback_active": False,
            "mpv_runtime_stream_loaded": False,
            "mpv_runtime_playback_started": False,
            "mpv_runtime_error": "",
            "mpv_runtime_sample_detail": "",
        },
    )
    monkeypatch.setattr(player, "_qt_runtime_active", lambda require_active_session=False: False)
    monkeypatch.setattr(player.os.path, "exists", lambda path: False)

    def fake_load(stream_url: str, audio_url: str | None = None):
        observed["load"] = {"stream": stream_url, "audio": audio_url}
        return {"error": "success"}

    monkeypatch.setattr(player, "_qt_shell_runtime_load_stream", fake_load)
    monkeypatch.setattr(
        player, "_reset_mpv_up_next_state", lambda: observed.setdefault("reset", True)
    )

    assert player._load_stream_in_existing_mpv("https://example.com/stream.m3u8") is True
    assert observed["load"] == {
        "stream": "https://example.com/stream.m3u8",
        "audio": None,
    }
    assert observed["reset"] is True


def test_idle_qt_shell_is_not_reused_when_idle_dashboard_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_snapshot",
        lambda max_age_sec=3.0: {
            "alive": True,
            "control_file": "/tmp/relaytv-qt-runtime-control.json",
            "mpv_runtime_core_idle": True,
            "mpv_runtime_playback_active": False,
            "mpv_runtime_stream_loaded": False,
            "mpv_runtime_playback_started": False,
            "mpv_runtime_error": "",
            "mpv_runtime_sample_detail": "",
        },
    )

    assert player._load_stream_in_existing_mpv("https://example.com/stream.m3u8") is False


def test_idle_qt_shell_can_be_reused_without_fresh_snapshot_control_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda max_age_sec=3.0: {})
    monkeypatch.setattr(
        player, "_qt_shell_runtime_control_file", lambda: "/tmp/relaytv-qt-runtime-control.json"
    )
    monkeypatch.setattr(player, "_qt_runtime_active", lambda require_active_session=False: False)
    monkeypatch.setattr(player.os.path, "exists", lambda path: False)

    def fake_load(stream_url: str, audio_url: str | None = None):
        observed["load"] = {"stream": stream_url, "audio": audio_url}
        return {"error": "success"}

    monkeypatch.setattr(player, "_qt_shell_runtime_load_stream", fake_load)
    monkeypatch.setattr(
        player, "_reset_mpv_up_next_state", lambda: observed.setdefault("reset", True)
    )

    assert player._load_stream_in_existing_mpv("https://example.com/stream.m3u8") is True
    assert observed["load"] == {
        "stream": "https://example.com/stream.m3u8",
        "audio": None,
    }
    assert observed["reset"] is True


def test_qt_runtime_active_treats_paused_loaded_stream_as_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player.state, "SESSION_STATE", "paused", raising=False)
    monkeypatch.setattr(
        player.state, "NOW_PLAYING", {"url": "https://example.com/video.mp4"}, raising=False
    )
    monkeypatch.setattr(player, "_QT_RUNTIME_ACTIVE_LAST_TS", 0.0, raising=False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_snapshot",
        lambda max_age_sec=3.0: {
            "mpv_runtime_playback_active": False,
            "mpv_runtime_stream_loaded": True,
            "mpv_runtime_playback_started": False,
            "mpv_runtime_paused": True,
            "mpv_runtime_core_idle": True,
            "mpv_runtime_eof_reached": False,
        },
    )

    assert player._qt_runtime_active(require_active_session=True) is True


def test_the_mpv_log_is_rotated_while_the_player_keeps_running(monkeypatch, tmp_path) -> None:
    """mpv runs --idle=yes and is reused across loadfiles.

    A size check that only happens at launch never runs again on a device that
    stays up for weeks, and /tmp is tmpfs. Removing the file alone is not
    enough either — mpv holds the descriptor — so the log-file option has to be
    re-set to make it reopen.
    """
    from relaytv_app import qt_shell_app

    log = tmp_path / "mpv.log"
    log.write_bytes(b"x" * 10)
    monkeypatch.setenv("MPV_LOG_FILE", str(log))
    monkeypatch.setattr(qt_shell_app, "_mpv_log_last_check", 0.0)

    reopened: list[str] = []
    qt_shell_app._rotate_mpv_log_if_needed(reopened.append)
    assert log.exists() and reopened == [], "a small log was rotated needlessly"

    log.write_bytes(b"x" * (qt_shell_app._MPV_LOG_MAX_BYTES + 1))
    monkeypatch.setattr(qt_shell_app, "_mpv_log_last_check", 0.0)
    qt_shell_app._rotate_mpv_log_if_needed(reopened.append)

    assert not log.exists()
    assert reopened == [str(log)], "mpv was never told to reopen its log"


def test_rotation_follows_an_operator_log_file_override(monkeypatch, tmp_path) -> None:
    """_build_mpv_args suppresses its own --log-file when an operator supplies one.

    Rotating the default path then leaves the log mpv is really writing to
    growing unbounded for the life of the idle player — on tmpfs.
    """
    from relaytv_app import qt_shell_app

    monkeypatch.delenv("MPV_LOG_FILE", raising=False)
    monkeypatch.delenv("MPV_ARGS", raising=False)
    custom = tmp_path / "custom-mpv.log"
    monkeypatch.setenv("RELAYTV_QT_SHELL_MPV_ARGS", f"--gpu-api=opengl --log-file={custom}")

    assert qt_shell_app._effective_mpv_log_path() == str(custom)

    custom.write_bytes(b"x" * (qt_shell_app._MPV_LOG_MAX_BYTES + 1))
    monkeypatch.setattr(qt_shell_app, "_mpv_log_last_check", 0.0)
    reopened: list[str] = []
    qt_shell_app._rotate_mpv_log_if_needed(reopened.append)

    assert not custom.exists(), "the operator's log was left to grow unbounded"
    assert reopened == [str(custom)]


def test_qt_shell_supervisor_recovers_stalled_active_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []
    stalled_pos = 2436.083333
    now = {
        "history_id": "hist-stalled",
        "url": "https://www.youtube.com/watch?v=qD3xYUIPS5U",
        "title": "Stalled Stream",
        "stream": "https://video.example/stalled.mp4",
        "audio": "https://audio.example/stalled.m4a",
        "started": player.time.time() - 60,
        "resume_pos": stalled_pos,
        "duration_sec": 2534.633333,
    }

    player._reset_qt_shell_playback_progress_state()
    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_VIDEO_GRACE_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **_: {
            "selected": True,
            "available": True,
            "freshness": "fresh",
            "alive": True,
        },
    )
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_snapshot",
        lambda max_age_sec=3.0: {
            "mpv_runtime_path": "https://video.example/stalled.mp4",
            "mpv_runtime_current_vo": "libmpv",
            "mpv_runtime_current_ao": "alsa",
            "mpv_runtime_aid": 1,
            "mpv_runtime_playback_active": True,
            "mpv_runtime_stream_loaded": True,
            "mpv_runtime_playback_started": True,
            "mpv_runtime_paused": False,
            "mpv_runtime_time_pos": stalled_pos,
            "mpv_runtime_duration": 2534.633333,
            "mpv_runtime_core_idle": False,
            "mpv_runtime_eof_reached": False,
            "mpv_runtime_sample_detail": "",
        },
    )
    monkeypatch.setattr(
        player, "mpv_get", lambda prop: stalled_pos if prop == "time-pos" else False
    )

    def fake_start_mpv(stream: str, audio_url: str | None = None, start_pos: float | None = None):
        calls.append(("start_mpv", {"stream": stream, "audio": audio_url, "start_pos": start_pos}))

    def fake_set_now_playing(payload: dict):
        player.state.NOW_PLAYING = dict(payload)
        calls.append(("now", dict(payload)))

    monkeypatch.setattr(player, "start_mpv", fake_start_mpv)
    monkeypatch.setattr(player.state, "set_now_playing", fake_set_now_playing)
    monkeypatch.setattr(
        player.state, "set_session_state", lambda value: calls.append(("state", value))
    )
    monkeypatch.setattr(
        player.state, "set_session_position", lambda value: calls.append(("position", value))
    )

    assert player._qt_shell_supervisor_tick(now_mono=100.0) is False
    assert calls == []
    assert player._qt_shell_supervisor_tick(now_mono=106.0) is False
    assert calls == []
    assert player._qt_shell_supervisor_tick(now_mono=112.0) is True

    supervisor = player.qt_shell_supervisor_state()
    assert calls[0] == (
        "start_mpv",
        {
            "stream": "https://video.example/stalled.mp4",
            "audio": "https://audio.example/stalled.m4a",
            "start_pos": stalled_pos,
        },
    )
    assert player.state.NOW_PLAYING["mode"] == "supervisor_recover"
    assert player.state.NOW_PLAYING["resume_pos"] == stalled_pos
    assert supervisor["last_action"] == "restarted_active_playback"
    assert supervisor["last_reason"] == "active_playback_stalled"


def test_qt_shell_supervisor_ignores_advancing_paused_or_live_playback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    state_snapshot = {
        "pos": 10.0,
        "paused": False,
        "is_live": False,
    }
    now = {
        "history_id": "hist-normal",
        "url": "https://www.youtube.com/watch?v=normal",
        "title": "Normal Stream",
        "stream": "https://video.example/normal.mp4",
        "started": player.time.time() - 60,
        "resume_pos": 10.0,
        "duration_sec": 300.0,
    }

    player._reset_qt_shell_playback_progress_state()
    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_VIDEO_GRACE_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **_: {"selected": True, "available": True, "freshness": "fresh", "alive": True},
    )
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_output_state",
        lambda max_age_sec=2.0: {
            "path": "https://video.example/normal.mp4",
            "current_vo": "libmpv",
            "current_ao": "alsa",
            "aid": 1,
            "playback_active": True,
            "stream_loaded": True,
            "playback_started": True,
            "paused": state_snapshot["paused"],
            "time_pos": state_snapshot["pos"],
            "duration": 300.0,
            "core_idle": False,
            "eof_reached": False,
            "sample_detail": "",
        },
    )
    monkeypatch.setattr(player, "start_mpv", lambda *a, **k: calls.append(("start_mpv", a, k)))

    for idx in range(5):
        state_snapshot["pos"] = 10.0 + idx * 3.0
        assert player._qt_shell_supervisor_tick(now_mono=200.0 + idx * 6.0) is False

    state_snapshot["paused"] = True
    assert player._qt_shell_supervisor_tick(now_mono=300.0) is False
    assert player._qt_shell_supervisor_tick(now_mono=320.0) is False

    state_snapshot["paused"] = False
    player.state.NOW_PLAYING["is_live"] = True
    assert player._qt_shell_supervisor_tick(now_mono=400.0) is False
    assert player._qt_shell_supervisor_tick(now_mono=420.0) is False

    assert calls == []


def test_qt_libmpv_disables_demuxer_buffer_donation(monkeypatch: pytest.MonkeyPatch) -> None:
    opts: list[tuple[str, str]] = []

    class FakeLib:
        @staticmethod
        def mpv_create() -> int:
            return 1

        @staticmethod
        def mpv_initialize(_handle: object) -> int:
            return 0

    mpv_player = qt_shell_app._QtLibMpvPlayer(debug=False)
    monkeypatch.setattr(mpv_player, "_bind_api", lambda: None)
    mpv_player._lib = FakeLib()
    monkeypatch.setattr(mpv_player, "_set_opt", lambda name, value: opts.append((name, value)))

    mpv_player.start(
        stream="https://video.example/stream.mp4",
        audio="https://audio.example/stream.m4a",
        start_pos=None,
        ipc_path=None,
        audio_device=None,
        sub_lang=None,
        volume=None,
        ytdl_enabled=False,
        ytdl_path=None,
        ytdl_format=None,
        ytdl_raw_options=None,
        user_agent=None,
        referrer=None,
    )

    assert ("demuxer-donate-buffer", "no") in opts


def test_cold_start_mpv_lock_and_inflight_load_block_supervisor_and_orphan_repairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real cold-start interleaving: neither supervisor nor orphan repair may kill an in-flight load."""
    in_start_mpv = threading.Event()
    release_start_mpv = threading.Event()
    before_publish = threading.Event()
    release_publish = threading.Event()
    shell_kills: list[str] = []
    orphan_stops: list[bool] = []
    results: list[dict[str, object]] = []
    errors: list[BaseException] = []

    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player.state, "persist_session", lambda: None)
    monkeypatch.setattr(player.state, "_persist_session_payload", lambda *_a, **_k: True)
    monkeypatch.setattr(player, "_add_history_entry", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **_k: None)
    monkeypatch.setattr(player, "prefetch_now_playing_metadata", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *_a, **_k: False)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **_: {
            "selected": True,
            "available": False,
            "freshness": "stale",
            "alive": False,
        },
    )
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: shell_kills.append("stop_qt_shell"))
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda force=False: shell_kills.append(f"ensure:{force}")
    )
    monkeypatch.setattr(
        player,
        "stop_mpv",
        lambda restart_splash=True: orphan_stops.append(bool(restart_splash)),
    )

    def slow_start_mpv(stream_url: str, *_a: object, **_k: object) -> None:
        # Simulate a slow cold start (>5s) whose initial transition hold expired
        # while start_mpv is still holding MPV_LOCK and NOW_PLAYING is still None.
        player._PLAYBACK_TRANSITION_UNTIL = 0.0
        in_start_mpv.set()
        if not release_start_mpv.wait(3.0):
            raise TimeoutError("test did not release start_mpv")

    def gated_mpv_set(prop: str, value: object) -> bool:
        if prop == "pause" and value is False:
            # MPV_LOCK has been released here, but NOW_PLAYING is not yet published.
            player._PLAYBACK_TRANSITION_UNTIL = 0.0
            before_publish.set()
            if not release_publish.wait(3.0):
                raise TimeoutError("test did not release pre-publish gate")
        return True

    monkeypatch.setattr(player, "start_mpv", slow_start_mpv)
    monkeypatch.setattr(player, "mpv_set", gated_mpv_set)

    def run_play() -> None:
        try:
            results.append(
                player.play_item(
                    {"url": "https://cdn.example.com/cold.mp4", "title": "Cold Start"},
                    use_resolver=False,
                    cec=False,
                    clear_queue=False,
                    mode="play",
                    start_pos=15.0,
                )
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_play, daemon=True)
    worker.start()
    try:
        assert in_start_mpv.wait(2.0)
        assert player.MPV_LOCK.locked() is True
        assert player.playback_any_intent_loading() is True
        assert player.playback_transitioning() is False
        assert player.state.NOW_PLAYING is None

        assert player._qt_shell_supervisor_tick(now_mono=500.0) is False
        assert player._repair_idle_qt_shell("idle_telemetry_stale") is False
        assert (
            player._repair_orphan_runtime_playback(
                {
                    "path": "https://cdn.example.com/cold.mp4",
                    "core-idle": False,
                    "eof-reached": False,
                }
            )
            is False
        )
        assert shell_kills == []
        assert orphan_stops == []

        release_start_mpv.set()
        assert before_publish.wait(2.0)
        assert player.MPV_LOCK.locked() is False
        assert player.playback_any_intent_loading() is True
        assert player.state.NOW_PLAYING is None

        assert player._qt_shell_supervisor_tick(now_mono=506.0) is False
        assert player._repair_idle_qt_shell("idle_telemetry_stale") is False
        assert (
            player._repair_orphan_runtime_playback(
                {
                    "path": "https://cdn.example.com/cold.mp4",
                    "core-idle": False,
                    "eof-reached": False,
                }
            )
            is False
        )
        assert shell_kills == []
        assert orphan_stops == []
    finally:
        release_start_mpv.set()
        release_publish.set()
        worker.join(3.0)

    assert not worker.is_alive()
    assert errors == []
    assert len(results) == 1
    assert player.state.NOW_PLAYING["url"] == "https://cdn.example.com/cold.mp4"
    assert player.playback_any_intent_loading() is False


def test_qt_shell_idle_needs_repair_honors_overlay_recycle_and_retry_grace(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import json

    now_ts = 1_750_000_000.0
    status_file = tmp_path / "qt-runtime.json"
    status_file.write_text(
        json.dumps(
            {
                "ts": now_ts,
                "alive": True,
                "qt_overlay_enabled": True,
                "qt_overlay_load_ok": False,
                "qt_overlay_load_failures": 1,
                "qt_overlay_last_error_ts": now_ts - 2.0,
                "qt_overlay_last_recycle_ts": now_ts - 1.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", str(status_file))
    monkeypatch.setenv("RELAYTV_QT_SHELL_MODULE", "relaytv_app.qt_shell_app")
    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setattr(player.time, "time", lambda: now_ts)
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)

    calls: list[str] = []
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: calls.append("stop_shell"))
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda force=False: calls.append(f"ensure:{force}")
    )

    telemetry = player.qt_shell_runtime_telemetry(max_age_sec=3.0)
    assert telemetry["qt_overlay_last_recycle_ts"] == now_ts - 1.0
    assert player._qt_shell_idle_needs_repair(telemetry) == (False, "")
    assert player._qt_shell_supervisor_tick(now_mono=100.0) is False
    assert calls == []

    # Low retry count (< _QT_OVERLAY_REPAIR_MIN_FAILURES) within error grace stays alive.
    retry_telemetry = {
        "freshness": "fresh",
        "alive": True,
        "qt_overlay_enabled": True,
        "qt_overlay_load_ok": False,
        "qt_overlay_load_failures": player._QT_OVERLAY_REPAIR_MIN_FAILURES - 1,
        "qt_overlay_last_error_ts": now_ts - 3.0,
        "qt_overlay_last_recycle_ts": 0.0,
    }
    assert player._qt_shell_idle_needs_repair(retry_telemetry) == (False, "")

    # Recent recycle suppresses kill even if prior load_failures exceeded min threshold.
    recent_recycle_telemetry = {
        "freshness": "fresh",
        "alive": True,
        "qt_overlay_enabled": True,
        "qt_overlay_load_ok": False,
        "qt_overlay_load_failures": player._QT_OVERLAY_REPAIR_MIN_FAILURES + 2,
        "qt_overlay_last_error_ts": now_ts - 20.0,
        "qt_overlay_last_recycle_ts": now_ts - 2.0,
    }
    assert player._qt_shell_idle_needs_repair(recent_recycle_telemetry) == (False, "")

    # Once recycle grace and failure threshold are exceeded, supervisor restarts the shell.
    expired_telemetry = {
        "freshness": "fresh",
        "alive": True,
        "qt_overlay_enabled": True,
        "qt_overlay_load_ok": False,
        "qt_overlay_load_failures": player._QT_OVERLAY_REPAIR_MIN_FAILURES,
        "qt_overlay_last_error_ts": now_ts - (player._QT_OVERLAY_REPAIR_GRACE_SEC + 1.0),
        "qt_overlay_last_recycle_ts": now_ts - (player._QT_OVERLAY_REPAIR_GRACE_SEC + 1.0),
    }
    assert player._qt_shell_idle_needs_repair(expired_telemetry) == (
        True,
        "idle_overlay_load_failed",
    )
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", lambda **_: expired_telemetry)
    assert player._qt_shell_supervisor_tick(now_mono=120.0) is True
    assert calls == ["stop_shell", "ensure:True"]


def test_qt_shell_idle_needs_repair_honors_post_launch_telemetry_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(player, "_qt_shell_supervisor_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_display_stable", lambda _now=None: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_LAST_LAUNCH_MONOTONIC", 200.0, raising=False)
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: calls.append("stop_shell"))
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda force=False: calls.append(f"ensure:{force}")
    )

    class _LiveProc:
        pid = 4200

        def poll(self):
            return None

    monkeypatch.setattr(player, "QT_SHELL_PROC", _LiveProc(), raising=False)
    missing_telemetry = {"freshness": "missing", "alive": False}
    old_pid_stale_telemetry = {"freshness": "stale", "alive": False, "qt_shell_pid": 4100}
    same_pid_stale_telemetry = {"freshness": "stale", "alive": False, "qt_shell_pid": 4200}
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", lambda **_: missing_telemetry)

    # Freshly launched idle shell gets startup grace before its first telemetry write
    # (including when an older child's stale heartbeat is still on disk).
    in_grace = 200.0 + (player._QT_SHELL_IDLE_STARTUP_GRACE_SEC - 1.0)
    assert player._qt_shell_idle_needs_repair(missing_telemetry, now_mono=in_grace) == (False, "")
    assert player._qt_shell_idle_needs_repair(old_pid_stale_telemetry, now_mono=in_grace) == (
        False,
        "",
    )
    assert player._qt_shell_supervisor_tick(now_mono=in_grace) is False
    assert calls == []

    # A stale heartbeat from the current child means it already started and then hung.
    assert player._qt_shell_idle_needs_repair(same_pid_stale_telemetry, now_mono=in_grace) == (
        True,
        "idle_telemetry_stale",
    )

    # An immediate crash during grace is still repaired right away.
    monkeypatch.setattr(player, "_qt_shell_running", lambda: False)
    assert player._qt_shell_idle_needs_repair(missing_telemetry, now_mono=in_grace) == (
        True,
        "idle_shell_not_running",
    )

    # Once startup grace expires without fresh telemetry, supervisor repairs the shell.
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    after_grace = 200.0 + player._QT_SHELL_IDLE_STARTUP_GRACE_SEC + 0.5
    assert player._qt_shell_idle_needs_repair(missing_telemetry, now_mono=after_grace) == (
        True,
        "idle_telemetry_missing",
    )
    assert player._qt_shell_supervisor_tick(now_mono=after_grace) is True
    assert calls == ["stop_shell", "ensure:True"]


def test_start_and_stop_qt_shell_maintain_launch_timestamp_for_idle_grace(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    class _DummyProc:
        pid = 999999

        def poll(self):
            return None

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

    monkeypatch.setenv("RELAYTV_MODE", "x11")
    monkeypatch.setenv("RELAYTV_QT_SHELL_MODULE", "relaytv_app.qt_shell_app")
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "refresh_display_credentials", lambda env: dict(env))
    monkeypatch.setattr(player, "display_child_env", lambda env: dict(env))
    monkeypatch.setattr(player, "_issue_display_files", lambda owner: (str(tmp_path / "d"), str(tmp_path / "c")))
    monkeypatch.setattr(player, "_clear_dismiss_file", lambda owner: None)
    monkeypatch.setattr(player, "QT_SHELL_PROC", None, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_LAST_LAUNCH_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player.subprocess, "Popen", lambda *a, **kw: _DummyProc())

    try:
        player._start_qt_shell()
        assert player._QT_SHELL_LAST_LAUNCH_MONOTONIC > 0.0
        assert player._qt_shell_idle_needs_repair({"freshness": "missing", "alive": False}) == (
            False,
            "",
        )
    finally:
        player._stop_qt_shell()
    assert player._QT_SHELL_LAST_LAUNCH_MONOTONIC == 0.0


def test_idle_arm_atomic_load_stream_bundles_headers_ytdl_lang_and_clears_headers_on_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import json

    control_file = tmp_path / "qt-control.json"
    written_payloads: list[dict[str, object]] = []
    mpv_commands: list[list[object]] = []
    current_settings: dict[str, object] = {"audio_lang": "ja", "sub_lang": "off"}

    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_FILE", str(control_file))
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "missing-mpv.sock"))
    monkeypatch.setattr(player, "_ACTIVE_HTTP_HEADERS", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_YTDL_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_LANG_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", False, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_active", lambda **_: False)
    monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)
    monkeypatch.setattr(player.state, "get_settings", lambda: dict(current_settings))
    monkeypatch.setattr(player, "_effective_ytdl_format", lambda *_a, **_k: "best")
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_snapshot",
        lambda max_age_sec=3.0: {
            "alive": True,
            "control_file": str(control_file),
            "mpv_runtime_initialized": False,
            "mpv_runtime_core_idle": True,
            "mpv_runtime_playback_active": False,
            "mpv_runtime_stream_loaded": False,
            "mpv_runtime_playback_started": False,
            "mpv_runtime_volume": 75.0,
            "mpv_runtime_mute": False,
            "mpv_runtime_sample_detail": "subprocess_runtime_idle",
        },
    )
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda cmd: mpv_commands.append(list(cmd)) or {"error": "timeout_or_unavailable"},
    )
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_finalize_control_result",
        lambda result, *, timeout_sec=None: (
            written_payloads.append(json.loads(control_file.read_text(encoding="utf-8")))
            or {**result, "ack_observed": True, "ack_reason": "control_acknowledged"}
        ),
    )

    assert (
        player._load_stream_in_existing_mpv(
            "https://iptv.example/live.ts",
            audio_url="https://iptv.example/audio.aac",
            start_pos=12.5,
            http_headers={"User-Agent": "RelayIPTV/1.0", "Referer": "https://iptv.example/"},
            ytdl_format_override="best[height<=1080]",
            ytdl_raw_options_override="concurrent-fragments=4",
        )
        is True
    )
    assert mpv_commands == []
    assert len(written_payloads) == 1
    assert written_payloads[0]["action"] == "load_stream"
    assert written_payloads[0]["stream"] == "https://iptv.example/live.ts"
    assert written_payloads[0]["audio"] == "https://iptv.example/audio.aac"
    assert written_payloads[0]["start_pos"] == 12.5
    assert written_payloads[0]["options"] == {
        "ytdl_format": "best[height<=1080]",
        "ytdl_raw_options": "concurrent-fragments=4",
        "user_agent": "RelayIPTV/1.0",
        "referrer": "https://iptv.example/",
        "audio_lang": player._format_mpv_lang_list("ja"),
        "sub_lang": "",
        "sub_off": True,
    }
    assert player._ACTIVE_HTTP_HEADERS == {
        "User-Agent": "RelayIPTV/1.0",
        "Referer": "https://iptv.example/",
    }

    # Subsequent headerless/default stream resets headers, ytdl, and language atomically.
    current_settings.clear()
    assert player._load_stream_in_existing_mpv("https://cdn.example/plain.mp4") is True
    assert mpv_commands == []
    assert len(written_payloads) == 2
    assert written_payloads[1]["options"] == {
        "ytdl_format": "best",
        "ytdl_raw_options": "",
        "user_agent": "",
        "referrer": "",
        "audio_lang": "",
        "sub_lang": "",
        "sub_off": False,
    }
    assert player._ACTIVE_HTTP_HEADERS == {}
    assert player._ACTIVE_YTDL_OVERRIDES == {}
    assert player._ACTIVE_LANG_OVERRIDES == {}
    assert player._LAST_MPV_SUB_FORCED_OFF is False

    # Teardown clears _ACTIVE_HTTP_HEADERS so stopped sessions never poison later plays.
    player._ACTIVE_HTTP_HEADERS["User-Agent"] = "Stale/1.0"
    monkeypatch.setattr(player, "QT_SHELL_PROC", None, raising=False)
    monkeypatch.setattr(player.os, "listdir", lambda _p: [])
    player._stop_qt_shell()
    assert player._ACTIVE_HTTP_HEADERS == {}

    player._ACTIVE_HTTP_HEADERS["User-Agent"] = "Stale/2.0"
    monkeypatch.setattr(player, "_persist_runtime_volume_before_stop", lambda: None)
    monkeypatch.setattr(player, "_cleanup_ipc_socket", lambda: None)
    monkeypatch.setattr(player, "MPV_PROC", None, raising=False)
    player.stop_mpv(restart_splash=False)
    assert player._ACTIVE_HTTP_HEADERS == {}


def test_subprocess_snapshot_telemetry_props_and_monotonic_ack_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap: dict[str, object] = {
        "alive": True,
        "mpv_runtime_initialized": False,
        "mpv_runtime_volume": 65.0,
        "mpv_runtime_mute": False,
        "mpv_runtime_aid": 2,
        "mpv_runtime_sid": False,
        "mpv_runtime_sub_visibility": True,
        "mpv_runtime_seekable": False,
        "mpv_runtime_current_vo": "gpu",
        "mpv_runtime_current_ao": "alsa",
        "mpv_runtime_sample_detail": "subprocess_runtime_idle",
    }
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda max_age_sec=3.0: dict(snap))

    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (snap, 0.01, "ok"))
    telemetry = player.qt_shell_runtime_telemetry()
    assert telemetry["mpv_runtime_sid"] is False
    assert telemetry["mpv_runtime_sub_visibility"] is True
    assert telemetry["mpv_runtime_seekable"] is False
    for prop, expected in (("aid", 2), ("current-vo", "gpu"), ("current-ao", "alsa"),
                           ("sid", False), ("sub-visibility", True), ("seekable", False)):
        assert player._qt_shell_runtime_supports_mpv_property(prop) is True
        assert player._qt_shell_runtime_mpv_property(prop) == expected

    assert player._qt_shell_runtime_requires_live_mpv_ipc(["volume", "mute"]) is False
    assert player._qt_shell_runtime_requires_live_mpv_ipc(["time-pos"]) is True
    assert player._qt_shell_runtime_requires_live_mpv_ipc() is False

    # _audio_output_ready falls through to mpv_get_many when subprocess snapshot omits ao and aid.
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_output_state",
        lambda max_age_sec=1.5: {
            "current_ao": "",
            "aid": None,
            "playback_active": True,
            "sample_detail": "subprocess_runtime_ipc",
        },
    )
    ipc_queries: list[list[str]] = []
    monkeypatch.setattr(
        player,
        "mpv_get_many",
        lambda props: ipc_queries.append(list(props)) or {"audio-params": {"samplerate": 48000}},
    )
    assert player._audio_output_ready() is True
    assert ipc_queries == [["current-ao", "audio-params", "current-tracks/audio/id"]]

    # Monotonic ack wait survives an NTP wall-clock jump forward on the first poll.
    wall_calls = {"n": 0}
    mono_state = {"t": 100.0}

    def jumping_wall_time() -> float:
        wall_calls["n"] += 1
        return 1000.0 if wall_calls["n"] == 1 else 5000.0

    def advancing_monotonic() -> float:
        return mono_state["t"]

    ack_polls = {"n": 0}

    def delayed_ack_telemetry(*, max_age_sec: float = 3.0) -> dict[str, object]:
        ack_polls["n"] += 1
        if ack_polls["n"] == 1:
            return {"last_control_request_id": "", "last_control_handled": None}
        return {
            "last_control_request_id": "req-ntp",
            "last_control_handled": 1.0,
            "last_control_ok": True,
        }

    monkeypatch.setattr(player.time, "time", jumping_wall_time)
    monkeypatch.setattr(player.time, "monotonic", advancing_monotonic)
    monkeypatch.setattr(
        player.time, "sleep", lambda sec: mono_state.__setitem__("t", mono_state["t"] + float(sec))
    )
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", delayed_ack_telemetry)

    ack = player._qt_shell_runtime_wait_for_ack("req-ntp", timeout_sec=0.5)
    assert ack["ok"] is True
    assert ack["observed"] is True
    assert ack_polls["n"] == 2


def test_reconcile_idle_surfaces_eof_stop_mpv_and_keep_shell_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from relaytv_app import playback_service, x11_overlay

    events: list[str] = []
    overlay_state = {"running": False}
    shell_state = {"running": True}
    flags = {
        "playing": False,
        "dashboard": False,
        "notifications": True,
        "x11_available": True,
    }

    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_is_playing", lambda: bool(flags["playing"]))
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: bool(flags["dashboard"]))
    monkeypatch.setattr(player, "_idle_notifications_enabled", lambda: bool(flags["notifications"]))
    monkeypatch.setattr(
        player, "_x11_idle_notifications_available", lambda: bool(flags["x11_available"])
    )
    monkeypatch.setattr(player, "_qt_shell_running", lambda: bool(shell_state["running"]))
    monkeypatch.setattr(
        player,
        "_stop_qt_shell",
        lambda: shell_state.__setitem__("running", False) or events.append("stop_qt_shell"),
    )
    monkeypatch.setattr(
        player,
        "ensure_qt_shell_idle",
        lambda force=False: (
            shell_state.__setitem__("running", True)
            or events.append(f"ensure_qt_idle:{force}")
        ),
    )
    monkeypatch.setattr(player, "stop_splash_screen", lambda: events.append("stop_splash"))
    monkeypatch.setattr(
        x11_overlay,
        "start_overlay",
        lambda: overlay_state.__setitem__("running", True) or events.append("start_x11_overlay"),
    )
    monkeypatch.setattr(
        x11_overlay,
        "stop_overlay",
        lambda: overlay_state.__setitem__("running", False) or events.append("stop_x11_overlay"),
    )
    monkeypatch.setattr(x11_overlay, "overlay_running", lambda: bool(overlay_state["running"]))

    # 1. Desktop notifications mode uncovers desktop by stopping idle Qt shell and starting x11_overlay.
    assert player.reconcile_idle_surfaces() == "idle_notifications"
    assert events == ["stop_qt_shell", "stop_splash", "start_x11_overlay"]

    # A failed overlay launch must not bring back the fullscreen shell.
    with monkeypatch.context() as m:
        m.setattr(x11_overlay, "start_overlay", lambda: None)
        overlay_state["running"] = False
        assert player.reconcile_idle_surfaces() == "idle_notifications"
        assert not shell_state["running"]

    # 2. Natural EOF when idle dashboard is disabled stops mpv and restarts x11_overlay.
    events.clear()
    overlay_state["running"] = False
    monkeypatch.setattr(player, "_emit_jellyfin_stopped_from_now", lambda _now: None)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(player.state, "NOW_PLAYING", {"title": "Clip"}, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "set_now_playing", lambda _v: None)
    monkeypatch.setattr(player.state, "set_session_state", lambda _v: None)
    monkeypatch.setattr(player.state, "set_session_position", lambda _v: None)
    monkeypatch.setattr(player, "_persist_runtime_volume_before_stop", lambda: None)
    monkeypatch.setattr(player, "_cleanup_ipc_socket", lambda: None)
    monkeypatch.setattr(player, "MPV_PROC", None, raising=False)

    player._handle_playback_idle_no_queue()
    assert "start_x11_overlay" in events
    assert overlay_state["running"] is True

    # 3. stop_mpv(restart_splash=True) starts x11_overlay when Qt idle shell is disabled.
    events.clear()
    overlay_state["running"] = False
    player.stop_mpv(restart_splash=True)
    assert "start_x11_overlay" in events

    # 4. Both surfaces disabled stops everything and returns "desktop".
    events.clear()
    shell_state["running"] = True
    flags["notifications"] = False
    flags["x11_available"] = False
    assert player.reconcile_idle_surfaces() == "desktop"
    assert events == ["stop_qt_shell", "stop_splash", "stop_x11_overlay"]

    # 5. stop_current() and non-resumable close_current() keep Qt shell alive when idle shell enabled.
    flags["dashboard"] = True
    stop_keep_calls: list[bool] = []
    stop_all_calls: list[object] = []
    monkeypatch.setattr(player.state, "update_session", lambda **_kw: True)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(playback_service, "can_preserve_closed_session", lambda: False)
    monkeypatch.setattr(
        playback_service,
        "stop_keep_shell",
        lambda **kw: stop_keep_calls.append(kw.get("retire_intents", True)) or True,
    )
    monkeypatch.setattr(
        playback_service,
        "stop_all",
        lambda **kw: stop_all_calls.append(dict(kw)),
    )

    stop_res = playback_service.stop_current()
    assert stop_res["stopped_in_place"] is True
    assert stop_keep_calls == [True]
    assert stop_all_calls == []

    close_res = playback_service.close_current(idle_surface_enabled=True, keep_shell_allowed=True)
    assert close_res["preserve_resume"] is False
    assert close_res["stopped_in_place"] is True
    assert stop_keep_calls == [True, False]
    assert stop_all_calls == []

    # 6. resume_session() marks playback transition under MPV_LOCK before loading stream.
    transition_marks: list[bool] = []
    load_lock_states: list[tuple[bool, int]] = []
    monkeypatch.setattr(
        player.state,
        "NOW_PLAYING",
        {
            "url": "https://cdn.example/resume.mp4",
            "stream": "https://cdn.example/resume.mp4",
            "resume_pos": 33.0,
            "closed": True,
        },
        raising=False,
    )
    monkeypatch.setattr(player.state, "SESSION_STATE", "closed", raising=False)
    monkeypatch.setattr(
        player,
        "_mark_playback_transition",
        lambda *_a, **_k: transition_marks.append(player.MPV_LOCK.locked()),
    )
    monkeypatch.setattr(
        player,
        "_load_stream_in_existing_mpv",
        lambda *_a, **_k: (
            load_lock_states.append((player.MPV_LOCK.locked(), len(transition_marks))) or True
        ),
    )
    monkeypatch.setattr(player, "mpv_set_result", lambda *_a, **_k: {"error": "success"})

    resumed, _ack = playback_service.resume_session()
    assert resumed["closed"] is False
    assert transition_marks == [True]
    assert load_lock_states == [(True, 1)]


def test_mpv_loadfile_byte_length_unwrap_and_qt_runtime_command_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_with_utf8_and_comma = "https://a.example/café,1.m4a"
    formatted = player._mpv_format_loadfile_opt("audio-files-append", audio_with_utf8_and_comma)
    raw_with_trailing_opt = formatted.split("=", 1)[1] + ",ytdl=no"
    assert player._mpv_unwrap_loadfile_opt_value(raw_with_trailing_opt) == audio_with_utf8_and_comma

    published_controls: list[dict[str, object]] = []
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_write_control",
        lambda payload: (
            published_controls.append(dict(payload)) or {"error": "success", "request_id": "r1"}
        ),
    )

    player._qt_shell_runtime_command(
        [
            "loadfile",
            "https://v.example/video.mp4",
            "replace",
            "-1",
            f"start=12.5,{formatted}",
        ]
    )
    assert len(published_controls) == 1
    assert published_controls[0]["action"] == "load_stream"
    assert published_controls[0]["stream"] == "https://v.example/video.mp4"
    assert published_controls[0]["audio"] == audio_with_utf8_and_comma
    assert published_controls[0]["start_pos"] == 12.5

    published_controls.clear()
    cmd_with_ytdl_no = [
        "loadfile",
        "https://v.example/video.mp4",
        "replace",
        "-1",
        f"{formatted},ytdl=no",
    ]
    player._qt_shell_runtime_command(cmd_with_ytdl_no)
    assert len(published_controls) == 1
    assert published_controls[0]["action"] == "command"
    assert published_controls[0]["command"] == cmd_with_ytdl_no


def test_mpv_lock_alone_blocks_idle_and_orphan_repairs_without_inflight_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions: list[str] = []
    monkeypatch.setattr(player, "_PLAYBACK_TRANSITION_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player, "_AUTO_NEXT_TRANSITION_UNTIL", 0.0, raising=False)
    monkeypatch.setattr(player, "_PLAYBACK_INFLIGHT_LOAD_INTENT", 0, raising=False)
    monkeypatch.setattr(player, "_is_playing", lambda: False)
    monkeypatch.setattr(player, "_idle_qt_shell_enabled", lambda **_: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_stop_qt_shell", lambda: actions.append("stop_qt_shell"))
    monkeypatch.setattr(
        player, "ensure_qt_shell_idle", lambda **_: actions.append("ensure_qt_shell_idle")
    )
    monkeypatch.setattr(player, "stop_mpv", lambda **_: actions.append("stop_mpv"))
    monkeypatch.setattr(player, "natural_idle_reset_holding", lambda: False)
    monkeypatch.setattr(player, "_startup_session_restore_waiting_for_qt_runtime", lambda: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle", raising=False)
    monkeypatch.setattr(player.state, "AUTO_NEXT_SUPPRESS_UNTIL", 0.0, raising=False)

    assert player.playback_transitioning() is False
    assert player.playback_any_intent_loading() is False

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_mpv_lock() -> None:
        with player.MPV_LOCK:
            lock_acquired.set()
            release_lock.wait(timeout=3.0)

    holder = threading.Thread(target=_hold_mpv_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=1.0)

    repair_outcomes: list[tuple[bool, bool]] = []

    def _run_repairs() -> None:
        idle_res = player._repair_idle_qt_shell("idle_runtime_not_alive")
        orphan_res = player._repair_orphan_runtime_playback(
            {"path": "https://example.com/orphan.mp4", "core-idle": False, "eof-reached": False}
        )
        repair_outcomes.append((idle_res, orphan_res))

    try:
        worker = threading.Thread(target=_run_repairs, daemon=True)
        worker.start()
        worker.join(timeout=0.5)
        assert not worker.is_alive(), "repairs blocked on MPV_LOCK instead of skipping non-blocking"
        assert repair_outcomes == [(False, False)]
        assert actions == []
    finally:
        release_lock.set()
        holder.join(timeout=1.0)


def test_mpv_get_many_fresh_bypasses_subprocess_snapshot_and_active_intent_tracks_resolve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(player, "_MPV_PROP_CACHE", {})
    monkeypatch.setattr(player, "_MPV_PROP_CACHE_TS", 0.0)
    snap = {
        "alive": True,
        "mpv_runtime_initialized": True,
        "mpv_runtime_sample_detail": "subprocess_runtime_ipc",
        "mpv_runtime_time_pos": 10.0,
        "mpv_runtime_paused": False,
    }
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (dict(snap), 0.01, "ok"))
    ipc_calls: list[list[dict[str, object]]] = []

    def _fake_ipc_many(payloads, timeout=0.5):
        ipc_calls.append(list(payloads))
        return [{"error": "success", "data": 42.5}, {"error": "success", "data": True}]

    monkeypatch.setattr(player, "_mpv_ipc_request_many", _fake_ipc_many)

    cached_vals = player.mpv_get_many(["time-pos", "pause"], fresh=False)
    assert cached_vals == {"time-pos": 10.0, "pause": False}
    assert ipc_calls == []

    fresh_vals = player.mpv_get_many(["time-pos", "pause"], fresh=True)
    assert fresh_vals == {"time-pos": 42.5, "pause": True}
    assert len(ipc_calls) == 1

    # Verify playback_any_intent_active() tracks mid-resolution play_item before MPV_LOCK load.
    resolving_entered = threading.Event()
    allow_finish = threading.Event()
    active_during_resolve: list[bool] = []

    def _slow_owned(*_a, **_kw):
        active_during_resolve.append(player.playback_any_intent_active())
        resolving_entered.set()
        allow_finish.wait(timeout=2.0)
        return {"url": "https://example.com/v.mp4"}

    monkeypatch.setattr(player, "_play_item_owned", _slow_owned)
    t = threading.Thread(
        target=lambda: player.play_item(
            "https://example.com/v.mp4",
            use_resolver=True,
            cec=False,
            clear_queue=False,
            mode="play_now",
        ),
        daemon=True,
    )
    t.start()
    assert resolving_entered.wait(timeout=1.0)
    assert active_during_resolve == [True]
    assert player.playback_any_intent_active() is True
    allow_finish.set()
    t.join(timeout=1.0)
    assert player.playback_any_intent_active() is False


@pytest.mark.parametrize("namespace", ["self_unreadable", "target_unreadable", "different", "same"])
def test_orphan_cleanup_requires_matching_pid_namespace(monkeypatch, namespace):
    import io
    import signal
    from types import SimpleNamespace

    def readlink(path):
        own = path == "/proc/self/ns/pid"
        if namespace == ("self_unreadable" if own else "target_unreadable"):
            raise PermissionError(path)
        return "pid:[2]" if not own and namespace == "different" else "pid:[1]"

    def kill(pid, sig):
        if sig == 0:
            raise ProcessLookupError(pid)
        signals.append((pid, sig))

    signals = []
    proc = SimpleNamespace(
        getenv=player.os.getenv, getpid=lambda: 7, listdir=lambda path: ["8"],
        readlink=readlink, kill=kill,
    )
    monkeypatch.setattr(player, "os", proc)
    monkeypatch.setattr(player, "open", lambda *args: io.BytesIO(b"python\0-m\0relaytv_app.qt_shell_app\0"), raising=False)
    monkeypatch.setattr(player, "MPV_PROC", None)
    monkeypatch.setattr(player, "QT_SHELL_PROC", None)
    monkeypatch.setattr(player, "_drm_qt_enabled", lambda: False)
    monkeypatch.setattr(player, "_clear_active_audio_volume_state", lambda: None)
    player._stop_qt_shell()
    assert signals == ([(8, signal.SIGTERM)] if namespace == "same" else [])


@pytest.mark.parametrize("overrides, expected", [
    ({}, True),
    ({"paused": True, "core_idle": True}, True),
    ({"core_idle": True}, True),
    ({"core_idle": True, "time_pos": None}, False),
    ({"path": "  "}, False),
    ({"eof_reached": True}, False),
    ({"time_pos": None}, False),
    ({"error": "mpv_ipc_unresponsive"}, False),
    ({"track_list": [{"type": "video", "selected": True, "albumart": True}]}, False),
    ({"track_list": [{"type": "audio", "selected": True}]}, False),
    ({"track_list": [{"type": "video", "selected": False}]}, False),
])
def test_controls_require_confirmed_video(overrides, expected):
    from relaytv_app.qt_shell_app import _video_controls_eligible
    from relaytv_app.qt_shell_engine import build_runtime_snapshot

    args = dict(initialized=True, paused=False, path="movie", time_pos=0,
                track_list=[{"type": "video", "selected": True}])
    sample = build_runtime_snapshot(**(args | overrides))
    assert _video_controls_eligible(sample) is expected
    for change in ({"mpv_runtime_hang_recovered": True}, {"qt_native_idle_visible": True}, {"alive": False}):
        assert not _video_controls_eligible(sample | change)
