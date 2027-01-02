# SPDX-License-Identifier: GPL-3.0-only
"""Regression tests for media workers, resource limits, and runtime operations."""

from __future__ import annotations

import importlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest

import relaytv_app
from relaytv_app import (
    container_entrypoint,
    discovery_mdns,
    playback_service,
    postlive_relay,
    qt_control_ipc,
    qt_shell_engine,
    resolver,
    state,
    upload_store,
    youtube_playlist,
    ytdlp_update,
)

ROOT = Path(__file__).resolve().parents[1]


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _pid_gone(pid: int) -> bool:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return True
    return stat_text.rsplit(")", 1)[1].split()[0] == "Z"


# --- postlive relay ----------------------------------------------------------


class _FakeProc:
    def __init__(self, cmd=(), **kwargs):
        self.cmd, self.kwargs = list(cmd), kwargs
        self.stdout = open(os.devnull, "rb")
        self.stderr = io.BytesIO()
        self.pid = -1
        self.returncode = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        pass

    kill = terminate


@pytest.fixture
def relay(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(postlive_relay, "_MIN_FREE_DISK_BYTES", 0)
    spawned: list[_FakeProc] = []

    def popen(cmd, **kwargs):
        proc = _FakeProc(cmd, **kwargs)
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"mkv")
        spawned.append(proc)
        return proc

    monkeypatch.setattr(postlive_relay.subprocess, "Popen", popen)
    yield spawned
    postlive_relay.close_all()


def test_postlive_workdirs_live_under_the_spool_root_in_their_own_group(relay):
    session = postlive_relay.create_session("https://youtu.be/abc12345678", "bv+ba")
    root = postlive_relay._spool_root()
    assert [os.path.dirname(w) for w in session.workdirs] == [root, root]
    assert all(p.kwargs.get("start_new_session") for p in session.ytdlp_procs)


def test_postlive_spawn_failure_closes_child_pipes(monkeypatch, relay):
    first: list[_FakeProc] = []

    def popen(cmd, **kwargs):
        if first:
            raise OSError("spawn failed")
        first.append(_FakeProc(cmd, **kwargs))
        return first[0]

    monkeypatch.setattr(postlive_relay.subprocess, "Popen", popen)
    with pytest.raises(postlive_relay.RelayError):
        postlive_relay.create_session("https://youtu.be/abc12345678", "bv+ba")
    assert first[0].stdout.closed and first[0].stderr.closed


def test_postlive_end_process_reaps_after_kill_and_reaches_helpers(monkeypatch, tmp_path):
    monkeypatch.setattr(postlive_relay, "_TERMINATE_WAIT_SEC", 0.3)
    pid_file = tmp_path / "helper.pid"
    code = (
        "import signal,subprocess,sys,time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "helper=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
        "open(sys.argv[1],'w').write(str(helper.pid))\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code, str(pid_file)], start_new_session=True)
    try:
        assert _wait_until(lambda: pid_file.exists() and pid_file.read_text())
        helper = int(pid_file.read_text())
        session = SimpleNamespace(ffmpeg_proc=None, ytdlp_procs=[proc])
        postlive_relay._terminate_session_processes(session)
        assert proc.returncode is not None, "killed child was never reaped"
        assert _wait_until(lambda: _pid_gone(helper)), "helper outlived the group kill"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)
            proc.wait()


def test_postlive_superseded_close_cannot_publish_over_its_replacement(monkeypatch, relay):
    old = postlive_relay.create_session("https://youtu.be/abc12345678", "bv")
    entered, release = threading.Event(), threading.Event()
    real_terminate = postlive_relay._terminate_session_processes

    def slow_terminate(session):
        if session is old:
            entered.set()
            assert release.wait(5)
        real_terminate(session)

    monkeypatch.setattr(postlive_relay, "_terminate_session_processes", slow_terminate)
    closer = threading.Thread(target=postlive_relay.close_session, args=(old.token,), kwargs={"reason": "x"})
    closer.start()
    assert entered.wait(5)
    new = postlive_relay.create_session("https://youtu.be/def12345678", "bv")
    postlive_relay.close_session(new.token, reason="finished")
    release.set()
    closer.join(5)
    assert postlive_relay.spool_ready_path(new.token) == new.spool_path
    assert postlive_relay.spool_ready_path(old.token) is None
    assert not os.path.exists(old.spool_path)


# --- resolver ----------------------------------------------------------------


def test_resolver_worker_start_failure_releases_the_inflight_key(monkeypatch):
    real_start = threading.Thread.start

    def start(self):
        if self.name == "relaytv-resolve":
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    monkeypatch.setattr(resolver, "_RESOLVE_INFLIGHT", {})
    with pytest.raises(RuntimeError):
        resolver.resolve_streams("https://example.com/video")
    assert resolver._RESOLVE_INFLIGHT == {}


