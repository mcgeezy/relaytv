# SPDX-License-Identifier: GPL-3.0-only
"""Unit tests for qt_shell_engine.py and Slice A Qt shell engine/GL/mailbox behavior."""

from __future__ import annotations

import ast
import ctypes
import json
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from relaytv_app import player, qt_shell_app, qt_shell_engine
from relaytv_app.qt_shell_engine import (
    CANONICAL_SNAPSHOT_KEYS,
    MPV_RENDER_UPDATE_FRAME,
    LibMpvEngine,
    QtRuntimeController,
    StagedMpvOptions,
    SubprocessMpvEngine,
    atomic_write_json,
    dedupe_mpv_args,
)

pytestmark = pytest.mark.native


class _MockMpvUnixServer:
    """Real AF_UNIX mock mpv IPC server supporting batched JSON commands and events."""

    def __init__(self, sock_path: Path, initial_props: dict[str, object] | None = None) -> None:
        self.sock_path = sock_path
        self.props: dict[str, object] = dict(initial_props or {})
        self.received_commands: list[list[object]] = []
        self.connection_count = 0
        self.emit_event_before_reply = False
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if sock_path.exists():
            sock_path.unlink()
        self._sock.bind(str(sock_path))
        self._sock.listen(8)
        self._sock.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.connection_count += 1
            with conn:
                conn.settimeout(0.2)
                buf = b""
                while not self._stop.is_set():
                    try:
                        chunk = conn.recv(65536)
                    except TimeoutError:
                        break
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if not line.strip():
                            continue
                        req = json.loads(line.decode("utf-8"))
                        cmd = list(req.get("command") or [])
                        rid = req.get("request_id")
                        self.received_commands.append(cmd)
                        if self.emit_event_before_reply:
                            ev = json.dumps({"event": "playback-restart"}).encode("utf-8") + b"\n"
                            conn.sendall(ev)
                        resp: dict[str, object] = {"error": "success"}
                        if rid is not None:
                            resp["request_id"] = rid
                        if cmd and cmd[0] == "get_property" and len(cmd) >= 2:
                            prop_name = str(cmd[1])
                            if prop_name in self.props:
                                resp["data"] = self.props[prop_name]
                            else:
                                resp["error"] = "property unavailable"
                        elif cmd and cmd[0] == "set_property" and len(cmd) >= 3:
                            self.props[str(cmd[1])] = cmd[2]
                        conn.sendall(
                            json.dumps(resp, ensure_ascii=True, separators=(",", ":")).encode(
                                "utf-8"
                            )
                            + b"\n"
                        )

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass
        self._thread.join(timeout=1.0)
        try:
            if self.sock_path.exists():
                self.sock_path.unlink()
        except Exception:
            pass


class _FakeRunningProc:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self.terminated = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.returncode = -9


def _extract_main_classes(*names: str) -> dict[str, ast.ClassDef]:
    widgets_path = Path(qt_shell_app.__file__).with_name("qt_shell_widgets.py")
    tree = ast.parse(widgets_path.read_text(encoding="utf-8"))
    found = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in set(names)
    }
    assert set(found) == set(names)
    return found


