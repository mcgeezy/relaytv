# SPDX-License-Identifier: GPL-3.0-only
"""Qt playback dock interaction, lifecycle, transport and rendering contracts."""

import json
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from relaytv_app import qt_shell_app as shell
from relaytv_app.qt_shell_engine import build_runtime_snapshot

pytestmark = pytest.mark.native

VIDEO = build_runtime_snapshot(
    initialized=True,
    paused=False,
    path="movie",
    duration=120,
    time_pos=12,
    playlist_pos=0,
    track_list=[
        {"type": "video", "selected": True},
        {"type": "audio", "id": 1},
        {"type": "audio", "id": 2},
        {"type": "sub", "id": 1},
    ],
)
SNAPSHOT = dict(
    ok=True,
    playback_generation="first",
    playing=True,
    has_video=True,
    seekable=True,
    live=False,
    can_skip_relative=True,
    has_next=True,
    audio_tracks=[dict(id=0, label="A", selected=True), dict(id=1, label="B")],
    subtitle_tracks=[
        dict(id=None, is_off=True, label="Off"),
        dict(id=0, label="<img src='x'> & " + "abc" * 80, selected=True),
    ],
    audio_count=2,
    subtitle_count=1,
    subtitle_state="active",
)


def wait(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline
        app.processEvents()
        time.sleep(0.003)


@pytest.fixture
def ui(monkeypatch, tmp_path, request):
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", getattr(request, "param", "autohide"))
    monkeypatch.setenv("RELAYTV_QT_CURSOR_AUTOHIDE_MS", "3000")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QCursor
    from PySide6.QtTest import QTest
    from relaytv_app import qt_shell_widgets as qt

    app = widgets.QApplication.instance() or widgets.QApplication([])
    win = widgets.QMainWindow()
    win.setGeometry(0, 0, 720, 480)
    video = widgets.QWidget(win)
    win.setCentralWidget(video)
    win.show()
    win.activateWindow()
    app.processEvents()
    display = shell._DismissDisplay(drm_qt=True, stream="movie")
    display.dashboard = False
    button = display.button = qt._DismissButton(
        win,
        tool_window=False,
        use_wayland_window_flags=False,
        url="",
        token_file=str(tmp_path / "missing"),
        eligible=display.eligible,
    )
    token = tmp_path / "token"
    bar = qt._PlaybackControlsBar(
        win,
        tool_window=False,
        use_wayland_window_flags=False,
        snapshot_url="",
        action_url="",
        token_file=token,
        eligible=lambda: display.video and button.available(),
    )
    display.bind_controls(bar)
    display.sample(VIDEO)
    bar.set_locale("en")
    cursor = shell._setup_cursor_management(
        app=app,
        win=win,
        video_widget=video,
        overlay=None,
        overlay_win=None,
        native_idle_host=None,
        native_toast_host=None,
        dismiss_button=button,
        controls=bar,
        headless_qpa=False,
        qpa_platform="offscreen",
        is_wayland=True,
        layout_overlay=display.sync_stack,
        qt_ns=Qt,
        qapp_cls=app,
        qgui_cls=app,
        qcursor_cls=QCursor,
        qwidget_cls=widgets.QWidget,
        qtimer_cls=QTimer,
        resize_filter_cls=qt._ResizeFilter,
        cursor_filter_cls=qt._CursorActivityFilter,
    )

    def reveal(**data):
        bar.reveal()
        bar._received(200, SNAPSHOT | data)
        app.processEvents()

    try:
        yield SimpleNamespace(
            app=app,
            win=win,
            display=display,
            button=button,
            token=token,
            bar=bar,
            cursor=cursor,
            reveal=reveal,
            widgets=widgets,
            qt=qt,
            Qt=Qt,
            QTimer=QTimer,
            QCursor=QCursor,
            QTest=QTest,
        )
    finally:
        cursor["shutdown"]()
        win.close()
        win.deleteLater()
        app.processEvents()


def test_drawer_and_localized_compact_layout(ui):
    bar, qt, Qt = ui.bar, ui.qt, ui.Qt
    ui.win.resize(320, 300)
    bar.reveal()
    assert bar.elapsed.text() == "00:12" and bar.duration.text() == "02:00"
    assert bar.audio.isHidden() and bar.subtitles.isHidden()
    assert not bar.play.isEnabled()
    ui.reveal(audio_count=1, subtitle_count=0, has_next=False)
    assert bar.audio.isHidden() and bar.subtitles.isHidden() and not bar.next.isEnabled()
    ui.reveal()
    assert bar.audio.isVisible() and bar.subtitles.isVisible()
    assert bar.subtitles.isChecked() and bar.next.isEnabled()
    bar.set_locale("he")
    ui.app.processEvents()
    assert bar.width() <= ui.win.width()
    assert bar.back.x() > bar.forward.x() > bar.audio.x() >= 0
    assert bar.elapsed.x() < bar.slider.x() < bar.duration.x()
    assert bar.slider.layoutDirection() == Qt.LeftToRight
    assert bar.forward.accessibleName() == "קדימה 10 שניות"
    bar.audio.click()
    assert bar.drawer_kind == "audio"
    bar.audio.click()
    assert bar.drawer_kind is None
    bar.subtitles.click()
    ui.app.processEvents()
    assert bar.drawer_kind == "subtitle" and bar.drawer.isVisible()
    assert bar.geometry().bottom() == ui.win.height() - 25
    assert bar.drawer.height() <= 120 and not bar.drawer.isWindow()
    assert all(c.focusPolicy() == Qt.NoFocus for c in bar.findChildren(qt.QWidget))
    rows = bar.scroll.widget().findChildren(qt._TrackRow)
    assert len(rows) == 2 and rows[0].accessibleName() == bar._t("common.off")
    assert "<img" in rows[1].text() and "…" in rows[1].text()
    assert rows[1].isChecked()
    ui.QTest.keyClick(ui.win, Qt.Key_Escape)
    assert bar.drawer_kind is None
    bar.send = Mock()
    for kind, index, expected in (
        ("subtitle", 0, {"off": True}),
        ("subtitle", 1, {"track_id": 0}),
        ("audio", 0, {"track_id": 0}),
    ):
        bar.toggle_drawer(kind)
        bar.scroll.widget().findChildren(qt._TrackRow)[index].click()
        bar.send.assert_called_with("select_" + kind, **expected)
        assert bar.drawer_kind is None


def test_projected_clock_and_vod_click(ui):
    bar = ui.bar
    ui.reveal(clock_projected=True, clock_offset=2700, duration=5400)
    bar.sample(VIDEO)
    assert bar.elapsed.text() == "45:12" and bar.duration.text() == "1:30:00"
    bar.send = Mock()
    ui.QTest.mouseClick(bar.slider, ui.Qt.LeftButton)
    bar.send.assert_called_once()
    assert bar.send.call_args.args == ("seek_abs",)
    assert bar.send.call_args.kwargs["sec"] == pytest.approx(
        2700, abs=5400 / (bar.slider.width() - 16) + 0.3
    )
    bar.back.click()
    bar.send.assert_called_with("seek", sec=-10)
    bar.forward.click()
    bar.send.assert_called_with("seek", sec=10)
    bar.next.click()
    bar.send.assert_called_with("next")
    for duration in (0, float("inf"), float("nan")):
        bar.sample(VIDEO | {"mpv_runtime_duration": duration})
        ui.reveal()
        assert not bar.slider.isEnabled()


@pytest.mark.parametrize("fraction", [0.5, 0.9799, 0.98, 1])
def test_live_drag_freezes_bounds_until_one_release(ui, fraction):
    bar = ui.bar
    ui.reveal(live=True, dvr=dict(seekable=True, buffer_start=10, live_edge=110))
    assert bar.live.text() == "Live -01:38"
    bar.send = Mock()
    bar.live.click()
    bar.send.assert_called_once_with("live")
    bar.send.reset_mock()

    def tick(start):
        bar.sample(
            VIDEO
            | {
                "mpv_runtime_demuxer_cache_state": {
                    "seekable-ranges": [{"start": start, "end": start + 100}],
                }
            }
        )

    tick(20)
    bar.slider.setSliderDown(True)
    bar.slider.setSliderPosition(round(fraction * 10000))
    preview = bar.elapsed.text()
    if fraction == 0.5:
        assert preview == "01:10"
    tick(30)
    assert bar.elapsed.text() == preview and not bar.send.called
    bar.slider.setSliderDown(False)
    if fraction >= 0.98:
        bar.send.assert_called_once_with("live")
    else:
        bar.send.assert_called_once_with("seek_abs", sec=20 + fraction * 100)


@pytest.mark.parametrize("live", [True, False])
def test_non_seekable_and_rtsp_cache(ui, live):
    bar = ui.bar
    bar.sample(
        VIDEO
        | {
            "mpv_runtime_path": "rtsp://camera" if live else "postlive",
            "mpv_runtime_demuxer_cache_state": {"seekable-ranges": [{"start": 10, "end": 30}]},
        }
    )
    ui.reveal(live=live, seekable=False, can_skip_relative=False)
    assert not bar.slider.isEnabled() and not bar.forward.isEnabled()
    assert bar.live.isVisible() == live and not bar.live.isEnabled()
    if live:
        assert bar.live.text() == "LIVE"


@pytest.mark.parametrize(
    "reason", ["dismiss", "stop", "eof", "hung", "replace", "lost", "deactivate"]
)
def test_cancel_drag_without_committing(ui, reason):
    from PySide6.QtCore import QEvent

    bar = ui.bar
    ui.reveal()
    bar.send = Mock()
    bar.audio.click()
    bar.slider.setSliderDown(True)
    bar.slider.setSliderPosition(3333)
    assert not ui.cursor["timers"][0].isActive()
    ui.cursor["hide_cursor"]("timer")
    assert bar.isVisible()
    if reason == "dismiss":
        ui.button.reveal()
        ui.button.click()
        ui.button._dismissed = True
        bar.reveal()
    elif reason == "lost":
        ui.app.sendEvent(bar.slider, QEvent(QEvent.UngrabMouse))
    elif reason == "deactivate":
        other = ui.widgets.QMainWindow()
        other.show()
        other.activateWindow()
        ui.app.processEvents()
        other.close()
    else:
        ui.display.sample(
            VIDEO
            | {
                "stop": {"mpv_runtime_path": "", "mpv_runtime_playback_active": False},
                "eof": {"mpv_runtime_eof_reached": True},
                "hung": {"mpv_runtime_hang_recovered": True},
                "replace": {"mpv_runtime_playlist_pos": 1},
            }[reason]
        )
    assert bar.isHidden() and bar.drawer_kind is None and not bar.slider.isSliderDown()
    assert not bar.send.called


def test_bounded_holds_and_toast_clearance(ui):
    bar = ui.bar
    toast = ui.qt._NativeToastLayer(ui.win, overlay_url="")
    overlay = Mock()
    shell._attach_controls_clearance(bar, toast, overlay)
    ui.reveal()
    normal = bar.height() + 24
    assert toast.layout().contentsMargins().bottom() == normal + 22
    overlay.page().runJavaScript.assert_called_with(f"window.relaySetControlsClearance?.({normal})")
    ui.QCursor.setPos(bar.mapToGlobal(bar.rect().center()))
    bar.interaction_changed.emit()
    timer = ui.cursor["timers"][0]
    assert timer.isActive() and timer.interval() == 5000
    timer.timeout.emit()
    assert bar.isHidden()
    ui.reveal()
    bar.audio.click()
    assert timer.isActive() and timer.interval() == 10000
    assert toast.layout().contentsMargins().bottom() > normal + 22
    timer.timeout.emit()
    assert bar.drawer_kind is None and bar.isHidden()
    assert toast.layout().contentsMargins().bottom() == 22
    overlay.page().runJavaScript.assert_called_with("window.relaySetControlsClearance?.(0)")


@pytest.fixture
def serve(ui):
    import uvicorn

    servers = []

    def start(app):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                lifespan="off",
                loop="asyncio",
                log_level="error",
                ws="none",
            )
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        servers.append((server, thread, sock))
        wait(ui.app, lambda: server.started)
        base = f"http://127.0.0.1:{port}/x11/overlay/playback_control"
        ui.bar.client.snapshot_url = base + "s"
        ui.bar.client.action_url = base

    yield start
    ui.bar.hide()
    for server, thread, sock in servers:
        server.should_exit = True
        thread.join(4)
        sock.close()
        assert not thread.is_alive()


