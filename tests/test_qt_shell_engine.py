# SPDX-License-Identifier: GPL-3.0-only
"""Unit tests for qt_shell_engine.py and Slice A Qt shell engine/GL/mailbox behavior."""

from __future__ import annotations

import ast
import ctypes
import gc
import json
import locale
from contextlib import nullcontext
import os
from pathlib import Path
import select
import signal
import socket
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
import weakref

import pytest

import relaytv_app
from relaytv_app import overlay_app, player, qt_shell_app, qt_shell_engine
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
            "codec": "aac",
            "forced": False,
            "external": True,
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
            "sid": 3,
            "sub-visibility": False,
            "seekable": True,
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
            "sid": "3",
            "sub-visibility": "no",
            "seekable": "yes",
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

        assert sub_snap["mpv_runtime_sid"] == 3
        assert sub_snap["mpv_runtime_sub_visibility"] is False
        assert sub_snap["mpv_runtime_seekable"] is True
        assert sub_snap["mpv_runtime_track_list"] == sample_tracks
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

        # Unavailable, disabled and active are distinct even while the path stays put.
        for sid in (False, "no", None, 4):
            server.props["sid"] = sid
            server.props["track-list"] = [*sample_tracks, {"type": "sub", "id": 4, "selected": sid == 4}]
            before = server.received_commands.count(["get_property", "track-list"])
            snap = sub_engine.runtime_snapshot(max_age_sec=0.0)
            assert snap["mpv_runtime_sid"] == sid
            assert server.received_commands.count(["get_property", "track-list"]) > before
        for key, val in (("sid", 4), ("aid", 3), ("sub-auto", "no"), ("sub-visibility", True)):
            before = server.received_commands.count(["get_property", "track-list"])
            sub_engine.set_property(key, val)
            sub_engine.runtime_snapshot()
            assert server.received_commands.count(["get_property", "track-list"]) > before
        lib_str_props["sid"] = "no"
        lib_node_props["track-list"] = [{"type": "sub", "id": 5}]
        changed = lib_engine.runtime_snapshot()
        assert changed["mpv_runtime_sid"] == "no"
        assert changed["mpv_runtime_track_list"] == lib_node_props["track-list"]
        lib_str_props["playlist-pos"] = "1"
        lib_node_props["track-list"] = sample_tracks
        assert lib_engine.runtime_snapshot()["mpv_runtime_track_list"] == sample_tracks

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
        assert srv.received_commands[-2:] == [
            ["loadfile", "https://vod.example/movie.mp4", "replace"],
            ["set_property", "pause", False],
        ]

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
    # Options were applied BEFORE loadfile, and unpause AFTER loadfile.
    load_idx = next(idx for idx, (kind, val) in enumerate(events) if kind == "cmd" and val[0] == "loadfile")
    last_opt_set_idx = max(
        idx for idx, (kind, val) in enumerate(events) if kind == "set_property" and val[0] != "pause"
    )
    assert last_opt_set_idx < load_idx
    assert events[-1] == ("cmd", ("set", "pause", "no"))

    # Follow-up with sub_off=False + sub_lang="de" restores sid="auto".
    events.clear()
    engine.load_stream("https://cdn.example/clip2.mp4", options={"sub_off": False, "sub_lang": "de"})
    set_calls2 = [val for kind, val in events if kind == "set_property"]
    assert set_calls2 == [("sub-auto", "fuzzy"), ("slang", "de"), ("sid", "auto"), ("pause", False)]

    # Force off again, then sub_off=False + sub_lang="" restores sub-auto="exact" & sid="auto".
    engine.load_stream("https://cdn.example/clip3.mp4", options={"sub_off": True})
    events.clear()
    engine.load_stream("https://cdn.example/clip4.mp4", options={"sub_off": False, "sub_lang": ""})
    set_calls3 = [val for kind, val in events if kind == "set_property"]
    assert set_calls3 == [("slang", ""), ("sub-auto", "exact"), ("sid", "auto"), ("pause", False)]


@pytest.mark.parametrize(
    ("sub_lang", "sub_auto"),
    [("", "exact"), ("en", "fuzzy")],
    ids=["auto", "en"],
)
def test_libmpv_engine_retries_sid_auto_after_sub_auto_succeeds_and_sid_fails(
    monkeypatch: pytest.MonkeyPatch,
    sub_lang: str,
    sub_auto: str,
) -> None:
    """A successful sub-auto restore must not clear forced-off tracking when sid=auto fails."""
    engine = LibMpvEngine(debug=False)
    commands: list[tuple[str, ...]] = []
    fail_sid_auto = False

    def _fake_command(*parts: str) -> None:
        if fail_sid_auto and parts == ("set", "sid", "auto"):
            raise RuntimeError("set_property sid=auto failed: property unavailable")
        commands.append(parts)

    monkeypatch.setattr(engine, "_command", _fake_command)

    # 1. Live set_property sequence: sub-auto succeeds, sid=auto fails -> next load retries sid=auto.
    engine.load_stream("https://cdn.example/off1.mp4", options={"sub_off": True})
    commands.clear()
    fail_sid_auto = True
    engine.set_property("sub-auto", sub_auto)
    with pytest.raises(RuntimeError, match="sid=auto"):
        engine.set_property("sid", "auto")
    assert ("set", "sub-auto", sub_auto) in commands
    assert ("set", "sid", "auto") not in commands

    fail_sid_auto = False
    commands.clear()
    engine.load_stream(
        "https://cdn.example/next1.mp4",
        options={"sub_off": False, "sub_lang": sub_lang},
    )
    assert ("set", "sid", "auto") in commands
    assert commands.index(("set", "sid", "auto")) < next(
        idx for idx, cmd in enumerate(commands) if cmd[0] == "loadfile"
    )

    # 2. load_stream partial failure: sub-auto succeeds, sid=auto fails -> next load retries sid=auto.
    engine.load_stream("https://cdn.example/off2.mp4", options={"sub_off": True})
    commands.clear()
    fail_sid_auto = True
    with pytest.raises(RuntimeError, match="sid=auto"):
        engine.load_stream(
            "https://cdn.example/fail2.mp4",
            options={"sub_off": False, "sub_lang": sub_lang},
        )
    assert ("set", "sub-auto", sub_auto) in commands

    fail_sid_auto = False
    commands.clear()
    engine.load_stream(
        "https://cdn.example/next2.mp4",
        options={"sub_off": False, "sub_lang": sub_lang},
    )
    assert ("set", "sid", "auto") in commands
    assert commands.index(("set", "sid", "auto")) < next(
        idx for idx, cmd in enumerate(commands) if cmd[0] == "loadfile"
    )


