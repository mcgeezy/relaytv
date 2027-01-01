# SPDX-License-Identifier: GPL-3.0-only
"""Tests for extracted CEC & mpv IPC subadapters, Qt UNIX control socket IPC, and upload enqueue."""

from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import socket
import stat
import threading
import time

from fastapi import HTTPException
import pytest

from relaytv_app import (
    cec_controller,
    mpv_ipc,
    playback_service,
    player,
    qt_control_ipc,
    qt_shell_app,
    state,
)
from relaytv_app.config import runtime_config
from relaytv_app.qt_shell_engine import (
    QtRuntimeController,
    StagedMpvOptions,
    SubprocessMpvEngine,
)
from relaytv_app.routes import uploads as uploads_routes


# ---------------------------------------------------------------------------
# 1. CEC controller extraction, lock-free atomic session commits & timelines
# ---------------------------------------------------------------------------


def test_cec_standby_commits_session_under_mpv_lock_and_notifies_timelines_outside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mpv_lock_during_mpv_set: list[bool] = []
    session_commits: list[tuple[bool, dict[str, object]]] = []
    plex_hints: list[tuple[bool, dict | None, str, float | None]] = []
    jf_lock_states: list[bool] = []
    jf_notified = threading.Event()

    now_item = {
        "url": "https://plex.invalid/item",
        "title": "Movie",
        "provider": "plex",
        "plex_item_id": "plex-42",
        "jellyfin_item_id": "jf-42",
    }

    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player, "mpv_get_many", lambda names, *, fresh: {"pause": False, "time-pos": 42.5}
    )
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "persist_session", lambda: True)

    def fake_mpv_set(name: str, value: object):
        mpv_lock_during_mpv_set.append(player.MPV_LOCK.locked())
        assert (name, value) == ("pause", True)
        return {"error": "success"}

    def fake_update_session(**kwargs):
        session_commits.append((player.MPV_LOCK.locked(), dict(kwargs)))
        return True

    def fail_individual_setter(*_a, **_kw):
        raise AssertionError("standby must use one atomic state.update_session(), not set_*")

    monkeypatch.setattr(player, "mpv_set_result", fake_mpv_set)
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now_item), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "update_session", fake_update_session)
    monkeypatch.setattr(state, "set_session_state", fail_individual_setter)
    monkeypatch.setattr(state, "set_session_position", fail_individual_setter)
    monkeypatch.setattr(state, "set_pause_reason", fail_individual_setter)
    monkeypatch.setattr(state, "set_now_playing", fail_individual_setter)
    monkeypatch.setattr(state, "update_tv_state", lambda **_kw: None)
    monkeypatch.setattr(
        player,
        "_emit_plex_timeline_from_now",
        lambda now, st, *, position_sec=None, duration_sec=None: plex_hints.append(
            (player.MPV_LOCK.locked(), now, st, position_sec)
        ),
    )

    orig_jf_notify = player._notify_jellyfin_progress_from_cec

    def _spy_jf_notify(now: dict | None) -> None:
        jf_lock_states.append(player.MPV_LOCK.locked())
        orig_jf_notify(now)

    monkeypatch.setattr(player, "_notify_jellyfin_progress_from_cec", _spy_jf_notify)
    monkeypatch.setattr(
        player.jellyfin_receiver,
        "send_progress_once",
        lambda: jf_notified.set() or {"ok": True},
    )

    player._pause_for_tv_standby()

    assert mpv_lock_during_mpv_set == [True]
    assert len(session_commits) == 1
    locked_during_commit, commit_kwargs = session_commits[0]
    assert locked_during_commit is True
    assert commit_kwargs["session_state"] == "paused"
    assert commit_kwargs["pause_reason"] == "tv_standby"
    assert commit_kwargs["session_position"] == 42.5
    assert isinstance(commit_kwargs["now_playing"], dict)
    assert commit_kwargs["now_playing"]["resume_pos"] == 42.5

    # Network timeline hints MUST run outside MPV_LOCK.
    assert len(plex_hints) == 1
    assert plex_hints[0][0] is False
    assert plex_hints[0][2] == "paused"
    assert plex_hints[0][3] == 42.5
    assert jf_lock_states == [False]
    assert jf_notified.wait(timeout=2.0)