@pytest.mark.parametrize("pending", [False, True])
def test_http_to_qt_control_socket_round_trip(ui, serve, route_app, monkeypatch, pending):
    from relaytv_app import api_auth, player, qt_control_ipc, state
    from relaytv_app.qt_shell_engine import QtRuntimeController

    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "movie"})
    monkeypatch.setattr(state, "QUEUE", [])
    monkeypatch.setattr(state, "SESSION_CONTROL_REVISION", 2)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "SESSION_PAUSE_REVISION", 1)
    monkeypatch.setattr(state, "_persist_session_payload", Mock(return_value=True))
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", Mock())
    monkeypatch.setattr(api_auth, "_CONTROL_TOKENS", {})
    ui.token.write_text(api_auth.issue_control_token("qt_shell"))
    ui.token.chmod(0o600)
    control = str(ui.token.with_name("socket-control"))
    telemetry = dict(VIDEO, alive=True, available=True)
    monkeypatch.setattr(player, "qt_shell_runtime_telemetry", lambda **kw: dict(telemetry))
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda **kw: dict(telemetry))
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_resolve_control_file", lambda: control)
    monkeypatch.setattr(player, "_qt_shell_runtime_pause_wait_sec", lambda: 0.15 if pending else 2)
    monkeypatch.setattr(player, "queue_preload_pending", lambda: False)
    dispatched = []

    def set_property(name, value):
        dispatched.append((threading.get_ident(), name, value))
        telemetry["mpv_runtime_paused"] = value
        ui.display.sample(telemetry)

    controller = QtRuntimeController(
        control_file=control,
        engine=SimpleNamespace(set_property=set_property, _get_property_string=lambda key: "0"),
    )
    telemetry["playback_instance"] = controller.control_state["playback_instance"]
    dispatch = shell._make_socket_control_dispatcher(
        controller,
        sync_idle_visibility=lambda: None,
        write_runtime_status=lambda: None,
    )
    queued = threading.Event()
    server = qt_control_ipc.QtControlSocketServer(
        control_file=control,
        dispatch_fn=dispatch,
        schedule_main_thread=lambda fn: queued.set(),
    )
    server.start()
    try:
        serve(route_app)
        bar = ui.bar
        bar.reveal()
        wait(ui.app, lambda: bar.play.isEnabled())
        generation = bar.generation
        bar.play.click()
        wait(ui.app, queued.is_set)
        # The real socket client is now waiting on the Qt thread. A timer
        # must still be able to run before the HTTP response can complete.
        ticks = []
        ui.QTimer.singleShot(20, lambda: ticks.append(bar.client.action))
        wait(ui.app, lambda: ticks)
        assert ticks == ["toggle_pause"]
        if pending:
            wait(ui.app, lambda: bar.client.reply is None)
            assert bar.generation and bar.play.symbol == "play"
            bar.sample(VIDEO)
            bar.play.click()
            assert bar.play.symbol == "play" and not bar.play.isEnabled()
        server.drain_pending()
        wait(ui.app, lambda: bar.play.isEnabled() and bar.client.reply is None)
        assert bar.generation == generation and bar.play.symbol == "play"
        assert dispatched == [(threading.get_ident(), "pause", True)]
        assert state.SESSION_STATE == "paused"
    finally:
        server.stop()