def test_subprocess_and_libmpv_snapshot_schema_and_type_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_path = tmp_path / "mpv.sock"
    sample_tracks = [
        {
            "type": "video",
            "id": 1,
            "src-id": 0,
            "ff-index": 0,
            "selected": True,
            "default": True,
        },
        {
            "type": "audio",
            "id": 2,
            "src-id": 1,
            "ff-index": 1,
            "lang": "jpn",
            "title": "Japanese Stereo",
            "selected": True,
            "default": False,
        },
    ]
    sample_cache = {"cache-duration": 14.5, "demuxer-cache-time": 55.0}
    server = _MockMpvUnixServer(
        sock_path,
        {
            "pause": False,
            "time-pos": 41.25,
            "duration": 120.5,
            "volume": 72.0,
            "mute": False,
            "core-idle": False,
            "eof-reached": False,
            "path": "https://cdn.example/video.m3u8",
            "current-vo": "gpu",
            "current-ao": "alsa",
            "aid": 2,
            "playlist-pos": 0,
            "playlist-count": 3,
            "demuxer-cache-state": sample_cache,
            "track-list": sample_tracks,
        },
    )
    try:
        sub_engine = SubprocessMpvEngine(
            wid=100,
            ipc_path=str(sock_path),
            proc=_FakeRunningProc(),
            snapshot_cache_ttl_sec=0.35,
            track_list_refresh_sec=5.0,
        )
        sub_snap = sub_engine.runtime_snapshot()
        assert sub_snap is not None

        lib_engine = LibMpvEngine(debug=False)
        lib_str_props = {
            "pause": "no",
            "time-pos": "41.25",
            "duration": "120.5",
            "volume": "72.0",
            "mute": "no",
            "core-idle": "no",
            "eof-reached": "no",
            "path": "https://cdn.example/video.m3u8",
            "current-vo": "gpu",
            "current-ao": "alsa",
            "aid": "2",
            "playlist-pos": "0",
            "playlist-count": "3",
        }
        lib_node_props = {
            "track-list": sample_tracks,
            "demuxer-cache-state": sample_cache,
        }
        monkeypatch.setattr(lib_engine, "_get_property_string", lambda k: lib_str_props.get(k))
        monkeypatch.setattr(lib_engine, "_get_property_node", lambda k: lib_node_props.get(k))
        lib_snap = lib_engine.runtime_snapshot()

        assert set(sub_snap.keys()) == set(CANONICAL_SNAPSHOT_KEYS)
        assert set(lib_snap.keys()) == set(CANONICAL_SNAPSHOT_KEYS)

        for key in CANONICAL_SNAPSHOT_KEYS:
            if key == "mpv_runtime_sample_detail":
                assert sub_snap[key] == "subprocess_runtime_ipc"
                assert lib_snap[key] == ""
                continue
            assert sub_snap[key] == lib_snap[key], f"mismatch on {key}"
            assert type(sub_snap[key]) is type(lib_snap[key]), f"type mismatch on {key}"

        # Track-list cache avoids re-fetching when path and aid are unchanged,
        # even when snapshot cache TTL is bypassed.
        track_queries_initial = sum(
            1 for cmd in server.received_commands if cmd == ["get_property", "track-list"]
        )
        assert track_queries_initial == 1

        # Within 0.35s TTL, snapshot returns cached result with zero socket hits.
        conns_before = server.connection_count
        cached_snap = sub_engine.runtime_snapshot()
        assert cached_snap == sub_snap
        assert server.connection_count == conns_before

        # Bypassing snapshot TTL still reuses cached track-list for same (path, aid).
        sub_engine.runtime_snapshot(max_age_sec=0.0)
        track_queries_after = sum(
            1 for cmd in server.received_commands if cmd == ["get_property", "track-list"]
        )
        assert track_queries_after == 1

        # Changing aid invalidates track-list cache and refreshes it.
        server.props["aid"] = 3
        sub_engine.runtime_snapshot(max_age_sec=0.0)
        track_queries_aid_changed = sum(
            1 for cmd in server.received_commands if cmd == ["get_property", "track-list"]
        )
        assert track_queries_aid_changed == 2

        # Control mutation invalidates the 0.35s snapshot cache immediately.
        server.emit_event_before_reply = True
        sub_engine.set_property("volume", 60.0)
        refreshed = sub_engine.runtime_snapshot()
        assert refreshed is not None
        assert refreshed["mpv_runtime_volume"] == 60.0

        # Real SubprocessMpvEngine snapshot satisfies player._audio_output_ready()
        # and active_audio_without_video detection (F1 revert proof).
        monkeypatch.setattr(player, "_qt_shell_runtime_preferred", lambda: True)
        monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
        monkeypatch.setattr(player, "_qt_shell_runtime_snapshot", lambda max_age_sec=1.5: sub_snap)
        assert player._audio_output_ready() is True

        # Simulate audio-only state (current-vo empty, current-ao populated):
        server.props["current-vo"] = ""
        audio_only_snap = sub_engine.runtime_snapshot(max_age_sec=0.0)
        assert audio_only_snap is not None
        monkeypatch.setattr(
            player, "_qt_shell_runtime_snapshot", lambda max_age_sec=1.0: audio_only_snap
        )
        monkeypatch.setattr(player.state, "SESSION_STATE", "playing", raising=False)
        monkeypatch.setattr(
            player.state,
            "NOW_PLAYING",
            {
                "url": "https://cdn.example/video.m3u8",
                "stream": "https://cdn.example/video.m3u8",
                "started": time.time() - 30.0,
            },
            raising=False,
        )
        monkeypatch.setattr(player, "_is_playing", lambda: True)
        monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
        monkeypatch.setenv("RELAYTV_QT_SHELL_VIDEO_GRACE_SEC", "0")
        assert (
            player._qt_shell_active_video_repair_reason(
                {"selected": True, "available": True, "freshness": "fresh", "alive": True}
            )
            == "active_audio_without_video"
        )
    finally:
        server.close()


def test_subprocess_engine_idle_option_staging_and_fast_fail(tmp_path: Path) -> None:
    missing_sock = tmp_path / "never-created.sock"
    engine = SubprocessMpvEngine(
        wid=101,
        ipc_path=str(missing_sock),
        staged=StagedMpvOptions(volume=80.0, mute=False),
        proc=None,
    )

    t0 = time.monotonic()
    engine.set_property("volume", 65)
    engine.set_property("mute", True)
    engine.set_property("audio-device", "alsa/hdmi")
    engine.set_property("alang", "de,en")
    engine.set_property("slang", "en")
    engine.set_property("user-agent", "IdleAgent/1.0")
    engine.set_property("referrer", "https://ref.example/")
    engine.set_property("ytdl-format", "best[height<=1080]")
    engine.set_property("ytdl-raw-options", "force-ipv4=")
    engine.set_property("log-file", str(tmp_path / "staged.log"))
    engine.command_list(["set_property", "volume", 55])
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"idle staging unexpectedly blocked: {elapsed_ms:.1f}ms"

    snap = engine.idle_snapshot()
    assert set(snap.keys()) == set(CANONICAL_SNAPSHOT_KEYS)
    assert snap["mpv_runtime_initialized"] is False
    assert snap["mpv_runtime_playback_active"] is False
    assert snap["mpv_runtime_stream_loaded"] is False
    assert snap["mpv_runtime_playback_started"] is False
    assert snap["mpv_runtime_core_idle"] is True
    assert snap["mpv_runtime_volume"] == 55.0
    assert snap["mpv_runtime_mute"] is True
    assert snap["mpv_runtime_sample_detail"] == "subprocess_runtime_idle"
    assert engine.runtime_snapshot() == snap

    # Non-stageable mutations fail fast in <50ms without blocking in wait_for_ipc.
    t1 = time.monotonic()
    with pytest.raises(RuntimeError, match="mpv_not_running"):
        engine.set_property("time-pos", 30.0)
    with pytest.raises(RuntimeError, match="mpv_not_running"):
        engine.command_list(["seek", 10.0, "relative"])
    with pytest.raises(RuntimeError, match="mpv_not_running"):
        engine.set_property("pause", True)
    fail_ms = (time.monotonic() - t1) * 1000.0
    assert fail_ms < 50.0, f"non-stageable idle error unexpectedly blocked: {fail_ms:.1f}ms"


