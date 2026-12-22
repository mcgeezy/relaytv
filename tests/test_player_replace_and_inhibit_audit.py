# SPDX-License-Identifier: GPL-3.0-only
"""Regression tests for review findings 4 (replacement pause state) and 10 (helper exit reap)."""

from __future__ import annotations

from contextlib import nullcontext
import locale
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import relaytv_app
from relaytv_app import playback_service, player, qt_shell_app, state
from relaytv_app.qt_shell_engine import (
    LibMpvEngine,
    QtRuntimeController,
    StagedMpvOptions,
    SubprocessMpvEngine,
    _find_libmpv,
)

_TEST_LAVFI_A = "av://lavfi:testsrc=duration=15:size=64x64:rate=10"
_TEST_LAVFI_B = "av://lavfi:testsrc2=duration=15:size=64x64:rate=10"
_TEST_LAVFI_SHORT = "av://lavfi:testsrc=duration=0.6:size=64x64:rate=10"


def _wait_for_snapshot(
    get_snapshot,
    predicate,
    *,
    timeout_sec: float = 4.0,
    interval_sec: float = 0.05,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout_sec
    last: dict[str, object] | None = None
    while time.monotonic() < deadline:
        snap = get_snapshot()
        if isinstance(snap, dict):
            last = snap
            if predicate(snap):
                return snap
        time.sleep(interval_sec)
    raise AssertionError(f"condition not reached within {timeout_sec}s; last snapshot={last!r}")


# ---------------------------------------------------------------------------
# Finding 4 — Real engine integration tests (LibMpvEngine & SubprocessMpvEngine)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _find_libmpv(), reason="libmpv shared library unavailable")
def test_real_libmpv_engine_unpauses_on_normal_replace_and_honors_explicit_pause() -> None:
    engine = LibMpvEngine(debug=False)
    engine._bind_api()
    assert engine._lib is not None
    engine._handle = engine._lib.mpv_create()
    assert engine._handle
    engine._set_opt("vo", "null")
    engine._set_opt("ao", "null")
    engine._set_opt("idle", "yes")
    engine._set_opt("keep-open", "no")
    assert int(engine._lib.mpv_initialize(engine._handle)) >= 0

    try:
        engine.load_stream(_TEST_LAVFI_A)
        _wait_for_snapshot(
            engine.runtime_snapshot,
            lambda s: s.get("mpv_runtime_paused") is False
            and (s.get("mpv_runtime_time_pos") or 0.0) > 0.1,
        )

        # Pause active clip A, then perform a normal replacement with clip B.
        engine.set_property("pause", True)
        paused_snap = _wait_for_snapshot(
            engine.runtime_snapshot,
            lambda s: s.get("mpv_runtime_paused") is True,
        )
        assert paused_snap["mpv_runtime_paused"] is True

        engine.load_stream(_TEST_LAVFI_B)
        sample1 = _wait_for_snapshot(
            engine.runtime_snapshot,
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_B
            and s.get("mpv_runtime_paused") is False
            and s.get("mpv_runtime_time_pos") is not None,
        )
        time.sleep(0.35)
        sample2 = engine.runtime_snapshot()
        assert sample2["mpv_runtime_paused"] is False
        assert float(sample2["mpv_runtime_time_pos"] or 0.0) > float(
            sample1["mpv_runtime_time_pos"] or 0.0
        )

        # Explicit pause=True replacement keeps the new stream paused at 0.0.
        engine.load_stream(_TEST_LAVFI_A, pause=True)
        p1 = _wait_for_snapshot(
            engine.runtime_snapshot,
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_A
            and s.get("mpv_runtime_paused") is True
            and s.get("mpv_runtime_time_pos") is not None,
        )
        time.sleep(0.3)
        p2 = engine.runtime_snapshot()
        assert p2["mpv_runtime_paused"] is True
        assert float(p2["mpv_runtime_time_pos"] or 0.0) == pytest.approx(
            float(p1["mpv_runtime_time_pos"] or 0.0), abs=0.05
        )

        # Explicit pause=None preserves paused state when paused...
        engine.load_stream(_TEST_LAVFI_B, pause=None)
        keep_paused = _wait_for_snapshot(
            engine.runtime_snapshot,
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_B
            and s.get("mpv_runtime_time_pos") is not None,
        )
        assert keep_paused["mpv_runtime_paused"] is True

        # ...and preserves playing state when playing.
        engine.set_property("pause", False)
        _wait_for_snapshot(
            engine.runtime_snapshot,
            lambda s: s.get("mpv_runtime_paused") is False,
        )
        engine.load_stream(_TEST_LAVFI_A, pause=None)
        keep_playing_1 = _wait_for_snapshot(
            engine.runtime_snapshot,
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_A
            and s.get("mpv_runtime_paused") is False
            and s.get("mpv_runtime_time_pos") is not None,
        )
        time.sleep(0.35)
        keep_playing_2 = engine.runtime_snapshot()
        assert keep_playing_2["mpv_runtime_paused"] is False
        assert float(keep_playing_2["mpv_runtime_time_pos"] or 0.0) > float(
            keep_playing_1["mpv_runtime_time_pos"] or 0.0
        )
    finally:
        engine.terminate()


@pytest.mark.skipif(not shutil.which("mpv"), reason="mpv binary unavailable")
def test_real_subprocess_mpv_engine_unpauses_on_normal_replace_and_honors_explicit_pause(
    tmp_path: Path,
) -> None:
    sock = tmp_path / "mpv-replace-pause.sock"
    proc = subprocess.Popen(
        [
            "mpv",
            "--vo=null",
            "--ao=null",
            "--no-terminal",
            "--idle=yes",
            "--keep-open=no",
            f"--input-ipc-server={sock}",
            _TEST_LAVFI_A,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    engine = SubprocessMpvEngine(wid=0, ipc_path=str(sock), proc=proc, spawn_settle_sec=0.0)
    try:
        assert engine.wait_for_ipc(timeout_sec=3.0) is True
        _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_paused") is False
            and (s.get("mpv_runtime_time_pos") or 0.0) > 0.1,
        )

        # Pause clip A, then perform a normal replacement with clip B.
        engine.set_property("pause", True)
        _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_paused") is True,
        )

        engine.load_stream(_TEST_LAVFI_B)
        sample1 = _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_B
            and s.get("mpv_runtime_paused") is False
            and s.get("mpv_runtime_time_pos") is not None,
        )
        time.sleep(0.35)
        sample2 = engine.runtime_snapshot(max_age_sec=0.0)
        assert sample2 is not None
        assert sample2["mpv_runtime_paused"] is False
        assert float(sample2["mpv_runtime_time_pos"] or 0.0) > float(
            sample1["mpv_runtime_time_pos"] or 0.0
        )

        # Verify global pause was cleared (so auto-next append-play also continues unpaused).
        engine.set_property("pause", True)
        _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_paused") is True,
        )
        engine.load_stream(_TEST_LAVFI_SHORT)
        engine.command_list(["loadfile", _TEST_LAVFI_B, "append-play"])
        auto_next_1 = _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_B
            and s.get("mpv_runtime_paused") is False
            and s.get("mpv_runtime_time_pos") is not None,
            timeout_sec=4.0,
        )
        time.sleep(0.35)
        auto_next_2 = engine.runtime_snapshot(max_age_sec=0.0)
        assert auto_next_2 is not None
        assert auto_next_2["mpv_runtime_paused"] is False
        assert float(auto_next_2["mpv_runtime_time_pos"] or 0.0) > float(
            auto_next_1["mpv_runtime_time_pos"] or 0.0
        )

        # Explicit pause=True replacement starts paused and stays paused.
        engine.load_stream(_TEST_LAVFI_A, pause=True)
        p1 = _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_A
            and s.get("mpv_runtime_paused") is True
            and s.get("mpv_runtime_time_pos") is not None,
        )
        time.sleep(0.3)
        p2 = engine.runtime_snapshot(max_age_sec=0.0)
        assert p2 is not None
        assert p2["mpv_runtime_paused"] is True
        assert float(p2["mpv_runtime_time_pos"] or 0.0) == pytest.approx(
            float(p1["mpv_runtime_time_pos"] or 0.0), abs=0.05
        )

        # Explicit pause=None preserves paused state...
        engine.load_stream(_TEST_LAVFI_B, pause=None)
        keep_paused = _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_B
            and s.get("mpv_runtime_time_pos") is not None,
        )
        assert keep_paused["mpv_runtime_paused"] is True

        # ...and preserves playing state.
        engine.set_property("pause", False)
        _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_paused") is False,
        )
        engine.load_stream(_TEST_LAVFI_A, pause=None)
        kp1 = _wait_for_snapshot(
            lambda: engine.runtime_snapshot(max_age_sec=0.0),
            lambda s: s.get("mpv_runtime_path") == _TEST_LAVFI_A
            and s.get("mpv_runtime_paused") is False
            and s.get("mpv_runtime_time_pos") is not None,
        )
        time.sleep(0.35)
        kp2 = engine.runtime_snapshot(max_age_sec=0.0)
        assert kp2 is not None
        assert kp2["mpv_runtime_paused"] is False
        assert float(kp2["mpv_runtime_time_pos"] or 0.0) > float(
            kp1["mpv_runtime_time_pos"] or 0.0
        )
    finally:
        engine.terminate()


