# SPDX-License-Identifier: GPL-3.0-only
"""Offscreen integration of the native idle widget, HTTP and the Qt control socket."""

from concurrent.futures import ThreadPoolExecutor
import socket
import locale
import threading
import time
from unittest.mock import Mock

import httpx
import pytest
import uvicorn
from fastapi.responses import JSONResponse

from relaytv_app import player, qt_shell_app, state
from relaytv_app.main import create_app
from relaytv_app.routes import settings


@pytest.mark.native
def test_native_idle_offscreen_http_save_and_visibility_races(monkeypatch, tmp_path):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import QObject, Qt, Signal
    from PySide6.QtWidgets import QApplication

    from relaytv_app.qt_shell_widgets import _NativeIdleLayer

    app = QApplication.instance() or QApplication([])
    locale.setlocale(locale.LC_NUMERIC, "C")
    app.setQuitOnLastWindowClosed(False)
    control = str(tmp_path / "control")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_FILE", control)
    monkeypatch.setattr(player, "QT_SHELL_PROC", Mock(poll=lambda: None))
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player, "can_apply_live_runtime_settings", lambda: False)
    monkeypatch.setattr(settings.discovery_mdns, "refresh_advertise_async", Mock())
    monkeypatch.setattr(settings.jellyfin_receiver, "set_device_identity", Mock())
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(state, "SETTINGS", {
        **state._default_settings(), "device_name": "Den", "idle_qr_enabled": True,
    })
    api = create_app(testing=True)
    requests = []
    hold = threading.Event()
    release = threading.Event()
    fail_poll = threading.Event()

    @api.middleware("http")
    async def local_data(request, call_next):
        path = request.url.path
        if request.method == "GET":
            requests.append(path)
            if path == "/settings" and fail_poll.is_set():
                return JSONResponse({}, status_code=503)
            if path == "/idle/weather":
                return JSONResponse({"current": {"temperature_2m": 73}})
            if path == "/x11/host_urls":
                return JSONResponse({"public_urls": ["http://tv.local/ui"]})
        return await call_next(request)

    # Hold the response after the real GET has captured its settings snapshot.
    @api.middleware("http")
    async def delay_settings(request, call_next):
        import asyncio

        response = await call_next(request)
        if request.method == "GET" and request.url.path == "/settings" and hold.is_set():
            hold.clear()
            await asyncio.to_thread(release.wait, 5)
        return response

    def until(condition):
        deadline = time.monotonic() + 4
        while not condition():
            assert time.monotonic() < deadline, requests
            app.processEvents()
            time.sleep(0.002)

    class Bridge(QObject):
        wake = Signal()

    with socket.socket() as listener, ThreadPoolExecutor(2) as pool:
        listener.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(api, lifespan="off", log_level="error"))
        serving = pool.submit(server.run, sockets=[listener])
        bridge = Bridge()
        idle = _NativeIdleLayer(None, overlay_url=base + "/x11/overlay")
        sync = qt_shell_app._make_idle_visibility_sync(idle, None, lambda: False)
        dispatch = qt_shell_app._make_socket_control_dispatcher(
            Mock(), native_idle_host=idle, sync_idle_visibility=sync, write_runtime_status=Mock(),
        )
        ipc = qt_shell_app.QtControlSocketServer(
            control_file=control, dispatch_fn=dispatch,
            schedule_main_thread=lambda _: bridge.wake.emit(),
        )
        bridge.wake.connect(ipc.drain_pending, Qt.QueuedConnection)
        try:
            ipc.start()
            until(lambda: server.started)
            sync()
            until(lambda: not idle._replies)
            assert idle._last_settings_payload is not None
            assert idle._device_label.text() == "Den" and idle._qr_enabled
            assert idle._qr_target_url == "http://tv.local/ui"
            assert idle._weather_temp.text() == "73°F"

            requests.clear()
            hold.set()
            saving = pool.submit(
                httpx.post, base + "/settings", json={"device_name": "Kitchen", "idle_qr_enabled": False}
            )
            until(lambda: saving.done() and not hold.is_set())
            assert saving.result().status_code == 200
            fail_poll.set()
            idle._qr_refresh.timeout.emit()
            until(lambda: len(idle._replies) == 1)
            release.set()
            until(lambda: not idle._replies)
            assert idle._device_label.text() == "Kitchen" and not idle._qr_enabled
            assert requests.count("/settings") == 1

            # A real HTTP failure preserves the last successful settings.
            idle._qr_refresh.timeout.emit()
            until(lambda: not idle._replies)
            assert requests.count("/settings") == 2 and not idle._qr_enabled
            fail_poll.clear()
            hold.set()
            release.clear()
            idle.refresh_settings()
            until(lambda: not hold.is_set())
            idle.close()
            assert not idle.isVisible() and not idle._qr_refresh.isActive()
            release.set()
            until(lambda: not idle._replies)
            assert "/idle/weather" not in requests
            requests.clear()
            for _ in range(5):
                sync()
            until(lambda: not idle._replies)
            assert idle.isVisible() and idle._qr_refresh.isActive()
            assert requests.count("/settings") == requests.count("/idle/weather") == 1
        finally:
            release.set()
            idle.close()
            ipc.stop()
            server.should_exit = True
            serving.result(timeout=5)