def test_cec_source_switch_commits_under_mpv_lock_and_notifies_timelines_outside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mpv_ops: list[tuple[str, object, bool]] = []
    session_commits: list[tuple[bool, dict[str, object]]] = []
    plex_hints: list[tuple[bool, str, float | None]] = []
    jf_lock_states: list[bool] = []
    monkeypatch.setattr(state, "SESSION_PAUSE_REASON", None)
    monkeypatch.setattr(state, "persist_session", lambda: True)

    now_item = {
        "url": "https://plex.invalid/item",
        "provider": "plex",
        "plex_item_id": "plex-99",
    }

    monkeypatch.setenv("RELAYTV_CEC_PHYS_ADDR", "1000")
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player, "mpv_get_many",
        lambda names, *, fresh: {"pause": state.SESSION_STATE == "paused", "time-pos": 17.25},
    )
    monkeypatch.setattr(
        player,
        "mpv_set_result",
        lambda name, val: mpv_ops.append((name, val, player.MPV_LOCK.locked())) or {"error": "success"},
    )
    monkeypatch.setattr(
        state,
        "get_settings",
        lambda: {"tv_pause_on_input_change": "1", "tv_auto_resume_on_return": "1"},
    )
    monkeypatch.setattr(state, "NOW_PLAYING", dict(now_item), raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "playing", raising=False)
    monkeypatch.setattr(state, "update_tv_state", lambda **_kw: None)
    original_update = state.update_session

    def fake_update_session(**kwargs):
        session_commits.append((player.MPV_LOCK.locked(), dict(kwargs)))
        return original_update(**kwargs)

    monkeypatch.setattr(state, "update_session", fake_update_session)
    monkeypatch.setattr(
        player,
        "_emit_plex_timeline_from_now",
        lambda _now, st, *, position_sec=None, duration_sec=None: plex_hints.append(
            (player.MPV_LOCK.locked(), st, position_sec)
        ),
    )
    monkeypatch.setattr(
        player,
        "_notify_jellyfin_progress_from_cec",
        lambda _now: jf_lock_states.append(player.MPV_LOCK.locked()),
    )

    player._handle_tv_source_switch("2000", event="active_source")
    player._handle_tv_source_switch("1000", event="set_stream_path")

    assert mpv_ops == [
        ("pause", True, True),
        ("pause", False, True),
    ]
    assert len(session_commits) == 2
    assert session_commits[0] == (
        True,
        {"session_state": "paused", "pause_reason": "input_changed", "session_position": 17.25, "persist": False},
    )
    assert session_commits[1] == (
        True,
        {"session_state": "playing", "pause_reason": None, "persist": False},
    )
    assert plex_hints == [(False, "paused", 17.25), (False, "playing", None)]
    assert jf_lock_states == [False, False]


def test_cec_controller_helpers_remain_compatible_via_player_monkeypatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert cec_controller.parse_cec_traffic("TRAFFIC: [1]\t>> 0f:86:20:00") == (
        "86",
        ["20", "00"],
    )
    assert cec_controller.detect_phys_addr_line("physical address: 2.1.0.0") == "2100"

    monkeypatch.delenv("RELAYTV_CEC_PHYS_ADDR", raising=False)
    monkeypatch.setitem(player._CEC_CONTROLLER_STATUS, "phys_addr", "3000")
    assert player._our_phys_addr() == "3000"

    # Exercise player._CEC_CONTROLLER_PROC seam via tv_on_and_switch.
    writes: list[str] = []

    class _FakeStdin:
        def write(self, text: str) -> None:
            writes.append(text)

        def flush(self) -> None:
            writes.append("<flush>")

    class _FakeProc:
        pid = 4321
        stdin = _FakeStdin()

        def poll(self):
            return None

    monkeypatch.setenv("RELAYTV_CEC", "1")
    runtime_config.refresh_from_env()
    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "1")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", _FakeProc())
    monkeypatch.setattr(player, "cec_probe_status", lambda force=False: {"available": True})
    monkeypatch.setattr(
        player.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not run one-shot")),
    )
    player.tv_on_and_switch()
    assert writes == [f"on {player.CEC_TV_ADDR}\nas\n", "<flush>"]

    # Exercise player.subprocess.run seam on one-shot fallback.
    one_shot_calls: list[dict[str, object]] = []

    class _FakeCompleted:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setenv("RELAYTV_CEC_MONITOR", "0")
    monkeypatch.setattr(player, "_CEC_CONTROLLER_PROC", None)
    monkeypatch.setattr(
        player.subprocess,
        "run",
        lambda args, **kw: one_shot_calls.append({"args": args, **kw}) or _FakeCompleted(),
    )
    player.cec_send("standby 0\n")
    assert len(one_shot_calls) == 1
    assert one_shot_calls[0]["input"] == "standby 0\n"


# ---------------------------------------------------------------------------
# 2. mpv_ipc property projection cache, socket retry, log tail, sentinel guard
# ---------------------------------------------------------------------------