def test_ytdlp_info_hands_the_result_to_waiters_even_with_ttl_zero(monkeypatch):
    resolver.reset_ytdlp_info_cache_for_tests()
    monkeypatch.setattr(resolver, "_ytdlp_info_ttl_sec", lambda: 0)
    entered, release = threading.Event(), threading.Event()

    def command(*_a, **_k):
        entered.set()
        assert release.wait(5)
        return subprocess.CompletedProcess([], 0, '{"title": "T"}', ""), [], False

    monkeypatch.setattr(resolver, "_run_ytdlp_provider_command", command)
    results: list[object] = []
    url = "https://example.com/ttl-zero"
    threads = [threading.Thread(target=lambda: results.append(resolver.ytdlp_info(url))) for _ in range(2)]
    threads[0].start()
    assert entered.wait(5)
    threads[1].start()

    def joined() -> bool:
        pending = resolver._YTDLP_INFO_INFLIGHT.get(url)
        return int(getattr(pending, "waiters", getattr(pending, "_waiters", 0))) == 1

    assert _wait_until(joined)
    release.set()
    for t in threads:
        t.join(5)
    assert results == [{"title": "T"}, {"title": "T"}]


def test_ytdlp_info_unpublishes_a_cancelling_lookup_before_it_is_killed(monkeypatch):
    resolver.reset_ytdlp_info_cache_for_tests()
    seen: list[int] = []

    def command(*_a, **_k):
        assert resolver._current_should_cancel()() is True
        seen.append(len(resolver._YTDLP_INFO_INFLIGHT))
        raise resolver.ResolverCancelledError("resolver cancelled")

    monkeypatch.setattr(resolver, "_run_ytdlp_provider_command", command)
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(resolver.ResolverCancelledError):
        with resolver.resolve_cancel_scope(cancelled.is_set):
            resolver.ytdlp_info("https://example.com/cancel")
    assert seen == [0]


def test_title_lookup_is_stdout_capped(monkeypatch):
    caps: list[object] = []

    def command(*_a, **_k):
        caps.append(resolver._current_max_stdout_bytes())
        return subprocess.CompletedProcess([], 0, "T", ""), [], False

    monkeypatch.setattr(resolver, "_run_ytdlp_provider_command", command)
    assert resolver.title_from_ytdlp("https://example.com/title") == "T"
    assert caps == [64 * 1024]


# --- playlist imports --------------------------------------------------------

PLAYLIST = "https://www.youtube.com/playlist?list=PLreview123"


@pytest.fixture
def service(monkeypatch):
    retired: list[object] = []
    monkeypatch.setattr(playback_service, "reserve_playlist_action", lambda action: (action, 7))
    monkeypatch.setattr(playback_service, "retire_playlist_action", lambda intent, **_k: retired.append(intent))
    svc = youtube_playlist.PlaylistImports()
    svc.retired = retired
    yield svc
    svc.stop()
    for worker in list(svc._workers):
        worker.join(5)


def _failing_extract(url, cancelled=None):
    raise ValueError("nope")


def test_playlist_history_evicts_finished_jobs_instead_of_locking_out(monkeypatch, service):
    monkeypatch.setattr(youtube_playlist, "MAX_JOBS", 2)
    monkeypatch.setattr(youtube_playlist, "extract_playlist", _failing_extract)
    for name in ("a", "b", "c"):
        service.submit(PLAYLIST, name, lambda *_: None)
        assert _wait_until(lambda: not service._workers)
    assert sorted(service._jobs) == ["b", "c"]


def test_playlist_cancel_kills_the_running_extractor(monkeypatch, service):
    monkeypatch.setattr(
        resolver, "build_ytdlp_base_args",
        lambda: [sys.executable, "-c", "import time; time.sleep(20)"],
    )
    service.submit(PLAYLIST, "slow", lambda *_: None)
    time.sleep(0.3)
    service.cancel("slow")
    assert _wait_until(lambda: not service._workers, timeout=4), "extractor kept its worker slot"


def test_playlist_completion_callback_runs_without_the_service_lock(monkeypatch, service):
    monkeypatch.setattr(youtube_playlist, "extract_playlist", _failing_extract)
    reentered: list[bool] = []
    done = threading.Event()

    def on_complete(job, _snapshot):
        probe = threading.Thread(target=service.get, args=(job["job_id"],), daemon=True)
        probe.start()
        probe.join(1)
        reentered.append(not probe.is_alive())
        done.set()

    service.submit(PLAYLIST, "cb", on_complete)
    assert done.wait(5)
    assert reentered == [True]


def test_playlist_worker_start_failure_retires_the_reserved_intent(monkeypatch, service):
    def start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(RuntimeError):
        service.submit(PLAYLIST, "nostart", lambda *_: None)
    assert service.retired == [7]


# --- mDNS --------------------------------------------------------------------


@pytest.fixture
def browse():
    discovery_mdns.reset_browse_for_tests()
    yield
    discovery_mdns.reset_browse_for_tests()


def _service_info(addresses, port=8787, **txt):
    return SimpleNamespace(
        parsed_addresses=lambda: list(addresses),
        port=port,
        properties={k.encode(): v.encode() for k, v in txt.items()},
    )