@pytest.mark.parametrize(
    ("sub_lang", "sub_auto"),
    [("", "exact"), ("fr", "fuzzy")],
    ids=["auto", "fr"],
)
def test_subprocess_engine_retries_sid_auto_after_sub_auto_succeeds_and_sid_fails(
    tmp_path: Path,
    sub_lang: str,
    sub_auto: str,
) -> None:
    """SubprocessMpvEngine must keep retrying sid=auto after sub-auto succeeds and sid=auto fails."""
    engine = SubprocessMpvEngine(
        wid=89,
        ipc_path=str(tmp_path / "mpv-sid-retry.sock"),
        proc=_FakeRunningProc(6162),
        spawn_settle_sec=0.0,
    )
    fail_sid_auto = False
    batches: list[list[list[object]]] = []

    def _fake_ipc_request(cmd: list[object], **_kw) -> dict[str, object]:
        if fail_sid_auto and cmd == ["set_property", "sid", "auto"]:
            return {"error": "property unavailable"}
        return {"error": "success"}

    def _fake_ipc_batch(cmds: list[list[object]], **_kw) -> list[dict[str, object]]:
        batches.append([list(c) for c in cmds])
        out: list[dict[str, object]] = []
        for idx, cmd in enumerate(cmds):
            err = (
                "property unavailable"
                if (fail_sid_auto and cmd == ["set_property", "sid", "auto"])
                else "success"
            )
            out.append({"error": err, "request_id": idx})
        return out

    engine.ipc_request = _fake_ipc_request  # type: ignore[method-assign]
    engine.ipc_batch_commands = _fake_ipc_batch  # type: ignore[method-assign]

    # 1. Live set_property sequence: sub-auto succeeds, sid=auto fails -> next load retries sid=auto.
    engine.load_stream("https://vod.example/off1.mp4", options={"sub_off": True})
    fail_sid_auto = True
    engine.set_property("sub-auto", sub_auto)
    with pytest.raises(RuntimeError, match="property unavailable"):
        engine.set_property("sid", "auto")

    fail_sid_auto = False
    batches.clear()
    engine.load_stream(
        "https://vod.example/next1.mp4",
        options={"sub_off": False, "sub_lang": sub_lang},
    )
    assert ["set_property", "sid", "auto"] in batches[-1]
    assert batches[-1].index(["set_property", "sid", "auto"]) < len(batches[-1]) - 1

    # 2. load_stream batched failure: sub-auto succeeds, sid=auto fails -> next load retries sid=auto.
    engine.load_stream("https://vod.example/off2.mp4", options={"sub_off": True})
    fail_sid_auto = True
    with pytest.raises(RuntimeError, match="property unavailable"):
        engine.load_stream(
            "https://vod.example/fail2.mp4",
            options={"sub_off": False, "sub_lang": sub_lang},
        )

    fail_sid_auto = False
    batches.clear()
    engine.set_property("sub-auto", sub_auto)
    engine.load_stream(
        "https://vod.example/next2.mp4",
        options={"sub_off": False, "sub_lang": sub_lang},
    )
    assert ["set_property", "sid", "auto"] in batches[-1]
    assert batches[-1].index(["set_property", "sid", "auto"]) < len(batches[-1]) - 1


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


@pytest.fixture
def native_layers():
    classes = _extract_main_classes("_NativeToastLayer", "_NativeIdleLayer")

    class _FakeSignal:
        def connect(self, callback) -> None:
            self.callback = callback

    class _FakeTimer:
        def __init__(self, *_a, **_kw) -> None:
            self.timeout = _FakeSignal()

        def setInterval(self, ms: int) -> None:  # noqa: N802
            self.interval = ms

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

    return ns, info_logs


def test_native_toast_ssrf_defense_and_native_idle_host_urls_and_log_demotion(
    monkeypatch: pytest.MonkeyPatch, native_layers,
) -> None:
    ns, info_logs = native_layers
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


@pytest.mark.parametrize("visible", [True, False, None])
def test_idle_socket_refresh_preserves_playback_ack_and_skips_hooks(visible):
    controller = qt_shell_app.QtRuntimeController(control_file="", engine=MagicMock())
    assert controller.handle_control_request({
        "action": "set_property", "request_id": "player", "name": "volume", "value": 50,
    })["ok"]
    before = controller.control_state.copy()
    assert before["last_request_id"] == "player"
    controller.handle_control_request = MagicMock(wraps=controller.handle_control_request)
    idle, sync, write = MagicMock(), MagicMock(), MagicMock()
    idle.isVisible.return_value = visible
    dispatch = qt_shell_app._make_socket_control_dispatcher(
        controller, sync_idle_visibility=sync, write_runtime_status=write,
        native_idle_host=idle if visible is not None else None,
    )
    assert dispatch({"action": "refresh_idle_settings"}) == {"ok": True}
    assert controller.control_state == before
    assert idle.refresh_settings.call_count == int(visible is True)
    controller.handle_control_request.assert_not_called()
    sync.assert_not_called()
    write.assert_not_called()


def test_native_idle_json_reply_and_timer_overlap(native_layers):
    from enum import Enum

    class NetworkError(Enum):
        NoError = 0
        ServiceUnavailableError = 403

    ns, _ = native_layers
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle.setVisible(True)
    pending = []
    idle._request_json = lambda path, cb: pending.append((path, cb))

    def reply(error, name):
        response = MagicMock(NetworkError=NetworkError)
        response.error.return_value = error
        response.readAll.return_value = json.dumps({"device_name": name}).encode()
        idle._replies.add(response)
        idle._finish_json_request(response, pending[0][1])
        response.deleteLater.assert_called_once()
        assert response not in idle._replies

    idle.refresh_settings()
    idle._qr_refresh.timeout.callback()
    assert [path for path, _ in pending] == ["/settings", "/x11/host_urls"]
    reply(NetworkError.NoError, "Kitchen")
    assert idle._device_name == "Kitchen"
    pending.clear()
    idle._qr_refresh.timeout.callback()
    reply(NetworkError.ServiceUnavailableError, "Error page")
    assert idle._device_name == "Kitchen"
    assert [path for path, _ in pending] == ["/settings", "/x11/host_urls"]