def test_mpv_property_cache_linear_projection_clamp_and_path_switch() -> None:
    cache = mpv_ipc.MpvPropertyCache()
    cache.update(
        {
            "path": "https://cdn.example/video1.mp4",
            "time-pos": 10.0,
            "duration": 15.0,
            "pause": False,
            "core-idle": False,
            "eof-reached": False,
            "volume": 80.0,
        },
        now=1000.0,
    )

    # Playing: projects time-pos forward by elapsed 2.5s.
    proj = cache.get_many(["time-pos", "volume"], max_age_sec=5.0, project_playback=True, now=1002.5)
    assert proj["time-pos"] == pytest.approx(12.5)
    assert proj["volume"] == 80.0

    # Clamps projection at duration.
    clamped = cache.get_many(["time-pos"], max_age_sec=10.0, project_playback=True, now=1009.0)
    assert clamped["time-pos"] == pytest.approx(15.0)

    # Paused: does NOT advance time-pos.
    cache.update({"pause": True, "time-pos": 12.0}, now=1010.0)
    paused = cache.get_many(["time-pos"], max_age_sec=5.0, project_playback=True, now=1013.0)
    assert paused["time-pos"] == pytest.approx(12.0)

    # Switching path drops prior item's media properties while retaining volume.
    cache.update({"path": "https://cdn.example/video2.mp4"}, now=1015.0)
    after_switch = cache.get_many(
        ["path", "time-pos", "duration", "volume"], max_age_sec=30.0, now=1015.0
    )
    assert after_switch["path"] == "https://cdn.example/video2.mp4"
    assert "time-pos" not in after_switch
    assert "duration" not in after_switch
    assert after_switch["volume"] == 80.0

    cache.invalidate()
    assert cache.get_many(["path", "volume"], max_age_sec=30.0, now=1015.0) == {}


def test_mpv_ipc_request_recovers_from_transient_socket_reset_and_raises_409_when_missing(
    tmp_path: Path,
) -> None:
    missing = str(tmp_path / "missing.sock")
    with pytest.raises(HTTPException) as exc_info:
        mpv_ipc.mpv_ipc_request(missing, {"command": ["get_property", "pause"]})
    assert exc_info.value.status_code == 409

    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-ipc-retry"))
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv.bind(sock_path)
    srv.listen(4)
    attempts_seen = {"n": 0}
    stop_srv = threading.Event()

    def _serve() -> None:
        srv.settimeout(0.5)
        while not stop_srv.is_set() and attempts_seen["n"] < 2:
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            attempts_seen["n"] += 1
            with conn:
                if attempts_seen["n"] == 1:
                    # Drop first connection abruptly to simulate transient error.
                    continue
                _ = conn.recv(4096)
                conn.sendall(b'{"error":"success","data":true}\n')

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        resp = mpv_ipc.mpv_ipc_request(
            sock_path,
            {"command": ["get_property", "pause"]},
            timeout=1.0,
            attempts=2,
            backoff=0.01,
        )
        assert resp == {"error": "success", "data": True}
        assert attempts_seen["n"] == 2
    finally:
        stop_srv.set()
        srv.close()
        t.join(timeout=2.0)
        if os.path.exists(sock_path):
            os.unlink(sock_path)


