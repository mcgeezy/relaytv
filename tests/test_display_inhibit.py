# SPDX-License-Identifier: GPL-3.0-only
"""Display power follows the selected video track, never shell lifetime."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from relaytv_app import display_inhibit as inhibit
from relaytv_app.qt_shell_engine import TrackListCache, build_runtime_snapshot, normalize_track_list


def snapshot(**overrides):
    fields = dict(
        initialized=True,
        paused=False,
        time_pos=0,
        path="movie",
        core_idle=False,
        track_list=normalize_track_list([{"type": "video", "selected": True}]),
    )
    return build_runtime_snapshot(**(fields | overrides))


class Process:
    ProcessState = SimpleNamespace(NotRunning="stopped")

    def __init__(self):
        self.events = []
        self.running = False

    def state(self):
        return "running" if self.running else "stopped"

    def start(self, program, args):
        assert program == sys.executable
        assert args == ["-m", "relaytv_app.display_inhibit"]
        assert not self.running
        self.running = True
        self.events.append("start")

    def kill(self):
        assert self.running
        self.running = False
        self.events.append("stop")


@pytest.mark.parametrize(
    "inactive",
    [
        snapshot(paused=True),
        snapshot(paused=None),
        snapshot(path=""),
        snapshot(core_idle=True),
        snapshot(eof_reached=True),
        snapshot(time_pos=None),
        snapshot(track_list=None),
        snapshot(track_list=[{"type": "video", "selected": False}]),
        snapshot(track_list=[{"type": "audio", "selected": True}]),
        snapshot(
            track_list=normalize_track_list([{"type": "video", "selected": True, "albumart": True}])
        ),
        {"mpv_runtime_playback_active": True},  # subprocess has no IPC sample yet
    ],
)
def test_only_running_video_holds_one_inhibitor(inactive):
    process = Process()
    owner = inhibit.DisplayInhibitor(process)
    for sample in (inactive, snapshot(), snapshot(path="next"), inactive, inactive, snapshot()):
        owner.update(sample)
    owner.release()
    owner.release()
    assert process.events == ["start", "stop", "start", "stop"]


def test_empty_startup_tracks_do_not_delay_inhibition_until_cache_expiry():
    cache = TrackListCache(refresh_sec=5)
    # mpv has published a path but the demuxer has not identified any tracks.
    fetch = MagicMock(side_effect=[[], [{"type": "video", "selected": True}]])
    initial = cache.get_or_refresh(path="clip", aid=None, fetch_fn=fetch, now=10)
    assert not inhibit.playing_video(snapshot(track_list=initial))
    playing = cache.get_or_refresh(path="clip", aid=None, fetch_fn=fetch, now=10.3)
    assert inhibit.playing_video(snapshot(track_list=playing))
    assert cache.get_or_refresh(path="clip", aid=None, fetch_fn=fetch, now=10.6) == playing
    assert fetch.call_count == 2


def test_unavailable_desktop_does_not_spawn_per_frame(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(inhibit.time, "monotonic", lambda: clock[0])
    process = Process()
    owner = inhibit.DisplayInhibitor(process)
    owner.update(snapshot())
    process.running = False
    clock[0] += 5
    owner.update(snapshot())
    assert process.events == ["start"]
    clock[0] += 60
    owner.update(snapshot())
    assert process.events == ["start", "start"]


@pytest.mark.parametrize("gnome", [True, False])
def test_session_request_and_disconnect_on_parent_exit(monkeypatch, gnome):
    bus = MagicMock()
    jeepney = MagicMock()
    jeepney.DBusAddress.side_effect = lambda path, **kw: kw["bus_name"]
    jeepney.new_method_call.side_effect = lambda *args: MagicMock()
    monkeypatch.setitem(sys.modules, "jeepney", jeepney)
    monkeypatch.setitem(sys.modules, "jeepney.io.blocking", jeepney.io.blocking)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1234")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    connection = jeepney.io.blocking.open_dbus_connection.return_value
    connection.__enter__.return_value = bus
    success = SimpleNamespace(
        header=SimpleNamespace(message_type=jeepney.MessageType.method_return), body=(42,)
    )
    bus.send_and_get_reply.side_effect = [success] if gnome else [MagicMock(), success]
    monkeypatch.setattr(inhibit.signal, "alarm", lambda _: None)
    monkeypatch.setattr(inhibit.select, "select", lambda *args: ([sys.stdin], [], []))
    assert inhibit._hold_session_inhibitor()
    jeepney.io.blocking.open_dbus_connection.assert_called_once_with("unix:path=/run/user/1234/bus")
    calls = jeepney.new_method_call.call_args_list
    assert calls[0].args == (
        "org.gnome.SessionManager",
        "Inhibit",
        "susu",
        ("RelayTV", 0, "Playing video", 8),
    )
    if gnome:
        assert len(calls) == 1
    else:
        assert calls[1].args == (
            "org.freedesktop.ScreenSaver",
            "Inhibit",
            "ss",
            ("RelayTV", "Playing video"),
        )
    connection.__exit__.assert_called_once()


def test_wayland_fallback_without_session_bus(monkeypatch):
    monkeypatch.setattr(inhibit.signal, "alarm", lambda _: None)
    monkeypatch.setattr(inhibit, "_hold_session_inhibitor", MagicMock(side_effect=OSError))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    wayland = MagicMock()
    monkeypatch.setitem(sys.modules, "relaytv_app.wayland_inhibit", wayland)
    assert inhibit.main() == 0
    wayland.hold_wayland_inhibitor.assert_called_once()


def test_denied_bus_and_missing_wayland_bindings(monkeypatch, capsys):
    class BusAccessDenied(Exception):
        pass

    monkeypatch.setattr(inhibit.signal, "alarm", lambda _: None)
    monkeypatch.setattr(inhibit, "_hold_session_inhibitor", MagicMock(side_effect=BusAccessDenied))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setitem(sys.modules, "relaytv_app.wayland_inhibit", None)
    assert inhibit.main() == 1
    assert capsys.readouterr().err.strip() == "RelayTV display inhibitor unavailable"