def test_native_idle_forecast_tracks_completed_location_and_units(native_layers):
    ns, _ = native_layers
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle.setVisible(True)
    pending = []
    idle._request_json = lambda path, cb: pending.append((path, cb))
    settings = {"idle_panels": {"weather": {"enabled": True, "layout": "minimal"}}}
    idle._apply_settings({**settings, "weather": {"units": "imperial"}})
    pending.pop()[1]({"current": {"temperature_2m": 73}})
    assert idle._weather_temp.text == "73°F"
    london = {"latitude": 51.5, "longitude": -0.12, "units": "metric"}
    idle._apply_settings({**settings, "weather": london})
    idle._apply_settings({**settings, "weather": {**london, "location_name": "My London"}})
    assert idle._weather_temp.text == "--"
    assert [path for path, _ in pending] == ["/idle/weather"]
    pending.pop()[1]({"current": {"temperature_2m": 21}})
    assert idle._weather_temp.text == "21°C"
    assert idle._weather_location.text == "My London"

    idle._refresh_weather(force=True)
    stale = pending.pop()[1]
    idle._apply_settings({**settings, "weather": {"units": "imperial"}})
    stale({"current": {"temperature_2m": 20}})
    assert idle._weather_temp.text == "--"
    idle.setVisible(False)
    pending.pop()[1]({"current": {"temperature_2m": 75}})
    assert idle._weather_temp.text == "--"


@pytest.mark.parametrize("change", [{"units": "metric"}, {"latitude": 51.5}, {"longitude": -0.12}])
def test_cached_forecast_can_be_translated_but_not_reassigned(native_layers, change):
    ns, _ = native_layers
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle.setVisible(True)
    idle._request_json = MagicMock()
    original = {"latitude": 40.7, "longitude": -74, "units": "imperial"}
    settings = {
        "locale": "en", "idle_panels": {"weather": {"enabled": True, "layout": "minimal"}},
        "weather": original,
    }
    idle._apply_settings(settings)
    idle._request_json.call_args.args[1]({"current": {"temperature_2m": 73, "weather_code": 0}})
    summary = idle._weather_summary.text
    idle._apply_settings({**settings, "locale": "es"})
    assert idle._weather_temp.text == "73°F"
    assert idle._weather_summary.text != summary
    idle._apply_settings({**settings, "locale": "de", "weather": {**original, **change}})
    assert idle._weather_temp.text == "--"


def test_idle_reentry_invalidates_pending_forecast_before_settings_reply(native_layers):
    ns, _ = native_layers
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle.show = lambda: idle.setVisible(True)
    idle.hide = lambda: idle.setVisible(False)
    pending = []
    idle._request_json = lambda path, cb: pending.append((path, cb))
    settings = {"idle_panels": {"weather": {"enabled": True, "layout": "minimal"}}}
    idle.set_idle_active(True)
    pending[0][1](settings)
    stale = pending[-1][1]
    idle.set_idle_active(False)
    pending.clear()
    idle.set_idle_active(True)
    stale({"current": {"temperature_2m": 82}})
    assert idle._weather_temp.text == "--"
    pending[0][1](settings)
    assert [path for path, _ in pending] == ["/settings", "/x11/host_urls", "/idle/weather"]
    late = pending[-1][1]
    idle._apply_settings({"idle_panels": {"weather": {"enabled": False}}})
    late({"current": {"temperature_2m": 90}})
    assert not idle._weather_frame.isVisible()
    pending.clear()
    idle._apply_settings(settings)
    assert [path for path, _ in pending] == ["/idle/weather"]


def test_native_idle_activation_fetches_weather_once_and_repairs_visibility(native_layers):
    ns, _ = native_layers
    scheduled = []
    ns["QTimer"].singleShot = lambda ms, cb: scheduled.append(cb)
    order = []
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay",
                                  on_raised=lambda: order.append("dismiss"))
    idle.raise_ = lambda: order.append("idle")
    idle.show = lambda: idle.setVisible(True)
    idle.hide = MagicMock(side_effect=lambda: idle.setVisible(False))
    idle.activateWindow = MagicMock()
    idle._request_json = MagicMock()
    idle._refresh_qr_image = MagicMock()
    settings = {"idle_panels": {"weather": {"enabled": True}}}

    def requests():
        return [call.args[0] for call in idle._request_json.call_args_list]

    idle.set_idle_active(True)
    for callback in scheduled:
        callback()
    assert requests() == ["/settings", "/x11/host_urls"]
    idle._request_json.call_args_list[0].args[1](settings)
    for _ in range(10):
        idle.set_idle_active(True)
    assert requests() == ["/settings", "/x11/host_urls", "/idle/weather"]
    idle.activateWindow.assert_not_called()
    assert order == ["idle", "dismiss"]
    idle._refresh_qr_image.assert_called_once()

    idle.set_idle_active(False)
    idle.set_idle_active(False)
    idle.hide.assert_called_once()
    idle._weather_frame.setVisible(True)
    for payload in (settings, None):
        idle.setVisible(False)
        idle._request_json.reset_mock()
        idle.set_idle_active(True)
        assert idle.isVisible()
        assert requests() == ["/settings", "/x11/host_urls"]
        idle._request_json.call_args_list[0].args[1](payload)
        assert requests().count("/idle/weather") == 1


@pytest.mark.parametrize("coordinate", ["latitude", "longitude"])
def test_native_idle_zero_coordinate_replaces_default_forecast(native_layers, coordinate):
    ns, _ = native_layers
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle._request_json = MagicMock()
    settings = {"idle_panels": {"weather": {"enabled": True}}}
    idle._apply_settings(settings)
    idle._weather_frame.setVisible(True)
    idle._request_json.reset_mock()
    updated = {**settings, "weather": {coordinate: 0}}
    idle._apply_settings(updated)
    idle._apply_settings(updated)
    assert [call.args[0] for call in idle._request_json.call_args_list] == ["/idle/weather"]