def test_mpv_ipc_read_failure_reason_honors_offset_rotation_and_scrubs_urls(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "mpv.log"
    first_entry = "[0.100][e][ffmpeg] Failed to open https://secret.example/video?token=abc123\n"
    log_path.write_text(first_entry, encoding="utf-8")
    offset_after_first = log_path.stat().st_size

    # Nothing new after offset -> empty reason.
    assert mpv_ipc.read_mpv_failure_reason(str(log_path), start_offset=offset_after_first) == ""

    # Append new failure -> parsed and URL scrubbed.
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write("[0.200][f][stream] HTTP 403 for https://cdn.example/signed?sig=xyz\n")
    reason = mpv_ipc.read_mpv_failure_reason(str(log_path), start_offset=offset_after_first)
    assert reason == "stream: HTTP 403 for <url>"
    assert "sig=xyz" not in reason

    # Rotated (shorter) log resets start offset to 0.
    log_path.write_text("[0.010][e][ao] Device busy\n", encoding="utf-8")
    rotated = mpv_ipc.read_mpv_failure_reason(str(log_path), start_offset=999999)
    assert rotated == "ao: Device busy"


def test_mpv_up_next_eligible_item_rejects_jellyfin_sentinel_but_accepts_stream_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RELAYTV_MPV_YTDL", "1")
    monkeypatch.setattr(player, "_providers_forced_to_resolve", lambda: set())
    monkeypatch.setattr(player, "_item_should_prefetch_stream", lambda _item: False)

    sentinel_item = {
        "url": "https://jellyfin.invalid/item/123",
        "provider": "jellyfin",
        "jellyfin_item_id": "123",
    }
    direct_stream_item = {
        "url": "http://jellyfin.local:8096/Videos/123/stream",
        "provider": "jellyfin",
        "jellyfin_item_id": "123",
    }
    assert player._mpv_up_next_eligible_item(sentinel_item) is False
    assert player._mpv_up_next_eligible_item(direct_stream_item) is True


# ---------------------------------------------------------------------------
# 3. Qt UNIX domain socket control IPC (FIFO queue, long paths, fallback)
# ---------------------------------------------------------------------------


def test_qt_control_socket_path_hashes_long_paths_under_unix_limit(tmp_path: Path) -> None:
    short = "/tmp/relaytv-qt-ctl.json"
    assert qt_control_ipc.control_socket_path(short) == f"{short}.sock"

    deep = tmp_path / ("a" * 40) / ("b" * 40) / ("c" * 40) / "control.json"
    assert len(str(deep).encode("utf-8")) > 120
    derived = qt_control_ipc.control_socket_path(str(deep))
    assert derived.startswith("/tmp/relaytv-qtctl-")
    assert derived.endswith(".sock")
    assert len(derived.encode("utf-8")) <= 96
    # Deterministic across repeated calls.
    assert derived == qt_control_ipc.control_socket_path(str(deep))

    # Server actually binds cleanly on the hashed path with 0600 permissions.
    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(deep),
        dispatch_fn=lambda payload: {
            "ok": True,
            "result": payload.get("action"),
            "error": "",
            "request_id": payload.get("request_id", ""),
        },
    )
    try:
        bound = server.start()
        assert bound == derived
        mode = stat.S_IMODE(os.stat(bound).st_mode)
        assert mode == 0o600
        ack = qt_control_ipc.send_control_command_socket(
            str(deep),
            {"request_id": "long-1", "action": "set_property", "name": "volume", "value": 42},
            timeout_sec=2.0,
        )
        assert ack is not None
        assert ack["ok"] is True
        assert ack["request_id"] == "long-1"
    finally:
        server.stop()
        # Idempotent second stop and socket removed.
        server.stop()
        assert not os.path.exists(derived)


def test_qt_control_socket_server_executes_rapid_burst_of_10_commands_in_strict_fifo_order(
    tmp_path: Path,
) -> None:
    control_file = tmp_path / "qt-control.json"
    main_q: queue.Queue[object] = queue.Queue()
    stop_main = threading.Event()
    main_tid_box: dict[str, int] = {}

    first_started = threading.Event()
    release_first = threading.Event()
    executed_order: list[int] = []
    executed_threads: list[int] = []

    engine = SubprocessMpvEngine(
        wid=1,
        ipc_path=str(tmp_path / "idle.sock"),
        staged=StagedMpvOptions(volume=10.0),
        proc=None,
    )
    controller = QtRuntimeController(control_file=str(control_file), engine=engine)

    def _dispatch_on_main(payload: dict[str, object]) -> dict[str, object]:
        executed_threads.append(threading.get_ident())
        val = int(payload["value"])
        if val == 0:
            first_started.set()
            assert release_first.wait(timeout=2.0)
        executed_order.append(val)
        return controller.handle_control_request(payload)

    def _main_loop() -> None:
        main_tid_box["tid"] = threading.get_ident()
        while not stop_main.is_set():
            try:
                fn = main_q.get(timeout=0.05)
            except queue.Empty:
                continue
            if callable(fn):
                fn()

    main_thread = threading.Thread(target=_main_loop, daemon=True, name="fake-qt-main")
    main_thread.start()

    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(control_file),
        dispatch_fn=_dispatch_on_main,
        schedule_main_thread=lambda fn: main_q.put(fn),
    )

    try:
        server.start()
        acks: list[dict[str, object] | None] = [None] * 10
        errors: list[BaseException] = []

        # Fire command 0 first and wait until it is actively executing on the main thread.
        def _send_zero() -> None:
            try:
                acks[0] = qt_control_ipc.send_control_command_socket(
                    str(control_file),
                    {
                        "request_id": "burst-0",
                        "action": "set_property",
                        "name": "volume",
                        "value": 0,
                    },
                    timeout_sec=3.0,
                )
            except BaseException as exc:
                errors.append(exc)

        t0 = threading.Thread(target=_send_zero, daemon=True)
        t0.start()
        assert first_started.wait(timeout=2.0)

        # While command 0 holds the main thread, rapidly enqueue commands 1..9 in order
        # over raw sockets so their arrival order on the server is deterministic 1..9.
        raw_clients: list[tuple[int, socket.socket]] = []
        sock_path = server.socket_path
        for idx in range(1, 10):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(3.0)
            s.connect(sock_path)
            payload = {
                "request_id": f"burst-{idx}",
                "action": "set_property",
                "name": "volume",
                "value": idx,
            }
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            raw_clients.append((idx, s))
            # Wait until server thread has enqueued this request into FIFO before sending next.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with server._queue_lock:
                    if len(server._pending) >= idx:
                        break
                time.sleep(0.002)
            with server._queue_lock:
                assert len(server._pending) == idx

        # Release command 0; all 10 commands must drain sequentially in exact FIFO order.
        release_first.set()
        t0.join(timeout=2.0)
        assert not t0.is_alive()

        for idx, s in raw_clients:
            try:
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                acks[idx] = json.loads(buf.decode("utf-8").strip())
            finally:
                s.close()

        assert errors == []
        assert executed_order == list(range(10))
        assert all(tid == main_tid_box["tid"] for tid in executed_threads)
        for idx, ack in enumerate(acks):
            assert ack is not None
            assert ack["ok"] is True
            assert ack["request_id"] == f"burst-{idx}"
        # Final staged volume equals the last command in FIFO order (9).
        assert engine.staged.volume == 9.0
    finally:
        release_first.set()
        server.stop()
        stop_main.set()
        main_thread.join(timeout=2.0)