def test_single_flight_discovery_hidden_and_late_get(ui, serve):
    from fastapi import FastAPI, Request

    api = FastAPI()
    calls = []
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    @api.get("/x11/overlay/playback_controls")
    def get(request: Request, discover_tracks: bool = False):
        calls.append((discover_tracks, request.headers.get("X-RelayTV-Control-Token")))
        if discover_tracks:
            entered.set()
            assert release.wait(5)
            finished.set()
            return SNAPSHOT | {"audio_count": 1}
        return SNAPSHOT | {"needs_discovery": True}

    ui.token.write_text("test-only")
    serve(api)
    bar = ui.bar
    bar.sample(VIDEO)
    bar.refresh()
    assert bar.client.reply is None and not calls and not bar._poll.isActive()
    bar.reveal()
    wait(ui.app, entered.is_set)
    try:
        assert bar._poll.interval() == 1500
        bar.audio.click()
        bar._poll.timeout.emit()
        bar.subtitles.click()
        assert bar.scroll.widget().findChild(ui.qt.QLabel).text() == "Loading…"
        assert bar.client.discovering
        bar.hide()
        assert not bar._poll.isActive() and bar.client.reply is None
        bar._poll.timeout.emit()
        bar.reveal()
        wait(ui.app, lambda: len(calls) == 4 and bar.client.discovering)
    finally:
        release.set()
    wait(ui.app, finished.is_set)
    ui.QTest.qWait(100)
    assert calls == [(False, "test-only"), (True, "test-only")] * 2
    wait(ui.app, lambda: bar.audio.isHidden())
    assert len(calls) == 4 and calls[-1][0] and bar.drawer_kind is None