def test_discovered_cache_is_capped_with_oldest_eviction(browse):
    for i in range(140):
        discovery_mdns._remember_service({"service_name": f"s{i}", "last_seen_at": float(i)})
    assert len(discovery_mdns._DISCOVERED) == 128
    assert "s11" not in discovery_mdns._DISCOVERED and "s139" in discovery_mdns._DISCOVERED


def test_refresh_sweep_is_bounded_in_wall_clock(monkeypatch, browse):
    monkeypatch.setattr(discovery_mdns, "_REFRESH_BUDGET_SEC", 0.2, raising=False)
    for i in range(40):
        discovery_mdns._remember_service({"service_name": f"s{i}", "last_seen_at": float(i)})
    calls: list[str] = []

    class _Zc:
        def get_service_info(self, _type, name, timeout):
            calls.append(name)
            time.sleep(0.05)
            return None

    discovery_mdns._refresh_known_services(_Zc(), "_relaytv._tcp.local.")
    assert 0 < len(calls) < 12
    assert calls[0] == "s0"


@pytest.mark.parametrize(
    "address,port",
    [("127.0.0.1", 8787), ("169.254.169.254", 8787), ("0.0.0.0", 8787), ("192.168.1.9", 70000)],
)
def test_discovery_rejects_unsafe_addresses_and_ports(address, port):
    record = discovery_mdns.discovered_record_from_service("x._t.", _service_info([address], port))
    assert record is None


def test_discovery_bounds_txt_strings():
    record = discovery_mdns.discovered_record_from_service(
        "x._t.",
        _service_info(["192.168.1.9"], id="i" * 200, name="n" * 200, app="v" * 200),
    )
    assert (len(record["device_id"]), len(record["device_name"]), len(record["version"])) == (128, 80, 64)


# --- yt-dlp updater and entrypoint ------------------------------------------


def test_pip_runs_wheels_only_without_server_secrets(monkeypatch, tmp_path):
    calls: list[tuple[list[str], dict]] = []

    def run(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs.get("env") or {})))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(container_entrypoint.subprocess, "run", run)
    env = {
        "PATH": "/usr/bin",
        "HTTPS_PROXY": "http://proxy:3128",
        "RELAYTV_API_TOKEN": "s3cret",
        "RELAYTV_YTDLP_UPDATE_DIR": str(tmp_path / "up"),
        "RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE": str(tmp_path / "state.json"),
    }
    container_entrypoint.run_yt_dlp_update(env, force=True)
    cmd, pip_env = next(c for c in calls if "pip" in c[0])
    assert cmd[cmd.index("--only-binary") + 1] == ":all:"
    assert "RELAYTV_API_TOKEN" not in pip_env
    assert pip_env["HTTPS_PROXY"] == "http://proxy:3128"


def test_stop_worker_retires_the_pending_oneshot_rerun(monkeypatch):
    ytdlp_update.stop_worker()
    entered, release = threading.Event(), threading.Event()
    calls: list[bool] = []

    def check(*, force=False):
        calls.append(force)
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(ytdlp_update, "run_update_check", check)
    ytdlp_update.kick_async(force=True)
    assert entered.wait(5)
    ytdlp_update.kick_async(force=True)
    ytdlp_update.stop_worker()
    release.set()
    assert _wait_until(lambda: not ytdlp_update._ASYNC_KICK_INFLIGHT)
    assert calls == [True]