def test_player_qt_control_uses_socket_without_polling_or_file_write_and_falls_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control_file = tmp_path / "runtime-control.json"
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda max_age_sec=10.0: None)
    monkeypatch.setattr(player, "_qt_shell_runtime_control_file", lambda: str(control_file))

    engine = SubprocessMpvEngine(
        wid=1,
        ipc_path=str(tmp_path / "idle.sock"),
        staged=StagedMpvOptions(volume=50.0),
        proc=None,
    )
    controller = QtRuntimeController(control_file=str(control_file), engine=engine)
    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(control_file),
        dispatch_fn=controller.handle_control_request,
    )

    def _fail_poll_wait(*_a, **_kw):
        raise AssertionError("socket path must not fall back to _qt_shell_runtime_wait_for_ack")

    monkeypatch.setattr(player, "_qt_shell_runtime_wait_for_ack", _fail_poll_wait)

    try:
        server.start()
        result = player._qt_shell_runtime_submit_control(
            {"action": "set_property", "name": "volume", "value": 73},
            timeout_sec=1.5,
        )
        assert result["error"] == "success"
        assert result["ack_observed"] is True
        assert engine.staged.volume == 73.0
        # Zero polling and zero control_file writes on the socket path!
        assert not control_file.exists()
    finally:
        server.stop()

    # With server stopped (no socket file), falls back cleanly to JSON control_file.
    raw = player._qt_shell_send_control_command(
        {"action": "set_property", "name": "volume", "value": 61, "request_id": "fb-1"},
        timeout_sec=0.5,
    )
    assert raw == {"error": "success", "request_id": "fb-1"}
    assert control_file.exists()
    written = json.loads(control_file.read_text(encoding="utf-8"))
    assert written["request_id"] == "fb-1"
    assert written["value"] == 61


def test_player_qt_control_does_not_fallback_on_post_send_read_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control_file = tmp_path / "timeout-control.json"
    monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda max_age_sec=10.0: None)
    monkeypatch.setattr(player, "_qt_shell_runtime_control_file", lambda: str(control_file))

    received = threading.Event()
    release_server = threading.Event()

    def _hanging_dispatch(_payload: dict[str, object]) -> dict[str, object]:
        received.set()
        release_server.wait(timeout=2.0)
        return {"ok": True, "result": None, "error": "", "request_id": "hang-1"}

    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(control_file),
        dispatch_fn=_hanging_dispatch,
    )
    try:
        server.start()
        result = player._qt_shell_runtime_submit_control(
            {"action": "command", "command": ["playlist-next"], "request_id": "hang-1"},
            timeout_sec=0.1,
        )
        assert received.wait(timeout=1.0)
        assert result["error"] == "timeout_or_unavailable"
        assert result["ack_observed"] is False
        # Non-idempotent command MUST NOT be replayed into control_file!
        assert not control_file.exists()
    finally:
        release_server.set()
        server.stop()


def test_qt_shell_socket_dispatcher_guards_post_hook_failures(tmp_path: Path) -> None:
    control_file = tmp_path / "posthook-control.json"
    engine = SubprocessMpvEngine(
        wid=1,
        ipc_path=str(tmp_path / "idle.sock"),
        staged=StagedMpvOptions(volume=20.0),
        proc=None,
    )
    controller = QtRuntimeController(control_file=str(control_file), engine=engine)
    hook_calls: list[str] = []

    def _boom_sync() -> None:
        hook_calls.append("sync")
        raise RuntimeError("idle visibility boom")

    def _boom_status() -> None:
        hook_calls.append("status")
        raise OSError("status write boom")

    dispatcher = qt_shell_app._make_socket_control_dispatcher(
        controller,
        sync_idle_visibility=_boom_sync,
        write_runtime_status=_boom_status,
    )
    ack = dispatcher(
        {"request_id": "ph-1", "action": "set_property", "name": "volume", "value": 55}
    )
    assert ack["ok"] is True
    assert ack["request_id"] == "ph-1"
    assert engine.staged.volume == 55.0
    assert hook_calls == ["sync", "status"]


