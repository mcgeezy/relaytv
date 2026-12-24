# SPDX-License-Identifier: GPL-3.0-only
"""Revert-proof tests for Slice B: VAAPI/QSV drivers, hwdec, drm_mode, and idle shell sync."""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

from fastapi.testclient import TestClient
import pytest

from relaytv_app import player, qt_shell_app, qt_shell_engine, routes, state, video_profile
from relaytv_app.config import (
    MIRRORED_TO_ENV,
    SETTINGS_BUS_VARS,
    normalize_drm_connector,
    normalize_drm_mode,
    normalize_video_mode,
    runtime_config,
)
from relaytv_app.main import create_app
from relaytv_app.qt_shell_engine import (
    CANONICAL_SNAPSHOT_KEYS,
    DEFAULT_SAFE_HWDEC,
    LibMpvEngine,
    QtRuntimeController,
    StagedMpvOptions,
    SubprocessMpvEngine,
    atomic_write_json,
    build_mpv_args,
    compute_load_stream_property_updates,
)


REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE_PATH = REPO_ROOT / "app" / "Dockerfile"


@pytest.fixture(autouse=True)
def _reset_player_audio_volume_tracking(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(state, "SETTINGS", dict(state.SETTINGS), raising=False)
    player._clear_active_audio_volume_state()
    yield
    player._clear_active_audio_volume_state()
    state.reset_persistence_health_for_tests()


class _MiniMpvUnixServer:
    """Minimal real UNIX domain socket mpv IPC server for deterministic tests."""

    def __init__(self, sock_path: Path, initial_props: dict[str, object]) -> None:
        self.sock_path = sock_path
        self.props = dict(initial_props)
        self.received_commands: list[list[object]] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(sock_path))
        self._sock.listen(8)
        self._sock.settimeout(0.1)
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
            with conn:
                conn.settimeout(0.5)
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
                        rid = req.get("request_id", 0)
                        self.received_commands.append(cmd)
                        resp: dict[str, object] = {"request_id": rid, "error": "success"}
                        if len(cmd) >= 2 and cmd[0] == "get_property":
                            name = str(cmd[1])
                            if name in self.props:
                                resp["data"] = self.props[name]
                            else:
                                resp["error"] = "property unavailable"
                        elif len(cmd) >= 3 and cmd[0] == "set_property":
                            self.props[str(cmd[1])] = cmd[2]
                        conn.sendall(
                            json.dumps(resp, separators=(",", ":")).encode("utf-8") + b"\n"
                        )

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def test_dockerfile_installs_vaapi_qsv_drivers_and_vainfo_via_pkg_is_installable(
    tmp_path: Path,
) -> None:
    content = DOCKERFILE_PATH.read_text(encoding="utf-8")
    expected_pkgs = ("intel-media-va-driver", "i965-va-driver", "libvpl2", "vainfo")
    for pkg in expected_pkgs:
        assert f"pkg_is_installable {pkg}" in content, f"missing pkg_is_installable guard for {pkg}"

    # Extract the main RUN apt-get block up to `apt-get install` and execute it
    # under /bin/sh with mocked apt-get / apt-cache binaries for amd64 vs arm64.
    install_end = content.index("apt-get install -y --no-install-recommends $pkgs;") + len(
        "apt-get install -y --no-install-recommends $pkgs;"
    )
    run_start = content.rindex("RUN set -eux;", 0, install_end)
    raw_run = content[run_start + len("RUN ") : install_end]
    # Unwrap Dockerfile line continuations while preserving comment lines.
    script_lines: list[str] = []
    for raw_line in raw_run.splitlines():
        stripped_cont = raw_line[:-1] if raw_line.endswith("\\") else raw_line
        script_lines.append(stripped_cont)
    shell_snippet = "\n".join(script_lines)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    installed_record = tmp_path / "installed.txt"

    apt_get = bin_dir / "apt-get"
    apt_get.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "install" ]; then\n'
        '  printf "%s\\n" "$@" > "$RECORD_FILE"\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    apt_get.chmod(0o755)

    apt_cache = bin_dir / "apt-cache"
    apt_cache.write_text(
        "#!/bin/sh\n"
        'pkg="$2"\n'
        'if [ "$FAKE_ARCH" = "arm64" ]; then\n'
        '  case "$pkg" in\n'
        "    intel-media-va-driver|i965-va-driver|libvpl2)\n"
        '      printf "  Candidate: (none)\\n"\n'
        "      exit 0\n"
        "      ;;\n"
        "  esac\n"
        "fi\n"
        'printf "  Candidate: 1.0-1\\n"\n',
        encoding="utf-8",
    )
    apt_cache.chmod(0o755)

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "RECORD_FILE": str(installed_record),
        "RELAYTV_INSTALL_QT": "0",
        "RELAYTV_INSTALL_X11_OVERLAY": "0",
        "RELAYTV_INSTALL_HEADLESS": "0",
        "RELAYTV_INSTALL_NODE": "0",
        "RELAYTV_INSTALL_OPS_TOOLS": "0",
        "RELAYTV_INSTALL_CJK_FONTS": "0",
    }

    amd64_res = subprocess.run(
        ["/bin/sh", "-c", shell_snippet],
        env={**base_env, "FAKE_ARCH": "amd64"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert amd64_res.returncode == 0, amd64_res.stderr
    amd64_installed = set(installed_record.read_text(encoding="utf-8").splitlines())
    for pkg in expected_pkgs:
        assert pkg in amd64_installed

    arm64_res = subprocess.run(
        ["/bin/sh", "-c", shell_snippet],
        env={**base_env, "FAKE_ARCH": "arm64"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert arm64_res.returncode == 0, arm64_res.stderr
    arm64_installed = set(installed_record.read_text(encoding="utf-8").splitlines())
    assert "vainfo" in arm64_installed
    assert "intel-media-va-driver" not in arm64_installed
    assert "i965-va-driver" not in arm64_installed
    assert "libvpl2" not in arm64_installed


def test_default_hwdec_and_override_precedence_across_all_three_engines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert DEFAULT_SAFE_HWDEC == "auto-safe"
    log_path = str(tmp_path / "mpv.log")
    monkeypatch.setenv("MPV_LOG_FILE", log_path)
    monkeypatch.delenv("RELAYTV_MPV_HWDEC", raising=False)
    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.delenv("RELAYTV_QT_SHELL_MPV_ARGS", raising=False)
    monkeypatch.delenv("RELAYTV_MPV_AUTO_TUNE", raising=False)

    # 1. LibMpvEngine.start()
    def _run_libmpv_start(extra_args: list[str] | None = None) -> list[tuple[str, str]]:
        opts: list[tuple[str, str]] = []
        engine = LibMpvEngine(debug=False, log_file=log_path)

        class _FakeLib:
            @staticmethod
            def mpv_create() -> int:
                return 0xBEEF

            @staticmethod
            def mpv_set_option_string(_h: object, name: bytes, val: bytes) -> int:
                opts.append((name.decode("utf-8"), val.decode("utf-8")))
                return 0

            @staticmethod
            def mpv_initialize(_h: object) -> int:
                return 0

        monkeypatch.setattr(engine, "_bind_api", lambda: setattr(engine, "_lib", _FakeLib()))
        engine.start(
            stream="",
            audio=None,
            start_pos=None,
            ipc_path=None,
            audio_device=None,
            sub_lang=None,
            volume=100.0,
            ytdl_enabled=False,
            ytdl_path=None,
            ytdl_format=None,
            ytdl_raw_options=None,
            user_agent=None,
            referrer=None,
            log_file=log_path,
            extra_args=extra_args,
        )
        assert isinstance(engine._handle, ctypes.c_void_p)
        return [pair for pair in opts if pair[0] == "hwdec"]

    assert _run_libmpv_start() == [("hwdec", "auto-safe")]

    monkeypatch.setenv("RELAYTV_MPV_HWDEC", "no")
    assert _run_libmpv_start() == [("hwdec", "no")]

    # Explicit extra_args --hwdec overrides RELAYTV_MPV_HWDEC without duplicate sets.
    assert _run_libmpv_start(extra_args=["--hwdec=vaapi"]) == [("hwdec", "vaapi")]
    assert _run_libmpv_start(extra_args=["--no-hwdec"]) == [("hwdec", "no")]

    def _hwdec_flags(argv: list[str]) -> list[str]:
        return [a for a in argv if a.startswith(("--hwdec", "--no-hwdec"))]

    # 2. qt_shell_engine.build_mpv_args() & SubprocessMpvEngine.spawn()
    monkeypatch.delenv("RELAYTV_MPV_HWDEC", raising=False)
    qt_default = build_mpv_args("https://example.com/v.mp4", wid=77, log_file=log_path)
    assert _hwdec_flags(qt_default) == ["--hwdec=auto-safe"]

    monkeypatch.setenv("RELAYTV_MPV_HWDEC", "no")
    qt_env_no = build_mpv_args("https://example.com/v.mp4", wid=77, log_file=log_path)
    assert _hwdec_flags(qt_env_no) == ["--hwdec=no"]

    monkeypatch.setenv("MPV_ARGS", "--hwdec=vaapi")
    qt_override = qt_shell_app._build_mpv_args("https://example.com/v.mp4", wid=77)
    assert _hwdec_flags(qt_override) == ["--hwdec=vaapi"]

    spawned_cmds: list[list[str]] = []

    class _AliveProc:
        pid = 4242
        returncode = None

        @staticmethod
        def poll() -> None:
            return None

    sub_engine = SubprocessMpvEngine(
        wid=88,
        ipc_path=str(tmp_path / "sub.sock"),
        mpv_env={"RELAYTV_MPV_HWDEC": "v4l2m2m-copy"},
        log_file=log_path,
        spawn_settle_sec=0.0,
        popen_factory=lambda cmd, env=None: spawned_cmds.append(list(cmd)) or _AliveProc(),
    )
    sub_engine.spawn("https://example.com/pi.mp4")
    assert _hwdec_flags(spawned_cmds[0]) == ["--hwdec=v4l2m2m-copy"]

    # 3. player._build_mpv_args()
    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.delenv("RELAYTV_MPV_HWDEC", raising=False)
    monkeypatch.setattr(player.state, "get_settings", lambda: {"volume": 80})
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")

    player_default = player._build_mpv_args("https://example.com/v.mp4", None, "x11")
    assert _hwdec_flags(player_default) == ["--hwdec=auto-safe"]

    monkeypatch.setenv("RELAYTV_MPV_HWDEC", "no")
    player_no = player._build_mpv_args("https://example.com/v.mp4", None, "x11")
    assert _hwdec_flags(player_no) == ["--hwdec=no"]

    monkeypatch.setenv("MPV_ARGS", "--hwdec=vaapi")
    player_override = player._build_mpv_args("https://example.com/v.mp4", None, "x11")
    assert _hwdec_flags(player_override) == ["--hwdec=vaapi"]

    # Headless mode without /dev/dri and without RELAYTV_MPV_HWDEC omits --hwdec.
    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.delenv("RELAYTV_MPV_HWDEC", raising=False)
    orig_exists = player.os.path.exists
    monkeypatch.setattr(
        player.os.path,
        "exists",
        lambda p: False if p == "/dev/dri" else orig_exists(p),
    )
    headless_args = player._build_mpv_args("https://example.com/v.mp4", None, "headless")
    assert _hwdec_flags(headless_args) == []


def test_hwdec_current_telemetry_across_engines_and_capabilities_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert "mpv_runtime_hwdec_current" in CANONICAL_SNAPSHOT_KEYS
    assert "hwdec-current" in qt_shell_engine.SUBPROCESS_SNAPSHOT_PROPS

    # 1. LibMpvEngine.runtime_snapshot()
    lib_engine = LibMpvEngine(debug=False)
    lib_props = {
        "pause": "no",
        "time-pos": "12.5",
        "duration": "60.0",
        "volume": "80.0",
        "mute": "no",
        "core-idle": "no",
        "eof-reached": "no",
        "path": "https://cdn.example/stream.mp4",
        "current-vo": "libmpv",
        "current-ao": "alsa",
        "hwdec-current": "vaapi",
        "aid": "1",
        "playlist-pos": "0",
        "playlist-count": "1",
    }
    monkeypatch.setattr(lib_engine, "_get_property_string", lambda k: lib_props.get(k))
    monkeypatch.setattr(lib_engine, "_get_property_node", lambda _k: None)
    lib_snap = lib_engine.runtime_snapshot()
    assert lib_snap["mpv_runtime_hwdec_current"] == "vaapi"

    # 2. SubprocessMpvEngine.runtime_snapshot() over real UNIX IPC socket
    sock_path = tmp_path / "mpv-telemetry.sock"
    srv = _MiniMpvUnixServer(
        sock_path,
        {
            "pause": False,
            "time-pos": 8.0,
            "duration": 90.0,
            "volume": 75.0,
            "mute": False,
            "core-idle": False,
            "eof-reached": False,
            "path": "https://cdn.example/pi.mp4",
            "current-vo": "gpu",
            "current-ao": "alsa",
            "hwdec-current": "v4l2m2m-copy",
            "aid": 1,
            "playlist-pos": 0,
            "playlist-count": 1,
            "demuxer-cache-state": {},
            "track-list": [],
        },
    )
    try:
        sub_engine = SubprocessMpvEngine(
            wid=1,
            ipc_path=str(sock_path),
            proc=type("_Proc", (), {"poll": staticmethod(lambda: None)})(),
        )
        sub_snap = sub_engine.runtime_snapshot(max_age_sec=0.0)
        assert sub_snap is not None
        assert sub_snap["mpv_runtime_hwdec_current"] == "v4l2m2m-copy"
    finally:
        srv.close()

    # 3. GET /runtime/capabilities surfaces Qt runtime hwdec_current, av1_hwdec, gpu_vendor
    status_file = tmp_path / "qt-status.json"
    atomic_write_json(
        str(status_file),
        {
            "runtime": "qt_shell_native",
            "alive": True,
            "qt_shell_pid": os.getpid(),
            "ts": time.time(),
            "control_file": str(tmp_path / "qt-control.json"),
            **lib_snap,
        },
    )
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", str(status_file))
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda **_kw: {
            "decode_profile": "intel_amd64_vaapi",
            "display_cap_height": 2160,
            "av1_allowed": True,
            "av1_hwdec": True,
            "gpu_vendor": "intel",
        },
    )

    client = TestClient(create_app(testing=True))
    res_qt = client.get("/runtime/capabilities")
    assert res_qt.status_code == 200
    body_qt = res_qt.json()
    assert body_qt["native_qt_mpv_runtime_hwdec_current"] == "vaapi"
    assert body_qt["hwdec_current"] == "vaapi"
    assert body_qt["av1_hwdec"] is True
    assert body_qt["gpu_vendor"] == "intel"
    assert player.current_hwdec() == "vaapi"

    # The companion dashboard can still publish a different decoder while
    # external mpv owns playback. Verify against its actual IPC socket.
    external_path = tmp_path / "external.sock"
    external = _MiniMpvUnixServer(external_path, {"hwdec-current": "nvdec-copy"})
    try:
        with monkeypatch.context() as m:
            m.setattr(player, "IPC_PATH", str(external_path))
            m.setattr(player, "qt_runtime_mode_effective", lambda: "external_mpv")
            m.setattr(player, "_qt_runtime_uses_external_mpv", lambda: True)
            m.setattr(player, "is_playing", lambda: True)
            body = client.get("/runtime/capabilities").json()
            assert body["native_qt_mpv_runtime_hwdec_current"] == "vaapi"
            assert body["hwdec_current"] == "nvdec-copy"
            assert ["get_property", "hwdec-current"] in external.received_commands
    finally:
        external.close()

    # 4. Classic mpv fallback via player.current_hwdec() when Qt shell is inactive
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", str(tmp_path / "missing-status.json"))
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: False)
    monkeypatch.setattr(player, "is_playing", lambda: True)
    monkeypatch.setattr(
        player,
        "mpv_get",
        lambda prop: "v4l2m2m-copy" if prop == "hwdec-current" else None,
    )
    monkeypatch.setattr(
        video_profile,
        "get_profile",
        lambda **_kw: {
            "decode_profile": "arm_safe",
            "display_cap_height": 1080,
            "av1_allowed": False,
            "av1_hwdec": False,
            "gpu_vendor": "broadcom",
        },
    )
    assert player.current_hwdec() == "v4l2m2m-copy"
    res_mpv = client.get("/runtime/capabilities")
    assert res_mpv.status_code == 200
    body_mpv = res_mpv.json()
    assert body_mpv["native_qt_mpv_runtime_hwdec_current"] == ""
    assert body_mpv["hwdec_current"] == "v4l2m2m-copy"
    assert body_mpv["av1_hwdec"] is False
    assert body_mpv["gpu_vendor"] == "broadcom"


def test_settings_validation_persistence_and_drm_mode_plumbing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert "RELAYTV_DRM_MODE" in SETTINGS_BUS_VARS
    assert "RELAYTV_DRM_MODE" not in MIRRORED_TO_ENV

    # Unit checks for strict vs non-strict normalizers
    assert normalize_video_mode("", strict=True) == "auto"
    assert normalize_video_mode(" DRM ", strict=True) == "drm"
    assert normalize_video_mode("bogus", strict=False) == "auto"
    assert normalize_drm_connector("card0-HDMI-A-1", strict=True) == "card0-HDMI-A-1"
    assert normalize_drm_connector("--evil", strict=False) == ""
    assert normalize_drm_mode("PREFERRED", strict=True) == "preferred"
    assert normalize_drm_mode("1920x1080@59.94i", strict=True) == "1920x1080@59.94i"
    assert normalize_drm_mode("--evil", strict=False) == ""

    # Isolate real disk state in tmp_path
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json", raising=False)
    monkeypatch.setattr(state, "QUEUE_STATE_FILE", "queue.json", raising=False)
    monkeypatch.setattr(state, "HISTORY_STATE_FILE", "history.json", raising=False)
    monkeypatch.setattr(state, "SESSION_STATE_FILE", "session.json", raising=False)
    monkeypatch.delenv("RELAYTV_DRM_MODE", raising=False)
    monkeypatch.delenv("RELAYTV_DRM_CONNECTOR", raising=False)
    monkeypatch.delenv("RELAYTV_VIDEO_MODE", raising=False)
    state.reset_persistence_health_for_tests()
    state.load_settings()

    monkeypatch.setattr(routes.player, "is_playing", lambda: False)
    monkeypatch.setattr(routes.player, "can_apply_live_runtime_settings", lambda: False)

    invalidated: list[str] = []
    monkeypatch.setattr(
        video_profile,
        "invalidate_cache",
        lambda: invalidated.append("invalidated"),
        raising=False,
    )

    client = TestClient(create_app(testing=True))

    invalid_payloads = [
        {"video_mode": "unknown"},
        {"video_mode": "drm x11"},
        {"video_mode": "--script=/tmp/evil"},
        {"drm_connector": "--script=/tmp/evil"},
        {"drm_connector": "-HDMI-A-1"},
        {"drm_connector": "HDMI-A-1 --vo=null"},
        {"drm_connector": "HDMI A 1"},
        {"drm_connector": "HDMI\nA-1"},
        {"drm_mode": "--script=/tmp/evil"},
        {"drm_mode": "3840x2160 --vo=null"},
        {"drm_mode": "3840 x 2160"},
        {"drm_mode": "3840x2160\n@60"},
        {"drm_mode": "unknown_mode"},
        {"drm_mode": "99x99"},
    ]
    for bad in invalid_payloads:
        resp = client.post("/settings", json=bad)
        assert resp.status_code == 400, f"expected 400 for {bad!r}, got {resp.status_code}"

    # Valid update persists to settings.json, updates runtime_config, and invalidates profile cache.
    ok_resp = client.post(
        "/settings",
        json={
            "video_mode": "drm",
            "drm_connector": "card0-HDMI-A-1",
            "drm_mode": "3840x2160@60",
        },
    )
    assert ok_resp.status_code == 200
    saved = ok_resp.json()["settings"]
    assert saved["video_mode"] == "drm"
    assert saved["drm_connector"] == "card0-HDMI-A-1"
    assert saved["drm_mode"] == "3840x2160@60"
    assert state.get_settings()["drm_mode"] == "3840x2160@60"
    assert runtime_config.snapshot().raw("RELAYTV_VIDEO_MODE") == "drm"
    assert runtime_config.snapshot().raw("RELAYTV_DRM_CONNECTOR") == "card0-HDMI-A-1"
    assert runtime_config.snapshot().raw("RELAYTV_DRM_MODE") == "3840x2160@60"
    assert "RELAYTV_DRM_MODE" not in os.environ
    assert invalidated == ["invalidated"]

    on_disk = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert on_disk["drm_mode"] == "3840x2160@60"

    # Startup sync populates RELAYTV_DRM_MODE from persisted settings on fresh app boot.
    monkeypatch.setattr("relaytv_app.upload_store.cleanup_uploads", lambda settings: None)
    monkeypatch.setattr("relaytv_app.postlive_relay.sweep_spool_root", lambda: 0)
    runtime_config.set_value("RELAYTV_DRM_MODE", "")
    with TestClient(create_app(testing=True)):
        assert runtime_config.snapshot().raw("RELAYTV_DRM_MODE") == "3840x2160@60"
        assert "RELAYTV_DRM_MODE" not in os.environ

    # player._build_mpv_args(..., mode="drm") emits --drm-connector and --drm-mode once.
    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.setattr(player, "_effective_audio_device", lambda settings=None: "")
    drm_args = player._build_mpv_args("https://example.com/4k.mkv", None, mode="drm")
    assert "--vo=gpu" in drm_args
    assert "--gpu-context=drm" in drm_args
    assert "--drm-connector=HDMI-A-1" in drm_args
    assert "--drm-device=/dev/dri/card0" in drm_args
    assert [a for a in drm_args if a.startswith("--drm-mode")] == ["--drm-mode=3840x2160@60"]

    # _first_wins_dedupe treats --drm-mode as a singleton.
    deduped = player._first_wins_dedupe(
        ["mpv", "--drm-mode=3840x2160@60", "--drm-mode=1920x1080@60"]
    )
    assert [a for a in deduped if a.startswith("--drm-mode")] == ["--drm-mode=3840x2160@60"]

    # Corrupt settings.json on disk self-heals on load_settings() (strict=False).
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "video_mode": "--evil",
                "drm_connector": "--script=/tmp/evil.lua",
                "drm_mode": "--script=/tmp/evil.lua",
            }
        ),
        encoding="utf-8",
    )
    state.load_settings()
    healed = state.get_settings()
    assert healed["video_mode"] == "auto"
    assert healed["drm_connector"] == ""
    assert healed["drm_mode"] == ""