def test_atomic_load_stream_options_on_subprocess_spawn_and_reuse(tmp_path: Path) -> None:
    sock_path = tmp_path / "spawn.sock"
    spawned_cmds: list[list[str]] = []
    server_holder: dict[str, _MockMpvUnixServer] = {}

    def _fake_popen(cmd: list[str], env: dict[str, str] | None = None):
        spawned_cmds.append(list(cmd))
        server_holder["srv"] = _MockMpvUnixServer(sock_path, {})
        return _FakeRunningProc()

    engine = SubprocessMpvEngine(
        wid=202,
        ipc_path=str(sock_path),
        staged=StagedMpvOptions(volume=80.0, ytdl_enabled=True),
        popen_factory=_fake_popen,
        spawn_settle_sec=0.0,
        log_file=str(tmp_path / "mpv.log"),
    )
    try:
        # 1. Cold spawn from idle with atomic options bundle.
        engine.load_stream(
            "https://iptv.example/channel.m3u8",
            audio="https://iptv.example/audio.m4a",
            start_pos=12.5,
            options={
                "user_agent": "RelayIPTV/2.0",
                "referrer": "https://portal.example/",
                "ytdl_format": "bestvideo+bestaudio",
                "ytdl_raw_options": "cookies=/tmp/c.txt",
                "audio_lang": "ja,en",
                "sub_lang": "en",
                "sub_off": False,
                "audio_device": "alsa/hdmi",
                "volume": 62.0,
            },
        )
        assert len(spawned_cmds) == 1
        cmd = spawned_cmds[0]
        assert "--user-agent=RelayIPTV/2.0" in cmd
        assert "--referrer=https://portal.example/" in cmd
        assert "--ytdl-format=bestvideo+bestaudio" in cmd
        assert "--ytdl-raw-options=cookies=/tmp/c.txt" in cmd
        assert "--alang=ja,en" in cmd
        assert "--sub-auto=fuzzy" in cmd
        assert "--slang=en" in cmd
        assert "--audio-device=alsa/hdmi" in cmd
        assert "--volume=62" in cmd

        srv = server_holder["srv"]

        # 2. Reuse running mpv with sub_off=True and updated headers in one batch.
        conns_before = srv.connection_count
        engine.load_stream(
            "https://vod.example/movie.mp4",
            options={
                "user_agent": "",
                "referrer": "",
                "audio_lang": "es",
                "sub_off": True,
                "volume": 45.0,
            },
        )
        assert srv.connection_count == conns_before + 1
        assert ["set_property", "user-agent", ""] in srv.received_commands
        assert ["set_property", "referrer", ""] in srv.received_commands
        assert ["set_property", "alang", "es"] in srv.received_commands
        assert ["set_property", "sub-auto", "no"] in srv.received_commands
        assert ["set_property", "slang", ""] in srv.received_commands
        assert ["set_property", "sid", "no"] in srv.received_commands
        assert ["set_property", "volume", 45.0] in srv.received_commands
        assert srv.received_commands[-1] == ["loadfile", "https://vod.example/movie.mp4", "replace"]

        # 3. Re-enable subtitles with a specific language after forced off -> sid="auto".
        srv.received_commands.clear()
        engine.load_stream(
            "https://vod.example/ep2.mp4",
            options={"sub_off": False, "sub_lang": "fr"},
        )
        assert ["set_property", "sub-auto", "fuzzy"] in srv.received_commands
        assert ["set_property", "slang", "fr"] in srv.received_commands
        assert ["set_property", "sid", "auto"] in srv.received_commands

        # 4. Force off again, then clear sub_lang with sub_off=False -> sub-auto="exact", sid="auto".
        engine.load_stream("https://vod.example/ep3.mp4", options={"sub_off": True})
        srv.received_commands.clear()
        engine.load_stream(
            "https://vod.example/ep4.mp4",
            options={"sub_off": False, "sub_lang": ""},
        )
        assert ["set_property", "slang", ""] in srv.received_commands
        assert ["set_property", "sub-auto", "exact"] in srv.received_commands
        assert ["set_property", "sid", "auto"] in srv.received_commands
    finally:
        if "srv" in server_holder:
            server_holder["srv"].close()

    # 5. Cold spawn with sub_off=True passes --sub-auto=no and --sid=no (no --slang).
    sock_path2 = tmp_path / "spawn2.sock"
    spawned_sub_off: list[list[str]] = []

    def _fake_popen2(cmd: list[str], env: dict[str, str] | None = None):
        spawned_sub_off.append(list(cmd))
        sock_path2.write_text("", encoding="utf-8")
        return _FakeRunningProc()

    engine2 = SubprocessMpvEngine(
        wid=203,
        ipc_path=str(sock_path2),
        staged=StagedMpvOptions(sub_lang="en"),
        popen_factory=_fake_popen2,
        spawn_settle_sec=0.0,
        log_file=str(tmp_path / "mpv2.log"),
    )
    engine2.load_stream("https://vod.example/nosub.mp4", options={"sub_off": True})
    assert "--sub-auto=no" in spawned_sub_off[0]
    assert "--sid=no" in spawned_sub_off[0]
    assert not any(tok.startswith("--slang=") for tok in spawned_sub_off[0])