def test_command_supersedes_older_get_and_409_resyncs(ui, serve):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    api = FastAPI()
    calls = []
    entered, release = threading.Event(), threading.Event()

    @api.get("/x11/overlay/playback_controls")
    def get():
        calls.append("get")
        if len(calls) == 2:
            entered.set()
            assert release.wait(5)
            return SNAPSHOT | {"has_next": False}
        return SNAPSHOT | {"playback_generation": "new" if len(calls) > 2 else "first"}

    @api.post("/x11/overlay/playback_control")
    async def post(request: Request):
        calls.append(await request.json())
        return JSONResponse({"detail": "superseded"}, status_code=409)

    ui.token.write_text("test-only")
    serve(api)
    bar = ui.bar
    bar.reveal()
    wait(ui.app, lambda: bar.generation)
    bar.refresh()
    wait(ui.app, entered.is_set)
    try:
        bar.next.click()
        wait(ui.app, lambda: bar.generation == "new")
    finally:
        release.set()
    ui.QTest.qWait(100)
    assert bar.next.isEnabled() and bar.generation == "new"
    assert calls == ["get", "get", {"action": "next", "playback_generation": "first"}, "get"]


def test_request_scope_deadlines_and_no_retry(ui):
    from PySide6.QtNetwork import QNetworkProxy, QNetworkRequest

    bar = ui.bar
    ui.token.write_text("test-only")
    client = bar.client
    assert client.net.proxy().type() == QNetworkProxy.NoProxy
    net = client.net = Mock()
    for action, timeout in (
        ("", 3000),
        ("seek", 4000),
        ("seek_abs", 4000),
        ("live", 4000),
        ("next", 12000),
        ("select_audio", 12000),
        ("select_subtitle", 12000),
    ):
        client.request(Mock(), body={"action": action} if action else None)
        request = (net.post if action else net.get).call_args.args[0]
        assert request.transferTimeout() == timeout
        assert request.rawHeader("X-RelayTV-Control-Token") == b"test-only"
        assert (
            request.attribute(QNetworkRequest.RedirectPolicyAttribute)
            == QNetworkRequest.ManualRedirectPolicy
        )
        client.cancel()
    assert client.request(Mock(), discover=True)
    request = net.get.call_args.args[0]
    assert request.url().query() == "discover_tracks=1"
    assert request.transferTimeout() == 6500
    client.cancel()
    net.reset_mock()
    ui.reveal()
    bar.play.click()
    request, body = net.post.call_args.args
    assert request.transferTimeout() == 4000
    assert json.loads(body) == dict(action="toggle_pause", playback_generation="first", paused=True)
    reply = net.post.return_value
    reply.attribute.return_value = None
    reply.finished.connect.call_args.args[0]()
    assert net.post.call_count == 1 and net.get.call_count == 2
    assert bar.generation is None