def test_qt_control_socket_stop_during_inflight_drain_unblocks_client_promptly(
    tmp_path: Path,
) -> None:
    control_file = tmp_path / "inflight-stop.json"
    main_q: queue.Queue[object] = queue.Queue()
    stop_main = threading.Event()
    in_dispatch = threading.Event()
    release_dispatch = threading.Event()

    def _slow_dispatch(payload: dict[str, object]) -> dict[str, object]:
        in_dispatch.set()
        release_dispatch.wait(timeout=2.0)
        return {
            "ok": True,
            "result": {"action": "set_property"},
            "error": "",
            "request_id": str(payload.get("request_id") or ""),
        }

    def _main_loop() -> None:
        while not stop_main.is_set():
            try:
                fn = main_q.get(timeout=0.05)
            except queue.Empty:
                continue
            if callable(fn):
                fn()

    main_thread = threading.Thread(target=_main_loop, daemon=True)
    main_thread.start()

    server = qt_control_ipc.QtControlSocketServer(
        control_file=str(control_file),
        dispatch_fn=_slow_dispatch,
        schedule_main_thread=lambda fn: main_q.put(fn),
    )
    client_result: dict[str, object] = {}

    def _client_send() -> None:
        t0 = time.monotonic()
        ack = qt_control_ipc.send_control_command_socket(
            str(control_file),
            {"request_id": "inflight-1", "action": "set_property", "name": "volume", "value": 30},
            timeout_sec=5.0,
        )
        client_result["elapsed"] = time.monotonic() - t0
        client_result["ack"] = ack

    client_thread = threading.Thread(target=_client_send, daemon=True)
    try:
        server.start()
        client_thread.start()
        assert in_dispatch.wait(timeout=2.0)

        # Call stop() while drain_pending is actively running on main_thread.
        server.stop()
        # Release the in-flight handler; _enqueue_response must deliver/close directly.
        release_dispatch.set()
        client_thread.join(timeout=2.0)

        assert not client_thread.is_alive()
        assert float(client_result.get("elapsed", 99.0)) < 0.5
        ack = client_result.get("ack")
        assert isinstance(ack, dict) and ack.get("ok") is True
        with server._queue_lock:
            assert len(server._outbound) == 0
    finally:
        release_dispatch.set()
        server.stop()
        stop_main.set()
        main_thread.join(timeout=2.0)


def test_qt_control_socket_rejects_mismatched_peer_uid_before_sending_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control_file = tmp_path / "peercred-control.json"
    sock_path = qt_control_ipc.control_socket_path(str(control_file))
    if os.path.exists(sock_path):
        os.unlink(sock_path)

    received_bytes: list[bytes] = []
    accepted = threading.Event()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(2)

    def _accept_once() -> None:
        srv.settimeout(2.0)
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        accepted.set()
        with conn:
            conn.settimeout(0.5)
            try:
                data = conn.recv(4096)
            except OSError:
                data = b""
            if data:
                received_bytes.append(data)

    t = threading.Thread(target=_accept_once, daemon=True)
    t.start()
    try:
        monkeypatch.setattr(qt_control_ipc, "_verify_same_uid_peer", lambda _sock: False)
        res = qt_control_ipc.send_control_command_socket(
            str(control_file),
            {
                "request_id": "sec-1",
                "action": "load_stream",
                "stream": "https://secret.example/video?api_key=TOPSECRET",
            },
            timeout_sec=1.0,
        )
        assert res is None
        assert accepted.wait(timeout=1.0)
        t.join(timeout=2.0)
        # Client closed connection immediately on UID mismatch; zero bytes transmitted.
        assert received_bytes == []
    finally:
        srv.close()
        t.join(timeout=2.0)
        if os.path.exists(sock_path):
            os.unlink(sock_path)


# ---------------------------------------------------------------------------
# 4. routes/uploads.py queue transition containment via playback_service
# ---------------------------------------------------------------------------