# ---------------------------------------------------------------------------
# Finding 4 — Deterministic unit tests across engines, controller & player.py
# ---------------------------------------------------------------------------


def test_qt_engines_and_controller_pause_ordering_and_cold_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. LibMpvEngine ordering: pause=True before loadfile, pause=False after, pause=None omitted.
    lib = LibMpvEngine(debug=False)
    lib_cmds: list[tuple[str, ...]] = []
    monkeypatch.setattr(lib, "_command", lambda *parts: lib_cmds.append(parts))

    lib.load_stream("https://cdn.example/a.mp4")
    assert lib_cmds == [
        ("loadfile", "https://cdn.example/a.mp4", "replace"),
        ("set", "pause", "no"),
    ]

    lib_cmds.clear()
    lib.load_stream("https://cdn.example/b.mp4", pause=True)
    assert lib_cmds == [
        ("set", "pause", "yes"),
        ("loadfile", "https://cdn.example/b.mp4", "replace"),
    ]

    lib_cmds.clear()
    lib.load_stream("https://cdn.example/c.mp4", pause=None)
    assert lib_cmds == [("loadfile", "https://cdn.example/c.mp4", "replace")]

    # 2. SubprocessMpvEngine warm batch ordering + error propagation on post-load unpause failure.
    running_proc = SimpleNamespace(poll=lambda: None, pid=4242)
    sub = SubprocessMpvEngine(
        wid=10,
        ipc_path=str(tmp_path / "warm.sock"),
        proc=running_proc,
        spawn_settle_sec=0.0,
    )
    batches: list[list[list[object]]] = []
    fail_post_pause = False

    def _fake_batch(cmds: list[list[object]], **_kw) -> list[dict[str, object]]:
        batches.append([list(c) for c in cmds])
        out = []
        for idx, cmd in enumerate(cmds):
            err = (
                "pause_failed"
                if (fail_post_pause and cmd == ["set_property", "pause", False])
                else "success"
            )
            out.append({"error": err, "request_id": idx})
        return out

    sub.ipc_batch_commands = _fake_batch  # type: ignore[method-assign]

    sub.load_stream("https://cdn.example/a.mp4")
    assert batches[-1] == [
        ["loadfile", "https://cdn.example/a.mp4", "replace"],
        ["set_property", "pause", False],
    ]

    sub.load_stream("https://cdn.example/b.mp4", pause=True)
    assert batches[-1] == [
        ["set_property", "pause", True],
        ["loadfile", "https://cdn.example/b.mp4", "replace"],
    ]

    sub.load_stream("https://cdn.example/c.mp4", pause=None)
    assert batches[-1] == [["loadfile", "https://cdn.example/c.mp4", "replace"]]

    fail_post_pause = True
    with pytest.raises(RuntimeError, match="pause_failed"):
        sub.load_stream("https://cdn.example/d.mp4")

    # 3. SubprocessMpvEngine cold spawn passes --pause=yes only when pause=True.
    spawned: list[list[str]] = []
    cold_sock = tmp_path / "cold.sock"

    def _fake_popen(cmd: list[str], env: dict[str, str] | None = None):
        del env
        spawned.append(list(cmd))
        cold_sock.write_text("", encoding="utf-8")
        return SimpleNamespace(poll=lambda: None, pid=4243)

    cold_sub = SubprocessMpvEngine(
        wid=11,
        ipc_path=str(cold_sock),
        staged=StagedMpvOptions(),
        popen_factory=_fake_popen,
        spawn_settle_sec=0.0,
        log_file=str(tmp_path / "cold.log"),
    )
    cold_sub.load_stream("https://cdn.example/cold_paused.mp4", pause=True)
    assert "--pause=yes" in spawned[-1]

    cold_sock2 = tmp_path / "cold2.sock"

    def _fake_popen2(cmd: list[str], env: dict[str, str] | None = None):
        del env
        spawned.append(list(cmd))
        cold_sock2.write_text("", encoding="utf-8")
        return SimpleNamespace(poll=lambda: None, pid=4244)

    cold_sub2 = SubprocessMpvEngine(
        wid=12,
        ipc_path=str(cold_sock2),
        staged=StagedMpvOptions(),
        popen_factory=_fake_popen2,
        spawn_settle_sec=0.0,
        log_file=str(tmp_path / "cold2.log"),
    )
    cold_sub2.load_stream("https://cdn.example/cold_play.mp4")
    assert "--pause=yes" not in spawned[-1]

    # 4. QtRuntimeController maps omitted/False/True/None pause fields faithfully.
    recorded_loads: list[tuple[str, bool | None]] = []

    class _SpyEngine:
        def load_stream(self, stream, audio=None, start_pos=None, *, options=None, pause=False):
            del audio, start_pos, options
            recorded_loads.append((stream, pause))

    ctrl = QtRuntimeController(control_file="", engine=_SpyEngine())  # type: ignore[arg-type]
    for idx, extra in enumerate([{}, {"pause": False}, {"pause": True}, {"pause": None}]):
        assert (
            ctrl.handle_control_payload(
                {
                    "action": "load_stream",
                    "stream": f"https://cdn.example/{idx}.mp4",
                    "request_id": f"req-{idx}",
                    "ts": float(10 + idx),
                    **extra,
                }
            )
            is True
        )
        assert ctrl.control_state["last_ok"] is True

    assert recorded_loads == [
        ("https://cdn.example/0.mp4", False),
        ("https://cdn.example/1.mp4", False),
        ("https://cdn.example/2.mp4", True),
        ("https://cdn.example/3.mp4", None),
    ]