def test_state_file_write_is_atomic(monkeypatch, tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"old":1}', encoding="utf-8")

    def replace(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(container_entrypoint.os, "replace", replace)
    container_entrypoint._write_json_file(path, {"new": 2})
    assert path.read_text(encoding="utf-8") == '{"old":1}'
    assert os.listdir(tmp_path) == ["state.json"]


def test_update_runs_are_serialized_by_a_lock_file(monkeypatch, tmp_path):
    entered: list[int] = []
    release = threading.Event()

    def prune(_env):
        entered.append(1)
        assert release.wait(5)
        raise RuntimeError("stop here")

    monkeypatch.setattr(container_entrypoint, "_prune_persisted_ytdlp", prune)
    env = {"RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE": str(tmp_path / "state.json")}

    def run():
        with pytest.raises(RuntimeError):
            container_entrypoint.run_yt_dlp_update(dict(env))

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    time.sleep(0.4)
    concurrent = len(entered)
    release.set()
    for t in threads:
        t.join(5)
    assert concurrent == 1 and len(entered) == 2


def test_display_probe_is_time_bounded(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(container_entrypoint, "shutil_which", lambda name: name)
    monkeypatch.setattr(
        container_entrypoint.subprocess, "run",
        lambda cmd, **kw: seen.update(kw) or subprocess.CompletedProcess(cmd, 0),
    )
    container_entrypoint._display_alive(":99")
    assert seen.get("timeout") == 3


def test_failed_headless_start_terminates_what_it_spawned(monkeypatch):
    terminated: list[str] = []
    monkeypatch.setattr(container_entrypoint, "shutil_which", lambda name: name)
    monkeypatch.setattr(container_entrypoint, "_display_alive", lambda _d: False)
    monkeypatch.setattr(container_entrypoint, "_wait_for_socket", lambda *a, **k: False)
    monkeypatch.setattr(
        container_entrypoint.subprocess, "Popen",
        lambda cmd, **kw: SimpleNamespace(
            poll=lambda: None,
            terminate=lambda: terminated.append(cmd[0]),
            wait=lambda timeout=None: 0,
        ),
    )
    with pytest.raises(RuntimeError):
        container_entrypoint._start_headless_remote({"DISPLAY": ":97"})
    assert terminated == ["Xvfb"]


def test_helper_log_is_private_and_never_follows_a_symlink(tmp_path):
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    link = tmp_path / "x.log"
    link.symlink_to(victim)
    with container_entrypoint._open_private_log(str(link)) as fh:
        fh.write(b"clobber")
    assert victim.read_bytes() == b"keep"
    plain = tmp_path / "plain.log"
    container_entrypoint._open_private_log(str(plain)).close()
    assert plain.stat().st_mode & 0o777 == 0o600


# --- upload store ------------------------------------------------------------


@pytest.fixture
def uploads(monkeypatch, tmp_path):
    root = tmp_path / "uploads"
    root.mkdir()
    monkeypatch.setattr(upload_store, "_UPLOADS_ROOT", str(root))
    monkeypatch.setattr(state, "NOW_PLAYING", None)
    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())
    return root


def _make_dir(root: Path, name: str, *, age: float) -> Path:
    path = root / name
    path.mkdir()
    (path / "clip.mp4").write_bytes(b"x")
    stamp = time.time() - age
    os.utime(path / "clip.mp4", (stamp, stamp))
    os.utime(path, (stamp, stamp))
    return path


def test_cleanup_sweeps_only_stale_inactive_orphans(uploads):
    orphan = _make_dir(uploads, "u_" + "a" * 20, age=600)
    young = _make_dir(uploads, "u_" + "b" * 20, age=1)
    active = _make_dir(uploads, "u_" + "c" * 20, age=600)
    foreign = _make_dir(uploads, "not-an-upload", age=600)
    upload_store.register_active_upload(active.name)
    try:
        upload_store.cleanup_uploads({})
    finally:
        upload_store.unregister_active_upload(active.name)
    assert not orphan.exists()
    assert young.exists() and active.exists() and foreign.exists()


def test_cleanup_never_evicts_the_upload_that_is_playing(monkeypatch, uploads):
    upload_id = "u_" + "d" * 20
    path = _make_dir(uploads, upload_id, age=600)
    upload_store.write_metadata(
        upload_id,
        {"id": upload_id, "stored_name": "clip.mp4", "created_unix": 1.0, "size_bytes": 1},
    )
    monkeypatch.setattr(state, "NOW_PLAYING", {"upload_id": upload_id})
    upload_store.cleanup_uploads({})
    assert path.exists()


def test_upload_containment_follows_symlinks(uploads, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    upload_id = "u_" + "e" * 20
    (uploads / upload_id).symlink_to(outside)
    assert upload_store.upload_dir(upload_id) == ""


# --- Qt control IPC ----------------------------------------------------------


def _request(path: str, timeout: float = 3.0) -> socket.socket:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    client.connect(path)
    return client


def test_control_ipc_reports_a_scheduling_failure(tmp_path):
    def schedule(_fn):
        raise RuntimeError("event loop gone")

    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(tmp_path / "c.json"),
        dispatch_fn=lambda p: {"ok": True},
        schedule_main_thread=schedule,
    )
    path = server.start()
    try:
        with _request(path) as client:
            client.sendall(b'{"request_id":"r1"}\n')
            ack = json.loads(client.recv(4096))
    finally:
        server.stop()
    assert ack["ok"] is False and ack["error"] == "schedule_failed"
    assert not server._pending


def test_control_ipc_bounds_pending_requests(tmp_path):
    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(tmp_path / "c.json"),
        dispatch_fn=lambda p: {"ok": True},
        schedule_main_thread=lambda fn: None,
    )
    peers = []
    for _ in range(70):
        ours, theirs = socket.socketpair()
        peers.append(theirs)
        server._handle_client_line(ours, b"{}")
    try:
        assert len(server._pending) == 64
    finally:
        for req in server._pending:
            req.conn.close()
        for peer in peers:
            peer.close()


def test_control_ipc_bounds_connected_clients(tmp_path):
    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(tmp_path / "c.json"), dispatch_fn=lambda p: {"ok": True}
    )
    path = server.start()
    clients = []
    try:
        for _ in range(65):
            clients.append(_request(path, timeout=2.0))
        assert clients[-1].recv(1) == b""
    finally:
        for client in clients:
            client.close()
        server.stop()