def test_uploads_enqueue_delegates_to_playback_service_and_advances_queue_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_item_calls: list[dict] = []
    ui_events: list[dict[str, object]] = []
    toasts: list[tuple[object, str]] = []

    orig_queue_item = playback_service.queue_item

    def _spy_queue_item(item: dict):
        queue_item_calls.append(dict(item))
        return orig_queue_item(item)

    monkeypatch.setattr(playback_service, "queue_item", _spy_queue_item)
    monkeypatch.setattr(state, "persist_queue", lambda: True)
    monkeypatch.setattr(player, "prefetch_queue_item_stream", lambda _item: False)
    monkeypatch.setattr(player, "prime_mpv_up_next_from_queue", lambda force=False: False)
    monkeypatch.setattr(
        uploads_routes,
        "_smart_item_from_url",
        lambda url, lightweight=False: {"url": url, "title": "Uploaded Clip"},
    )
    monkeypatch.setattr(
        uploads_routes,
        "_push_queue_added_toast_async",
        lambda item, label: toasts.append((item, label)),
    )
    monkeypatch.setattr(
        uploads_routes,
        "_ui_event_push_queue",
        lambda action, **kw: ui_events.append({"action": action, **kw}),
    )

    monkeypatch.setattr(state, "QUEUE", state._RevisionedQueue())

    rev_before = state.queue_revision()
    resp = uploads_routes._enqueue_uploaded_media_url(
        "http://127.0.0.1:8787/media/uploads/u1/clip.mp4"
    )
    rev_after = state.queue_revision()

    assert len(queue_item_calls) == 1
    assert queue_item_calls[0]["url"] == "http://127.0.0.1:8787/media/uploads/u1/clip.mp4"
    assert rev_after > rev_before
    assert resp["status"] == "queued"
    assert resp["queue_length"] == 1
    assert len(toasts) == 1
    assert ui_events and ui_events[0]["action"] == "add"
    assert ui_events[0]["source"] == "ingest_media_enqueue"


# ---------------------------------------------------------------------------
# 5. CORE-1: mpv IPC framing with unsolicited async events & request_id
# ---------------------------------------------------------------------------


def test_mpv_ipc_request_ignores_unsolicited_events_and_matches_request_id(
    tmp_path: Path,
) -> None:
    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-ipc-events-one"))
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv.bind(sock_path)
    srv.listen(4)
    seen_requests: list[dict[str, object]] = []

    def _serve() -> None:
        srv.settimeout(2.0)
        for _ in range(2):
            conn, _ = srv.accept()
            with conn:
                raw = conn.recv(4096).decode("utf-8").strip()
                req = json.loads(raw)
                seen_requests.append(req)
                rid = req.get("request_id")
                lines = [
                    {"event": "file-loaded"},
                    {"event": "playback-restart"},
                    {"request_id": -999, "error": "success", "data": "wrong"},
                    {"request_id": rid, "error": "success", "data": False},
                ]
                conn.sendall(("".join(json.dumps(x) + "\n" for x in lines)).encode("utf-8"))

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        caller_payload = {"command": ["get_property", "pause"]}
        resp = mpv_ipc.mpv_ipc_request(sock_path, caller_payload, timeout=1.5, attempts=1)
        assert "request_id" not in caller_payload
        assert isinstance(seen_requests[0].get("request_id"), int)
        assert resp == {
            "request_id": seen_requests[0]["request_id"],
            "error": "success",
            "data": False,
        }

        explicit_payload = {"command": ["get_property", "pause"], "request_id": 4242}
        resp2 = mpv_ipc.mpv_ipc_request(sock_path, explicit_payload, timeout=1.5, attempts=1)
        assert seen_requests[1]["request_id"] == 4242
        assert resp2["request_id"] == 4242
        assert resp2["data"] is False
    finally:
        srv.close()
        t.join(timeout=2.0)
        if os.path.exists(sock_path):
            os.unlink(sock_path)