def test_play_now_next_temporary_restore_and_postlive_upgrade_pause_semantics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify Play now, Next, temporary restore, explicit pause, and post-live upgrade."""
    mpv_state = {"path": "", "paused": False, "commands": []}

    def _fake_mpv_command(cmd: list[object]) -> dict[str, object]:
        mpv_state["commands"].append(list(cmd))
        op = str(cmd[0])
        if op == "loadfile":
            mpv_state["path"] = str(cmd[1])
            return {"error": "success"}
        if op == "set_property" and cmd[1] == "pause":
            mpv_state["paused"] = bool(cmd[2])
            return {"error": "success"}
        if op == "get_property" and cmd[1] == "pause":
            return {"error": "success", "data": mpv_state["paused"]}
        if op == "get_property" and cmd[1] == "path":
            return {"error": "success", "data": mpv_state["path"]}
        return {"error": "success"}

    ipc_sock = tmp_path / "direct-mpv.sock"
    ipc_sock.touch()

    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "IPC_PATH", str(ipc_sock))
    monkeypatch.setattr(player, "MPV_PROC", SimpleNamespace(poll=lambda: None), raising=False)
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: False)
    monkeypatch.setattr(player, "mpv_command", _fake_mpv_command)
    monkeypatch.setattr(player, "_ACTIVE_HTTP_HEADERS", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_YTDL_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_LANG_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", False, raising=False)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_HIDDEN", False, raising=False)
    monkeypatch.setattr(player, "_LAST_SYNCED_SETTINGS_VOLUME", None, raising=False)
    monkeypatch.setattr(player, "_LAST_SYNCED_AUDIO_SETTINGS_KEY", None, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_AUDIO_DEVICE", None, raising=False)
    monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda _c: False)
    monkeypatch.setattr(player, "_add_history_entry", lambda _n: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda _n: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **_k: False)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(player, "start_mpv", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should reuse mpv")))
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(state, "SESSION_FILE", str(tmp_path / "session.json"), raising=False)
    monkeypatch.setattr(state, "QUEUE_FILE", str(tmp_path / "queue.json"), raising=False)
    monkeypatch.setattr(state, "persist_session", lambda: None)
    monkeypatch.setattr(state, "persist_queue", lambda: None)
    monkeypatch.setattr(state, "QUEUE", [], raising=False)
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)

    # 1. Play A, then pause A.
    playback_service.play_now(
        {"url": "https://cdn.example/a.mp4", "title": "A"},
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="play",
    )
    assert mpv_state["path"] == "https://cdn.example/a.mp4"
    assert mpv_state["paused"] is False

    player.mpv_set("pause", True)
    assert mpv_state["paused"] is True

    # 2. Play now B (no start_pos) must unpause the reused mpv process.
    playback_service.play_now(
        {"url": "https://cdn.example/b.mp4", "title": "B"},
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="play",
    )
    assert mpv_state["path"] == "https://cdn.example/b.mp4"
    assert mpv_state["paused"] is False
    assert state.SESSION_STATE == "playing"

    # 3. Pause B, enqueue C, then Next must unpause C.
    player.mpv_set("pause", True)
    assert mpv_state["paused"] is True
    state.QUEUE[:] = [{"url": "https://cdn.example/c.mp4", "title": "C"}]
    next_item = playback_service.advance_queue(mode="next")
    assert next_item is not None
    assert mpv_state["path"] == "https://cdn.example/c.mp4"
    assert mpv_state["paused"] is False
    assert state.SESSION_STATE == "playing"

    # 4. Temporary restore:
    #    a) Restoring an unpaused snapshot while mpv is paused must unpause.
    player.mpv_set("pause", True)
    playback_service.restore_playback_state(
        {
            "now_playing": {"url": "https://cdn.example/restored_play.mp4", "title": "Restored Play"},
            "queue": [],
            "position": None,
            "paused": False,
        }
    )
    assert mpv_state["path"] == "https://cdn.example/restored_play.mp4"
    assert mpv_state["paused"] is False
    assert state.SESSION_STATE == "playing"

    #    b) Restoring a paused snapshot must end paused.
    playback_service.restore_playback_state(
        {
            "now_playing": {"url": "https://cdn.example/restored_paused.mp4", "title": "Restored Paused"},
            "queue": [],
            "position": 12.0,
            "paused": True,
        }
    )
    assert mpv_state["path"] == "https://cdn.example/restored_paused.mp4"
    assert mpv_state["paused"] is True
    assert state.SESSION_STATE == "paused"

    # 5. Explicit play_item(pause=True) even with start_pos stays paused and publishes paused.
    player.play_item(
        {"url": "https://cdn.example/explicit_paused.mp4", "title": "Explicit Paused"},
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="play",
        start_pos=25.0,
        pause=True,
    )
    assert mpv_state["path"] == "https://cdn.example/explicit_paused.mp4"
    assert mpv_state["paused"] is True
    assert state.SESSION_STATE == "paused"

    # 6. Post-live relay spool upgrade preserves paused state instead of unpausing.
    spool = tmp_path / "relay.mkv"
    spool.write_bytes(b"mkv")
    relay_url = "http://127.0.0.1:8787/postlive/tok_pause.mkv"
    mpv_state["path"] = relay_url
    mpv_state["paused"] = True
    state.NOW_PLAYING = {"stream": relay_url, "closed": False}
    monkeypatch.setattr(player.postlive_relay, "spool_ready_path", lambda _t: str(spool))
    monkeypatch.setattr(player, "_notify_post_live_seek_ready", lambda: None)
    monkeypatch.setattr(player, "mpv_get", lambda prop: 7.5 if prop == "time-pos" else mpv_state["path"])

    verdict, _ = player._post_live_upgrade_step("tok_pause", relay_url, 0)
    assert verdict == "upgraded"
    assert mpv_state["path"] == str(spool)
    assert mpv_state["paused"] is True


def test_qt_control_load_stream_forwards_pause_semantics_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """_load_stream_in_existing_mpv -> _qt_shell_runtime_load_stream -> QtRuntimeController -> LibMpvEngine."""
    engine = LibMpvEngine(debug=False)
    engine_cmds: list[tuple[str, ...]] = []
    monkeypatch.setattr(engine, "_command", lambda *parts: engine_cmds.append(parts))
    controller = QtRuntimeController(control_file="", engine=engine)
    submitted: list[dict[str, object]] = []

    def _submit(payload: dict[str, object], *, timeout_sec: float | None = None) -> dict[str, object]:
        del timeout_sec
        submitted.append(dict(payload))
        ack = controller.handle_control_request(payload)
        return {"error": "success" if ack.get("ok") else str(ack.get("error") or "failed")}

    control_file = tmp_path / "qt-ctrl.json"
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_FILE", str(control_file))
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "missing.sock"))
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_runtime_accepts_mpv_commands", lambda: True)
    monkeypatch.setattr(
        player,
        "_qt_shell_runtime_snapshot",
        lambda max_age_sec=3.0: {
            "alive": True,
            "control_file": str(control_file),
            "mpv_runtime_initialized": True,
            "mpv_runtime_playback_active": True,
        },
    )
    monkeypatch.setattr(player, "_qt_shell_runtime_submit_control", _submit)
    monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)
    monkeypatch.setattr(state, "get_settings", lambda: {})
    monkeypatch.setattr(player, "_ACTIVE_HTTP_HEADERS", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_YTDL_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_LANG_OVERRIDES", {}, raising=False)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_FORCED_OFF", False, raising=False)
    monkeypatch.setattr(player, "_LAST_MPV_SUB_HIDDEN", False, raising=False)
    monkeypatch.setattr(player, "_LAST_SYNCED_SETTINGS_VOLUME", None, raising=False)
    monkeypatch.setattr(player, "_LAST_SYNCED_AUDIO_SETTINGS_KEY", None, raising=False)
    monkeypatch.setattr(player, "_ACTIVE_AUDIO_DEVICE", None, raising=False)

    # Normal replace -> pause=False in payload, unpauses after loadfile.
    assert player._load_stream_in_existing_mpv("https://cdn.example/qt_play.mp4") is True
    assert submitted[-1]["pause"] is False
    assert engine_cmds == [
        ("loadfile", "https://cdn.example/qt_play.mp4", "replace"),
        ("set", "pause", "no"),
    ]
    assert player._mpv_cache_get("pause", max_age_sec=5.0) is False

    # Explicit pause=True -> pauses before loadfile and updates pause cache.
    engine_cmds.clear()
    assert player._load_stream_in_existing_mpv("https://cdn.example/qt_pause.mp4", pause=True) is True
    assert submitted[-1]["pause"] is True
    assert engine_cmds == [
        ("set", "pause", "yes"),
        ("loadfile", "https://cdn.example/qt_pause.mp4", "replace"),
    ]
    assert player._mpv_cache_get("pause", max_age_sec=5.0) is True

    # Explicit pause=None -> preserves pause state (no set pause command).
    engine_cmds.clear()
    assert player._load_stream_in_existing_mpv("https://cdn.example/qt_keep.mp4", pause=None) is True
    assert submitted[-1]["pause"] is None
    assert engine_cmds == [("loadfile", "https://cdn.example/qt_keep.mp4", "replace")]


def test_cold_start_play_item_honors_explicit_pause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cold start via start_mpv must honor explicit pause=True even when start_pos is set."""
    mpv_sets: list[tuple[str, object]] = []
    started: list[str] = []

    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_load_stream_in_existing_mpv", lambda *_a, **_k: False)
    monkeypatch.setattr(player, "start_mpv", lambda stream, **_k: started.append(stream))
    monkeypatch.setattr(player, "mpv_set", lambda prop, val: mpv_sets.append((prop, val)) or True)
    monkeypatch.setattr(player, "cec_auto_on_switch", lambda _c: False)
    monkeypatch.setattr(player, "_add_history_entry", lambda _n: None)
    monkeypatch.setattr(player, "_arm_playback_start_watchdog", lambda _n: None)
    monkeypatch.setattr(player, "_prime_mpv_up_next_from_queue", lambda **_k: False)
    monkeypatch.setattr(player, "update_history_progress", lambda *_a, **_k: None)
    monkeypatch.setattr(state, "SESSION_FILE", str(tmp_path / "session.json"), raising=False)
    monkeypatch.setattr(state, "persist_session", lambda: None)
    monkeypatch.setattr(state, "NOW_PLAYING", None, raising=False)
    monkeypatch.setattr(state, "SESSION_STATE", "idle", raising=False)

    player.play_item(
        {"url": "https://cdn.example/cold_paused.mp4", "title": "Cold Paused"},
        use_resolver=False,
        cec=False,
        clear_queue=False,
        mode="play",
        start_pos=30.0,
        pause=True,
    )
    assert started == ["https://cdn.example/cold_paused.mp4"]
    assert mpv_sets == [("pause", True)]
    assert state.SESSION_STATE == "paused"