# --- Qt engine and widgets ---------------------------------------------------


def test_runtime_snapshot_survives_a_failing_log_rotation(monkeypatch, tmp_path):
    def rotate(_apply):
        raise OSError("ipc gone")

    engine = qt_shell_engine.SubprocessMpvEngine(
        wid=1,
        ipc_path=str(tmp_path / "x.sock"),
        staged=qt_shell_engine.StagedMpvOptions(volume=50.0),
        proc=None,
        on_rotate_log=rotate,
    )
    monkeypatch.setattr(engine, "is_running", lambda: True)
    monkeypatch.setattr(engine, "get_props", lambda _names: {})
    assert engine.runtime_snapshot(max_age_sec=0) is not None


def test_payload_without_ts_does_not_reset_the_replay_watermark(tmp_path):
    engine = qt_shell_engine.SubprocessMpvEngine(
        wid=1,
        ipc_path=str(tmp_path / "x.sock"),
        staged=qt_shell_engine.StagedMpvOptions(volume=50.0),
        proc=None,
    )
    controller = qt_shell_engine.QtRuntimeController(control_file=str(tmp_path / "c.json"), engine=engine)
    base = {"action": "set_property", "name": "volume"}
    assert controller.handle_control_payload({**base, "value": 60, "ts": 100.0})
    assert controller.handle_control_payload({**base, "value": 70, "request_id": "no-ts"})
    assert controller.handle_control_payload({**base, "value": 10, "ts": 100.0}) is False


class _Signal:
    def __init__(self):
        self.slots: list = []

    def connect(self, slot):
        self.slots.append(slot)


class _Timer:
    def __init__(self, parent=None):
        self.parent, self.timeout = parent, _Signal()
        self.started: object = False

    def setSingleShot(self, _v):
        pass

    def start(self, ms=None):
        self.started = ms or True
        created.append(self)

    def stop(self):
        self.started = False


created: list[_Timer] = []


class _Widget:
    def showEvent(self, _event):
        pass

    hideEvent = showEvent


@pytest.fixture
def widgets(monkeypatch):
    """Import qt_shell_widgets against stub PySide6 modules."""

    def module(name, **attrs):
        mod = ModuleType(name)
        mod.__getattr__ = lambda attr: type(attr, (), {})
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)

    module("PySide6")
    module("PySide6.QtCore", QTimer=_Timer, QUrl=str, Signal=lambda *a: None, Qt=SimpleNamespace())
    module("PySide6.QtGui")
    module("PySide6.QtNetwork", QNetworkRequest=lambda url: url)
    module("PySide6.QtOpenGLWidgets")
    module("PySide6.QtWidgets", QWidget=_Widget, QFrame=_Widget)
    sys.modules.pop("relaytv_app.qt_shell_widgets", None)
    monkeypatch.delattr(relaytv_app, "qt_shell_widgets", raising=False)
    created.clear()
    yield importlib.import_module("relaytv_app.qt_shell_widgets")
    sys.modules.pop("relaytv_app.qt_shell_widgets", None)
    if hasattr(relaytv_app, "qt_shell_widgets"):
        delattr(relaytv_app, "qt_shell_widgets")


def test_idle_layer_requests_are_aborted_after_eight_seconds(widgets):
    class _Reply:
        finished = _Signal()

        def abort(self):
            pass

    reply = _Reply()
    layer = SimpleNamespace(_net=SimpleNamespace(get=lambda _r: reply), _replies=set())
    widgets._NativeIdleLayer._request_json_url(layer, "http://x/", lambda _p: None)
    assert [t.started for t in created] == [8000]
    assert created[0].timeout.slots == [reply.abort]


def test_idle_layer_polls_only_while_visible(widgets):
    layer = object.__new__(widgets._NativeIdleLayer)
    layer._qr_refresh, layer._weather_refresh = _Timer(), _Timer()
    layer.showEvent(None)
    assert layer._qr_refresh.started and layer._weather_refresh.started
    layer.hideEvent(None)
    assert not layer._qr_refresh.started and not layer._weather_refresh.started


# --- shell scripts -----------------------------------------------------------