def test_native_idle_timer_failure_and_stale_reply_preserve_newer_settings(native_layers):
    ns, _ = native_layers
    idle = ns["_NativeIdleLayer"](None, overlay_url="http://127.0.0.1:8787/x11/overlay")
    idle.show = lambda: idle.setVisible(True)
    idle.hide = lambda: idle.setVisible(False)
    pending = []
    idle._request_json = lambda path, callback: pending.append((path, callback))
    settings = {"idle_panels": {"weather": {"enabled": True}}, "idle_qr_enabled": False}
    idle.set_idle_active(True)
    pending[0][1](settings)
    pending[-1][1](None)  # Render the unavailable forecast and keep the panel visible.
    assert idle._qr_refresh.interval == 30000
    assert idle._weather_refresh.interval == 180000
    pending.clear()
    idle._qr_refresh.timeout.callback()
    stale = pending[0][1]
    idle.refresh_settings()
    pending[-1][1]({**settings, "device_name": "New"})
    stale({**settings, "device_name": "Old"})
    assert idle._device_name == "New"

    for _ in range(3):
        pending.clear()
        idle._qr_refresh.timeout.callback()
        pending[0][1](None)
        assert [path for path, _ in pending] == ["/settings", "/x11/host_urls"]
        assert not idle._qr_enabled
    idle._weather_refresh.timeout.callback()
    assert pending[-1][0] == "/idle/weather"

    pending.clear()
    idle.refresh_settings()
    idle.set_idle_active(False)
    pending[0][1]({**settings, "device_name": "Hidden"})
    assert idle._device_name == "New"
    idle.set_idle_active(True)
    pending[1][1](None)
    assert [path for path, _ in pending].count("/idle/weather") == 1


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


# --- P0 shell stability: teardown, HiDPI, signals, leaks, click-through ----------


class _RecordingRenderLib:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def mpv_render_context_create(self, out_ctx_ptr, _handle, _params) -> int:
        out_ctx_ptr._obj.value = 777
        self.log.append("create")
        return 0

    def mpv_render_context_set_update_callback(self, _ctx, _cb, _cb_ctx) -> None:
        pass

    def mpv_render_context_free(self, _ctx) -> None:
        self.log.append("free")

    def mpv_terminate_destroy(self, _handle) -> None:
        self.log.append("destroy")


class _Slot:
    def __init__(self) -> None:
        self.slots: list = []

    def connect(self, slot, *_a) -> None:
        self.slots.append(slot)

    def emit(self) -> None:
        for slot in list(self.slots):
            slot()


def _video_widget_class(log: list[str], viewports: list, *, ratio: float = 1.0):
    classes = _extract_main_classes("_LibMpvVideoWidget")

    class _GLWidget:
        def __init__(self, _parent=None) -> None:
            self.about_to_be_destroyed = _Slot()

        def setObjectName(self, _name) -> None:  # noqa: N802
            pass

        def setStyleSheet(self, _css) -> None:  # noqa: N802
            pass

        def update(self) -> None:
            pass

        def context(self):
            return SimpleNamespace(aboutToBeDestroyed=self.about_to_be_destroyed)

        def makeCurrent(self) -> None:  # noqa: N802
            log.append("makeCurrent")

        def doneCurrent(self) -> None:  # noqa: N802
            log.append("doneCurrent")

        def devicePixelRatioF(self) -> float:  # noqa: N802
            return ratio

        def width(self) -> int:
            return 1280

        def height(self) -> int:
            return 720

        def defaultFramebufferObject(self) -> int:  # noqa: N802
            return 3

        def closeEvent(self, _event) -> None:  # noqa: N802
            pass

    functions = SimpleNamespace(
        glViewport=lambda *a: viewports.append(a),
        glClearColor=lambda *a: None,
        glClear=lambda *a: None,
    )

    class _Timer:
        def __init__(self, _parent=None) -> None:
            self.timeout = _Slot()

        def setInterval(self, _ms) -> None:  # noqa: N802
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    ns = dict(qt_shell_app.__dict__)
    ns.update(
        {
            "ctypes": ctypes,
            "QOpenGLWidget": _GLWidget,
            "QOpenGLContext": SimpleNamespace(
                currentContext=lambda: SimpleNamespace(functions=lambda: functions)
            ),
            "QTimer": _Timer,
            "Qt": SimpleNamespace(QueuedConnection="QUEUED"),
            "_LibMpvFrameBridge": lambda _parent: SimpleNamespace(frame_ready=_Slot()),
        }
    )
    module = ast.Module(body=[classes["_LibMpvVideoWidget"]], type_ignores=[])
    exec(compile(module, "<libmpv_widget>", "exec"), ns)
    return ns["_LibMpvVideoWidget"]


def test_libmpv_widget_releases_render_context_with_gl_current_and_reinitializes() -> None:
    log: list[str] = []
    engine = LibMpvEngine(debug=False)
    engine._lib = _RecordingRenderLib(log)
    engine._handle = ctypes.c_void_p(123)
    widget = _video_widget_class(log, [])(None, engine)

    widget.initializeGL()
    assert engine.render_context_ready() is True

    # Qt destroying the GL context frees the render context while it is current.
    log.clear()
    widget.about_to_be_destroyed.emit()
    assert log == ["makeCurrent", "free", "doneCurrent"]
    assert engine.render_context_ready() is False

    # A recreated context gets a fresh render context.
    log.clear()
    widget.initializeGL()
    assert log == ["create"]
    assert engine.render_context_ready() is True

    log.clear()
    widget.closeEvent(None)
    engine.terminate()
    assert log == ["makeCurrent", "free", "doneCurrent", "destroy"]


def test_libmpv_widget_paints_in_device_pixels_on_hidpi() -> None:
    viewports: list = []
    renders: list[dict] = []
    player_stub = SimpleNamespace(
        render_context_ready=lambda: True, render=lambda **kw: renders.append(kw)
    )
    widget = _video_widget_class([], viewports, ratio=1.5)(None, player_stub)

    widget.paintGL()

    assert viewports == [(0, 0, 1920, 1080)]
    assert renders == [{"fbo": 3, "width": 1920, "height": 1080}]