def test_atomic_load_stream_options_on_libmpv_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = LibMpvEngine(debug=False)
    events: list[tuple[str, object]] = []

    orig_set_property = engine.set_property

    def _rec_set(name: str, value: object) -> None:
        events.append(("set_property", (name, value)))
        # Keep _sub_forced_off tracking active by calling real helper logic via _command stub.
        orig_set_property(name, value)

    monkeypatch.setattr(engine, "_command", lambda *parts: events.append(("cmd", parts)))
    monkeypatch.setattr(engine, "set_property", _rec_set)

    engine.load_stream(
        "https://cdn.example/clip.m3u8",
        audio="https://cdn.example/clip.m4a",
        start_pos=5.0,
        options={
            "user_agent": "LibAgent/1.0",
            "referrer": "https://site.example/",
            "ytdl_format": "best",
            "ytdl_raw_options": "geo-bypass=",
            "audio_lang": "en,ja",
            "sub_off": True,
            "audio_device": "pulse/hdmi",
            "volume": 70.0,
        },
    )

    set_calls = [val for kind, val in events if kind == "set_property"]
    load_calls = [val for kind, val in events if kind == "cmd" and val[0] == "loadfile"]
    assert ("user-agent", "LibAgent/1.0") in set_calls
    assert ("referrer", "https://site.example/") in set_calls
    assert ("ytdl-format", "best") in set_calls
    assert ("ytdl-raw-options", "geo-bypass=") in set_calls
    assert ("alang", "en,ja") in set_calls
    assert ("sub-auto", "no") in set_calls
    assert ("slang", "") in set_calls
    assert ("sid", "no") in set_calls
    assert ("audio-device", "pulse/hdmi") in set_calls
    assert ("volume", 70.0) in set_calls
    assert load_calls[-1][0] == "loadfile"
    assert load_calls[-1][1] == "https://cdn.example/clip.m3u8"
    # Options were applied BEFORE loadfile.
    last_set_idx = max(idx for idx, (kind, _) in enumerate(events) if kind == "set_property")
    load_idx = next(idx for idx, (kind, val) in enumerate(events) if kind == "cmd" and val[0] == "loadfile")
    assert last_set_idx < load_idx

    # Follow-up with sub_off=False + sub_lang="de" restores sid="auto".
    events.clear()
    engine.load_stream("https://cdn.example/clip2.mp4", options={"sub_off": False, "sub_lang": "de"})
    set_calls2 = [val for kind, val in events if kind == "set_property"]
    assert set_calls2 == [("sub-auto", "fuzzy"), ("slang", "de"), ("sid", "auto")]

    # Force off again, then sub_off=False + sub_lang="" restores sub-auto="exact" & sid="auto".
    engine.load_stream("https://cdn.example/clip3.mp4", options={"sub_off": True})
    events.clear()
    engine.load_stream("https://cdn.example/clip4.mp4", options={"sub_off": False, "sub_lang": ""})
    set_calls3 = [val for kind, val in events if kind == "set_property"]
    assert set_calls3 == [("slang", ""), ("sub-auto", "exact"), ("sid", "auto")]


def test_runtime_controller_request_id_dedupe_survives_backward_ntp_clock_step(
    tmp_path: Path,
) -> None:
    control_file = tmp_path / "control.json"
    loaded_callbacks: list[str] = []
    engine = SubprocessMpvEngine(
        wid=1,
        ipc_path=str(tmp_path / "idle.sock"),
        staged=StagedMpvOptions(volume=50.0),
        proc=None,
    )
    controller = QtRuntimeController(
        control_file=str(control_file),
        engine=engine,
        on_stream_loaded=lambda: loaded_callbacks.append("loaded"),
    )

    # Command 1 at a future wall-clock timestamp.
    atomic_write_json(
        str(control_file),
        {
            "action": "set_property",
            "name": "volume",
            "value": 60,
            "ts": 2_000_000_000.0,
            "request_id": "req-future-1",
        },
    )
    assert controller.handle_control_file() is True
    assert controller.control_state["last_ok"] is True
    assert controller.control_state["last_request_id"] == "req-future-1"
    assert engine.staged.volume == 60.0

    # Duplicate read of same request_id is ignored.
    assert controller.handle_control_file() is False

    # Backward NTP step by > 3600s with a new request_id MUST still execute!
    atomic_write_json(
        str(control_file),
        {
            "action": "set_property",
            "name": "volume",
            "value": 85,
            "ts": 1_999_990_000.0,
            "request_id": "req-stepped-back-2",
        },
    )
    assert controller.handle_control_file() is True
    assert controller.control_state["last_ok"] is True
    assert controller.control_state["last_request_id"] == "req-stepped-back-2"
    assert engine.staged.volume == 85.0

    # Legacy payload without request_id falls back to ts monotonicity.
    atomic_write_json(
        str(control_file),
        {"action": "set_property", "name": "volume", "value": 10, "ts": 1_999_990_000.0},
    )
    assert controller.handle_control_file() is False
    assert engine.staged.volume == 85.0

    atomic_write_json(
        str(control_file),
        {"action": "set_property", "name": "volume", "value": 77, "ts": 1_999_990_005.0},
    )
    assert controller.handle_control_file() is True
    assert engine.staged.volume == 77.0