def _script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def host_ops(tmp_path):
    """A copy of host-ops.sh with fake docker/curl first on PATH."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(ROOT / "scripts" / "host-ops.sh", scripts / "host-ops.sh")
    _script(tmp_path / "bin" / "docker", f'echo "$@" >> "{tmp_path}/docker.log"\n')
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    env.pop("RELAYTV_API_TOKEN", None)

    def source_and_run(body: str, **extra):
        text = (scripts / "host-ops.sh").read_text(encoding="utf-8")
        (scripts / "lib.sh").write_text(text.replace('\nmain "$@"', "\n"), encoding="utf-8")
        return subprocess.run(
            ["bash", "-c", f'source "{scripts}/lib.sh"\n{body}'],
            env={**env, **extra}, capture_output=True, text=True, timeout=60,
        )

    return SimpleNamespace(root=tmp_path, run=source_and_run)


def test_curl_config_values_cannot_inject_directives(host_ops):
    res = host_ops.run("curl_escape_config_value $'a\\r\\nurl = \"x\"'")
    assert "\n" not in res.stdout and "\r" not in res.stdout


def test_logs_tail_keeps_since(host_ops):
    res = host_ops.run("main logs relaytv --since 7m --tail 9")
    assert res.returncode == 0, res.stderr
    assert "--since=7m --tail=9" in (host_ops.root / "docker.log").read_text()


def test_soak_rejects_non_integer_durations(host_ops):
    res = host_ops.run(
        "do_native_ready(){ :; }\nconfigured_runtime_profile(){ echo native_qt; }\n"
        "do_soak 'x[0]' 1 '' '' 0 0 0 1 '' ''"
    )
    assert res.returncode == 2
    assert "positive integers" in res.stderr


def test_soak_leaves_no_temp_files_and_writes_valid_json(host_ops):
    root = host_ops.root
    tmp = root / "tmp"
    tmp.mkdir()
    payload = json.dumps(
        {
            "visual_runtime_mode": "qt_shell",
            "configured_player_backend": "qt",
            "player_runtime_engine": "none",
            "notifications_available": True,
        }
    )
    _script(root / "bin" / "curl", f"cat <<'EOF'\n{payload}\nEOF\n")
    report = root / "report.json"
    res = host_ops.run(
        "do_native_ready(){ :; }\nconfigured_runtime_profile(){ echo native_qt; }\n"
        "build_soak_runtime_summary_json(){ echo '{}'; }\n"
        f"do_soak 1 1 'say \"hi\"' '' 0 0 0 1 '{root}/art' '{report}'",
        TMPDIR=str(tmp),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(report.read_text())["mode"] == 'say "hi"'
    assert list(tmp.iterdir()) == []


def test_validate_script_does_not_reparse_paths_through_a_shell(tmp_path):
    fake = tmp_path / "py"
    _script(fake, f'echo "$PYTHONPATH|$*" >> "{tmp_path}/calls.log"\n')
    env = {
        **os.environ,
        "PYTHON_BIN": str(fake),
        "PYTHONPATH": "app:it's",
        "RUN_LIVE_CHECKS": "0",
    }
    env.pop("PYTEST_BIN", None)
    res = subprocess.run(
        [str(ROOT / "scripts" / "validate-native-qt-telemetry.sh")],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "app:it's|-m pytest -q" in (tmp_path / "calls.log").read_text()


@pytest.mark.parametrize("flag", ["--native-playback", "--stable-playback"])
def test_host_ops_deprecated_playback_flags_warn_clearly(host_ops, flag: str) -> None:
    res = host_ops.run(f"main up --x11-native {flag}")
    assert res.returncode == 0, res.stderr
    assert f"WARN: {flag} is deprecated and has no effect" in res.stderr
    assert "RELAYTV_QT_RUNTIME_MODE" in res.stderr
    assert res.stderr.count("is deprecated and has no effect") == 1


def test_host_ops_native_ready_wait_retries_until_notifications_deliverable(host_ops) -> None:
    root = host_ops.root
    counter = root / "poll.count"
    counter.write_text("0", encoding="utf-8")

    stub = f"""
sleep() {{ :; }}
resolve_service_container() {{ echo relaytv; }}
configured_runtime_profile() {{ echo native_qt; }}
relay_container_get() {{
  local path="$2"
  if [[ "$path" == "/status" ]]; then
    echo '{{"qt_shell_running":true,"visual_runtime_mode":"qt_shell","configured_player_backend":"qt","player_backend":"qt","player_runtime_engine":"qt_shell","backend_runtime_mismatch":false}}'
  else
    local n
    n="$(cat "{counter}")"
    n=$((n + 1))
    printf '%s' "$n" > "{counter}"
    if (( n < 2 )); then
      echo '{{"notifications_deliverable":false,"headless_runtime":false,"host_session_type":"wayland","qt_shell_module":"relaytv_app.qt_shell_app"}}'
    else
      echo '{{"notifications_deliverable":true,"headless_runtime":false,"host_session_type":"wayland","qt_shell_module":"relaytv_app.qt_shell_app"}}'
    fi
  fi
}}
do_native_ready 3
"""
    res = host_ops.run(stub)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "native-ready: PASS" in res.stdout
    assert int(counter.read_text(encoding="utf-8")) == 2

    # With wait=0, a single unready sample fails immediately without retrying.
    counter.write_text("0", encoding="utf-8")
    res_nowait = host_ops.run(stub.replace("do_native_ready 3", "do_native_ready 0"))
    assert res_nowait.returncode == 1
    assert "notifications_deliverable=false" in res_nowait.stdout
    assert int(counter.read_text(encoding="utf-8")) == 1


@pytest.mark.parametrize("advance", [True, False])
def test_host_ops_acceptance_youtube_runs_inline_without_pipeline_test_script(
    host_ops, advance: bool
) -> None:
    root = host_ops.root
    assert not (root / "scripts" / "pipeline-test.sh").exists()
    assert "pipeline-test.sh" not in (root / "scripts" / "host-ops.sh").read_text(encoding="utf-8")

    ticks = root / "yt.ticks"
    ticks.write_text("0", encoding="utf-8")
    calls_log = root / "yt.calls"
    pos_step = "1.5" if advance else "0.5"

    _script(
        root / "bin" / "curl",
        f"""