def test_mpv_ipc_request_many_ignores_events_and_reorders_by_request_id(
    tmp_path: Path,
) -> None:
    sock_path = qt_control_ipc.control_socket_path(str(tmp_path / "mpv-ipc-events-many"))
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
    srv.bind(sock_path)
    srv.listen(4)
    seen_batches: list[list[dict[str, object]]] = []

    def _serve() -> None:
        srv.settimeout(2.0)
        # Connection 1: unsolicited async events + out-of-order request_id replies.
        conn, _ = srv.accept()
        with conn:
            buf = b""
            while buf.count(b"\n") < 3:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            reqs = [json.loads(line) for line in buf.decode("utf-8").splitlines() if line.strip()]
            seen_batches.append(reqs)
            values = {"pause": False, "duration": 123.5, "eof-reached": True}
            replies = [
                {"event": "file-loaded"},
                {
                    "request_id": reqs[2]["request_id"],
                    "error": "success",
                    "data": values[reqs[2]["command"][1]],
                },
                {"event": "playback-restart"},
                {
                    "request_id": reqs[1]["request_id"],
                    "error": "success",
                    "data": values[reqs[1]["command"][1]],
                },
                {
                    "request_id": reqs[0]["request_id"],
                    "error": "success",
                    "data": values[reqs[0]["command"][1]],
                },
            ]
            conn.sendall(("".join(json.dumps(x) + "\n" for x in replies)).encode("utf-8"))

        # Connection 2: legacy mock server omitting request_id on non-event replies.
        conn2, _ = srv.accept()
        with conn2:
            buf = b""
            while buf.count(b"\n") < 2:
                chunk = conn2.recv(4096)
                if not chunk:
                    break
                buf += chunk
            replies2 = [
                {"event": "audio-reconfig"},
                {"error": "success", "data": 10.0},
                {"error": "success", "data": 200.0},
            ]
            conn2.sendall(("".join(json.dumps(x) + "\n" for x in replies2)).encode("utf-8"))

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        props = ["pause", "duration", "eof-reached"]
        payloads = [{"command": ["get_property", p]} for p in props]
        resps = mpv_ipc.mpv_ipc_request_many(sock_path, payloads, timeout=1.5, attempts=1)
        assert all("request_id" not in p for p in payloads)
        sent_ids = [r["request_id"] for r in seen_batches[0]]
        assert all(isinstance(i, int) for i in sent_ids)
        assert sent_ids[0] < sent_ids[1] < sent_ids[2]
        assert [r["data"] for r in resps] == [False, 123.5, True]

        # Fallback path when server omits request_id on non-event replies.
        fallback = mpv_ipc.mpv_ipc_request_many(
            sock_path,
            [{"command": ["get_property", "time-pos"]}, {"command": ["get_property", "duration"]}],
            timeout=1.5,
            attempts=1,
        )
        assert [r["data"] for r in fallback] == [10.0, 200.0]
    finally:
        srv.close()
        t.join(timeout=2.0)
        if os.path.exists(sock_path):
            os.unlink(sock_path)


# ---------------------------------------------------------------------------
# 6. CORE-3: cold-start start_mpv retains _ACTIVE_HTTP_HEADERS past stop_mpv
# ---------------------------------------------------------------------------


def test_start_mpv_retains_active_http_headers_after_stop_mpv_for_seamless_reset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ipc_file = tmp_path / "mpv.sock"
    ipc_file.write_text("", encoding="utf-8")
    mpv_commands: list[list[object]] = []

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(player, "IPC_PATH", str(ipc_file), raising=False)
    monkeypatch.setattr(player, "MPV_PROC", None, raising=False)
    monkeypatch.setattr(player, "QT_SHELL_PROC", None, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_HTTP_HEADERS", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_YTDL_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_LANG_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", False, raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "stop_splash_screen", lambda: None)
    monkeypatch.setattr(player, "_persist_runtime_volume_before_stop", lambda: None)
    monkeypatch.setattr(player, "_cleanup_ipc_socket", lambda: None)
    monkeypatch.setattr(player.os, "listdir", lambda _p: [])
    monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)
    monkeypatch.setattr(player.state, "get_settings", lambda: {"video_mode": "x11"})
    monkeypatch.setattr(player, "refresh_display_credentials", lambda env: dict(env))
    monkeypatch.setattr(player, "_build_mpv_args", lambda *_a, **_k: ["mpv", "--", "dummy"])
    monkeypatch.setattr(player, "_issue_dismiss_file", lambda owner: "/private/test-token")
    monkeypatch.setattr(player.subprocess, "Popen", lambda *_a, **_k: _FakeProc())
    monkeypatch.setattr(player, "wait_for_ipc_ready", lambda timeout=5.0: True)
    monkeypatch.setattr(player, "_apply_startup_mpv_runtime_settings", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "_recover_audio_output_if_needed", lambda *_a, **_k: None)
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")

    # Cold start with custom headers runs real stop_mpv(restart_splash=False) internally.
    player.start_mpv(
        "https://iptv.example/live.ts",
        http_headers={"User-Agent": "RelayIPTV/2.0", "Referer": "https://iptv.example/"},
    )
    assert player._ACTIVE_HTTP_HEADERS == {
        "User-Agent": "RelayIPTV/2.0",
        "Referer": "https://iptv.example/",
    }

    # Subsequent headerless seamless replace must actively clear User-Agent and Referer.
    monkeypatch.setattr(player, "_is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_command",
        lambda cmd: mpv_commands.append(list(cmd)) or {"error": "success"},
    )
    assert player._load_stream_in_existing_mpv("https://cdn.example/plain.mp4") is True
    assert ["set_property", "user-agent", ""] in mpv_commands
    assert ["set_property", "referrer", ""] in mpv_commands
    assert player._ACTIVE_HTTP_HEADERS == {}