# ---------------------------------------------------------------------------
# Finding 10 — qt_shell_app.main() reaps running display inhibitor before exit
# ---------------------------------------------------------------------------


def test_qt_shell_main_shutdown_reaps_display_inhibitor_before_app_destruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit must wait briefly for the helper QProcess to finish, while pause stays async."""

    class _AsyncHelperQProcess:
        ProcessChannelMode = SimpleNamespace(ForwardedErrorChannel="fwd")
        ProcessState = SimpleNamespace(NotRunning=0, Starting=1, Running=2)

        def __init__(self, _parent=None) -> None:
            self._state = self.ProcessState.NotRunning
            self.killed = False
            self.wait_calls: list[int] = []
            self.start_calls = 0

        def setProcessChannelMode(self, _mode) -> None:  # noqa: N802
            pass

        def state(self) -> int:
            return self._state

        def start(self, _program: str, _args: list[str]) -> None:
            self.start_calls += 1
            self.killed = False
            self._state = self.ProcessState.Running

        def kill(self) -> None:
            # Asynchronous like real QProcess.kill(): state stays Running until reaped.
            self.killed = True

        def waitForFinished(self, ms: int) -> bool:  # noqa: N802
            self.wait_calls.append(ms)
            if self.killed:
                self._state = self.ProcessState.NotRunning
                return True
            return False

    created_helpers: list[_AsyncHelperQProcess] = []
    paused_flag = {"paused": False}

    qt_widgets = MagicMock()
    qt_core = MagicMock()
    qt_core.QProcess.ProcessChannelMode = _AsyncHelperQProcess.ProcessChannelMode
    qt_core.QProcess.side_effect = lambda parent=None: (
        created_helpers.append(_AsyncHelperQProcess(parent)) or created_helpers[-1]
    )

    def _run_event_loop() -> int:
        heartbeat = qt_core.QTimer.return_value.timeout.connect.call_args.args[0]
        # 1. Active video starts the inhibitor.
        heartbeat()
        assert len(created_helpers) == 1
        assert created_helpers[0].state() == _AsyncHelperQProcess.ProcessState.Running
        # 2. Pausing releases asynchronously (no waitForFinished during runtime heartbeat).
        paused_flag["paused"] = True
        heartbeat()
        assert created_helpers[0].killed is True
        assert created_helpers[0].wait_calls == []
        # 3. Resuming leaves helper running at final exit.
        paused_flag["paused"] = False
        created_helpers[0]._state = _AsyncHelperQProcess.ProcessState.NotRunning
        heartbeat()
        assert created_helpers[0].state() == _AsyncHelperQProcess.ProcessState.Running
        return 0

    def _qapplication(*_a):
        locale.setlocale(locale.LC_NUMERIC, "C.UTF-8")
        app = MagicMock()
        app.exec.side_effect = _run_event_loop
        return app

    qt_widgets.QApplication.side_effect = _qapplication

    class _Player:
        def __init__(self, **_k) -> None:
            pass

        def start(self, **_k) -> None:
            pass

        def terminate(self) -> None:
            pass

        def runtime_snapshot(self) -> dict[str, object]:
            return {
                "mpv_runtime_playback_started": True,
                "mpv_runtime_paused": paused_flag["paused"],
                "mpv_runtime_track_list": [{"type": "video", "selected": True}],
            }

    widgets = MagicMock()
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

    helper = created_helpers[0]
    assert helper.state() == _AsyncHelperQProcess.ProcessState.NotRunning
    assert len(helper.wait_calls) == 1
    assert 0 < helper.wait_calls[0] <= 500