echo "$*" >> "{calls_log}"
if [[ "$*" == *"/play_now"* ]]; then
  echo '{{"ok":true,"now_playing":{{"provider":"youtube"}}}}'
elif [[ "$*" == *"/stop"* ]]; then
  echo '{{"ok":true,"status":"stopped"}}'
elif [[ "$*" == *"/resume/clear"* ]]; then
  echo '{{"ok":true}}'
elif [[ "$*" == *"/status"* ]]; then
  n="$(cat "{ticks}")"
  n=$((n + 1))
  printf '%s' "$n" > "{ticks}"
  if (( n == 1 )); then
    echo '{{"playing":true,"position":0.5,"resume_available":false,"now_playing":{{"provider":"youtube","url":"https://www.youtube.com/watch?v=jNQXAC9IVRw"}}}}'
  elif (( n <= 3 )); then
    echo '{{"playing":true,"position":{pos_step},"resume_available":false,"now_playing":{{"provider":"youtube","url":"https://www.youtube.com/watch?v=jNQXAC9IVRw"}}}}'
  else
    echo '{{"playing":false,"position":null,"resume_available":true,"now_playing":{{"provider":"youtube","url":"https://www.youtube.com/watch?v=jNQXAC9IVRw"}}}}'
  fi
else
  echo '{{}}'
fi
""",
    )

    body = """