@pytest.mark.parametrize("ui", ["hidden", "visible", "autohide"], indirect=True)
def test_cursor_modes_and_shutdown(ui):
    mode = shell._cursor_mode()
    ui.cursor["hide_cursor"]("startup")
    ui.cursor["cursor_filter"]._on_show("movement")
    assert ui.bar.isVisible() == ui.button.isVisible() == (mode != "hidden")
    ui.cursor["hide_cursor"]("timer")
    assert not ui.bar.isVisible() and not ui.button.isVisible()
    assert (ui.app.overrideCursor() is None) == (mode == "visible")
    ui.cursor["cursor_filter"]._on_show("movement")
    ui.cursor["shutdown"]()
    assert not ui.bar.isVisible() and not ui.bar._poll.isActive()


def test_replacement_and_post_dismiss_black_screen(ui):
    bar = ui.bar
    ui.reveal()
    ui.display.stream_loaded()
    assert not bar.isVisible()
    ui.display.sample(VIDEO)
    ui.reveal()
    bar._received(200, SNAPSHOT | {"playback_generation": "replacement"})
    assert not bar.isVisible()
    ui.display.sample(VIDEO)
    ui.reveal()
    ui.display.sample(build_runtime_snapshot(initialized=True))
    bar.reveal()
    assert bar.isHidden() and not ui.display.eligible()
    ui.display.sample(VIDEO)
    ui.button._pending = True
    bar.reveal()
    assert bar.isHidden()