def test_libmpv_engine_failed_start_destroys_the_mpv_handle() -> None:
    log: list[str] = []

    class _FailingStartLib(_RecordingRenderLib):
        def mpv_create(self) -> int:
            return 321

        def mpv_set_option_string(self, *_a) -> int:
            return 0

        def mpv_initialize(self, _handle) -> int:
            return -1

        def mpv_error_string(self, _rc) -> bytes:
            return b"boom"

    engine = LibMpvEngine(debug=False)
    engine._bind_api = lambda: setattr(engine, "_lib", _FailingStartLib(log))

    with pytest.raises(RuntimeError, match="mpv_initialize failed"):
        engine.start(
            stream="",
            audio=None,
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

    assert log == ["destroy"]
    assert not engine._handle


@pytest.fixture
def restore_signals():
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    previous_fd = signal.set_wakeup_fd(-1)
    yield
    signal.set_wakeup_fd(previous_fd)
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def test_sigterm_only_wakes_the_event_loop_which_then_runs_shutdown(restore_signals) -> None:
    calls: list[str] = []
    notifiers: list = []

    class _Notifier:
        Type = SimpleNamespace(Read="read")

        def __init__(self, fd, kind) -> None:
            self.fd = fd
            self.activated = _Slot()
            notifiers.append(self)

        def setEnabled(self, enabled):
            assert not enabled

    with qt_shell_app._install_shutdown_signals(
        lambda: calls.append("shutdown"), notifier_cls=_Notifier, timer_cls=None
    ):
        os.kill(os.getpid(), signal.SIGTERM)

        assert calls == [], "shutdown must not run inside the signal handler"
        assert select.select([notifiers[0].fd], [], [], 1.0)[0], "wakeup fd was not written"
        notifiers[0].activated.emit()
        assert calls == ["shutdown"]
    assert signal.set_wakeup_fd(-1) == -1
    with pytest.raises(OSError):
        os.fstat(notifiers[0].fd)


def test_shutdown_signals_fall_back_to_a_timer_without_wakeup_fd(
    restore_signals, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    class _Timer:
        def __init__(self) -> None:
            self.timeout = _Slot()

        def start(self, _ms) -> None:
            pass

        def stop(self):
            pass

    def _unavailable(*_a, **_k):
        raise ValueError("no wakeup fd")

    with monkeypatch.context() as patched:
        patched.setattr(signal, "set_wakeup_fd", _unavailable)
        with qt_shell_app._install_shutdown_signals(
            lambda: calls.append("shutdown"), notifier_cls=None, timer_cls=_Timer
        ) as timer:
            os.kill(os.getpid(), signal.SIGINT)
            assert calls == []
            timer.timeout.emit()
            timer.timeout.emit()
    assert calls == ["shutdown"]


def test_main_resets_lc_numeric_and_releases_render_context_before_mpv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log: list[str] = []

    qt_widgets = MagicMock()
    qt_core = MagicMock()
    helper = qt_core.QProcess.return_value
    helper.state.return_value = helper.ProcessState.NotRunning

    def heartbeat():
        qt_core.QTimer.return_value.timeout.connect.call_args.args[0]()
        helper.start.assert_called_once()
        helper.state.return_value = helper.ProcessState.Running
        return 0

    def _qapplication(*_a):
        locale.setlocale(locale.LC_NUMERIC, "C.UTF-8")  # as Qt adopts the user's locale
        app = MagicMock()
        app.exec.side_effect = heartbeat
        return app

    qt_widgets.QApplication.side_effect = _qapplication

    class _Player:
        def __init__(self, **_k) -> None:
            pass

        def start(self, **_k) -> None:
            log.append(f"start LC_NUMERIC={locale.setlocale(locale.LC_NUMERIC)}")

        def terminate(self) -> None:
            log.append("terminate")

        def runtime_snapshot(self) -> dict:
            return {
                "mpv_runtime_playback_started": True,
                "mpv_runtime_paused": False,
                "mpv_runtime_track_list": [{"type": "video", "selected": True}],
            }

    widgets = MagicMock()
    widgets._LibMpvVideoWidget.return_value.release_render_context.side_effect = (
        lambda: log.append("release")
    )
    for name, module in {
        "PySide6": MagicMock(),
        "PySide6.QtCore": qt_core,
        "PySide6.QtGui": MagicMock(),
        "PySide6.QtWidgets": qt_widgets,
        "relaytv_app.qt_shell_widgets": widgets,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(relaytv_app, "qt_shell_widgets", widgets, raising=False)
    monkeypatch.setattr(qt_shell_app, "_QtLibMpvPlayer", _Player)
    monkeypatch.setattr(qt_shell_app, "_libmpv_enabled", lambda: True)
    monkeypatch.setattr(qt_shell_app, "_qt_runtime_status_file", lambda: "")
    monkeypatch.setattr(qt_shell_app, "_qt_runtime_control_file", lambda: "")
    monkeypatch.setattr(qt_shell_app, "_cleanup_stale_runtime_files", lambda *_a: None)
    monkeypatch.setattr(qt_shell_app, "_setup_cursor_management", lambda **_k: {"enabled": False})
    monkeypatch.setattr(qt_shell_app, "_install_shutdown_signals", lambda *_a, **_k: nullcontext())
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_ENABLED", "0")
    previous = locale.setlocale(locale.LC_NUMERIC)
    try:
        assert qt_shell_app.main([]) == 0
    finally:
        locale.setlocale(locale.LC_NUMERIC, previous)

    helper.kill.assert_called_once()
    assert log == ["start LC_NUMERIC=C", "release", "terminate"]


@pytest.mark.parametrize("extra", [[], ["--input-cursor-passthrough=no", "--cursor-autohide=700"],
                                   ["--no-input-cursor-passthrough", "--cursor-autohide=always"]])
def test_embedded_mpv_pointer_ownership(tmp_path, extra):
    args = qt_shell_engine.build_mpv_args("clip", 41, extra=extra, log_file=str(tmp_path / "log"))
    cursor_args = [arg for arg in args if "cursor" in arg]
    assert cursor_args == (extra or ["--input-cursor-passthrough=yes", "--cursor-autohide=no"])


@pytest.mark.parametrize("mode", ["hidden", "autohide"])
def test_cursor_sweeps_reuse_blank_and_throttle_only_mouse_moves(monkeypatch, mode):
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", mode)
    debug = MagicMock(return_value=False)
    monkeypatch.setattr(qt_shell_app, "_env_bool", debug)
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(qt_shell_app, "time", clock)
    now = 0.0
    app, widget, window = MagicMock(), MagicMock(), MagicMock()
    widget.windowHandle.return_value = window
    app.allWidgets.return_value = [widget]
    app.topLevelWindows.return_value = [window]
    stack = [SimpleNamespace(shape=lambda: 7)]
    app.overrideCursor.side_effect = lambda: stack[-1]
    app.setOverrideCursor.side_effect = stack.append
    app.restoreOverrideCursor.side_effect = stack.pop
    cursor = MagicMock(side_effect=lambda shape: SimpleNamespace(shape=lambda: shape))
    state = qt_shell_app._setup_cursor_management(
        app=app, win=widget, video_widget=MagicMock(), overlay_win=None, overlay=None,
        native_idle_host=None, native_toast_host=None, headless_qpa=False, qpa_platform="xcb",
        is_wayland=False, layout_overlay=lambda: None, qt_ns=SimpleNamespace(BlankCursor=1),
        qapp_cls=app, qgui_cls=app, qcursor_cls=cursor, qwidget_cls=MagicMock,
        qtimer_cls=MagicMock(), resize_filter_cls=MagicMock(), cursor_filter_cls=SimpleNamespace,
    )
    activity = state["cursor_filter"]
    activity.on_hide("startup")
    blank = app.setOverrideCursor.call_args.args[0]
    app.installEventFilter.assert_called_once_with(activity)
    widget.installEventFilter.assert_called_once_with(state["resize_filter"])
    assert len(stack) == 2
    if mode == "hidden":
        now = 0.249
        activity.on_hide("event:5")
        activity.on_hide("event:5")
        assert app.allWidgets.call_count == 1
        now = 0.250
        activity.on_hide("event:5")
        assert app.allWidgets.call_count == 2
        activity.on_hide("event:2")  # button press
        activity.on_hide("sweep")
        assert app.allWidgets.call_count == 4
        hides = 4
        assert app.changeOverrideCursor.call_count == 3
        app.setOverrideCursor.assert_called_once()
        state["timers"][2].start.assert_called_once()
    else:
        activity.on_show("event:5")
        activity.on_show("event:5")
        app.allWidgets.assert_not_called()
        widget.unsetCursor.assert_not_called()
        window.unsetCursor.assert_not_called()
        assert len(stack) == 1 and stack[0].shape() == 7
        assert state["timers"][0].start.call_count == 2
        activity.on_hide("timer")
        assert len(stack) == 2
        hides = 0
    state["shutdown"]()
    assert len(stack) == 1 and stack[0].shape() == 7
    cursor.assert_called_once_with(1)
    debug.assert_called_once_with("RELAYTV_QT_CURSOR_DEBUG", False)
    widget.objectName.assert_not_called()
    for setter in (widget.setCursor, window.setCursor):
        assert setter.call_count == hides
        assert all(call.args[0] is blank for call in setter.call_args_list)


@pytest.mark.parametrize("libmpv,wayland,headless", [
    (True, False, False), (False, True, False), (False, False, True), (False, False, False),
])
def test_x11_wid_pointer_fallback_is_bounded(monkeypatch, libmpv, wayland, headless):
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "visible")
    app, win, cursor, button = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    button.isVisible.return_value = False
    win.isMinimized.return_value = False
    cursor.pos.return_value = 5
    win.frameGeometry.return_value.contains.side_effect = lambda pos: 0 <= pos < 100
    state = qt_shell_app._setup_cursor_management(
        app=app, win=win, video_widget=MagicMock(), overlay_win=None, overlay=None,
        native_idle_host=None, native_toast_host=None, headless_qpa=headless, qpa_platform="xcb",
        is_wayland=wayland, layout_overlay=lambda: None, qt_ns=MagicMock(),
        qapp_cls=app, qgui_cls=app, qcursor_cls=cursor, qwidget_cls=MagicMock,
        qtimer_cls=lambda *_: MagicMock(), resize_filter_cls=lambda fn, **_: fn,
        cursor_filter_cls=SimpleNamespace, use_libmpv=libmpv, dismiss_button=button,
    )
    timer = state["pointer_timer"]
    if libmpv or wayland or headless:
        assert timer is None
        return
    layout = state["resize_filter"]
    layout()
    tick = timer.timeout.connect.call_args.args[0]
    tick()
    cursor.pos.return_value = 101
    tick()
    cursor.pos.return_value = 10
    state["cursor_filter"].on_synthetic_move()
    tick()
    button.reveal.assert_not_called()
    cursor.pos.return_value = 11
    tick()
    button.reveal.assert_called_once()
    for flag, disabled in ((win.isVisible, False), (win.isMinimized, True), (win.isActiveWindow, False)):
        flag.return_value = disabled
        timer.stop.reset_mock()
        layout()
        timer.stop.assert_called_once()
        cursor.pos.return_value += 1
        tick()
        flag.return_value = not disabled
        layout()
        tick()
    state["shutdown"]()
    cursor.pos.return_value += 1
    tick()
    button.reveal.assert_called_once()
    app.setOverrideCursor.assert_not_called()


def test_cursor_management_does_not_retain_destroyed_widgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Widget:
        def setMouseTracking(self, _on) -> None:  # noqa: N802
            pass

        def installEventFilter(self, _f) -> None:  # noqa: N802
            pass

        def findChildren(self, _cls) -> list:  # noqa: N802
            return []

        def setCursor(self, _cursor) -> None:  # noqa: N802
            pass

        def windowHandle(self):  # noqa: N802
            return None

        def objectName(self) -> str:  # noqa: N802
            return ""

    live: list = []
    app_cls = SimpleNamespace(allWidgets=lambda: list(live), overrideCursor=lambda: None)

    class _Timer:
        def __init__(self, _parent=None) -> None:
            self.timeout = _Slot()

        def setSingleShot(self, _on) -> None:  # noqa: N802
            pass

        def setInterval(self, _ms) -> None:  # noqa: N802
            pass

        def start(self, *_a) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "hidden")
    state = qt_shell_app._setup_cursor_management(
        app=MagicMock(),
        win=_Widget(),
        video_widget=_Widget(),
        overlay_win=None,
        overlay=None,
        native_idle_host=None,
        native_toast_host=None,
        headless_qpa=False,
        qpa_platform="xcb",
        is_wayland=False,
        layout_overlay=lambda: None,
        qt_ns=SimpleNamespace(BlankCursor=1),
        qapp_cls=app_cls,
        qgui_cls=SimpleNamespace(topLevelWindows=lambda: []),
        qcursor_cls=lambda _shape: object(),
        qwidget_cls=_Widget,
        qtimer_cls=_Timer,
        resize_filter_cls=lambda *_a, **_k: object(),
        cursor_filter_cls=lambda **_k: object(),
    )
    toast = _Widget()
    live.append(toast)
    state["hide_cursor"](reason="sweep")
    ref = weakref.ref(toast)

    live.remove(toast)
    del toast
    gc.collect()

    assert ref() is None


@pytest.mark.parametrize("wayland", [False, True])
def test_toplevel_overlay_is_input_transparent_on_x11(wayland: bool) -> None:
    qt_ns = SimpleNamespace(
        FramelessWindowHint=1,
        WindowStaysOnTopHint=2,
        Window=4,
        Tool=8,
        X11BypassWindowManagerHint=16,
        WindowTransparentForInput=32,
        WindowDoesNotAcceptFocus=64,
        WA_ShowWithoutActivating="no-activate",
        WA_TranslucentBackground="translucent",
        WA_TransparentForMouseEvents="mouse",
    )
    widget = MagicMock()

    qt_shell_app._configure_toplevel_overlay_window(
        widget, qt_ns=qt_ns, use_wayland_window_flags=wayland
    )

    flags = widget.setWindowFlags.call_args.args[0]
    assert bool(flags & 32) is (not wayland)
    assert flags & 1


@pytest.mark.parametrize("shape_fails", [False, True])
def test_gtk_overlay_click_through_uses_an_empty_cairo_region(
    monkeypatch: pytest.MonkeyPatch, shape_fails: bool
) -> None:
    gtk = MagicMock()
    repository = MagicMock()
    del repository.Gdk.Region  # removed in GTK 3
    repository.Gtk = gtk
    empty_region = object()
    gi = MagicMock()
    gi.repository = repository
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    monkeypatch.setitem(sys.modules, "cairo", SimpleNamespace(Region=lambda: empty_region))
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setenv("DISPLAY", ":0")

    win = gtk.Window.return_value
    fallback = MagicMock(return_value=0)
    monkeypatch.setattr(overlay_app, "_run_qt_overlay", fallback)
    if shape_fails:
        win.get_window.return_value.input_shape_combine_region.side_effect = TypeError
    assert overlay_app._run_gtk_overlay("http://x", click_through=True) == 0
    if shape_fails:
        win.show_all.assert_not_called()
        fallback.assert_called_once_with("http://x", click_through=True)
    else:
        win.show_all.assert_called_once()
        fallback.assert_not_called()

    win.get_window.return_value.input_shape_combine_region.assert_called_once_with(
        empty_region, 0, 0
    )


def test_gtk_overlay_reapplies_hidden_cursor_on_motion(monkeypatch):
    repository = MagicMock()
    monkeypatch.setitem(sys.modules, "gi", MagicMock(repository=repository))
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", "hidden")
    assert overlay_app._run_gtk_overlay("http://x", click_through=False) == 0
    view = repository.WebKit2.WebView.return_value
    view.add_events.assert_called_once_with(repository.Gdk.EventMask.POINTER_MOTION_MASK)
    callbacks = dict(call.args for call in view.connect.call_args_list)
    window = view.get_window.return_value
    display = repository.Gtk.Window.return_value.get_display.return_value
    pointer = display.get_default_seat.return_value.get_pointer.return_value
    blank = repository.Gdk.Cursor.new_for_display.return_value
    for name in ("realize", "motion-notify-event"):
        window.reset_mock()
        callbacks[name](view, None)
        window.set_cursor.assert_called_once_with(blank)
        window.set_device_cursor.assert_called_once_with(pointer, blank)
    repository.GLib.timeout_add.assert_not_called()


@pytest.mark.parametrize("click_through", [True, False])
@pytest.mark.parametrize("mode", ["hidden", "autohide", "visible"])
def test_qt_overlay_window_flags_follow_click_through(
    monkeypatch: pytest.MonkeyPatch, click_through: bool, mode
) -> None:
    qt_core = MagicMock()
    qt = qt_core.Qt
    qt.FramelessWindowHint, qt.WindowStaysOnTopHint, qt.Tool = 1, 2, 4
    qt.X11BypassWindowManagerHint, qt.WindowTransparentForInput = 8, 16
    qt.WindowDoesNotAcceptFocus = 32
    activity = MagicMock()
    qt_widgets = MagicMock()
    qt_widgets.QApplication.return_value.exec.return_value = 0
    for name, module in {
        "PySide6": MagicMock(),
        "PySide6.QtCore": qt_core,
        "PySide6.QtGui": MagicMock(),
        "PySide6.QtWidgets": qt_widgets,
        "PySide6.QtWebEngineCore": MagicMock(),
        "PySide6.QtWebEngineWidgets": MagicMock(),
        "relaytv_app.qt_shell_widgets": None,
        "relaytv_app.qt_cursor_filter": SimpleNamespace(_CursorActivityFilter=activity),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("RELAYTV_QT_OVERLAY_SOFTWARE", "0")
    monkeypatch.setenv("RELAYTV_QT_CURSOR_MODE", mode)
    monkeypatch.setenv("RELAYTV_QT_CURSOR_AUTOHIDE_MS", "567")

    assert overlay_app._run_qt_overlay("http://x", click_through=click_through) == 0

    flags = qt_widgets.QMainWindow.return_value.setWindowFlags.call_args.args[0]
    assert bool(flags & 16) is click_through
    assert bool(flags & 32) is click_through
    if click_through or mode == "visible":
        qt_widgets.QApplication.return_value.setOverrideCursor.assert_not_called()
        qt_widgets.QMainWindow.return_value.setCursor.assert_not_called()
    else:
        app = qt_widgets.QApplication.return_value
        app.setOverrideCursor.assert_called_once()
        if mode == "autohide":
            timer = qt_core.QTimer.return_value
            timer.setSingleShot.assert_called_once_with(True)
            timer.setInterval.assert_called_with(567)
            qt_core.QTimer.singleShot.call_args.args[1]()
            activity.return_value.watch_windows.assert_called_once()
            activity.call_args.kwargs["on_show"]("event:5")
            app.restoreOverrideCursor.assert_called_once()
            timer.timeout.connect.call_args.args[0]()
            assert app.setOverrideCursor.call_count == 2
        else:
            app.installEventFilter.assert_not_called()


def test_snapshot_batches_reuse_socket_ignore_events_and_reconnect(tmp_path, monkeypatch):
    path = tmp_path / "mpv.sock"
    server = _MockMpvUnixServer(path, {"path": "movie", "volume": 7, "track-list": [{"id": 1}]})
    server.emit_event_before_reply = True
    engine = SubprocessMpvEngine(ipc_path=str(path), proc=_FakeRunningProc())
    batches = []
    read = engine.get_props

    def observe(names):
        batches.append(names)
        return read(names)

    monkeypatch.setattr(engine, "get_props", observe)
    try:
        assert engine.runtime_snapshot(0)["mpv_runtime_volume"] == 7
        assert len(batches) == 1 and "track-list" in batches[0]
        server.props["volume"] = 8
        assert engine.runtime_snapshot(0)["mpv_runtime_volume"] == 8
        assert len(batches) == 2 and server.connection_count == 1
        server.close()
        server = _MockMpvUnixServer(path, {"volume": 9})
        assert read(["volume"]) == {"volume": 9}
        client = engine._props_socket
        engine.terminate()
        assert client.fileno() == -1
    finally:
        engine.terminate()
        server.close()


def test_heartbeat_shares_visibility_sample_and_refreshes_idle_status(tmp_path, monkeypatch):
    clock = SimpleNamespace(t=0)
    monkeypatch.setattr(qt_shell_app, "time", SimpleNamespace(
        monotonic=lambda: clock.t, time=lambda: clock.t
    ))
    path = tmp_path / "status.json"
    writer = qt_shell_app._RuntimeStatusWriter(str(path))
    samples = []
    active = False

    def snapshot():
        samples.append(clock.t)
        return {"mpv_runtime_playback_active": active}

    engine = SimpleNamespace(runtime_snapshot=snapshot)

    def publish():
        writer.write(qt_shell_app._build_runtime_status_payload(
            runtime_control_file="", control_state={}, overlay_health={}, overlay=None,
            native_idle_host=None, libmpv_player=engine, subprocess_engine=None,
        ))

    def sync():
        assert qt_shell_app._playback_surface_active(engine, None) is active

    stamps = []
    for clock.t in (0, 0.3, 0.6, 0.9, 1.2, 1.5):
        active = clock.t >= 1.2
        qt_shell_app._publish_heartbeat(sync, publish)
        stamps.append(json.loads(path.read_text())["ts"])
    assert samples == [0, 0.3, 0.6, 0.9, 1.2, 1.5]
    assert stamps == [0, 0, 0, 0.9, 1.2, 1.5]


def test_event_with_request_id_is_ignored(tmp_path):
    left, right = socket.socketpair()
    engine = SubprocessMpvEngine(ipc_path=str(tmp_path / "mpv.sock"))
    left.bind(engine.ipc_path)
    engine._props_socket = left
    with left, right:
        right.sendall(b'{"event":"property-change","request_id":0,"data":88}\n')
        right.shutdown(socket.SHUT_WR)
        with pytest.raises(RuntimeError, match="mpv_ipc_no_response"):
            engine.get_props(["pause"])


def test_failed_spawn_drops_old_socket(tmp_path):
    left, right = socket.socketpair()
    engine = SubprocessMpvEngine(
        ipc_path=str(tmp_path / "socket"), popen_factory=MagicMock(side_effect=OSError)
    )
    engine._props_socket = left
    with left, right:
        with pytest.raises(OSError):
            engine.spawn("movie")
        assert left.fileno() == -1


def test_preencoded_snapshot(monkeypatch, tmp_path):
    left, right = socket.socketpair()
    engine = SubprocessMpvEngine(ipc_path=str(tmp_path / "mpv.sock"))
    left.bind(engine.ipc_path)
    engine._props_socket = left
    encode = MagicMock(wraps=qt_shell_engine._property_batch)
    monkeypatch.setattr(qt_shell_engine, "_property_batch", encode)
    with left, right:
        for keys in (qt_shell_engine.SUBPROCESS_SNAPSHOT_PROPS, qt_shell_engine._SNAPSHOT_WITH_TRACKS):
            for i in range(len(keys)):
                right.sendall(('{"request_id":%d,"error":"success","data":1}\n' % i).encode())
            assert engine.get_props(list(keys)) == dict.fromkeys(keys, 1)
            assert len(right.recv(65536).splitlines()) == len(keys)
        encode.assert_not_called()


def test_local_dvr_uses_same_contiguous_window_as_controls_api():
    sample = qt_shell_engine.build_runtime_snapshot(
        initialized=True, path="live", time_pos=95,
        demuxer_cache_state={"seekable-ranges": [
            {"start": 90, "end": 110}, {"start": 10, "end": 30}, {"start": 80, "end": 100},
        ]},
    )
    cache = sample["mpv_runtime_demuxer_cache_state"]
    bounds = qt_shell_engine.extract_dvr_status(cache, pos=95, is_live=True)
    assert bounds == player.extract_dvr_status(cache, pos=95, is_live=True)
    assert (bounds["buffer_start"], bounds["live_edge"], bounds["delay_sec"]) == (80, 110, 15)


def test_core_idle_with_clock_has_started_but_is_not_active():
    snapshot = qt_shell_engine.build_runtime_snapshot(
        initialized=True, path="movie", time_pos=35, core_idle=True, paused=False
    )
    assert snapshot["mpv_runtime_playback_started"]
    assert not snapshot["mpv_runtime_playback_active"]