def test_runtime_controller_invokes_on_stream_loaded_for_both_engines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_engine = LibMpvEngine(debug=False)
    monkeypatch.setattr(lib_engine, "_command", lambda *_a: None)
    lib_loaded: list[str] = []
    lib_ctrl = QtRuntimeController(
        control_file=str(tmp_path / "lib.json"),
        engine=lib_engine,
        on_stream_loaded=lambda: lib_loaded.append("lib"),
    )
    assert (
        lib_ctrl.handle_control_payload(
            {
                "action": "load_stream",
                "stream": "https://example.com/a.mp4",
                "request_id": "load-lib-1",
                "ts": 100.0,
            }
        )
        is True
    )
    assert lib_ctrl.control_state["last_ok"] is True
    assert lib_loaded == ["lib"]

    sock_path = tmp_path / "sub.sock"
    srv = _MockMpvUnixServer(sock_path, {})
    try:
        sub_engine = SubprocessMpvEngine(
            wid=1,
            ipc_path=str(sock_path),
            proc=_FakeRunningProc(),
        )
        sub_loaded: list[str] = []
        sub_ctrl = QtRuntimeController(
            control_file=str(tmp_path / "sub.json"),
            engine=sub_engine,
            on_stream_loaded=lambda: sub_loaded.append("sub"),
        )
        assert (
            sub_ctrl.handle_control_payload(
                {
                    "action": "load_stream",
                    "stream": "https://example.com/b.mp4",
                    "request_id": "load-sub-1",
                    "ts": 100.0,
                }
            )
            is True
        )
        assert sub_ctrl.control_state["last_ok"] is True
        assert sub_loaded == ["sub"]
    finally:
        srv.close()


def test_operator_extra_args_override_singleton_defaults_and_deduplicate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MPV_LOG_FILE", str(tmp_path / "mpv.log"))
    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.setenv(
        "RELAYTV_QT_SHELL_MPV_ARGS",
        "--volume=35 --osd-level=1 --ytdl=no --ytdl-raw-options=foo=bar --volume=42",
    )

    args = qt_shell_app._build_mpv_args(
        "https://example.com/video.mp4",
        wid=123,
        volume=80.0,
        ytdl_enabled=True,
        ytdl_raw_options="old=1",
    )

    assert "--volume=42" in args
    assert "--volume=35" not in args
    assert "--volume=80" not in args
    assert "--osd-level=1" in args
    assert "--osd-level=0" not in args
    assert "--ytdl=no" in args
    assert "--ytdl=yes" not in args
    assert "--ytdl-raw-options=foo=bar" in args
    assert "--ytdl-raw-options=old=1" not in args

    # Direct dedupe check for --no-ytdl negating --ytdl=yes
    deduped = dedupe_mpv_args(["mpv", "--ytdl=yes", "--osc=no"], ["--no-ytdl", "--osc=yes"])
    assert "--ytdl=yes" not in deduped
    assert "--no-ytdl" in deduped
    assert "--osc=no" not in deduped
    assert "--osc=yes" in deduped