def test_idle_qt_shell_audio_and_volume_live_sync_and_seamless_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. Direct unit check for Bug 1: empty audio_device resets to "auto" & StagedMpvOptions clears "auto".
    updates_auto, _ = compute_load_stream_property_updates({"audio_device": ""})
    assert updates_auto == [("audio-device", "auto")]
    updates_pinned, _ = compute_load_stream_property_updates(
        {"audio_device": "alsa/hdmi:CARD=vc4hdmi0,DEV=0"}
    )
    assert updates_pinned == [("audio-device", "alsa/hdmi:CARD=vc4hdmi0,DEV=0")]

    staged = StagedMpvOptions(audio_device="alsa/hdmi:CARD=vc4hdmi0,DEV=0", volume=80.0)
    assert staged.apply_property("audio-device", "auto") is True
    assert staged.audio_device is None

    # 2. End-to-end idle qt_shell simulation through POST /settings -> QtRuntimeController -> Engine
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json", raising=False)
    state.reset_persistence_health_for_tests()
    state.load_settings()

    control_file = tmp_path / "qt-control.json"
    status_file = tmp_path / "qt-status.json"
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_CONTROL_FILE", str(control_file))
    monkeypatch.setenv("RELAYTV_QT_RUNTIME_STATUS_FILE", str(status_file))
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")
    monkeypatch.setattr(player, "IPC_PATH", str(tmp_path / "missing-ipc.sock"))
    monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: True)
    monkeypatch.setattr(player, "_qt_runtime_uses_external_mpv", lambda: False)
    monkeypatch.setattr(player, "_qt_shell_running", lambda: True)
    monkeypatch.setattr(player, "_idle_dashboard_enabled", lambda: True)
    monkeypatch.setattr(player, "is_playing", lambda: False)
    monkeypatch.setattr(player.devices, "detect_audio_device", lambda *_a, **_kw: "")
    monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)

    engine = LibMpvEngine(debug=False)
    engine_events: list[tuple[str, object]] = []
    orig_set_property = engine.set_property

    def _record_set_property(name: str, value: object) -> None:
        engine_events.append(("set_property", (name, value)))
        orig_set_property(name, value)

    monkeypatch.setattr(
        engine, "_command", lambda *parts: engine_events.append(("command", parts))
    )
    monkeypatch.setattr(engine, "set_property", _record_set_property)

    controller = QtRuntimeController(control_file=str(control_file), engine=engine)

    def _publish_status() -> None:
        atomic_write_json(
            str(status_file),
            {
                "runtime": "qt_shell_native",
                "alive": True,
                "qt_shell_pid": os.getpid(),
                "ts": time.time(),
                "control_file": str(control_file),
                "last_control_action": controller.control_state["last_action"],
                "last_control_request_id": controller.control_state["last_request_id"],
                "last_control_handled": controller.control_state["last_handled"],
                "last_control_ok": controller.control_state["last_ok"],
                "last_control_error": controller.control_state["last_error"],
                "mpv_runtime_initialized": True,
                "mpv_runtime_core_idle": True,
                "mpv_runtime_playback_active": False,
                "mpv_runtime_stream_loaded": False,
                "mpv_runtime_playback_started": False,
                "mpv_runtime_path": "",
                "mpv_runtime_error": "",
                "mpv_runtime_sample_detail": "",
            },
        )

    _publish_status()

    orig_write_control = player._qt_shell_runtime_write_control

    def _write_and_dispatch(payload: dict[str, object]) -> dict[str, object]:
        res = orig_write_control(payload)
        controller.handle_control_file()
        _publish_status()
        return res

    monkeypatch.setattr(player, "_qt_shell_runtime_write_control", _write_and_dispatch)

    assert player.is_playing() is False
    assert player._qt_shell_runtime_accepts_mpv_commands() is True
    assert player.can_apply_live_runtime_settings() is True

    client = TestClient(create_app(testing=True))

    # Step A: While idle, pin ALSA HDMI sink and volume=35 via POST /settings.
    pin_resp = client.post(
        "/settings",
        json={"audio_device": "alsa/hdmi:CARD=vc4hdmi0,DEV=0", "volume": 35},
    )
    assert pin_resp.status_code == 200
    pin_body = pin_resp.json()
    assert pin_body["playing"] is False
    assert "audio_device" in pin_body["live_applied"]
    assert "volume" in pin_body["live_applied"]
    assert ("set_property", ("volume", 35.0)) in engine_events
    assert (
        "set_property",
        ("audio-device", "alsa/hdmi:CARD=vc4hdmi0,DEV=0"),
    ) in engine_events

    # Step B: Reset audio_device="" (Auto) while still idle -> updates live engine to "auto".
    engine_events.clear()
    reset_resp = client.post("/settings", json={"audio_device": ""})
    assert reset_resp.status_code == 200
    assert "audio_device" in reset_resp.json()["live_applied"]
    assert ("set_property", ("audio-device", "auto")) in engine_events

    # Step C: Simulate settings changed while runtime control was temporarily unreachable
    # (e.g. startup race: shell started with pinned sink, then settings reset to "" before
    # control ack was available) -> _load_stream_in_existing_mpv catches up and honors "auto"
    # and configured volume atomically before loadfile!
    player._record_startup_audio_volume_state("alsa/hdmi:CARD=vc4hdmi0,DEV=0", 80.0)
    engine_events.clear()
    assert player._load_stream_in_existing_mpv("https://cdn.example/video.mp4") is True
    assert ("set_property", ("audio-device", "auto")) in engine_events
    assert ("set_property", ("volume", 35.0)) in engine_events
    assert engine_events[-3:] == [
        ("command", ("loadfile", "https://cdn.example/video.mp4", "replace")),
        ("set_property", ("pause", False)),
        ("command", ("set", "pause", "no")),
    ]

    # Step D: SubprocessMpvEngine running IPC load_stream resets pinned audio_device="" -> "auto"
    # before issuing loadfile.
    sub_sock = tmp_path / "sub-reset.sock"
    srv = _MiniMpvUnixServer(sub_sock, {"audio-device": "alsa/hdmi:CARD=vc4hdmi0,DEV=0"})
    try:
        sub_engine = SubprocessMpvEngine(
            wid=12,
            ipc_path=str(sub_sock),
            staged=StagedMpvOptions(
                audio_device="alsa/hdmi:CARD=vc4hdmi0,DEV=0",
                volume=35.0,
            ),
            proc=type("_RunningProc", (), {"poll": staticmethod(lambda: None)})(),
        )
        sub_engine.load_stream(
            "https://cdn.example/second.mp4",
            options={"audio_device": ""},
        )
        assert sub_engine.staged.audio_device is None
        assert srv.props["audio-device"] == "auto"
        assert ["set_property", "audio-device", "auto"] in srv.received_commands
        set_idx = srv.received_commands.index(["set_property", "audio-device", "auto"])
        load_idx = srv.received_commands.index(
            ["loadfile", "https://cdn.example/second.mp4", "replace"]
        )
        assert set_idx < load_idx
    finally:
        srv.close()