def test_late_post_cannot_mutate_reopened_dock(ui):
    ui.token.write_text("test-only")
    bar = ui.bar
    net = bar.client.net = Mock()
    ui.reveal()
    bar.play.click()
    retired = net.post.return_value
    late = retired.finished.connect.call_args.args[0]
    bar.hide()
    retired.abort.assert_called_once()
    net.get.return_value = Mock()
    ui.reveal(playback_generation="replacement")
    current = bar.client.reply
    retired.attribute.return_value = 200
    retired.error.return_value = retired.NetworkError.NoError
    retired.readAll.return_value = json.dumps(
        dict(ok=True, action="toggle_pause", playback_generation="retired")
    ).encode()
    late()
    assert bar.generation == "replacement" and bar.client.reply is current
    assert bar.play.symbol == "pause"


def test_child_can_reveal_on_pointer_motion_without_keyboard_focus(ui, monkeypatch):
    # A Wayland compositor may deny the shell's activation request.
    monkeypatch.setattr(ui.win, "isActiveWindow", lambda: False)
    monkeypatch.setattr(ui.bar, "isActiveWindow", lambda: False)
    ui.cursor["cursor_filter"]._on_show("movement")
    assert ui.bar.isVisible() and ui.button.isVisible()


def test_buffering_after_seek_keeps_controls_interactive(ui):
    ui.reveal()
    bar = ui.bar
    bar.send = Mock()
    bar.forward.click()
    bar.send.assert_called_once_with("seek", sec=10)
    buffering = VIDEO | {"mpv_runtime_core_idle": True, "mpv_runtime_playback_active": False}
    assert buffering["mpv_runtime_playback_started"]
    ui.display.sample(buffering)
    assert bar.isVisible() and bar.slider.isEnabled()
    ui.QTest.mouseClick(bar.slider, ui.Qt.LeftButton)
    assert bar.send.call_args.args == ("seek_abs",)
    ui.display.sample(buffering)
    bar.back.click()
    bar.send.assert_called_with("seek", sec=-10)
    assert bar.isVisible() and bar.generation == "first"


def test_remote_pause_and_resume_leave_visible_dock_open(ui, route_app, monkeypatch):
    from fastapi.testclient import TestClient
    from relaytv_app import api_auth, player, state

    monkeypatch.setattr(api_auth, "_CONTROL_TOKENS", {})
    monkeypatch.setattr(state, "NOW_PLAYING", {"url": "movie"})
    monkeypatch.setattr(state, "SESSION_STATE", "playing")
    monkeypatch.setattr(state, "SESSION_CONTROL_REVISION", 1)
    monkeypatch.setattr(state, "SESSION_PAUSE_REVISION", 1)
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "_persist_session_payload", Mock(return_value=True))
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(player, "_emit_plex_timeline_from_now", Mock())
    monkeypatch.setattr(player, "maybe_take_over_tv", Mock())
    telemetry = dict(VIDEO, alive=True)
    monkeypatch.setattr(player, "_qt_shell_runtime_read", lambda: (telemetry, 0.1, "ok"))
    monkeypatch.setattr(player, "mpv_get", lambda prop: telemetry["mpv_runtime_paused"])

    def write(prop, value):
        assert prop == "pause"
        telemetry["mpv_runtime_paused"] = value
        return {"error": "success"}

    monkeypatch.setattr(player, "mpv_set_result", write)
    remote = TestClient(route_app)
    dock = TestClient(
        route_app, headers={api_auth.CONTROL_TOKEN_HEADER: api_auth.issue_control_token("qt_shell")}
    )

    def refresh():
        ui.display.sample(dict(telemetry))
        res = dock.get("/x11/overlay/playback_controls")
        ui.bar._received(res.status_code, res.json())

    ui.bar.reveal()
    refresh()
    generation = ui.bar.generation
    assert generation and ui.bar.play.isEnabled()
    for paused in (True, False):
        assert remote.post("/playback/toggle").json()["paused"] is paused
        refresh()
        assert ui.bar.isVisible() and ui.bar.generation == generation
        assert ui.bar.play.symbol == ("play" if paused else "pause")
    assert state.SESSION_CONTROL_REVISION == 3


