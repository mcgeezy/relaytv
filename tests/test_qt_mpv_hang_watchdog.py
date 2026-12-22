# SPDX-License-Identifier: GPL-3.0-only
"""Qt subprocess mpv IPC hang watchdog: detection, bounded probing, kill, recovery.

The stand-in mpv is a real subprocess on a real AF_UNIX socket. In ``hang``
mode it behaves like the wedged core seen with forced ``v4l2m2m-copy``: the
listener keeps accepting, each connection gets its own thread, and that
thread never answers. It ignores SIGTERM, so only SIGKILL ends it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from relaytv_app import player, qt_shell_app
from relaytv_app.qt_shell_engine import StagedMpvOptions, SubprocessMpvEngine

pytestmark = pytest.mark.native

_FAKE_MPV = r'''
import json, os, signal, socket, sys, threading, time

sock_path, ctl = sys.argv[1], sys.argv[2]
signal.signal(signal.SIGTERM, signal.SIG_IGN)


def load_props():
    with open(os.path.join(ctl, "props.json"), encoding="utf-8") as fh:
        return json.load(fh)


def mode():
    try:
        with open(os.path.join(ctl, "mode"), encoding="utf-8") as fh:
            return fh.read().strip() or "ok"
    except FileNotFoundError:
        return "ok"


def handle(conn):
    buf = b""
    served = 0
    while True:
        try:
            chunk = conn.recv(65536)
        except OSError:
            return
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            m = mode()
            if m == "hang" or (m == "partial" and served >= 3) or (m == "partial_path" and served >= 8):
                while True:
                    time.sleep(3600)
            if m.startswith("slow:"):
                time.sleep(float(m[5:]))
            req = json.loads(line)
            cmd = req.get("command") or [""]
            resp = {"request_id": req.get("request_id"), "error": "success"}
            props = load_props()
            if cmd[0] == "get_property":
                if cmd[1] in props:
                    resp["data"] = props[cmd[1]]
                else:
                    resp["error"] = "property unavailable"
            try:
                conn.sendall((json.dumps(resp) + "\n").encode())
            except OSError:
                return
            served += 1


srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.listen(64)
accepts = 0
while True:
    conn, _ = srv.accept()
    accepts += 1
    tmp = os.path.join(ctl, "accepts.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(str(accepts))
    os.replace(tmp, os.path.join(ctl, "accepts"))
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
'''

_PLAYING_PROPS = {
    "pid": 1,
    "pause": False,
    "time-pos": 734.5,
    "duration": 2600.0,
    "volume": 80.0,
    "mute": False,
    "core-idle": False,
    "eof-reached": False,
    "path": "https://media.example/film.mkv",
    "current-vo": "gpu",
    "current-ao": "alsa",
    "hwdec-current": "v4l2m2m-copy",
    "aid": 1,
    "playlist-pos": 0,
    "playlist-count": 1,
    "track-list": [],
}


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _FakeMpvHarness:
    def __init__(self, tmp_path: Path, props: dict[str, object]) -> None:
        self.ctl = tmp_path / "ctl"
        self.ctl.mkdir()
        self.sock = tmp_path / "mpv.sock"
        self.script = tmp_path / "fake_mpv.py"
        self.script.write_text(_FAKE_MPV, encoding="utf-8")
        self.set_props(props)
        self.procs: list[subprocess.Popen] = []
        self.clock = _Clock()

    def set_props(self, props: dict[str, object]) -> None:
        tmp = self.ctl / "props.json.tmp"
        tmp.write_text(json.dumps(props), encoding="utf-8")
        os.replace(tmp, self.ctl / "props.json")

    def set_mode(self, mode: str) -> None:
        (self.ctl / "mode").write_text(mode, encoding="utf-8")

    def accepts(self) -> int:
        try:
            return int((self.ctl / "accepts").read_text(encoding="utf-8") or 0)
        except FileNotFoundError:
            return 0

    def popen(self, _cmd, env=None):
        proc = subprocess.Popen(
            [sys.executable, "-I", str(self.script), str(self.sock), str(self.ctl)]
        )
        self.procs.append(proc)
        return proc

    def engine(self) -> SubprocessMpvEngine:
        return SubprocessMpvEngine(
            wid=1,
            ipc_path=str(self.sock),
            staged=StagedMpvOptions(volume=80.0),
            log_file=str(self.ctl / "mpv.log"),
            popen_factory=self.popen,
            spawn_settle_sec=0.0,
            snapshot_cache_ttl_sec=0.0,
            clock=self.clock,
        )

    def close(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass


@pytest.fixture
def fake_mpv(tmp_path: Path):
    harness = _FakeMpvHarness(tmp_path, _PLAYING_PROPS)
    try:
        yield harness
    finally:
        harness.close()


def _start(fake: _FakeMpvHarness, engine: SubprocessMpvEngine) -> None:
    engine.spawn("https://media.example/film.mkv")
    assert engine.wait_for_ipc(timeout_sec=5.0)


def _timed(fn):
    t0 = time.monotonic()
    out = fn()
    return out, time.monotonic() - t0


def _status_payload(engine: SubprocessMpvEngine) -> dict[str, object]:
    return qt_shell_app._build_runtime_status_payload(
        runtime_control_file="/tmp/ctl.json",
        control_state={},
        overlay_health={},
        overlay=None,
        native_idle_host=None,
        libmpv_player=None,
        subprocess_engine=engine,
    )


def test_hung_mpv_is_probed_on_one_connection_then_killed_reaped_and_recovered(
    fake_mpv: _FakeMpvHarness,
) -> None:
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    healthy = engine.runtime_snapshot(max_age_sec=0)
    assert healthy["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc"
    assert healthy["mpv_runtime_time_pos"] == 734.5
    hung_proc = engine.proc
    accepts_before = fake_mpv.accepts()

    fake_mpv.set_mode("hang")
    first, first_elapsed = _timed(lambda: engine.runtime_snapshot(max_age_sec=0))
    # The read that discovers the hang costs one bounded timeout, and its
    # all-None result is not published as a healthy sample.
    assert first_elapsed < 1.5
    assert first["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_unresponsive"
    assert first["mpv_runtime_path"] == "https://media.example/film.mkv"
    assert first["mpv_runtime_playback_active"] is True
    assert first["mpv_runtime_core_idle"] is None

    # Sustained hang: every heartbeat is non-blocking and no new connection
    # is opened per tick (each one would leak a wedged mpv thread).
    slowest = 0.0
    for _ in range(40):
        fake_mpv.clock.t += 0.3
        snap, elapsed = _timed(lambda: engine.runtime_snapshot(max_age_sec=0))
        slowest = max(slowest, elapsed)
        assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_unresponsive"
        assert qt_shell_app._subprocess_engine_tick(engine) is False
    assert slowest < 0.15
    assert hung_proc.poll() is None  # 12s silent: still under the 15s threshold
    time.sleep(0.2)
    assert fake_mpv.accepts() - accepts_before <= 2

    # Blocking commands fail fast instead of stalling the UI for 2s each.
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="mpv_ipc_unresponsive"):
        engine.command_list(["seek", 5, "relative"])
    with pytest.raises(RuntimeError, match="mpv_ipc_unresponsive"):
        engine.set_property("pause", True)
    assert time.monotonic() - t0 < 0.15

    fake_mpv.clock.t += 4.0
    assert qt_shell_app._subprocess_engine_tick(engine) is False  # shell stays up
    # Only the owned stuck process was killed (SIGTERM is ignored) and reaped.
    assert hung_proc.returncode is not None and hung_proc.returncode < 0
    assert engine.proc is None and engine.hang_kills == 1
    assert not fake_mpv.sock.exists()
    assert fake_mpv.accepts() - accepts_before <= 2

    payload = _status_payload(engine)
    assert payload["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_hung"
    assert payload["mpv_runtime_hang_recovered"] is True
    assert payload["mpv_runtime_time_pos"] == 734.5
    assert payload["mpv_runtime_paused"] is False
    assert payload["mpv_runtime_core_idle"] is None  # not an explicit end
    assert payload["mpv_runtime_playback_active"] is True

    # Recovery through the existing control path: load_stream respawns.
    fake_mpv.set_mode("ok")
    engine.load_stream("https://media.example/film.mkv", start_pos=734.5)
    assert engine.proc is not None and engine.proc is not hung_proc
    recovered = engine.runtime_snapshot(max_age_sec=0)
    assert recovered["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc"
    assert engine.hang_snapshot() is None
    fake_mpv.clock.t += 120.0
    assert engine.check_ipc_health() is False


def test_startup_silence_gets_the_longer_grace_before_a_kill(
    fake_mpv: _FakeMpvHarness,
) -> None:
    fake_mpv.set_mode("hang")
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    snap = engine.runtime_snapshot(max_age_sec=0)
    assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_unresponsive"
    fake_mpv.clock.t += 0.5
    assert engine.check_ipc_health() is False  # opens the probe
    fake_mpv.clock.t += 30.0  # silent and probed well past the normal threshold
    assert engine.check_ipc_health() is False
    assert engine.proc.poll() is None
    fake_mpv.clock.t += 16.0
    assert engine.check_ipc_health() is True
    assert engine.hang_kills == 1


def test_kill_waits_for_its_own_probe_to_go_unanswered(fake_mpv: _FakeMpvHarness) -> None:
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    engine.runtime_snapshot(max_age_sec=0)
    fake_mpv.set_mode("hang")
    engine.runtime_snapshot(max_age_sec=0)
    # The heartbeat stalled (e.g. a long modal) so no probe was sent yet:
    # elapsed silence alone is not evidence the player cannot answer.
    fake_mpv.clock.t += 20.0
    assert engine.check_ipc_health() is False
    fake_mpv.clock.t += 4.0
    assert engine.check_ipc_health() is False
    assert engine.proc.poll() is None
    fake_mpv.clock.t += 1.5
    assert engine.check_ipc_health() is True


def test_slow_partial_unsupported_and_idle_players_are_never_killed(
    fake_mpv: _FakeMpvHarness,
) -> None:
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    proc = engine.proc
    assert engine.runtime_snapshot(max_age_sec=0)["mpv_runtime_time_pos"] == 734.5

    # Idle player with unsupported/unavailable properties: those read None,
    # the sample stays healthy and nothing is suspected.
    fake_mpv.set_props(
        {"pid": 1, "pause": True, "core-idle": True, "eof-reached": False, "volume": 80.0}
    )
    idle = engine.runtime_snapshot(max_age_sec=0)
    assert idle["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc"
    assert idle["mpv_runtime_path"] == "" and idle["mpv_runtime_current_vo"] == ""
    assert engine.ipc_suspect() is False
    fake_mpv.clock.t += 600.0
    assert engine.check_ipc_health() is False

    # Partial reply (core stalls mid-batch): the gaps carry the last answered
    # values instead of publishing them as None, and it counts as alive.
    fake_mpv.set_props(_PLAYING_PROPS)
    assert engine.runtime_snapshot(max_age_sec=0)["mpv_runtime_time_pos"] == 734.5
    fake_mpv.set_mode("partial")
    partial = engine.runtime_snapshot(max_age_sec=0)
    assert partial["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_partial"
    assert partial["mpv_runtime_paused"] is False
    assert partial["mpv_runtime_path"] == "https://media.example/film.mkv"
    assert partial["mpv_runtime_time_pos"] == 734.5
    assert engine.ipc_suspect() is False

    # Slow but healthy: replies arrive after the 0.5s read timeout. The
    # single probe hears the late reply and clears the suspicion.
    fake_mpv.set_mode("slow:0.8")
    engine.runtime_snapshot(max_age_sec=0)
    assert engine.ipc_suspect() is True
    deadline = time.monotonic() + 5.0
    while engine.ipc_suspect() and time.monotonic() < deadline:
        time.sleep(0.1)
        fake_mpv.clock.t += 0.1  # the watchdog clock follows real time here
        assert engine.check_ipc_health() is False
    assert engine.ipc_suspect() is False
    fake_mpv.clock.t += 600.0
    assert engine.check_ipc_health() is False
    assert proc.poll() is None and engine.proc is proc and engine.hang_kills == 0


def test_replacement_is_fenced_from_the_previous_process_hang_evidence(
    fake_mpv: _FakeMpvHarness,
) -> None:
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    engine.runtime_snapshot(max_age_sec=0)
    first = engine.proc
    fake_mpv.set_mode("hang")
    engine.runtime_snapshot(max_age_sec=0)
    fake_mpv.clock.t += 0.5
    engine.check_ipc_health()  # the probe is now outstanding against `first`
    assert engine.ipc_suspect() is True

    # The old process dies on its own and a replacement spawns before the
    # watchdog acts. It is still in startup and is also silent.
    first.kill()
    first.wait(timeout=2)
    engine.load_stream("https://media.example/next.mkv")
    replacement = engine.proc
    assert replacement is not first
    # Well past the first process's kill threshold, with time for a probe
    # against the replacement to go unanswered.
    fake_mpv.clock.t += 20.0
    for _ in range(12):
        fake_mpv.clock.t += 1.0
        assert engine.check_ipc_health() is False
        time.sleep(0.01)
    assert replacement.poll() is None
    assert engine.hang_kills == 0
    # The replacement's own hang evidence still counts, with its own grace.
    engine.runtime_snapshot(max_age_sec=0)
    assert engine.ipc_suspect() is True
    fake_mpv.clock.t += 0.5
    engine.check_ipc_health()
    fake_mpv.clock.t += 46.0
    assert engine.check_ipc_health() is True
    assert replacement.returncode is not None


def test_explicit_stop_clears_a_pending_hang_recovery(fake_mpv: _FakeMpvHarness) -> None:
    fake_mpv.set_mode("hang")
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    engine.runtime_snapshot(max_age_sec=0)
    fake_mpv.clock.t += 60.0
    engine.check_ipc_health()
    fake_mpv.clock.t += 6.0
    assert engine.check_ipc_health() is True
    assert engine.hang_snapshot() is not None
    with pytest.raises(RuntimeError, match="mpv_not_running"):
        engine.command_list(["stop"])
    assert engine.hang_snapshot() is None
    assert _status_payload(engine)["mpv_runtime_sample_detail"] == "subprocess_runtime_idle"


def _hung_payload(tmp_path: Path) -> dict[str, object]:
    harness = _FakeMpvHarness(tmp_path, _PLAYING_PROPS)
    try:
        engine = harness.engine()
        _start(harness, engine)
        engine.runtime_snapshot(max_age_sec=0)
        harness.set_mode("hang")
        engine.runtime_snapshot(max_age_sec=0)
        harness.clock.t += 16.0
        engine.check_ipc_health()
        harness.clock.t += 6.0
        assert engine.check_ipc_health() is True
        return _status_payload(engine)
    finally:
        harness.close()


@pytest.mark.parametrize("reuse", [True, False])
def test_supervisor_resumes_hang_killed_playback_in_place_without_auto_next(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reuse: bool
) -> None:
    hung = _hung_payload(tmp_path)
    calls: list[dict[str, object]] = []
    now = {
        "history_id": "hist-hung",
        "url": "https://media.example/film.mkv",
        "stream": "https://media.example/film.mkv",
        "title": "Film",
        "started": player.time.time() - 120,
        "resume_pos": 700.0,
        "duration_sec": 2600.0,
    }
    player._reset_qt_shell_playback_progress_state()
    monkeypatch.setenv("RELAYTV_QT_SHELL_BOOT_GRACE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_DISPLAY_SETTLE_SEC", "0")
    monkeypatch.setenv("RELAYTV_QT_SHELL_SUPERVISOR_COOLDOWN_SEC", "0")
    monkeypatch.setattr(player, "_QT_SHELL_DISPLAY_READY_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_LAST_RESTART_MONOTONIC", 0.0, raising=False)
    monkeypatch.setattr(player, "_QT_SHELL_SUPERVISOR_THREAD_STARTED", True, raising=False)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", dict(now), raising=False)
    monkeypatch.setattr(player.state, "persist_session", lambda: None)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_display_available", lambda: True)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player, "playback_any_intent_loading", lambda: False)
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(
        player,
        "qt_shell_runtime_telemetry",
        lambda **_: {"freshness": "fresh", "alive": True, "source": "qt_runtime"},
    )
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda max_age_sec=3.0: dict(hung))

    def _dead_ipc(*_a, **_k):
        raise RuntimeError("mpv_ipc_unavailable")

    monkeypatch.setattr(player, "mpv_get_many", _dead_ipc)
    monkeypatch.setattr(
        player, "mpv_get", lambda prop: hung.get(f"mpv_runtime_{prop.replace('-', '_')}")
    )

    # The gap is not an end: no auto-next while the item is recovered.
    assert player.native_qt_playback_explicitly_ended() is False
    assert player._playback_runtime_idle_or_ended() is False

    monkeypatch.setattr(
        player,
        "start_mpv",
        lambda stream, audio_url=None, start_pos=None, **_k: calls.append(
            {"stream": stream, "start_pos": start_pos}
        ),
    )
    controls = []
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "_MPV_PROCESS_START_OPTION_ACTIVE", False)

    def submit(payload, **kwargs):
        controls.append(payload)
        return {"error": "success" if reuse else "timeout"}

    monkeypatch.setattr(player, "_qt_shell_runtime_submit_control", submit)
    assert player._qt_shell_supervisor_tick(now_mono=500.0) is True
    assert len(controls) == 1
    assert controls[0]["action"] == "load_stream"
    assert controls[0]["stream"] == now["stream"]
    assert controls[0]["start_pos"] == 734.5
    assert controls[0]["pause"] is False
    if reuse:
        assert not calls and player._MPV_PROCESS_START_OPTION_ACTIVE
    else:
        assert calls == [{"stream": now["stream"], "start_pos": 734.5}]
    supervisor = player.qt_shell_supervisor_state()
    assert supervisor["last_reason"] == "active_mpv_ipc_hung"
    assert player.state.NOW_PLAYING["mode"] == "supervisor_recover"
    assert player.state.NOW_PLAYING["history_id"] == "hist-hung"
    assert player.state.SESSION_STATE == "playing"


def test_hang_after_seamless_load_never_recovers_previous_item_position(
    fake_mpv: _FakeMpvHarness,
) -> None:
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    assert engine.runtime_snapshot(max_age_sec=0)["mpv_runtime_time_pos"] == 734.5
    engine.load_stream("https://media.example/next.mkv")
    fake_mpv.set_mode("hang")
    engine.runtime_snapshot(max_age_sec=0)
    engine.check_ipc_health()
    fake_mpv.clock.t += 20
    assert engine.check_ipc_health()
    snapshot = engine.hang_snapshot()
    assert snapshot["mpv_runtime_path"] == "https://media.example/next.mkv"
    assert snapshot["mpv_runtime_time_pos"] is None
    assert snapshot["mpv_runtime_duration"] is None


def test_partial_reply_on_new_playlist_item_drops_previous_output_state(
    fake_mpv: _FakeMpvHarness,
) -> None:
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    assert engine.runtime_snapshot(max_age_sec=0)["mpv_runtime_current_vo"] == "gpu"
    next_path = "https://media.example/next.mkv"
    fake_mpv.set_props(dict(_PLAYING_PROPS, path=next_path))
    fake_mpv.set_mode("partial_path")
    snapshot = engine.runtime_snapshot(max_age_sec=0)
    assert snapshot["mpv_runtime_path"] == next_path
    assert snapshot["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_partial"
    assert snapshot["mpv_runtime_current_vo"] == ""
    assert snapshot["mpv_runtime_hwdec_current"] == ""


@pytest.mark.parametrize("phase", ["unresponsive", "hung"])
def test_api_leaves_stalled_socket_to_qt_watchdog(
    fake_mpv: _FakeMpvHarness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str
) -> None:
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    engine.runtime_snapshot(max_age_sec=0)
    fake_mpv.set_mode("hang")
    snap = engine.runtime_snapshot(max_age_sec=0)
    assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_unresponsive"
    # Even if the old socket is still reachable, only the Qt probe may use it.
    runtime = tmp_path / "qt.json"
    snap.update(ts=time.time(), alive=True, mpv_runtime_sample_detail=f"subprocess_runtime_ipc_{phase}")
    runtime.write_text(json.dumps(snap))
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", str(runtime))
    monkeypatch.setattr(player, "IPC_PATH", str(fake_mpv.sock))
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player, "auto_next_transitioning", lambda: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", {"url": _PLAYING_PROPS["path"]})
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing")
    before = fake_mpv.accepts()
    assert player._is_playing()
    assert not player._playback_runtime_idle_or_ended()
    assert player._audio_output_ready()
    assert player.mpv_get("current-ao") in (None, "")
    assert player.mpv_get("audio-params") is None
    assert player.mpv_get_many(["path"])["path"] == _PLAYING_PROPS["path"]
    assert player.mpv_get_many(["core-idle", "path"], fresh=True) == {}
    assert not player._qt_shell_runtime_requires_live_mpv_ipc(["core-idle"])
    assert fake_mpv.accepts() == before

    # An expired publication cannot keep suppressing IPC after recovery.
    fake_mpv.set_mode("normal")
    snap["ts"] = time.time() - 4
    runtime.write_text(json.dumps(snap))
    assert player.mpv_get_many(["core-idle"], fresh=True) == {"core-idle": False}
    assert fake_mpv.accepts() > before


def test_start_timeout_does_not_compete_with_ipc_recovery(monkeypatch, tmp_path):
    from relaytv_app import playback_service

    runtime = tmp_path / "qt.json"
    runtime.write_text(json.dumps({
        "ts": time.time(), "alive": True,
        "mpv_runtime_sample_detail": "subprocess_runtime_ipc_unresponsive",
    }))
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", str(runtime))
    monkeypatch.setenv("RELAYTV_PLAYBACK_START_TIMEOUT_SEC", "0.1")
    now = {"history_id": "cold", "started": time.time(), "url": _PLAYING_PROPS["path"]}
    monkeypatch.setattr(player.state, "NOW_PLAYING", now)
    monkeypatch.setattr(player.state, "SESSION_STATE", "playing")
    actions = []
    monkeypatch.setattr(player, "mpv_command", lambda cmd: actions.append(cmd))
    monkeypatch.setattr(player, "_notify_warn_toast", lambda text: actions.append(text))
    monkeypatch.setattr(playback_service, "natural_end", lambda: actions.append("advance"))
    # Run the actual timeout loop to completion before inspecting the commands.
    monkeypatch.setattr(player.threading.Thread, "start", lambda thread: thread.run())
    player._arm_playback_start_watchdog(now)
    assert actions == []


def test_silent_idle_child_does_not_revive_playback(fake_mpv, monkeypatch, tmp_path):
    engine = fake_mpv.engine()
    _start(fake_mpv, engine)
    engine.command_list(["stop"])
    fake_mpv.set_mode("hang")
    snap = engine.runtime_snapshot(max_age_sec=0)
    assert not snap["mpv_runtime_path"]
    runtime = tmp_path / "qt.json"
    runtime.write_text(json.dumps(dict(snap, ts=time.time(), alive=True)))
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", str(runtime))
    monkeypatch.setattr(player, "IPC_PATH", str(fake_mpv.sock))
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "playback_transitioning", lambda: False)
    monkeypatch.setattr(player.state, "NOW_PLAYING", None)
    monkeypatch.setattr(player.state, "SESSION_STATE", "idle")
    assert not player._is_playing()
