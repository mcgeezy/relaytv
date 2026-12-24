# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import os
from pathlib import Path
import pwd
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from relaytv_app import container_entrypoint


ROOT_DIR = Path(__file__).resolve().parents[1]


def _copy_host_installer(tmp_path: Path) -> Path:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    installer = scripts_dir / "install.sh"
    shutil.copy2(ROOT_DIR / "scripts" / "install.sh", installer)
    return installer


def _clean_installer_env(env_overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("RELAYTV_") or key in (
            "DISPLAY",
            "MPV_AUDIO_DEVICE",
            "PORT",
            "QT_QPA_PLATFORM",
            "WAYLAND_DISPLAY",
            "XAUTHORITY",
            "XDG_RUNTIME_DIR",
            "XDG_SESSION_TYPE",
        ):
            env.pop(key, None)
    env.update(
        {
            "RELAYTV_TARGET_USER": pwd.getpwuid(os.getuid()).pw_name,
            "RELAYTV_CEC_ENABLED": "0",
            "RELAYTV_PI_VIDEO_DEVICES_ENABLED": "0",
        }
    )
    if env_overrides:
        env.update(env_overrides)
    return env


def _run_host_installer(
    tmp_path: Path,
    args: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    installer = _copy_host_installer(tmp_path)
    env = _clean_installer_env(env_overrides)
    return subprocess.run(
        [str(installer), *(args or ["--mode", "headless"])],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def _extract_bash_function(script_path: Path, func_name: str) -> str:
    text = script_path.read_text(encoding="utf-8")
    marker = f"{func_name}() {{"
    start = text.index(marker)
    depth = 0
    for idx in range(start, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    raise AssertionError(f"Could not extract {func_name} from {script_path}")


# --- Finding 1: emit_env_line & parse_dotenv_scalar quoting/round-trip -------


@pytest.mark.parametrize(
    ("raw_val", "expected_line"),
    [
        ("--osd-playing-msg=${media-title}", "KEY='--osd-playing-msg=${media-title}'"),
        ("value with spaces", "KEY='value with spaces'"),
        ("  leading", "KEY='  leading'"),
        ("trailing  ", "KEY='trailing  '"),
        ("hash#comment", "KEY='hash#comment'"),
        ("back\\slash", "KEY='back\\slash'"),
        ("back`tick`", "KEY='back`tick`'"),
        ("semi;amp&pipe|paren()", "KEY='semi;amp&pipe|paren()'"),
        ('double"quote', 'KEY=\'double"quote\''),
        ("line1\r\nline2", "KEY=line1line2"),
        (
            "--osd-playing-msg='${media-title}' # \"quote\" \\ `cmd`",
            'KEY="--osd-playing-msg=\'\\${media-title}\' # \\"quote\\" \\\\ `cmd`"',
        ),
    ],
)
def test_emit_env_line_quotes_special_characters_and_strips_newlines(
    raw_val: str, expected_line: str
) -> None:
    emit_fn = _extract_bash_function(ROOT_DIR / "scripts" / "install.sh", "emit_env_line")
    res = subprocess.run(
        ["bash", "-c", f'set -euo pipefail\n{emit_fn}\nemit_env_line KEY "$1"', "bash", raw_val],
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == expected_line + "\n"


@pytest.mark.parametrize("script_rel", ["scripts/install.sh", "install.sh", "scripts/doctor.sh"])
@pytest.mark.parametrize(
    "scalar",
    [
        "--osd-playing-msg=${media-title}",
        "--osd-playing-msg='${media-title}'",
        "it's a \"quoted\" $var with \\backslash\\ and `ticks` # comment",
        'escaped\\"quote\\$dollar\\\\slash\\`tick\'',
        "semi;colon&amp|pipe(paren) # hash",
        "  leading and trailing spaces  ",
        "plain-scalar_1.0:/path",
    ],
)
def test_parse_dotenv_scalar_round_trips_across_all_scripts(
    script_rel: str, scalar: str
) -> None:
    emit_fn = _extract_bash_function(ROOT_DIR / "scripts" / "install.sh", "emit_env_line")
    parse_fn = _extract_bash_function(ROOT_DIR / script_rel, "parse_dotenv_scalar")
    res = subprocess.run(
        [
            "bash",
            "-c",
            f'set -euo pipefail\n{emit_fn}\n{parse_fn}\n'
            'line="$(emit_env_line TEST_KEY "$1")"\n'
            'parse_dotenv_scalar "$line"',
            "bash",
            scalar,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == scalar


@pytest.mark.parametrize("scalar", [
    "/data/it's `archive`.json",
    "it's a \"quoted\" $var with \\backslash\\ and `ticks` # comment",
    "literal '\\`tick\\`' and ${media-title}",
])
def test_emitted_dotenv_round_trips_through_compose(tmp_path: Path, scalar: str) -> None:
    if not shutil.which("docker") or subprocess.run(
        ["docker", "compose", "version"], capture_output=True, check=False
    ).returncode:
        pytest.skip("Docker Compose is unavailable")
    emit_fn = _extract_bash_function(ROOT_DIR / "scripts" / "install.sh", "emit_env_line")
    emitted = subprocess.check_output(
        ["bash", "-c", f'{emit_fn}\nemit_env_line REVIEW_VALUE "$1"', "bash", scalar],
        text=True,
    )
    (tmp_path / ".env").write_text(emitted, encoding="utf-8")
    compose = tmp_path / "compose.yml"
    compose.write_text(
        "services:\n  review:\n    image: alpine\n    environment:\n"
        "      REVIEW_VALUE: ${REVIEW_VALUE}\n", encoding="utf-8"
    )
    result = subprocess.run(
        ["docker", "compose", "--project-directory", str(tmp_path), "-f", str(compose),
         "config", "--environment"],
        capture_output=True, text=True, check=False,
        env={k: v for k, v in os.environ.items() if k != "REVIEW_VALUE"},
    )
    assert result.returncode == 0, result.stderr
    assert f"REVIEW_VALUE={scalar}" in result.stdout.splitlines()


def test_installer_rerun_preserves_complex_dotenv_values_without_corruption(
    tmp_path: Path,
) -> None:
    mpv_args = "--osd-playing-msg='${media-title}' # \"quoted\" \\ `tick`"
    state_file = "/data/it's a \"state\" $file \\ `path` #1.json"

    first = _run_host_installer(
        tmp_path,
        args=["--mode", "headless"],
        env_overrides={
            "RELAYTV_QT_SHELL_MPV_ARGS": mpv_args,
            "RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE": state_file,
        },
    )
    assert first.returncode == 0, first.stderr
    first_env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert (
        'RELAYTV_QT_SHELL_MPV_ARGS="--osd-playing-msg=\'\\${media-title}\' # \\"quoted\\" \\\\ `tick`"\n'
        in first_env
    )
    assert (
        'RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE="/data/it\'s a \\"state\\" \\$file \\\\ `path` #1.json"\n'
        in first_env
    )

    shutil.rmtree(tmp_path / "scripts")
    second = _run_host_installer(tmp_path, args=["--mode", "headless"])
    assert second.returncode == 0, second.stderr
    second_env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert (
        'RELAYTV_QT_SHELL_MPV_ARGS="--osd-playing-msg=\'\\${media-title}\' # \\"quoted\\" \\\\ `tick`"\n'
        in second_env
    )
    assert (
        'RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE="/data/it\'s a \\"state\\" \\$file \\\\ `path` #1.json"\n'
        in second_env
    )
    assert f"RELAYTV_QT_SHELL_MPV_ARGS: {mpv_args}" in second.stdout


# --- Finding 2: DISPLAY / WAYLAND_DISPLAY / XDG_SESSION_TYPE leak ------------


def test_headless_override_explicitly_blanks_display_and_session_vars(
    tmp_path: Path,
) -> None:
    shutil.copy2(ROOT_DIR / "docker-compose.release.yml", tmp_path / "docker-compose.yml")
    res = _run_host_installer(
        tmp_path,
        args=["--mode", "headless", "--use-shell-env"],
        env_overrides={
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_SESSION_TYPE": "wayland",
        },
    )
    assert res.returncode == 0, res.stderr
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    override = (tmp_path / "docker-compose.override.yml").read_text(encoding="utf-8")

    # .env must continue omitting DISPLAY= and WAYLAND_DISPLAY=
    assert "DISPLAY=" not in env_text
    assert "WAYLAND_DISPLAY=" not in env_text

    # Override must explicitly blank them so host desktop shell vars do not leak
    assert 'DISPLAY: ""' in override
    assert 'WAYLAND_DISPLAY: ""' in override
    assert 'XDG_SESSION_TYPE: ""' in override
    assert 'RELAYTV_HOST_SESSION_TYPE: ""' in override

    if shutil.which("docker") is not None:
        env = os.environ.copy()
        env.update(
            {
                "DISPLAY": ":0",
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_SESSION_TYPE": "wayland",
            }
        )
        cfg = subprocess.run(
            ["docker", "compose", "config"],
            cwd=tmp_path,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert cfg.returncode == 0, cfg.stderr
        assert 'DISPLAY: ""' in cfg.stdout
        assert 'WAYLAND_DISPLAY: ""' in cfg.stdout
        assert 'XDG_SESSION_TYPE: ""' in cfg.stdout
        assert 'RELAYTV_HOST_SESSION_TYPE: ""' in cfg.stdout


def test_drm_override_blanks_display_and_stays_valid_with_nvidia(
    tmp_path: Path,
) -> None:
    shutil.copy2(ROOT_DIR / "docker-compose.release.yml", tmp_path / "docker-compose.yml")
    installer = _copy_host_installer(tmp_path)
    text = installer.read_text(encoding="utf-8")
    text = text.replace(
        'DRM_CONNECTOR_DETECTED="$(detect_connected_drm_connector)"',
        'DRM_CONNECTOR_DETECTED="HDMI-A-1"',
        1,
    ).replace(
        'NVIDIA_DEVICE_DETECTED="$(detect_nvidia_device)"',
        'NVIDIA_DEVICE_DETECTED="1"',
        1,
    )
    installer.write_text(text, encoding="utf-8")

    env = _clean_installer_env(
        {
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_SESSION_TYPE": "wayland",
            "RELAYTV_NVIDIA_DOCKER_TOOLKIT": "1",
            "RELAYTV_NVIDIA_CDI": "0",
        }
    )
    res = subprocess.run(
        [str(installer), "--mode", "drm", "--use-shell-env"],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    override = (tmp_path / "docker-compose.override.yml").read_text(encoding="utf-8")

    assert "DISPLAY=" not in env_text
    assert "WAYLAND_DISPLAY=" not in env_text
    assert "XDG_SESSION_TYPE=tty\n" in env_text
    assert 'DISPLAY: ""' in override
    assert 'WAYLAND_DISPLAY: ""' in override
    assert 'XDG_SESSION_TYPE: ""' not in override
    assert "gpus: all" in override
    assert override.count("environment:") == 1

    if shutil.which("docker") is not None:
        cfg = subprocess.run(
            ["docker", "compose", "config"],
            cwd=tmp_path,
            env={**env, "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"},
            check=False,
            capture_output=True,
            text=True,
        )
        assert cfg.returncode == 0, cfg.stderr
        assert 'DISPLAY: ""' in cfg.stdout
        assert 'WAYLAND_DISPLAY: ""' in cfg.stdout


def test_nvidia_cdi_override_emits_cdi_reservation_and_validates(
    tmp_path: Path,
) -> None:
    shutil.copy2(ROOT_DIR / "docker-compose.release.yml", tmp_path / "docker-compose.yml")
    installer = _copy_host_installer(tmp_path)
    text = installer.read_text(encoding="utf-8")
    text = text.replace(
        'NVIDIA_DEVICE_DETECTED="$(detect_nvidia_device)"',
        'NVIDIA_DEVICE_DETECTED="1"',
        1,
    )
    installer.write_text(text, encoding="utf-8")

    env = _clean_installer_env(
        {
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_SESSION_TYPE": "wayland",
            "RELAYTV_NVIDIA_DOCKER_TOOLKIT": "1",
            "RELAYTV_NVIDIA_CDI": "1",
        }
    )
    res = subprocess.run(
        [str(installer), "--mode", "wayland", "--use-shell-env"],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    override = (tmp_path / "docker-compose.override.yml").read_text(encoding="utf-8")

    assert "driver: cdi" in override
    assert "nvidia.com/gpu=all" in override
    assert "capabilities: [gpu]" in override
    assert "gpus: all" not in override
    assert override.count("environment:") == 1

    if shutil.which("docker") is not None:
        cfg = subprocess.run(
            ["docker", "compose", "config"],
            cwd=tmp_path,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert cfg.returncode == 0, cfg.stderr
        assert "driver: cdi" in cfg.stdout
        assert "nvidia.com/gpu=all" in cfg.stdout


DRM_QT_ENV = {
    "RELAYTV_MODE": "drm-qt",
    "RELAYTV_VIDEO_MODE": "drm",
    "RELAYTV_PLAYER_BACKEND": "qt",
    "XDG_SESSION_TYPE": "tty",
    "RELAYTV_HOST_SESSION_TYPE": "tty",
    "QT_QPA_PLATFORM": "eglfs",
    "QT_QPA_EGLFS_INTEGRATION": "eglfs_kms",
    "RELAYTV_QT_RUNTIME_MODE": "embed",
    "RELAYTV_QT_LIBMPV": "1",
    "RELAYTV_QT_OVERLAY_ENABLED": "1",
    "RELAYTV_QT_OVERLAY_TOPLEVEL": "0",
    "RELAYTV_QT_NATIVE_TOASTS": "0",
    "RELAYTV_QT_NATIVE_IDLE": "0",
    "RELAYTV_X11_OVERLAY": "0",
    "RELAYTV_HEADLESS_REMOTE_ENABLED": "0",
}

OLD_DISPLAY_ENV = {
    "DISPLAY": ":99",
    "WAYLAND_DISPLAY": "wayland-0",
    "XAUTHORITY": "/tmp/.Xauthority",
    "XDG_SESSION_TYPE": "wayland",
    "RELAYTV_HOST_SESSION_TYPE": "wayland",
    "QT_QPA_PLATFORM": "xcb",
    "QT_QPA_EGLFS_INTEGRATION": "none",
    "RELAYTV_VIDEO_MODE": "x11",
    "RELAYTV_PLAYER_BACKEND": "mpv",
    "RELAYTV_QT_SHELL_MODULE": "old.shell",
    "RELAYTV_QT_RUNTIME_MODE": "external_mpv",
    "RELAYTV_QT_LIBMPV": "0",
    "RELAYTV_QT_OVERLAY_ENABLED": "0",
    "RELAYTV_QT_OVERLAY_TOPLEVEL": "1",
    "RELAYTV_QT_NATIVE_TOASTS": "1",
    "RELAYTV_QT_NATIVE_IDLE": "1",
    "RELAYTV_X11_OVERLAY": "1",
    "RELAYTV_HEADLESS_REMOTE_ENABLED": "1",
}


@pytest.fixture
def drm_installer(tmp_path: Path):
    # Exercise the installer against a fake connector and no host sessions or devices.
    installer = _copy_host_installer(tmp_path)
    script = installer.read_text()
    for path in ("/dev/", "/sys/", "/proc/", "/run/user", "/tmp/.X11-unix"):
        script = script.replace(path, f"{tmp_path}{path}")
    script = script.replace(f"{tmp_path}/dev/null", "/dev/null")
    script = script.replace("\ndetect_via_loginctl\n", "\n")
    script = script.replace(
        'NVIDIA_DEVICE_DETECTED="$(detect_nvidia_device)"', "NVIDIA_DEVICE_DETECTED=0"
    )
    script = script.replace("detect_cec_device_nodes() {", "detect_cec_device_nodes() { return 0;")
    installer.write_text(script)
    status = tmp_path / "sys/class/drm/card1-HDMI-A-1/status"
    status.parent.mkdir(parents=True)
    status.write_text("disconnected\n")
    (tmp_path / "dev/dri").mkdir(parents=True)
    (tmp_path / ".Xauthority").touch()
    (tmp_path / "tmp/.X11-unix").mkdir(parents=True)
    env = _clean_installer_env(
        {
            "RELAYTV_TARGET_HOME": str(tmp_path),
            "RELAYTV_IMAGE_REF": "example.test/relaytv:local",
            "RELAYTV_NVIDIA_DOCKER_TOOLKIT": "0",
            "RELAYTV_NVIDIA_CDI": "0",
        }
    )
    dotenv = tmp_path / ".env"
    def install(*args, **overrides):
        result = subprocess.run(
            [str(installer), *args],
            cwd=tmp_path,
            env={**env, **overrides},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        rows = [
            line.split("=", 1)
            for line in dotenv.read_text().splitlines()
            if line and not line.startswith("#")
        ]
        assert len(dict(rows)) == len(rows)
        return dict(rows)

    return installer, status, env, install


@pytest.mark.parametrize(
    ("previous_mode", "rollback"), [("headless", "drm"), ("wayland", "auto"), ("x11", "headless")]
)
def test_drm_qt_installer_switch_update_and_rollback(
    tmp_path: Path,
    previous_mode: str,
    rollback: str,
    drm_installer,
) -> None:
    installer, status, env, install = drm_installer
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        f"RELAYTV_MODE={previous_mode}\n"
        + "".join(f"{key}={value}\n" for key, value in OLD_DISPLAY_ENV.items())
    )

    offline = subprocess.run(
        [str(installer), "--mode", "drm-qt"], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert offline.returncode == 3 and "no connected DRM output" in offline.stderr
    assert f"RELAYTV_MODE={previous_mode}\n" in dotenv.read_text()
    status.write_text("connected\n")
    if previous_mode == "headless":
        settings = install(RELAYTV_INSTALL_MODE="drm-qt")
    else:
        settings = install("--mode", "drm-qt", "--use-shell-env", **OLD_DISPLAY_ENV)
    assert DRM_QT_ENV.items() <= settings.items()
    assert (
        not {"DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "RELAYTV_QT_SHELL_MODULE"}
        & settings.keys()
    )
    assert settings["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-1"
    override = (tmp_path / "docker-compose.override.yml").read_text()
    assert '      DISPLAY: ""' in override and '      WAYLAND_DISPLAY: ""' in override
    assert ".Xauthority" not in override and ".X11-unix" not in override
    assert "/dev/dri" in override

    status.write_text("disconnected\n")
    updated = install()
    assert DRM_QT_ENV.items() <= updated.items()
    assert updated["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-1"

    status.write_text("connected\n")
    if rollback == "auto":
        assert DRM_QT_ENV.items() <= install("--mode", "auto").items()
        return

    classic = install("--mode", rollback)
    if rollback == "headless":
        assert classic["RELAYTV_MODE"] == "headless"
        assert classic["RELAYTV_HEADLESS_REMOTE_ENABLED"] == "1"
    else:
        assert classic["RELAYTV_MODE"] == classic["RELAYTV_VIDEO_MODE"] == "drm"
        assert classic["RELAYTV_PLAYER_BACKEND"] == "mpv"
        assert classic["QT_QPA_PLATFORM"] == "offscreen"
    assert "QT_QPA_EGLFS_INTEGRATION" not in classic
    assert not any(key.startswith("RELAYTV_QT_") for key in classic)
    assert "RELAYTV_SPLASH" not in classic
    assert "RELAYTV_X11_OVERLAY" not in classic

    if rollback == "drm":
        # A connected TV must not undo an explicit classic rollback on update.
        saved = install()
        assert saved["RELAYTV_MODE"] == "drm"
        assert saved["RELAYTV_PLAYER_BACKEND"] == "mpv"
        assert saved["RELAYTV_DRM_CLASSIC"] == "1"
        desktop = install("--use-shell-env", XDG_SESSION_TYPE="x11", DISPLAY=":0")
        assert desktop["RELAYTV_MODE"] == "drm"
        status.write_text("disconnected\n")
        assert install()["RELAYTV_MODE"] == "drm"
        status.write_text("connected\n")
        auto = install(RELAYTV_INSTALL_MODE="auto")
        assert DRM_QT_ENV.items() <= auto.items()
        assert "RELAYTV_DRM_CLASSIC" not in auto


def test_drm_migration_preserves_connected_tv_and_offline_rollback(tmp_path, drm_installer):
    _, first, _, install = drm_installer
    second = first.parents[1] / "card1-HDMI-A-2/status"
    second.parent.mkdir()
    first.write_text("connected\n")
    second.write_text("connected\n")
    (tmp_path / ".env").write_text(
        "RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=HDMI-A-2\n"
        "RELAYTV_PLAYER_BACKEND=mpv\nQT_QPA_PLATFORM=offscreen\n"
    )
    migrated = install()
    assert DRM_QT_ENV.items() <= migrated.items()
    assert migrated["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-2"
    assert install()["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-2"

    second.write_text("disconnected\n")
    assert install()["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-1"
    first.write_text("disconnected\n")
    classic = install(RELAYTV_INSTALL_MODE="drm")
    assert classic["RELAYTV_MODE"] == "drm"
    assert classic["RELAYTV_PLAYER_BACKEND"] == "mpv"
    first.write_text("connected\n")
    assert install()["RELAYTV_MODE"] == "drm"
    switched = install("--mode", "drm-qt")
    assert "RELAYTV_DRM_CLASSIC" not in switched
    assert DRM_QT_ENV.items() <= switched.items()


def test_drm_migration_waits_for_compatible_image(tmp_path, drm_installer):
    _, status, _, install = drm_installer
    status.write_text("connected\n")
    (tmp_path / ".env").write_text("RELAYTV_MODE=drm\n")
    old = install(RELAYTV_IMAGE_REF="ghcr.io/mcgeezy/relaytv:v0.15.0")
    assert old["RELAYTV_MODE"] == "drm"
    assert "RELAYTV_DRM_CLASSIC" not in old
    new = install(RELAYTV_IMAGE_REF="ghcr.io/mcgeezy/relaytv:0.16.0")
    assert DRM_QT_ENV.items() <= new.items()


@pytest.mark.parametrize("session", ["wayland", "x11"])
def test_drm_migration_keeps_active_desktop_precedence(tmp_path, drm_installer, session):
    _, status, _, install = drm_installer
    status.write_text("connected\n")
    (tmp_path / ".env").write_text("RELAYTV_MODE=drm\n")
    desktop = install("--use-shell-env", XDG_SESSION_TYPE=session, DISPLAY=":0")
    assert desktop["RELAYTV_MODE"] == session


@pytest.mark.parametrize("previous", [{}, OLD_DISPLAY_ENV], ids=["clean", "switch"])
def test_drm_qt_entrypoint_mode_alone(monkeypatch: pytest.MonkeyPatch, previous: dict) -> None:
    inherited = {"RELAYTV_MODE": "drm-qt", **previous}
    if previous:
        inherited.update(
            RELAYTV_PORT="9797",
            RELAYTV_SPLASH="1",
            RELAYTV_QT_OVERLAY_URL="old",
            WAYLAND_SOCKET="12",
        )
    monkeypatch.setattr(os, "environ", inherited)
    monkeypatch.setattr(container_entrypoint, "_normalize_path_env", lambda env: None)
    monkeypatch.setattr(container_entrypoint, "_prune_persisted_ytdlp", lambda env: None)
    monkeypatch.setattr(container_entrypoint, "_activate_pi_ffmpeg", lambda env: None)
    monkeypatch.setattr(container_entrypoint, "_sync_legacy_brand_assets", lambda: None)
    monkeypatch.setattr(container_entrypoint, "_host_model", lambda: "")
    monkeypatch.setattr(
        container_entrypoint, "_start_headless_remote", lambda env: pytest.fail("Xvfb")
    )
    launched = []

    def launch(args, *, env):
        launched.append(env)
        return SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(container_entrypoint.subprocess, "Popen", launch)
    assert container_entrypoint.main(["dummy-server"]) == 0
    [server_env] = launched
    assert DRM_QT_ENV.items() <= server_env.items()
    assert server_env["RELAYTV_QT_SHELL_MODULE"] == "relaytv_app.qt_shell_app"
    assert server_env["RELAYTV_SPLASH"] == "0"
    port = 9797 if previous else 8787
    assert server_env["RELAYTV_QT_OVERLAY_URL"] == f"http://127.0.0.1:{port}/x11/overlay"
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XAUTHORITY"):
        assert key not in server_env and key not in os.environ


def test_entrypoint_clears_inherited_display_vars_in_drm_and_non_remote_headless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. DRM mode clears DISPLAY and WAYLAND_DISPLAY, preserves XDG_SESSION_TYPE=tty
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "tty")
    drm_env = {
        "RELAYTV_MODE": "drm",
        "DISPLAY": ":0",
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_SESSION_TYPE": "tty",
    }
    container_entrypoint._normalize_runtime_defaults(drm_env)
    assert "DISPLAY" not in drm_env
    assert "WAYLAND_DISPLAY" not in drm_env
    assert "DISPLAY" not in os.environ
    assert "WAYLAND_DISPLAY" not in os.environ
    assert drm_env["XDG_SESSION_TYPE"] == "tty"

    # 2. Headless mode with RELAYTV_HEADLESS_REMOTE_ENABLED=0 clears all four
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("RELAYTV_HOST_SESSION_TYPE", "wayland")
    headless_env = {
        "RELAYTV_MODE": "headless",
        "RELAYTV_HEADLESS_REMOTE_ENABLED": "0",
        "DISPLAY": ":0",
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_SESSION_TYPE": "wayland",
        "RELAYTV_HOST_SESSION_TYPE": "wayland",
    }
    container_entrypoint._normalize_runtime_defaults(headless_env)
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE", "RELAYTV_HOST_SESSION_TYPE"):
        assert key not in headless_env
        assert key not in os.environ


# --- Finding 3: detect_from_session_leader SIGPIPE under pipefail ------------


def test_detect_from_session_leader_handles_large_proc_environ_without_sigpipe(
    tmp_path: Path,
) -> None:
    child_env = os.environ.copy()
    child_env["DISPLAY"] = ":42"
    child_env["WAYLAND_DISPLAY"] = "wayland-9"
    child_env["XDG_RUNTIME_DIR"] = "/run/user/1000"
    for i in range(100):
        child_env[f"ZZZ_PADDING_{i:03d}"] = "x" * 4096

    sleeper = subprocess.Popen(["sleep", "10"], env=child_env)
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
        uid = os.getuid()
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir()
        loginctl = fake_bin / "loginctl"
        loginctl.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "list-sessions" ]; then\n'
            f'  printf "1 {uid} {user} seat0 -\\n"\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "show-session" ]; then\n'
            '  case "$*" in\n'
            '    *"-p Type"*) printf "x11\\n" ;;\n'
            '    *"-p Active"*) printf "yes\\n" ;;\n'
            '    *"-p Display"*) printf "\\n" ;;\n'
            f'    *"-p Leader"*) printf "{sleeper.pid}\\n" ;;\n'
            "  esac\n"
            "fi\n",
            encoding="utf-8",
        )
        loginctl.chmod(0o755)

        systemctl = fake_bin / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        systemctl.chmod(0o755)

        res = _run_host_installer(
            tmp_path,
            args=["--mode", "x11", "--clean-autodetect"],
            env_overrides={"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"},
        )
        assert res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}"
        env_text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "DISPLAY=:42\n" in env_text
    finally:
        sleeper.terminate()
        sleeper.wait()


# --- Finding 4: scripts/doctor.sh octal port crash & compose config leak -----


def test_doctor_normalizes_leading_zero_port_and_suppresses_compose_config_stdout(
    tmp_path: Path,
) -> None:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    doctor = scripts_dir / "doctor.sh"
    shutil.copy2(ROOT_DIR / "scripts" / "doctor.sh", doctor)

    secret_val = "super-secret-compose-interpolated-token"
    (tmp_path / ".env").write_text(
        f"RELAYTV_API_TOKEN={secret_val}\n"
        "RELAYTV_PORT=08787\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").chmod(0o600)

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_curl = fake_bin / "curl"
    fake_curl.write_text("#!/bin/sh\nprintf '200'\n", encoding="utf-8")
    fake_curl.chmod(0o755)

    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then\n'
        "  printf 'Docker Compose version v2.29.0\\n'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "compose" ] && [ "$2" = "config" ]; then\n'
        f"  printf 'RELAYTV_API_TOKEN: {secret_val}\\n'\n"
        "  printf 'validating docker-compose.yml: invalid section\\n' >&2\n"
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env.pop("RELAYTV_PORT", None)
    env.pop("RELAYTV_BASE", None)

    res = subprocess.run(
        [str(doctor)],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "http://127.0.0.1:8787/health" in res.stdout
    assert "http://127.0.0.1:08787/health" not in res.stdout
    assert "docker compose config FAILED" in res.stdout
    assert "validating docker-compose.yml: invalid section" in res.stderr
    assert secret_val not in res.stdout
    assert secret_val not in res.stderr


# --- Finding 5: install.sh bare semver --branch retries with v${BRANCH} ------


def test_bootstrap_bare_semver_branch_retries_with_v_prefix(tmp_path: Path) -> None:
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    requests_log = tmp_path / "curl-requests.log"

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_docker.chmod(0o755)
    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_sudo.chmod(0o755)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/bin/bash\n"
        'url="${@: -1}"\n'
        f'printf "%s\\n" "$url" >> {shlex.quote(str(requests_log))}\n'
        'if [[ "$url" == *"/0.12.2/"* ]]; then\n'
        "  exit 22\n"
        "fi\n"
        'if [[ "$url" == *"/v0.12.2/"* ]]; then\n'
        '  rel="${url#*/v0.12.2/}"\n'
        f'  cat {shlex.quote(str(ROOT_DIR))}/"$rel"\n'
        "  exit 0\n"
        "fi\n"
        "exit 22\n",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    env = _clean_installer_env({"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"})
    res = subprocess.run(
        [
            "bash",
            str(ROOT_DIR / "install.sh"),
            "--dir",
            str(install_dir),
            "--branch",
            "0.12.2",
            "--yes",
            "--no-pull",
            "--no-start",
            "--mode",
            "headless",
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    logged = requests_log.read_text(encoding="utf-8").splitlines()
    assert any("/0.12.2/docker-compose.release.yml" in u for u in logged)
    assert any("/v0.12.2/docker-compose.release.yml" in u for u in logged)
    env_text = (install_dir / ".env").read_text(encoding="utf-8")
    assert "RELAYTV_IMAGE_REF=ghcr.io/mcgeezy/relaytv:0.12.2\n" in env_text


def test_bootstrap_non_semver_branch_does_not_retry_with_v_prefix(
    tmp_path: Path,
) -> None:
    install_dir = tmp_path / "install"
    install_dir.mkdir()
    requests_log = tmp_path / "curl-requests.log"

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_docker.chmod(0o755)
    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_sudo.chmod(0o755)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/bin/bash\n"
        'url="${@: -1}"\n'
        f'printf "%s\\n" "$url" >> {shlex.quote(str(requests_log))}\n'
        "exit 22\n",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    env = _clean_installer_env({"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"})
    res = subprocess.run(
        [
            "bash",
            str(ROOT_DIR / "install.sh"),
            "--dir",
            str(install_dir),
            "--branch",
            "main",
            "--yes",
            "--no-pull",
            "--no-start",
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    logged = requests_log.read_text(encoding="utf-8").splitlines()
    assert not any("/vmain/" in u for u in logged)


# --- Finding 6: RELAYTV_HEADLESS_VNC_PASSWORD_FILE fail-closed ---------------


@pytest.mark.parametrize("case", ["missing", "empty", "unreadable"])
def test_start_headless_remote_fails_closed_when_vnc_password_file_unusable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
) -> None:
    if case == "missing":
        pw_path = tmp_path / "missing.pass"
    elif case == "empty":
        pw_path = tmp_path / "empty.pass"
        pw_path.write_text("", encoding="utf-8")
    else:
        pw_path = tmp_path / "unreadable.pass"
        pw_path.write_text("secret\n", encoding="utf-8")
        pw_path.chmod(0o000)

    logged: list[str] = []
    spawned: list[list[str]] = []

    monkeypatch.setattr(container_entrypoint, "shutil_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(container_entrypoint, "_display_alive", lambda display: True)
    monkeypatch.setattr(container_entrypoint.Path, "exists", lambda self: True)
    monkeypatch.setattr(
        container_entrypoint,
        "_eprint",
        lambda *parts: logged.append(" ".join(str(p) for p in parts)),
    )
    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append(list(cmd)) or SimpleNamespace(poll=lambda: None),
    )

    try:
        env = {
            "RELAYTV_MODE": "headless",
            "RELAYTV_HEADLESS_REMOTE_DISPLAY": ":99",
            "RELAYTV_HEADLESS_VNC_ENABLED": "1",
            "RELAYTV_HEADLESS_VNC_PASSWORD_FILE": str(pw_path),
        }
        procs = container_entrypoint._start_headless_remote(env)
        assert procs == []
        assert not any(cmd[0] == "x11vnc" for cmd in spawned)
        assert any(
            "RELAYTV_HEADLESS_VNC_PASSWORD_FILE" in msg and "refusing to start x11vnc" in msg
            for msg in logged
        )
    finally:
        if case == "unreadable" and pw_path.exists():
            pw_path.chmod(0o600)


def test_start_headless_remote_starts_x11vnc_with_valid_password_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pw_path = tmp_path / "valid.pass"
    pw_path.write_text("secret\n", encoding="utf-8")
    pw_path.chmod(0o600)

    spawned: list[list[str]] = []
    monkeypatch.setattr(container_entrypoint, "shutil_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(container_entrypoint, "_display_alive", lambda display: True)
    monkeypatch.setattr(container_entrypoint.Path, "exists", lambda self: True)
    monkeypatch.setattr(
        container_entrypoint.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append(list(cmd)) or SimpleNamespace(poll=lambda: None),
    )

    env = {
        "RELAYTV_MODE": "headless",
        "RELAYTV_HEADLESS_REMOTE_DISPLAY": ":99",
        "RELAYTV_HEADLESS_VNC_ENABLED": "1",
        "RELAYTV_HEADLESS_VNC_PASSWORD_FILE": str(pw_path),
    }
    procs = container_entrypoint._start_headless_remote(env)
    assert len(procs) == 1
    assert len(spawned) == 1
    assert spawned[0][0] == "x11vnc"
    assert "-rfbauth" in spawned[0]
    assert str(pw_path) in spawned[0]
    assert "-nopw" not in spawned[0]


# --- Finding 7: detect_nvidia_cdi authoritative docker info & bootstrap ------


def test_detect_nvidia_cdi_treats_successful_docker_info_as_authoritative_and_falls_back_only_on_failure(
    tmp_path: Path,
) -> None:
    detect_fn = _extract_bash_function(ROOT_DIR / "scripts" / "install.sh", "detect_nvidia_cdi")
    cdi_etc = tmp_path / "etc-cdi"
    cdi_var = tmp_path / "var-cdi"
    cdi_etc.mkdir()
    cdi_var.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"

    def _run_detect(extra_env: dict[str, str] | None = None) -> str:
        env = {
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "RELAYTV_CDI_ETC_DIR": str(cdi_etc),
            "RELAYTV_CDI_VAR_DIR": str(cdi_var),
        }
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{detect_fn}\ndetect_nvidia_cdi"],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stderr
        return res.stdout

    # 1. docker info succeeds WITH nvidia.com/gpu -> "1"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "printf 'Server Version: 29.0\\nCDI spec directories:\\n  /etc/cdi\\nDiscovered Devices:\\n  cdi: nvidia.com/gpu=all\\n'\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    assert _run_detect() == "1"

    # 2. docker info succeeds WITHOUT nvidia.com/gpu even when /etc/cdi/nvidia.yaml exists -> "0"
    (cdi_etc / "nvidia.yaml").write_text(
        "cdiVersion: 0.5.0\nkind: nvidia.com/gpu\n",
        encoding="utf-8",
    )
    fake_docker.write_text(
        "#!/bin/sh\n"
        "printf 'Server Version: 24.0\\nRuntimes: io.containerd.runc.v2 nvidia runc\\n'\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    assert _run_detect() == "0"

    # 3. docker info fails (e.g. permission denied on socket) -> falls back to CDI spec file -> "1"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "printf 'permission denied while trying to connect to the Docker daemon socket\\n' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    assert _run_detect() == "1"

    # 4. docker info fails and no CDI spec file exists -> "0"
    (cdi_etc / "nvidia.yaml").unlink()
    assert _run_detect() == "0"

    # 5. Case-insensitive CDI spec file matching when docker info fails -> "1"
    (cdi_etc / "nvidia-upper.yaml").write_text(
        "cdiVersion: 0.5.0\nkind: NVIDIA.COM/GPU\n",
        encoding="utf-8",
    )
    assert _run_detect() == "1"

    # 6. Explicit RELAYTV_NVIDIA_CDI=0 / 1 overrides auto-detection
    assert _run_detect({"RELAYTV_NVIDIA_CDI": "0"}) == "0"
    (cdi_etc / "nvidia-upper.yaml").unlink()
    assert _run_detect({"RELAYTV_NVIDIA_CDI": "1"}) == "1"

    # 7. Invalid non-0|1 RELAYTV_NVIDIA_CDI warns on stderr and falls back to auto-detection
    (cdi_etc / "nvidia.yaml").write_text(
        "cdiVersion: 0.5.0\nkind: nvidia.com/gpu\n",
        encoding="utf-8",
    )
    warn_res = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\n{detect_fn}\ndetect_nvidia_cdi"],
        env={
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "RELAYTV_CDI_ETC_DIR": str(cdi_etc),
            "RELAYTV_CDI_VAR_DIR": str(cdi_var),
            "RELAYTV_NVIDIA_CDI": "yes",
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert warn_res.returncode == 0, warn_res.stderr
    assert warn_res.stdout == "1"
    assert "WARN: RELAYTV_NVIDIA_CDI must be 0 or 1" in warn_res.stderr


def test_nvidia_cdi_only_host_enables_passthrough_without_legacy_toolkit(
    tmp_path: Path,
) -> None:
    shutil.copy2(ROOT_DIR / "docker-compose.release.yml", tmp_path / "docker-compose.yml")
    installer = _copy_host_installer(tmp_path)
    text = installer.read_text(encoding="utf-8")
    text = (
        text.replace(
            'NVIDIA_DEVICE_DETECTED="$(detect_nvidia_device)"',
            'NVIDIA_DEVICE_DETECTED="1"',
            1,
        )
        .replace(
            'NVIDIA_DOCKER_TOOLKIT_AVAILABLE="$(detect_nvidia_docker_toolkit)"',
            'NVIDIA_DOCKER_TOOLKIT_AVAILABLE="0"',
            1,
        )
    )
    installer.write_text(text, encoding="utf-8")

    env = _clean_installer_env({"RELAYTV_NVIDIA_CDI": "1"})
    res = subprocess.run(
        [str(installer), "--mode", "headless"],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "NVIDIA passthrough enabled: 1" in res.stdout
    override = (tmp_path / "docker-compose.override.yml").read_text(encoding="utf-8")
    assert "driver: cdi" in override
    assert "nvidia.com/gpu=all" in override
    assert "capabilities: [gpu]" in override
    assert "gpus: all" not in override

    # Explicit RELAYTV_NVIDIA_CDI=0 with toolkit unavailable disables passthrough
    env_off = _clean_installer_env({"RELAYTV_NVIDIA_CDI": "0"})
    res_off = subprocess.run(
        [str(installer), "--mode", "headless"],
        cwd=tmp_path,
        env=env_off,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res_off.returncode == 0, res_off.stderr
    assert "NVIDIA passthrough enabled: 0" in res_off.stdout
    override_off = (tmp_path / "docker-compose.override.yml").read_text(encoding="utf-8")
    assert "driver: cdi" not in override_off
    assert "gpus: all" not in override_off


@pytest.mark.parametrize(
    ("sudo_info_body", "expect_cdi"),
    [
        (
            "Runtimes: io.containerd.runc.v2 runc\\nDiscovered Devices:\\n  cdi: nvidia.com/gpu=all\\n",
            True,
        ),
        (
            "Runtimes: io.containerd.runc.v2 nvidia runc\\n",
            False,
        ),
    ],
)
def test_bootstrap_sudo_docker_info_propagates_nvidia_cdi_hint(
    tmp_path: Path,
    sudo_info_body: str,
    expect_cdi: bool,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("sudo fallback path only runs for non-root users")

    install_dir = tmp_path / "install"
    install_dir.mkdir()
    cdi_etc = tmp_path / "etc-cdi"
    cdi_var = tmp_path / "var-cdi"
    cdi_etc.mkdir()
    cdi_var.mkdir()
    # Populate a CDI file on disk so the False case proves authoritative `sudo docker info`
    # propagates RELAYTV_NVIDIA_CDI=0 rather than letting scripts/install.sh fall back to disk.
    (cdi_etc / "nvidia.yaml").write_text(
        "cdiVersion: 0.5.0\nkind: nvidia.com/gpu\n",
        encoding="utf-8",
    )

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()

    # Direct `docker` fails `info` with permission denied unless invoked via our fake `sudo`
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then\n'
        "  printf 'Docker Compose version v2.29.0\\n'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "${FAKE_SUDO_ACTIVE:-0}" = "1" ] && [ "$1" = "info" ]; then\n'
        f"  printf '{sudo_info_body}'\n"
        "  exit 0\n"
        "fi\n"
        "printf 'permission denied\\n' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text(
        "#!/bin/sh\n"
        'FAKE_SUDO_ACTIVE=1 exec "$@"\n',
        encoding="utf-8",
    )
    fake_sudo.chmod(0o755)

    fake_systemctl = fake_bin / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o755)

    fake_nvidia_smi = fake_bin / "nvidia-smi"
    fake_nvidia_smi.write_text("#!/bin/sh\nprintf 'GPU 0: NVIDIA\\n'\n", encoding="utf-8")
    fake_nvidia_smi.chmod(0o755)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/bin/bash\n"
        'url="${@: -1}"\n'
        'rel="${url#*/main/}"\n'
        f'cat {shlex.quote(str(ROOT_DIR))}/"$rel"\n',
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    env = _clean_installer_env(
        {
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "RELAYTV_CDI_ETC_DIR": str(cdi_etc),
            "RELAYTV_CDI_VAR_DIR": str(cdi_var),
        }
    )
    res = subprocess.run(
        [
            "bash",
            str(ROOT_DIR / "install.sh"),
            "--dir",
            str(install_dir),
            "--yes",
            "--no-pull",
            "--no-start",
            "--mode",
            "headless",
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    override = (install_dir / "docker-compose.override.yml").read_text(encoding="utf-8")
    if expect_cdi:
        assert "driver: cdi" in override
        assert "nvidia.com/gpu=all" in override
        assert "gpus: all" not in override
    else:
        assert "gpus: all" in override
        assert "driver: cdi" not in override


def test_bootstrap_invalid_nvidia_cdi_warns_and_falls_back_to_sudo_autodetect(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("sudo fallback path only runs for non-root users")

    install_dir = tmp_path / "install"
    install_dir.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()

    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then\n'
        "  printf 'Docker Compose version v2.29.0\\n'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "${FAKE_SUDO_ACTIVE:-0}" = "1" ] && [ "$1" = "info" ]; then\n'
        "  printf 'Runtimes: io.containerd.runc.v2 runc\\nDiscovered Devices:\\n  cdi: nvidia.com/gpu=all\\n'\n"
        "  exit 0\n"
        "fi\n"
        "printf 'permission denied\\n' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text("#!/bin/sh\nFAKE_SUDO_ACTIVE=1 exec \"$@\"\n", encoding="utf-8")
    fake_sudo.chmod(0o755)

    fake_systemctl = fake_bin / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o755)

    fake_nvidia_smi = fake_bin / "nvidia-smi"
    fake_nvidia_smi.write_text("#!/bin/sh\nprintf 'GPU 0: NVIDIA\\n'\n", encoding="utf-8")
    fake_nvidia_smi.chmod(0o755)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/bin/bash\n"
        'url="${@: -1}"\n'
        'rel="${url#*/main/}"\n'
        f'cat {shlex.quote(str(ROOT_DIR))}/"$rel"\n',
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    env = _clean_installer_env(
        {
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "RELAYTV_NVIDIA_CDI": "invalid",
        }
    )
    res = subprocess.run(
        [
            "bash",
            str(ROOT_DIR / "install.sh"),
            "--dir",
            str(install_dir),
            "--yes",
            "--no-pull",
            "--no-start",
            "--mode",
            "headless",
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "WARN: RELAYTV_NVIDIA_CDI must be 0 or 1" in res.stderr
    override = (install_dir / "docker-compose.override.yml").read_text(encoding="utf-8")
    assert "driver: cdi" in override
    assert "nvidia.com/gpu=all" in override


def test_detect_nvidia_docker_toolkit_is_tristate_and_authoritative_on_docker_info(
    tmp_path: Path,
) -> None:
    detect_fn = _extract_bash_function(
        ROOT_DIR / "scripts" / "install.sh", "detect_nvidia_docker_toolkit"
    )
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_cli = fake_bin / "nvidia-container-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    def _run_detect(extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {"PATH": f"{fake_bin}:/usr/bin:/bin"}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{detect_fn}\ndetect_nvidia_docker_toolkit"],
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )

    # 1. docker info succeeds WITH Runtimes: ... nvidia -> "1"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "printf 'Server Version: 26.0\\nRuntimes: io.containerd.runc.v2 nvidia runc\\n'\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    assert _run_detect().stdout == "1"

    # 2. docker info succeeds WITHOUT nvidia runtime (even with CDI nvidia.com/gpu and
    #    working nvidia-container-cli) -> "0" authoritatively without falling through
    fake_docker.write_text(
        "#!/bin/sh\n"
        "printf 'Server Version: 29.0\\nOperating System: NVIDIA Jetson\\n"
        "Runtimes: io.containerd.runc.v2 runc\\nDiscovered Devices:\\n  cdi: nvidia.com/gpu=all\\n'\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    assert _run_detect().stdout == "0"

    # 3. docker info fails (e.g. permission denied) -> falls back to nvidia-container-cli -> "1"
    fake_docker.write_text(
        "#!/bin/sh\nprintf 'permission denied\\n' >&2\nexit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    assert _run_detect().stdout == "1"

    # 4. Explicit RELAYTV_NVIDIA_DOCKER_TOOLKIT=0 / 1 overrides auto-detection
    assert _run_detect({"RELAYTV_NVIDIA_DOCKER_TOOLKIT": "0"}).stdout == "0"
    fake_cli.unlink()
    assert _run_detect({"RELAYTV_NVIDIA_DOCKER_TOOLKIT": "1"}).stdout == "1"

    # 5. Invalid value warns on stderr and falls back to auto-detection
    fake_docker.write_text(
        "#!/bin/sh\nprintf 'Runtimes: nvidia runc\\n'\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    warn_res = _run_detect({"RELAYTV_NVIDIA_DOCKER_TOOLKIT": "maybe"})
    assert warn_res.returncode == 0, warn_res.stderr
    assert warn_res.stdout == "1"
    assert "WARN: RELAYTV_NVIDIA_DOCKER_TOOLKIT must be 0 or 1" in warn_res.stderr


def test_bootstrap_sudo_docker_info_checks_nvidia_runtime_specifically(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("sudo fallback path only runs for non-root users")

    install_dir = tmp_path / "install"
    install_dir.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()

    # sudo docker info mentions "NVIDIA" in OS string, NOT in Runtimes, and has no CDI
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "compose" ] && [ "$2" = "version" ]; then\n'
        "  printf 'Docker Compose version v2.29.0\\n'\n"
        "  exit 0\n"
        "fi\n"
        'if [ "${FAKE_SUDO_ACTIVE:-0}" = "1" ] && [ "$1" = "info" ]; then\n'
        "  printf 'Operating System: NVIDIA Jetson\\nRuntimes: io.containerd.runc.v2 runc\\n'\n"
        "  exit 0\n"
        "fi\n"
        "printf 'permission denied\\n' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    fake_sudo = fake_bin / "sudo"
    fake_sudo.write_text('#!/bin/sh\nFAKE_SUDO_ACTIVE=1 exec "$@"\n', encoding="utf-8")
    fake_sudo.chmod(0o755)

    fake_systemctl = fake_bin / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o755)

    fake_nvidia_smi = fake_bin / "nvidia-smi"
    fake_nvidia_smi.write_text("#!/bin/sh\nprintf 'GPU 0: NVIDIA\\n'\n", encoding="utf-8")
    fake_nvidia_smi.chmod(0o755)

    fake_cli = fake_bin / "nvidia-container-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    fake_curl = fake_bin / "curl"
    fake_curl.write_text(
        "#!/bin/bash\n"
        'url="${@: -1}"\n'
        'rel="${url#*/main/}"\n'
        f'cat {shlex.quote(str(ROOT_DIR))}/"$rel"\n',
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    env = _clean_installer_env({"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"})
    res = subprocess.run(
        [
            "bash",
            str(ROOT_DIR / "install.sh"),
            "--dir",
            str(install_dir),
            "--yes",
            "--no-pull",
            "--no-start",
            "--mode",
            "headless",
        ],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "NVIDIA Docker toolkit available: 0" in res.stdout
    override = (install_dir / "docker-compose.override.yml").read_text(encoding="utf-8")
    assert "gpus: all" not in override
    assert "driver: cdi" not in override
