# SPDX-License-Identifier: GPL-3.0-only
"""Qt subprocess mpv hang watchdog: failed probes, cold children, probe ids, stop, reap."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import pytest

from relaytv_app.qt_shell_engine import StagedMpvOptions, SubprocessMpvEngine

pytestmark = pytest.mark.native

# Real subprocess on a real AF_UNIX socket. ``startup`` picks how it comes
# up; ``mode`` (re-read per event) picks how it answers. SIGTERM is ignored.
_FAKE_MPV = r'''
import json, os, signal, socket, sys, threading, time

sock_path, ctl = sys.argv[1], sys.argv[2]
signal.signal(signal.SIGTERM, signal.SIG_IGN)


def read(name, default):
    try:
        with open(os.path.join(ctl, name), encoding="utf-8") as fh:
            return fh.read().strip() or default
    except FileNotFoundError:
        return default


def log(name):
    with open(os.path.join(ctl, "requests"), "a", encoding="utf-8") as fh:
        fh.write(name + "\n")


def reply(conn, obj):
    conn.sendall((json.dumps(obj) + "\n").encode())


def handle(conn):
    buf = b""
    served = 0
    try:
        while True:
            if read("mode", "ok") == "eof":
                conn.close()
                return
            chunk = conn.recv(65536)
            # Listener shutdown deliberately leaves accepted clients serving.
            if not chunk or read("mode", "ok") == "eof":
                conn.close()
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                req = json.loads(line)
                if req.get("request_id") == 0:
                    served = 0  # Partial failures start at the current batch.
                cmd = req.get("command") or [""]
                log(str(cmd[1] if cmd[0] == "get_property" else cmd[0]))
                mode = read("mode", "ok")
                if mode == "hang" or (mode == "partial" and served >= 3):
                    while True:
                        time.sleep(3600)
                if mode == "liar":
                    reply(conn, {"event": "playback-restart"})
                    reply(conn, {"request_id": 424242, "error": "success", "data": 1})
                    continue
                with open(os.path.join(ctl, "props.json"), encoding="utf-8") as fh:
                    props = json.load(fh)
                resp = {"request_id": req.get("request_id"), "error": "success"}
                if cmd[0] == "get_property":
                    if cmd[1] in props:
                        resp["data"] = props[cmd[1]]
                    else:
                        resp["error"] = "property unavailable"
                reply(conn, resp)
                served += 1
    except OSError:
        return


startup = read("startup", "ok")
if startup == "nobind":
    while True:
        time.sleep(3600)
if startup.startswith("bindlate:"):
    time.sleep(float(startup.split(":", 1)[1]))
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
if startup == "nolisten":
    while True:
        time.sleep(3600)
srv.listen(0 if startup == "noaccept" else 64)
if startup == "noaccept":
    while True:
        time.sleep(3600)
srv.settimeout(0.05)
while True:
    if read("mode", "ok") == "refuse":
        srv.close()
        log("listener_closed")
        while True:
            time.sleep(3600)
    try:
        conn, _ = srv.accept()
    except TimeoutError:
        continue
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
'''

_PROPS = {
    "pid": 1,
    "pause": False,
    "time-pos": 321.0,
    "duration": 2600.0,
    "volume": 80.0,
    "mute": False,
    "core-idle": False,
    "eof-reached": False,
    "path": "https://media.example/film.mkv",
    "current-vo": "gpu",
    "current-ao": "alsa",
    "aid": 1,
    "track-list": [],
}


class _Clock:
    t = 1000.0

    def __call__(self) -> float:
        return self.t


class _Fake:
    def __init__(self, tmp_path: Path) -> None:
        self.ctl = tmp_path / "ctl"
        self.ctl.mkdir()
        self.sock = tmp_path / "mpv.sock"
        self.script = tmp_path / "fake_mpv.py"
        self.script.write_text(_FAKE_MPV, encoding="utf-8")
        self.put("props.json", json.dumps(_PROPS))
        self.procs: list[subprocess.Popen] = []
        self.clock = _Clock()

    def put(self, name: str, text: str) -> None:
        tmp = self.ctl / (name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.ctl / name)

    def requests(self, name: str) -> int:
        try:
            return (self.ctl / "requests").read_text(encoding="utf-8").split().count(name)
        except FileNotFoundError:
            return 0

    def popen(self, _cmd, env=None):
        proc = subprocess.Popen(
            [sys.executable, "-I", str(self.script), str(self.sock), str(self.ctl)]
        )
        self.procs.append(proc)
        return proc

    def engine(self, *, healthy: bool = True) -> SubprocessMpvEngine:
        engine = SubprocessMpvEngine(
            wid=1,
            ipc_path=str(self.sock),
            staged=StagedMpvOptions(volume=80.0),
            log_file=str(self.ctl / "mpv.log"),
            popen_factory=self.popen,
            spawn_settle_sec=0.0,
            snapshot_cache_ttl_sec=0.0,
            clock=self.clock,
        )
        engine.spawn("https://media.example/film.mkv")
        if healthy:
            assert engine.wait_for_ipc(timeout_sec=5.0)
            snap = engine.runtime_snapshot(max_age_sec=0)
            assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc"
        return engine

    def close(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass


@pytest.fixture
def fake(tmp_path: Path):
    harness = _Fake(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _step_until_killed(fake: _Fake, engine: SubprocessMpvEngine, *, seconds: int) -> float:
    """Advance the watchdog clock 1s per tick; return the silence at the kill."""
    start = fake.clock.t
    for _ in range(seconds):
        time.sleep(0.02)  # let the real child answer, refuse or drop
        fake.clock.t += 1.0
        if engine.check_ipc_health():
            return fake.clock.t - start
    return -1.0


@pytest.mark.parametrize("failure", ["eof", "refuse", "unlink"])
def test_sustained_failed_probes_still_reach_cleanup(fake: _Fake, failure: str) -> None:
    engine = fake.engine()
    proc = engine.proc
    if failure == "unlink":
        fake.sock.unlink()
    else:
        fake.put("mode", failure)
        time.sleep(0.15)
        if failure == "refuse":
            assert fake.requests("listener_closed")
            fake.clock.t += 1
    snap = engine.runtime_snapshot(max_age_sec=0)
    assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_unresponsive"
    killed_at = _step_until_killed(fake, engine, seconds=40)
    assert 15.0 <= killed_at <= 25.0
    assert proc.returncode is not None and engine.hang_kills == 1


@pytest.mark.parametrize("startup", ["nobind", "nolisten", "noaccept"])
def test_cold_child_that_never_serves_ipc_is_recovered_after_startup_grace(
    fake: _Fake, startup: str
) -> None:
    fake.put("startup", startup)
    engine = fake.engine(healthy=False)
    proc = engine.proc
    time.sleep(0.3)
    snap = engine.runtime_snapshot(max_age_sec=0)
    assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_unresponsive"
    killed_at = _step_until_killed(fake, engine, seconds=60)
    assert 44.0 <= killed_at <= 52.0  # never before the 45s startup grace
    assert proc.returncode is not None


def test_late_binding_child_is_not_killed(fake: _Fake) -> None:
    fake.put("startup", "bindlate:0.3")
    engine = fake.engine(healthy=False)
    engine.runtime_snapshot(max_age_sec=0)
    assert engine.ipc_suspect() is True  # no socket yet counts as silence
    deadline = time.monotonic() + 5.0
    while engine.ipc_suspect() and time.monotonic() < deadline:
        time.sleep(0.1)
        fake.clock.t += 0.1
        assert engine.check_ipc_health() is False
    assert engine.ipc_suspect() is False
    fake.clock.t += 600.0
    assert engine.check_ipc_health() is False and engine.hang_kills == 0


def test_probe_ignores_events_and_foreign_request_ids(fake: _Fake) -> None:
    engine = fake.engine()
    fake.put("mode", "liar")
    snap = engine.runtime_snapshot(max_age_sec=0)
    assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_unresponsive"
    killed_at = _step_until_killed(fake, engine, seconds=30)
    assert 15.0 <= killed_at <= 20.0


def _hang_and_snapshot(fake: _Fake, engine: SubprocessMpvEngine) -> dict[str, object]:
    fake.put("mode", "hang")
    return engine.runtime_snapshot(max_age_sec=0)


def _recover(fake: _Fake, engine: SubprocessMpvEngine) -> None:
    fake.put("mode", "ok")
    deadline = time.monotonic() + 5.0
    while engine.ipc_suspect() and time.monotonic() < deadline:
        time.sleep(0.05)
        fake.clock.t += 0.05
        engine.check_ipc_health()
    assert engine.ipc_suspect() is False


def test_stop_forgets_media_but_playlist_clear_keeps_the_playing_item(fake: _Fake) -> None:
    engine = fake.engine()
    engine.command_list(["playlist-clear"])
    snap = _hang_and_snapshot(fake, engine)
    assert snap["mpv_runtime_path"] == "https://media.example/film.mkv"
    assert snap["mpv_runtime_playback_active"] is True

    _recover(fake, engine)
    engine.command_list(["stop"])
    snap = _hang_and_snapshot(fake, engine)
    assert snap["mpv_runtime_path"] == ""
    assert snap["mpv_runtime_playback_active"] is False

    # After a hang kill, playlist-clear does not cancel the pending recovery.
    _recover(fake, engine)
    engine.runtime_snapshot(max_age_sec=0)
    _hang_and_snapshot(fake, engine)
    assert _step_until_killed(fake, engine, seconds=30) > 0
    assert engine.hang_snapshot()["mpv_runtime_path"] == "https://media.example/film.mkv"
    with pytest.raises(RuntimeError, match="mpv_not_running"):
        engine.command_list(["playlist-clear"])
    assert engine.hang_snapshot() is not None


def test_partial_reply_skips_the_track_list_read(fake: _Fake) -> None:
    engine = fake.engine()
    engine.runtime_snapshot(max_age_sec=0)
    before = fake.requests("track-list")
    assert before >= 1  # an empty list is re-read on every healthy sample
    fake.put("mode", "partial")
    snap = engine.runtime_snapshot(max_age_sec=0)
    assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_ipc_partial"
    time.sleep(0.1)
    assert fake.requests("track-list") == before


class _UnreapableProc:
    """Popen stand-in stuck in uninterruptible sleep: signals land, wait times out."""

    pid = 4343
    returncode = None
    dead = False

    def poll(self):
        if self.dead:
            self.returncode = -9
        return self.returncode

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass

    def wait(self, timeout=None):
        if self.dead:
            return self.poll()
        time.sleep(float(timeout or 0.0))
        raise subprocess.TimeoutExpired("mpv", timeout)


def test_reap_wait_on_the_ui_thread_is_bounded_and_finished_later(tmp_path: Path) -> None:
    clock = _Clock()
    proc = _UnreapableProc()
    engine = SubprocessMpvEngine(
        wid=1,
        ipc_path=str(tmp_path / "never.sock"),
        staged=StagedMpvOptions(),
        proc=proc,
        clock=clock,
    )
    engine.runtime_snapshot(max_age_sec=0)
    assert engine.ipc_suspect() is True
    slowest = 0.0
    killed = False
    for _ in range(60):
        clock.t += 1.0
        t0 = time.monotonic()
        killed = engine.check_ipc_health()
        slowest = max(slowest, time.monotonic() - t0)
        if killed:
            break
    assert killed is True
    assert slowest < 0.5
    assert engine._hang_reap_pending == [proc]
    proc.dead = True
    engine.check_ipc_health()
    assert engine._hang_reap_pending == []


def test_first_command_after_late_bind_skips_missing_socket_backoff(fake: _Fake):
    fake.put("startup", "bindlate:0.3")
    engine = fake.engine(healthy=False)
    engine.runtime_snapshot(max_age_sec=0)
    engine.check_ipc_health()
    fake.clock.t += 1.1
    engine.check_ipc_health()
    assert engine.wait_for_ipc(timeout_sec=5)
    fake.clock.t += 1.2
    engine.set_property("volume", 70)
    assert fake.requests("set_property") == 1
    assert not engine.ipc_suspect()


def test_listener_loss_with_a_responsive_old_client(fake):
    engine = fake.engine()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as survivor:
        survivor.settimeout(2)
        survivor.connect(str(fake.sock))

        def read_volume():
            survivor.sendall(b'{"command":["get_property","volume"],"request_id":1}\n')
            assert json.loads(survivor.recv(4096))["data"] == 80

        read_volume()
        fake.put("mode", "refuse")
        deadline = time.monotonic() + 3
        while not fake.requests("listener_closed") and time.monotonic() < deadline:
            time.sleep(0.01)
        assert fake.requests("listener_closed")
        read_volume()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as control:
            with pytest.raises(ConnectionRefusedError):
                control.connect(str(fake.sock))
        fake.clock.t += 1
        assert engine.runtime_snapshot(10)["mpv_runtime_sample_detail"].endswith("unresponsive")
        read_volume()
        assert 15 <= _step_until_killed(fake, engine, seconds=40) <= 25


@pytest.mark.parametrize("direct", [False, True], ids=["cached", "direct"])
def test_rebound_listener_replaces_still_responsive_telemetry(fake, tmp_path, direct):
    engine = fake.engine()
    assert engine.runtime_snapshot(10)["mpv_runtime_volume"] == 80
    other = tmp_path / "second"
    other.mkdir()
    second = _Fake(other)
    second.put("props.json", json.dumps(dict(_PROPS, volume=17)))
    try:
        second.engine()
        os.replace(second.sock, fake.sock)
        # Both subprocesses are alive. Control and cached telemetry must
        # switch together even before the periodic listener check is due.
        assert engine.ipc_request(["get_property", "volume"])["data"] == 17
        assert fake.procs[0].poll() is None
        if direct:
            assert engine.get_props(["volume"]) == {"volume": 17}
        assert engine.runtime_snapshot(10)["mpv_runtime_volume"] == 17
        assert engine.get_props(["volume"]) == {"volume": 17}
    finally:
        second.close()