sleep() { :; }
do_native_ready() { :; }
resolve_service_container() { echo relaytv; }
configured_runtime_profile() { echo native_qt; }
relay_container_get() {
  case "$2" in
    /status)
      echo '{"configured_player_backend":"qt","player_backend":"qt","player_runtime_engine":"qt_shell","backend_runtime_mismatch":false}'
      ;;
    /runtime/capabilities)
      echo '{"visual_runtime_mode":"qt_shell","native_qt_telemetry_selected":true,"native_qt_telemetry_available":true,"native_qt_telemetry_source":"qt_runtime","native_qt_telemetry_control_file":""}'
      ;;
    /playback/state)
      echo '{"playback_telemetry_source":"qt_runtime"}'
      ;;
  esac
}
relay_container_post_json() {
  case "$2" in
    /overlay) echo '{"ok":true,"notifications_deliverable":true}' ;;
    /volume) echo '{"ok":true}' ;;
  esac
}
do_acceptance 1 '' '' 1 1 'https://www.youtube.com/watch?v=jNQXAC9IVRw' 2 2
"""
    res = host_ops.run(body)
    recorded = calls_log.read_text(encoding="utf-8")
    assert "/play_now" in recorded
    assert "/stop" in recorded
    assert "/resume/clear" in recorded
    if advance:
        assert res.returncode == 0, res.stdout + res.stderr
        assert "acceptance: PASS" in res.stdout
    else:
        assert res.returncode == 1
        assert "did not advance" in res.stdout


def test_host_ops_run_compose_up_warns_on_direct_deprecated_arg(host_ops) -> None:
    res = host_ops.run('run_compose_up 0 0 "" "1"')
    assert res.returncode == 0, res.stderr
    assert "WARN: run_compose_up native_playback argument (1) is deprecated" in res.stderr


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("logs relaytv --since", "logs: --since requires a value"),
        ("logs --tail", "logs: --tail requires a value"),
        ("native-ready --wait", "native-ready: --wait requires a value"),
        ("acceptance --youtube-url", "acceptance: --youtube-url requires a value"),
        ("toast-burst --count", "toast-burst: --count requires a value"),
        ("soak --sec", "soak: --sec requires a value"),
        ("soak --report", "soak: --report requires a value"),
    ],
)
def test_host_ops_missing_option_values_fail_cleanly_instead_of_shift_crash(
    host_ops, args: str, expected: str
) -> None:
    res = host_ops.run(f"main {args}")
    assert res.returncode == 2, f"expected exit 2, got {res.returncode}: stderr={res.stderr!r}"
    assert expected in res.stderr


def test_mdns_refresh_does_not_evict_starved_final_peer(
    monkeypatch: pytest.MonkeyPatch, browse
) -> None:
    budget = discovery_mdns._REFRESH_BUDGET_SEC
    now_mono = [0.0]
    monkeypatch.setattr(
        discovery_mdns,
        "time",
        SimpleNamespace(monotonic=lambda: now_mono[0], time=time.time),
    )
    discovery_mdns._remember_service({"service_name": "gone._relaytv._tcp.local.", "last_seen_at": 1.0})
    discovery_mdns._remember_service({"service_name": "starved._relaytv._tcp.local.", "last_seen_at": 2.0})

    probes: list[tuple[str, int]] = []

    def get_service_info(_service_type: str, name: str, timeout: int):
        probes.append((name, timeout))
        if name.startswith("gone."):
            now_mono[0] = budget - 0.01
            return None
        if timeout < 100:
            return None
        raise AssertionError(f"starved peer probe exceeded remaining budget: timeout={timeout}")

    discovery_mdns._refresh_known_services(
        SimpleNamespace(get_service_info=get_service_info),
        "_relaytv._tcp.local.",
    )

    assert "gone._relaytv._tcp.local." not in discovery_mdns._DISCOVERED
    assert "starved._relaytv._tcp.local." in discovery_mdns._DISCOVERED, probes


@pytest.mark.parametrize(("flags", "expected"), [("--tail 260", "--tail=260"), ("", "--since=5m")])
def test_logs_default_window_only_without_explicit_tail(host_ops, flags, expected):
    res = host_ops.run(f"main logs relaytv {flags}", RELAYTV_CONTAINER="relaytv")
    assert res.returncode == 0, res.stderr
    calls = (host_ops.root / "docker.log").read_text().splitlines()
    assert [line for line in calls if line.startswith("logs ")] == [f"logs {expected} relaytv"]


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("", "soak iter=2 profile=native_qt ok playing=True engine=qt_shell"),
        ("api", "API polling error (status=22 runtime=0)"),
        ("empty", "semantic checks failed at iteration 2"),
        ("duplicate", "expected one JSON object per response"),
        ("invalid", "bad visual_runtime_mode"),
        ("playing", "runtime engine not qt_shell while playing"),
        ("idle", "unexpected runtime engine while idle"),
    ],
)
def test_soak_reuses_files_and_checks_each_response(host_ops, failure, expected):
    root = host_ops.root
    tmp = root / "tmp"
    tmp.mkdir()
    result = host_ops.run(
        r"""
        do_native_ready(){ :; }
        configured_runtime_profile(){ echo native_qt; }
        build_soak_runtime_summary_json(){ echo '{}'; }
        capture_soak_host_logs(){ :; }
        unset SECONDS
        SECONDS=0
        sleep(){ SECONDS=$((SECONDS + $1)); }
        jq(){ echo jq >> "$ROOT_DIR/checks"; command jq "$@"; }
        curl(){
          if [[ "${!#}" == */runtime/capabilities ]]; then
            printf '%s\n' "$SOAK_TMP_DIR"/* >> "$ROOT_DIR/paths"
            if [[ "$SECONDS" == 1 && "$FAILURE" == invalid ]]; then
              echo '{"visual_runtime_mode":"bad"}'
            else
              echo '{"visual_runtime_mode":"wayland_display","overlay_delivery_state":"ready"}'
            fi
          elif [[ "$SECONDS" == 0 ]]; then
            echo '{"configured_player_backend":" QT ","playing":true,"transitioning_between_items":true,"player_runtime_engine":"none","notifications_available":true}'
          else
            case "$FAILURE" in
              api) return 22 ;;
              empty) return 0 ;;
              duplicate) echo '{"configured_player_backend":"qt","player_runtime_engine":"none","notifications_available":true} {}' ;;
              invalid) echo '{"configured_player_backend":"mpv","qt_shell_module":"bad","notifications_available":false}' ;;
              playing) echo '{"configured_player_backend":"qt","playing":true,"player_runtime_engine":"none","notifications_available":true}' ;;
              idle) echo '{"configured_player_backend":"qt","playing":false,"player_runtime_engine":"mpv","notifications_available":true}' ;;
              *) echo '{"configured_player_backend":"qt","playing":true,"player_runtime_engine":"qt_shell","notifications_available":true}' ;;
            esac
          fi
        }
        do_soak 2 1 '' '' 0 0 0 1 "$ROOT_DIR/art" "$ROOT_DIR/report.json"
        """,
        TMPDIR=str(tmp), FAILURE=failure,
    )
    assert result.returncode == int(bool(failure)), result.stdout + result.stderr
    assert expected in result.stdout
    assert "soak iter=1 profile=native_qt ok playing=True engine=none" in result.stdout
    if failure == "invalid":
        for error in ("configured_player_backend not qt", "qt_shell_module mismatch",
                      "notifications_available is false"):
            assert error in result.stdout
    paths = (root / "paths").read_text().splitlines()
    assert len(paths) == 4 and paths[:2] == paths[2:] and paths[0] != paths[1]
    assert (root / "checks").read_text().splitlines() == ["jq"] * (1 if failure == "api" else 2)
    assert list(tmp.iterdir()) == []
    assert json.loads((root / "report.json").read_text())["pass"] == (not failure)
    if not failure:
        snapshot = next((root / "art").glob("*-soak-pass-status.json"))
        assert json.loads(snapshot.read_text())["player_runtime_engine"] == "qt_shell"
        assert "overlay_state=ready" in result.stdout