def test_libmpv_start_truncates_oversized_log_before_opening(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    oversized_log = tmp_path / "libmpv-big.log"
    oversized_log.write_bytes(b"z" * (qt_shell_app._MPV_LOG_MAX_BYTES + 100))
    monkeypatch.setenv("MPV_LOG_FILE", str(oversized_log))
    monkeypatch.delenv("RELAYTV_QT_SHELL_MPV_ARGS", raising=False)
    monkeypatch.delenv("MPV_ARGS", raising=False)

    class _FakeLib:
        @staticmethod
        def mpv_create() -> int:
            return 99

        @staticmethod
        def mpv_initialize(_h) -> int:
            return 0

    opts: list[tuple[str, str]] = []
    lib_player = qt_shell_app._QtLibMpvPlayer(debug=False)
    lib_player._lib = _FakeLib()
    monkeypatch.setattr(lib_player, "_bind_api", lambda: None)
    monkeypatch.setattr(lib_player, "_set_opt", lambda k, v: opts.append((k, v)))
    monkeypatch.setattr(lib_player, "_set_opt_best_effort", lambda k, v: opts.append((k, v)))

    lib_player.start(
        stream="https://example.com/v.mp4",
        audio=None,
        start_pos=None,
        ipc_path=None,
        audio_device=None,
        sub_lang=None,
        volume=80.0,
        ytdl_enabled=False,
        ytdl_path=None,
        ytdl_format=None,
        ytdl_raw_options=None,
        user_agent=None,
        referrer=None,
    )

    assert ("log-file", str(oversized_log)) in opts
    assert oversized_log.exists()
    assert oversized_log.stat().st_size == 0


def test_libmpv_render_context_update_callback_and_gl_widget_coalescing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. LibMpvEngine registers a real ctypes update callback and poll_render_update works.
    registered: dict[str, object] = {}
    update_mask = {"val": MPV_RENDER_UPDATE_FRAME}

    class _FakeRenderLib:
        def mpv_render_context_create(self, out_ctx_ptr, _handle, _params) -> int:
            out_ctx_ptr._obj.value = 777
            return 0

        def mpv_render_context_set_update_callback(self, ctx, cb, _cb_ctx) -> None:
            registered["ctx"] = ctx
            registered["cb"] = cb

        def mpv_render_context_update(self, _ctx) -> int:
            return update_mask["val"]

        def mpv_render_context_render(self, _ctx, _params) -> None:
            registered["rendered"] = int(registered.get("rendered") or 0) + 1

        def mpv_render_context_free(self, _ctx) -> None:
            pass

        def mpv_terminate_destroy(self, _h) -> None:
            pass

    engine = LibMpvEngine(debug=False)
    engine._lib = _FakeRenderLib()
    engine._handle = ctypes.c_void_p(123)

    woke = threading.Event()
    wake_count = {"n": 0}

    def _on_frame() -> None:
        wake_count["n"] += 1
        woke.set()

    engine.init_render_context(lambda _name: 0x1000, on_frame_ready=_on_frame)
    assert engine.render_context_ready() is True
    assert engine.has_update_callback() is True
    assert engine._update_cb is not None
    assert registered["cb"] is engine._update_cb
    assert engine.poll_render_update() == MPV_RENDER_UPDATE_FRAME

    # Simulate libmpv calling the C update callback from a background thread.
    t = threading.Thread(target=lambda: engine._update_cb(None))
    t.start()
    t.join(timeout=1.0)
    assert woke.is_set()
    assert wake_count["n"] == 1

    # 2. Verify _LibMpvVideoWidget coalescing & 0 Hz idle quiescence via AST + Qt stubs.
    classes = _extract_main_classes("_LibMpvFrameBridge", "_LibMpvVideoWidget")

    class _FakeBoundSignal:
        def __init__(self) -> None:
            self.slots: list[tuple[object, object]] = []
            self.queued: list[object] = []

        def connect(self, slot, conn_type=None) -> None:
            self.slots.append((slot, conn_type))

        def emit(self) -> None:
            for slot, _ct in self.slots:
                self.queued.append(slot)

        def drain(self) -> None:
            pending = list(self.queued)
            self.queued.clear()
            for slot in pending:
                slot()

    class _FakeSignalDescriptor:
        def __set_name__(self, owner, name) -> None:
            self.attr = f"_sig_{name}"

        def __get__(self, obj, objtype=None):
            if obj is None:
                return self
            sig = getattr(obj, self.attr, None)
            if sig is None:
                sig = _FakeBoundSignal()
                setattr(obj, self.attr, sig)
            return sig

    class _FakeTimer:
        def __init__(self, _parent=None) -> None:
            self.interval = 0
            self.started = False
            self.timeout = _FakeBoundSignal()

        def setInterval(self, ms: int) -> None:  # noqa: N802
            self.interval = ms

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.started = False

    class _FakeGLFunctions:
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        def glViewport(self, *a) -> None:  # noqa: N802
            self.calls.append(("viewport", *a))

        def glClearColor(self, *a) -> None:  # noqa: N802
            self.calls.append(("clear_color", *a))

        def glClear(self, mask: int) -> None:  # noqa: N802
            self.calls.append(("clear", mask))

    gl_funcs = _FakeGLFunctions()

    class _FakeGLContext:
        @staticmethod
        def currentContext():  # noqa: N802
            return SimpleNamespace(functions=lambda: gl_funcs, getProcAddress=lambda _n: 0x2000)

    class _FakeGLWidget:
        def __init__(self, _parent=None) -> None:
            self.updates = 0

        def setObjectName(self, _name: str) -> None:  # noqa: N802
            pass

        def setStyleSheet(self, _css: str) -> None:  # noqa: N802
            pass

        def update(self) -> None:
            self.updates += 1

        def width(self) -> int:
            return 1920

        def height(self) -> int:
            return 1080

        def defaultFramebufferObject(self) -> int:  # noqa: N802
            return 7

        def closeEvent(self, _event) -> None:  # noqa: N802
            pass

    class _FakeQObject:
        def __init__(self, _parent=None) -> None:
            pass

    ns = dict(qt_shell_app.__dict__)
    ns.update(
        {
            "ctypes": ctypes,
            "QObject": _FakeQObject,
            "Signal": _FakeSignalDescriptor,
            "QOpenGLWidget": _FakeGLWidget,
            "QOpenGLContext": _FakeGLContext,
            "QTimer": _FakeTimer,
            "Qt": SimpleNamespace(QueuedConnection="QUEUED"),
        }
    )
    mod = ast.Module(
        body=[classes["_LibMpvFrameBridge"], classes["_LibMpvVideoWidget"]],
        type_ignores=[],
    )
    exec(compile(mod, "<libmpv_widget>", "exec"), ns)
    WidgetCls = ns["_LibMpvVideoWidget"]

    # Case A: Default (no RELAYTV_QT_LIBMPV_FRAME_MS), callback supported -> 0 Hz idle timer!
    monkeypatch.delenv("RELAYTV_QT_LIBMPV_FRAME_MS", raising=False)
    fake_player = SimpleNamespace(
        init_calls=[],
        render_calls=[],
        _has_cb=True,
        _ready=True,
    )
    fake_player.init_render_context = lambda gpa, on_frame_ready=None: fake_player.init_calls.append(
        on_frame_ready
    )
    fake_player.has_update_callback = lambda: fake_player._has_cb
    fake_player.render_context_ready = lambda: fake_player._ready
    fake_player.render = lambda **kw: fake_player.render_calls.append(kw)

    widget = WidgetCls(None, fake_player)
    assert widget._render_timer.started is False
    widget.initializeGL()
    assert widget._render_timer.started is False
    assert callable(fake_player.init_calls[0])

    # Coalescing: 5 rapid background callbacks produce 1 queued signal and 1 self.update().
    cb = fake_player.init_calls[0]
    for _ in range(5):
        cb()
    assert len(widget._frame_bridge.frame_ready.queued) == 1
    assert widget.updates == 0
    widget._frame_bridge.frame_ready.drain()
    assert widget.updates == 1

    # After GUI slot ran, a new frame callback schedules another single update.
    cb()
    cb()
    assert len(widget._frame_bridge.frame_ready.queued) == 1
    widget._frame_bridge.frame_ready.drain()
    assert widget.updates == 2

    # paintGL clears to opaque black and renders when context is ready.
    widget.paintGL()
    assert ("clear_color", 0.0, 0.0, 0.0, 1.0) in gl_funcs.calls
    assert ("clear", 0x00004000) in gl_funcs.calls
    assert fake_player.render_calls == [{"fbo": 7, "width": 1920, "height": 1080}]

    # Case B: Missing update callback on legacy libmpv starts fallback timer.
    fake_player._has_cb = False
    widget_legacy = WidgetCls(None, fake_player)
    assert widget_legacy._render_timer.started is False
    widget_legacy.initializeGL()
    assert widget_legacy._render_timer.started is True

    # Case C: Explicit RELAYTV_QT_LIBMPV_FRAME_MS operator override starts timer.
    monkeypatch.setenv("RELAYTV_QT_LIBMPV_FRAME_MS", "20")
    widget_override = WidgetCls(None, fake_player)
    assert widget_override._render_timer.started is True
    assert widget_override._render_timer.interval == 20


def test_native_toast_ssrf_defense_and_native_idle_host_urls_and_log_demotion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    classes = _extract_main_classes("_NativeToastLayer", "_NativeIdleLayer")

    class _FakeSignal:
        def connect(self, _cb) -> None:
            pass

    class _FakeTimer:
        def __init__(self, *_a, **_kw) -> None:
            self.timeout = _FakeSignal()

        def setInterval(self, _ms: int) -> None:  # noqa: N802
            pass

        def setSingleShot(self, _single: bool) -> None:  # noqa: N802
            pass

        def start(self, *_a) -> None:
            pass

        def stop(self) -> None:
            pass

        @staticmethod
        def singleShot(_ms: int, _cb) -> None:  # noqa: N802
            pass

    class _FakeLayout:
        def __init__(self, parent=None) -> None:
            if parent is not None:
                parent._own_layout = self

        def setContentsMargins(self, *_a) -> None:  # noqa: N802
            pass

        def setSpacing(self, *_a) -> None:  # noqa: N802
            pass

        def setAlignment(self, *_a) -> None:  # noqa: N802
            pass

        def addStretch(self, *_a) -> None:  # noqa: N802
            pass

        def addSpacing(self, *_a) -> None:  # noqa: N802
            pass

        def addWidget(self, *_a) -> None:  # noqa: N802
            pass

        def addLayout(self, *_a) -> None:  # noqa: N802
            pass

        def activate(self) -> None:
            pass

    class _FakeWidget:
        def __init__(self, *_a) -> None:
            self._own_layout = _FakeLayout()
            self.visible = False
            self.text = ""

        def __getattr__(self, _name: str):
            return lambda *_a, **_kw: None

        def layout(self):
            return self._own_layout

        def setText(self, text: str) -> None:  # noqa: N802
            self.text = str(text)

        def setVisible(self, vis: bool) -> None:  # noqa: N802
            self.visible = bool(vis)

        def isVisible(self) -> bool:  # noqa: N802
            return self.visible

    class _FakePixmap:
        def __init__(self, *_a) -> None:
            pass

        def fill(self, *_a) -> None:
            pass

        def isNull(self) -> bool:  # noqa: N802
            return True

    class _FakePainter:
        Antialiasing = 1

        def __init__(self, *_a) -> None:
            pass

        def setRenderHint(self, *_a) -> None:  # noqa: N802
            pass

        def fillRect(self, *_a) -> None:  # noqa: N802
            pass

        def end(self) -> None:
            pass

    info_logs: list[str] = []
    ns = dict(qt_shell_app.__dict__)
    ns.update(
        {
            "_eprint": lambda *a: info_logs.append(" ".join(str(p) for p in a)),
            "QWidget": _FakeWidget,
            "QFrame": _FakeWidget,
            "QLabel": _FakeWidget,
            "QVBoxLayout": _FakeLayout,
            "QHBoxLayout": _FakeLayout,
            "QSizePolicy": SimpleNamespace(
                Maximum=1, MinimumExpanding=2, Fixed=3, Expanding=4, Preferred=5
            ),
            "QNetworkAccessManager": lambda *_a: SimpleNamespace(get=lambda *_ga: SimpleNamespace(finished=_FakeSignal())),
            "QNetworkRequest": lambda u: u,
            "QUrl": lambda s: s,
            "QTimer": _FakeTimer,
            "QPixmap": _FakePixmap,
            "QPainter": _FakePainter,
            "Qt": SimpleNamespace(
                WA_TranslucentBackground=1,
                WA_TransparentForMouseEvents=2,
                LeftToRight=0,
                RightToLeft=1,
                AlignTop=1,
                AlignBottom=2,
                AlignLeft=4,
                AlignRight=8,
                AlignHCenter=16,
                AlignVCenter=32,
                AlignCenter=48,
                AlignLeading=64,
                KeepAspectRatio=1,
                SmoothTransformation=1,
                white=1,
                black=2,
            ),
        }
    )
    mod = ast.Module(
        body=[classes["_NativeToastLayer"], classes["_NativeIdleLayer"]],
        type_ignores=[],
    )
    exec(compile(mod, "<native_layers>", "exec"), ns)

    toast = ns["_NativeToastLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    assert toast._sanitize_image_url("data:image/png;base64,AAA") == "data:image/png;base64,AAA"
    assert toast._sanitize_image_url("/thumbs/abc.jpg") == "http://127.0.0.1:8787/thumbs/abc.jpg"
    assert (
        toast._sanitize_image_url("http://127.0.0.1:8787/thumbs/abc.jpg")
        == "http://127.0.0.1:8787/thumbs/abc.jpg"
    )
    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:9999/secret.png",
        "https://127.0.0.1:8787/thumbs/abc.jpg",
        "https://evil.example/img.png",
        "//evil.example/img.png",
        "file:///etc/passwd",
        "http://user:pass@127.0.0.1:8787/thumbs/abc.jpg",
    ):
        assert toast._sanitize_image_url(blocked) == "", f"expected rejection for {blocked}"

    # _NativeIdleLayer._refresh_qr requests /x11/host_urls first, honoring RELAYTV_PUBLIC_URL,
    # and falls back to _derive_native_idle_public_ui_url only when empty.
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    requested_paths: list[tuple[str, object]] = []
    idle._request_json = lambda path, cb: requested_paths.append((path, cb))
    monkeypatch.setattr(
        qt_shell_app,
        "_derive_native_idle_public_ui_url",
        lambda _url: "http://192.168.1.50:8787/ui",
    )
    ns["_derive_native_idle_public_ui_url"] = lambda _url: "http://192.168.1.50:8787/ui"

    idle._refresh_qr()
    assert [p for p, _ in requested_paths] == ["/settings", "/x11/host_urls"]
    host_cb = requested_paths[1][1]
    host_cb({"public_urls": ["https://tv.custom.example/ui"]})
    assert idle._qr_target_url == "https://tv.custom.example/ui"

    # When /x11/host_urls returns empty/None, fallback to derived local IP URL.
    host_cb(None)
    assert idle._qr_target_url == "http://192.168.1.50:8787/ui"

    # Repeating identical settings/host_urls refreshes does NOT spam INFO logs.
    info_logs.clear()
    idle._apply_settings({"device_name": "Living Room", "idle_qr_enabled": True, "idle_qr_size": 168})
    idle._apply_host_urls({"public_urls": ["https://tv.custom.example/ui"]})
    first_count = len(info_logs)
    assert first_count > 0

    info_logs.clear()
    idle._apply_settings({"device_name": "Living Room", "idle_qr_enabled": True, "idle_qr_size": 168})
    idle._apply_host_urls({"public_urls": ["https://tv.custom.example/ui"]})
    assert info_logs == []


def test_qt_shell_app_wires_qfilesystemwatcher_and_last_recycle_ts() -> None:
    src = Path(qt_shell_app.__file__).read_text(encoding="utf-8")
    assert "QFileSystemWatcher" in src
    assert "control_watcher.directoryChanged.connect(" in src
    assert "control_watcher.fileChanged.connect(" in src
    assert '"qt_overlay_last_recycle_ts": float(overlay_health.get("last_recycle_ts") or 0.0)' in src

    # Guardrail: qt_shell_engine.py must stay pure & env-agnostic.
    engine_src = Path(qt_shell_engine.__file__).read_text(encoding="utf-8")
    tree = ast.parse(engine_src)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_modules.add(node.module)
            for alias in node.names:
                imported_modules.add(alias.name)
    for forbidden in ("PySide6", "config", "state", "routes"):
        assert all(
            mod != forbidden and not mod.startswith(f"{forbidden}.") for mod in imported_modules
        ), f"forbidden import {forbidden} in qt_shell_engine.py: {imported_modules}"
    assert "os.getenv" not in engine_src


def test_qt_runtime_controller_blocks_reentrant_cold_start_and_skips_unchanged_stat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ipc_sock = tmp_path / "mpv-reentrant.sock"
    control_file = tmp_path / "control.json"
    popen_cmds: list[list[str]] = []
    reentrant_results: list[tuple[bool, str]] = []
    server_holder: list[_MockMpvUnixServer] = []
    event_ticks = {"n": 0}

    controller_ref: list[QtRuntimeController] = []

    def _on_process_events() -> None:
        event_ticks["n"] += 1
        # Simulate Qt heartbeat / QFileSystemWatcher firing during wait_for_ipc()
        # before the outer load_stream has finished.
        nested_ok = controller_ref[0].handle_control_file()
        reentrant_results.append(
            (nested_ok, str(controller_ref[0].control_state.get("last_request_id") or ""))
        )
        if event_ticks["n"] == 2 and not server_holder:
            server_holder.append(_MockMpvUnixServer(ipc_sock, {"pause": False}))

    engine = SubprocessMpvEngine(
        wid=77,
        ipc_path=str(ipc_sock),
        popen_factory=lambda cmd, env=None: (popen_cmds.append(list(cmd)) or _FakeRunningProc(5150)),
        spawn_settle_sec=0.0,
        on_process_events=_on_process_events,
    )
    controller = QtRuntimeController(control_file=str(control_file), engine=engine)
    controller_ref.append(controller)

    try:
        atomic_write_json(
            str(control_file),
            {
                "action": "load_stream",
                "stream": "https://example.com/live.m3u8",
                "request_id": "req-cold-1",
                "ts": 100.0,
            },
        )
        assert controller.handle_control_file() is True
        assert controller.control_state["last_ok"] is True
        assert controller.control_state["last_request_id"] == "req-cold-1"
        assert len(popen_cmds) == 1
        assert server_holder, "expected delayed IPC server creation during wait_for_ipc"
        # Nested re-entrant calls must be suppressed and must not publish last_request_id early.
        assert reentrant_results and all(res == (False, "") for res in reentrant_results)
        assert server_holder[0].received_commands == []

        # Subsequent directoryChanged / heartbeat ticks on an unchanged control file skip open().
        open_calls: list[str] = []
        real_open = open

        def _counting_open(file, *args, **kwargs):
            open_calls.append(str(file))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _counting_open)
        assert controller.handle_control_file() is False
        assert open_calls == []
    finally:
        for srv in server_holder:
            srv.close()


def test_subprocess_engine_load_stream_fails_when_batched_set_property_fails(
    tmp_path: Path,
) -> None:
    ipc_sock = tmp_path / "mpv-batch-err.sock"
    server = _MockMpvUnixServer(ipc_sock, {"pause": False})
    orig_serve = server._serve
    assert callable(orig_serve)

    engine = SubprocessMpvEngine(
        wid=88,
        ipc_path=str(ipc_sock),
        proc=_FakeRunningProc(6161),
        spawn_settle_sec=0.0,
    )
    try:
        engine.ipc_batch_commands = lambda cmds, **kw: [  # type: ignore[method-assign]
            {"error": "property unavailable", "request_id": 0},
            {"error": "success", "request_id": 1},
        ]
        with pytest.raises(RuntimeError, match="property unavailable"):
            engine.load_stream(
                "https://example.com/v.mp4",
                options={"ytdl_format": "bestvideo+bestaudio"},
            )
    finally:
        server.close()
