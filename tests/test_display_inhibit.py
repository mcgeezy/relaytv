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


class _AsyncQProcess:
    """Fake QProcess whose kill() is asynchronous until waitForFinished() reaps it."""

    ProcessState = SimpleNamespace(
        NotRunning="stopped",
        Starting="starting",
        Running="running",
    )

    def __init__(self, *, initial_state="stopped", reap_on_wait=True, start_reaps_to=None):
        self._state = initial_state
        self.reap_on_wait = reap_on_wait
        self.start_reaps_to = start_reaps_to
        self.events: list[tuple[str, object]] = []
        self.killed = False

    def state(self):
        return self._state

    def start(self, program, args):
        self._state = self.ProcessState.Running
        self.killed = False
        self.events.append(("start", (program, args)))

    def kill(self):
        self.killed = True
        self.events.append(("kill", self._state))

    def waitForStarted(self, ms: int) -> bool:  # noqa: N802
        self.events.append(("waitForStarted", ms))
        if self._state == self.ProcessState.Starting:
            if self.start_reaps_to is not None:
                self._state = self.start_reaps_to
            else:
                self._state = self.ProcessState.Running
        return self._state == self.ProcessState.Running

    def waitForFinished(self, ms: int) -> bool:  # noqa: N802
        self.events.append(("waitForFinished", ms))
        if self.reap_on_wait and self.killed:
            self._state = self.ProcessState.NotRunning
            return True
        return False


def test_pause_release_stays_asynchronous_while_shutdown_reaps_with_bounded_wait():
    proc = _AsyncQProcess()
    owner = inhibit.DisplayInhibitor(proc)

    owner.update(snapshot())
    assert proc.state() == proc.ProcessState.Running

    # Normal pause / idle release sends kill asynchronously and never blocks in waitForFinished.
    owner.update(snapshot(paused=True))
    assert ("kill", proc.ProcessState.Running) in proc.events
    assert not any(kind in ("waitForStarted", "waitForFinished") for kind, _ in proc.events)
    assert proc.state() == proc.ProcessState.Running  # still waiting to be reaped by event loop

    # Final shutdown reaps the running helper within the bounded timeout.
    proc.events.clear()
    assert owner.shutdown(timeout_ms=250) is True
    assert proc.state() == proc.ProcessState.NotRunning
    wait_calls = [ms for kind, ms in proc.events if kind == "waitForFinished"]
    assert len(wait_calls) == 1
    assert 0 < wait_calls[0] <= 250

    # Already stopped: shutdown is a no-op.
    proc.events.clear()
    assert owner.shutdown(timeout_ms=250) is True
    assert proc.events == []


def test_shutdown_handles_starting_state_and_bounded_timeout_fallback(monkeypatch):
    # Starting helper transitions to Running via bounded waitForStarted, then kill + reap.
    starting_proc = _AsyncQProcess(initial_state=_AsyncQProcess.ProcessState.Starting)
    owner_starting = inhibit.DisplayInhibitor(starting_proc)
    assert owner_starting.shutdown(timeout_ms=300) is True
    assert starting_proc.state() == starting_proc.ProcessState.NotRunning
    started_waits = [ms for kind, ms in starting_proc.events if kind == "waitForStarted"]
    finished_waits = [ms for kind, ms in starting_proc.events if kind == "waitForFinished"]
    assert started_waits == [100]
    assert len(finished_waits) == 1 and 0 < finished_waits[0] <= 300

    # Wedged helper that never exits must fall back and return False once the budget elapses.
    clock = [100.0]
    monkeypatch.setattr(inhibit.time, "monotonic", lambda: clock[0])

    class _WedgedQProcess(_AsyncQProcess):
        def waitForFinished(self, ms: int) -> bool:  # noqa: N802
            self.events.append(("waitForFinished", ms))
            clock[0] += ms / 1000.0
            return False

    wedged = _WedgedQProcess(initial_state=_AsyncQProcess.ProcessState.Running, reap_on_wait=False)
    owner_wedged = inhibit.DisplayInhibitor(wedged)
    assert owner_wedged.shutdown(timeout_ms=200) is False
    assert wedged.state() == wedged.ProcessState.Running
    assert [kind for kind, _ in wedged.events] == ["kill", "waitForFinished", "kill"]
    assert wedged.events[1] == ("waitForFinished", 200)
    assert clock[0] == pytest.approx(100.2, abs=1e-6)


def test_shutdown_reaps_real_subprocess():
    import subprocess
    import time

    class _SubprocessQProcess:
        ProcessState = SimpleNamespace(NotRunning=0, Starting=1, Running=2)

        def __init__(self, popen: subprocess.Popen):
            self._popen = popen

        def state(self) -> int:
            return (
                self.ProcessState.NotRunning
                if self._popen.poll() is not None
                else self.ProcessState.Running
            )

        def kill(self) -> None:
            self._popen.kill()

        def waitForFinished(self, ms: int) -> bool:  # noqa: N802
            try:
                self._popen.wait(timeout=max(0.0, ms / 1000.0))
                return True
            except subprocess.TimeoutExpired:
                return False

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        adapter = _SubprocessQProcess(child)
        owner = inhibit.DisplayInhibitor(adapter)
        t0 = time.monotonic()
        assert owner.shutdown(timeout_ms=500) is True
        elapsed = time.monotonic() - t0
        assert child.poll() is not None
        assert adapter.state() == adapter.ProcessState.NotRunning
        assert elapsed < 0.5
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=2)