def test_play_temporary_volume_override_not_clobbered_and_seamless_skips_audio_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(state, "STATE_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(state, "SETTINGS_STATE_FILE", "settings.json", raising=False)
    state.reset_persistence_health_for_tests()
    state.load_settings()
    state.update_settings({"volume": 100, "audio_device": ""})

    audio_probe_calls = 0

    def _counting_effective_audio(_settings=None) -> str:
        nonlocal audio_probe_calls
        audio_probe_calls += 1
        return ""

    monkeypatch.setattr(player, "_effective_audio_device", _counting_effective_audio)
    monkeypatch.setattr(player.youtube_stream, "proxy_url", lambda u: u)
    monkeypatch.setenv("RELAYTV_MPV_SEAMLESS_REPLACE", "1")

    # Classic mpv IPC path: shell launched with volume=100, audio_device="" (Auto)
    ipc_sock = tmp_path / "mpv-temp-vol.sock"
    srv = _MiniMpvUnixServer(ipc_sock, {"volume": 100.0, "audio-device": "auto"})
    try:
        dummy_proc = type("_RunningProc", (), {"poll": staticmethod(lambda: None)})()
        monkeypatch.setattr(player, "IPC_PATH", str(ipc_sock))
        monkeypatch.setattr(player, "MPV_PROC", dummy_proc)
        monkeypatch.setattr(player, "_qt_shell_backend_enabled", lambda: False)
        monkeypatch.setattr(player, "_is_playing", lambda: True)
        player._record_startup_audio_volume_state("", 100.0)

        # Simulate POST /play_temporary volume_override=0.2 -> mpv_set("volume", 20.0) without persisting
        player.mpv_set("volume", 20.0)
        assert srv.props["volume"] == 20.0
        srv.received_commands.clear()

        assert player._load_stream_in_existing_mpv("https://cdn.example/alert.mp4") is True
        # Volume override MUST remain 20.0 (no set_property volume=100.0!) and 0 audio probes ran!
        assert srv.props["volume"] == 20.0
        assert not any(
            cmd[:2] == ["set_property", "volume"] for cmd in srv.received_commands
        )
        assert audio_probe_calls == 0
    finally:
        srv.close()

    # Also pin player._build_mpv_args --no-hwdec, RELAYTV_MODE=headless, and drm_mode highest/index.
    monkeypatch.setenv("MPV_ARGS", "--no-hwdec")
    args_no_hwdec = player._build_mpv_args("https://example.com/v.mp4", None, "x11")
    assert [a for a in args_no_hwdec if "hwdec" in a] == ["--no-hwdec"]

    monkeypatch.delenv("MPV_ARGS", raising=False)
    monkeypatch.delenv("RELAYTV_MPV_HWDEC", raising=False)
    monkeypatch.setenv("RELAYTV_MODE", "headless")
    _orig_exists = os.path.exists
    monkeypatch.setattr(
        player.os.path, "exists", lambda p: False if p == "/dev/dri" else _orig_exists(p)
    )
    args_headless = player._build_mpv_args("https://example.com/v.mp4", None, "auto")
    assert not any("hwdec" in a for a in args_headless)

    from relaytv_app.config import normalize_drm_mode

    assert normalize_drm_mode("highest", strict=True) == "highest"
    assert normalize_drm_mode("0", strict=True) == "0"


@pytest.mark.parametrize("splash", [True, False])
@pytest.mark.parametrize(
    "connector,extra,expected",
    [
        ("card12-DVI-D-1", "", ["--drm-device=/dev/dri/card12", "--drm-connector=DVI-D-1"]),
        ("HDMI-A-1", "", ["--drm-connector=HDMI-A-1"]),
        ("card1-DP-1", "--drm-device=/dev/dri/card2", ["--drm-device=/dev/dri/card2", "--drm-connector=DP-1"]),
        ("card1-DP-1", "--drm-connector=DP-2", ["--drm-connector=DP-2"]),
    ],
)
def test_classic_drm_uses_mpv_card_and_connector(monkeypatch, splash, connector, extra, expected):
    monkeypatch.setattr(state, "get_settings", lambda: {"drm_connector": connector})
    monkeypatch.setenv("RELAYTV_SPLASH_ARGS" if splash else "MPV_ARGS", extra)
    if splash:
        args = player._build_splash_args("splash.png", mode="drm")
    else:
        args = player._build_mpv_args("https://example.com/movie.mkv", None, mode="drm")
    assert sorted(a for a in args if a.startswith(("--drm-device=", "--drm-connector="))) == sorted(expected)