def test_dock_centered_transport_hover_slider_and_monochrome_icons(ui):
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QEnterEvent

    bar = ui.bar
    ui.win.resize(1280, 720)
    ui.reveal()
    ui.app.processEvents()

    # Transport cluster stays horizontally centered even with Audio + CC on the right.
    cluster_center = (bar.back.geometry().left() + bar.next.geometry().right()) / 2.0
    dock_center = bar.width() / 2.0
    assert abs(cluster_center - dock_center) <= 4.0

    # All buttons use crisp monochromatic vector symbols with no separate pause pill.
    assert bar.back.symbol == "back10" and bar.back.text() == ""
    assert bar.forward.symbol == "forward10" and bar.forward.text() == ""
    assert bar.audio.symbol == "audio" and bar.audio.text() == ""
    assert bar.subtitles.symbol == "subtitle" and bar.subtitles.text() == ""
    assert "QPushButton#primary { background: transparent;" in bar.styleSheet()

    # Seek bar is thin at rest and expands smoothly on hover / drag.
    assert bar.slider._expand == 0.0
    enter = QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(10, 10))
    ui.app.sendEvent(bar.slider, enter)
    wait(ui.app, lambda: bar.slider._expand >= 0.99)
    assert bar.slider._expand == 1.0
    ui.app.sendEvent(bar.slider, QEvent(QEvent.Leave))
    wait(ui.app, lambda: bar.slider._expand <= 0.01)
    assert bar.slider._expand == 0.0


def test_pending_next_stays_disabled_until_replacement(ui):
    ui.reveal()
    bar = ui.bar
    sent = []

    def request(callback, *, body=None, discover=False):
        if body:
            sent.append(body)
            callback(200, dict(ok=True, playback_generation="first", action="next", ack_observed=False))
        else:
            callback(200, SNAPSHOT)
        return True

    bar.client.request = request
    bar.next.click()
    bar.refresh()
    assert not bar.next.isEnabled()
    bar.send("next")
    assert len(sent) == 1
    bar.hide()
    bar.reveal()
    assert not bar.next.isEnabled()
    bar.hide()
    bar.client.request = Mock(return_value=False)
    ui.reveal(playback_generation="second")
    assert bar.next.isEnabled()


@pytest.mark.parametrize("status", [0, 502, 504])
def test_discovery_retries_bounded_per_reveal(ui, status):
    bar = ui.bar
    callbacks = []

    def request(callback, *, body=None, discover=False):
        if discover:
            callbacks.append(callback)
        return True

    bar.client.request = request
    missing = dict(needs_discovery=True, audio_count=0, subtitle_count=0)
    ui.reveal(**missing)
    callbacks[0](status, {})
    bar._received(200, SNAPSHOT | missing)
    assert len(callbacks) == 2
    callbacks[1](status, {})
    bar._received(200, SNAPSHOT | missing)
    assert len(callbacks) == 2
    bar.hide()
    ui.reveal(**missing)
    assert len(callbacks) == 3
    callbacks[2](200, SNAPSHOT | {"needs_discovery": False})
    assert bar.audio.isVisible() and bar.subtitles.isVisible()


def test_seek_accessibility_tracks_locale_clock_and_drag(ui):
    ui.reveal()
    bar = ui.bar
    bar.set_locale("de")
    assert bar.slider.accessibleName() == bar._t("remote.drag_to_seek_or_tap")
    assert bar.slider.accessibleName() != "remote.drag_to_seek_or_tap"
    assert bar.slider.accessibleDescription() == "00:12 / 02:00"
    bar._begin_drag()
    bar._preview(5000)
    assert bar.slider.accessibleDescription() == "01:00 / 02:00"
