# SPDX-License-Identifier: GPL-3.0-only
"""DRM output, image and downgrade compatibility in both installers."""

import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from relaytv_app import devices
from test_install_review_fixes import DRM_QT_ENV
from test_install_review_fixes import drm_installer as drm_installer


ROOT = Path(__file__).resolve().parents[1]
OLD_IMAGE = "ghcr.io/mcgeezy/relaytv:v0.15.0"


@pytest.mark.parametrize("mode", ["drm-qt", "drm", "x11", "wayland", "headless"])
@pytest.mark.parametrize("stable", [True, False])
def test_only_drm_qt_maps_pointer_events(tmp_path, drm_installer, mode, stable):
    installer, hdmi, env, _ = drm_installer
    hdmi.write_text("connected\n")
    inputs = tmp_path / "dev/input"
    inputs.mkdir()
    for name in ("event0", "event1", "event2", "event3", "event4", "event5", "event6", "mice"):
        (inputs / name).touch()
    (inputs / "by-id").mkdir()
    (inputs / "by-path").mkdir()
    links = {
        "by-id/usb-keyboard": "event0",
        "by-id/usb-combined": "event4",
        "by-id/usb-query-failed": "event5",
        "by-id/usb-unknown": "event6",
        "by-id/missing": "event7",
        "by-id/not-evdev": "mice",
    }
    expected = ["by-id/usb-mouse", "by-id/usb-touchpad", "by-path/pci-0000:00:14.0-pointer"]
    if stable:
        links.update(zip(expected, ("event3", "event2", "event1")))
        links["by-path/also-mouse"] = "event3"
        links["by-id/usb-touchpad-alias"] = "event2"
    for link, target in links.items():
        (inputs / link).symlink_to(f"../{target}")
    tools = tmp_path / "tools"
    tools.mkdir()
    udev = tools / "udevadm"
    udev.write_text("""#!/bin/bash
[[ "$1 $2" == "info --query=property" ]] || exit 1
case "$3" in
  --name=*/event0) echo ID_INPUT_KEYBOARD=1 ;;
  --name=*/event1) echo ID_INPUT_MOUSE=1 ;;
  --name=*/event2) echo ID_INPUT_TOUCHPAD=1 ;;
  --name=*/event3) echo ID_INPUT_POINTER=1 ;;
  --name=*/event4) echo ID_INPUT_MOUSE=1; echo ID_INPUT_KEYBOARD=1 ;;
  --name=*/event5) echo ID_INPUT_MOUSE=1; exit 1 ;;
  --name=*/event6) echo ID_INPUT_JOYSTICK=1 ;;
  *) echo ID_INPUT_MOUSE=1 ;;
esac
""")
    udev.chmod(0o755)
    getent = tools / "getent"
    getent.write_text("""#!/bin/sh
if [ "$*" = "group input" ]; then echo input:x:54321:; else exec /usr/bin/getent "$@"; fi
""")
    getent.chmod(0o755)
    result = subprocess.run(
        [str(installer), "--mode", mode, "--use-shell-env"], cwd=tmp_path,
        env={**env, "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0",
             "XDG_RUNTIME_DIR": str(tmp_path), "PATH": f"{tools}:{env['PATH']}"},
        capture_output=True, text=True, check=True,
    )
    assert f"RELAYTV_MODE={mode}" in (tmp_path / ".env").read_text().splitlines()
    override = (tmp_path / "docker-compose.override.yml").read_text()
    assert "/dev/dri" in override
    mapped = mode == "drm-qt" and stable
    # drm_installer redirects every /dev/ literal, including container targets.
    mappings = [line for line in override.splitlines() if "/dev/input" in line]
    assert mappings == [
        line for i, link in enumerate(expected if mapped else [])
        for line in (f'      - source: "{inputs}/{link}"', f"        target: {inputs}/event{i}")
    ]
    assert ('      - "54321"' in override) == mapped
    assert ("mapped 3 pointing device" in result.stdout) == mapped
    assert ("unplugging or swapping" in result.stdout) == mapped
    assert ("no pointing device mapped" in result.stdout) == (mode == "drm-qt" and not stable)
    assert ("rerun the installer" in result.stdout.lower()) == (mode == "drm-qt")


def add_output(status: Path, name: str, state: str = "connected") -> Path:
    path = status.parents[1] / name / "status"
    path.parent.mkdir()
    path.write_text(f"{state}\n")
    return path


@pytest.mark.parametrize(
    "connector",
    "HDMI-A-1 HDMI-B-1 DP-1 DisplayPort-1 eDP-1 DSI-1 LVDS-1 DVI-D-1 DVI-I-1 VGA-1 "
    "DPI-1 Composite-1 SVIDEO-1 TV-1 USB-1 Unknown-1".split(),
)
@pytest.mark.parametrize("state", ["connected", "disconnected"])
def test_migration_matches_runtime_output_discovery(tmp_path, drm_installer, connector, state):
    _, hdmi, _, install = drm_installer
    drm = hdmi.parents[1]
    shutil.rmtree(hdmi.parent)
    output = drm / f"card1-{connector}" / "status"
    output.parent.mkdir()
    output.write_text(f"{state}\n")
    (tmp_path / ".env").write_text(f"RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR={connector}\n")

    found = {o["connector"] for o in devices.list_drm_connectors(base=str(drm), include_vga=True)}
    settings = install()
    assert settings["RELAYTV_MODE"] == ("drm-qt" if connector in found else "drm")
    assert settings["RELAYTV_DRM_CONNECTOR"] == connector
    assert "RELAYTV_DRM_CLASSIC" not in settings
    if connector not in found:
        assert settings["RELAYTV_PLAYER_BACKEND"] == "mpv"
        assert settings["QT_QPA_PLATFORM"] == "offscreen"


def test_unsupported_output_migrates_after_switching_to_hdmi(tmp_path, drm_installer):
    _, hdmi, _, install = drm_installer
    dpi = add_output(hdmi, "card1-DPI-1")
    (tmp_path / ".env").write_text("RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=DPI-1\n")
    hdmi.write_text("connected\n")
    # A connected saved output keeps priority over a newly attached display.
    assert install()["RELAYTV_MODE"] == "drm"
    dpi.write_text("disconnected\n")
    migrated = install()
    assert DRM_QT_ENV.items() <= migrated.items()
    assert migrated["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-1"


def test_fresh_install_keeps_classic_on_unsupported_output(drm_installer):
    _, hdmi, _, install = drm_installer
    add_output(hdmi, "card1-Composite-1")
    only_composite = install()
    assert only_composite["RELAYTV_MODE"] == "drm"
    assert only_composite["RELAYTV_DRM_CONNECTOR"] == "Composite-1"
    assert "RELAYTV_DRM_CLASSIC" not in only_composite


@pytest.mark.parametrize("saved", ["DVI-D-1", "DVI-I-1", "HDMI-A-1", ""])
def test_ambiguous_dvi_outputs_keep_classic_drm(tmp_path, drm_installer, saved):
    _, hdmi, _, install = drm_installer
    add_output(hdmi, "card1-DVI-D-1")
    second = add_output(hdmi, "card1-DVI-I-1")
    if saved:
        (tmp_path / ".env").write_text(f"RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR={saved}\n")
    if saved == "HDMI-A-1":
        # The collision only matters when one of those outputs is selected.
        hdmi.write_text("connected\n")
        assert install()["RELAYTV_MODE"] == "drm-qt"
        return
    classic = install()
    assert classic["RELAYTV_MODE"] == "drm"
    assert classic["RELAYTV_DRM_CONNECTOR"] == (saved or "DVI-D-1")
    assert "RELAYTV_DRM_CLASSIC" not in classic
    second.write_text("disconnected\n")
    assert install()["RELAYTV_MODE"] == "drm-qt"


def test_same_dvi_name_on_another_card_is_unambiguous(tmp_path, drm_installer):
    _, hdmi, _, install = drm_installer
    add_output(hdmi, "card0-DVI-I-1")
    add_output(hdmi, "card1-DVI-D-1")
    (tmp_path / ".env").write_text("RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=DVI-D-1\n")
    assert install()["RELAYTV_MODE"] == "drm-qt"


def test_drm_qt_keeps_saved_tv_when_only_unsupported_output_is_live(tmp_path, drm_installer):
    _, hdmi, _, install = drm_installer
    hdmi.write_text("connected\n")
    assert install()["RELAYTV_MODE"] == "drm-qt"
    hdmi.write_text("disconnected\n")
    add_output(hdmi, "card1-Composite-1")
    updated = install()
    assert DRM_QT_ENV.items() <= updated.items()
    assert updated["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-1"


def test_operator_output_override_controls_migration(tmp_path, drm_installer):
    _, hdmi, _, install = drm_installer
    hdmi.write_text("connected\n")
    (tmp_path / ".env").write_text("RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=HDMI-A-1\n")
    assert install(RELAYTV_DRM_CONNECTOR="DPI-1")["RELAYTV_MODE"] == "drm"


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ('{"drm_connector": "DPI-1"}', "drm"),
        ('{"drm_connector": "card1-DPI-1"}', "drm"),
        ('{"drm_connector": "HDMI-A-1"}', "drm-qt"),
        ('{"drm_connector": "", "nested": {"drm_connector": "DPI-1"}}', "drm-qt"),
        ('{"drm_connector": null}', "drm-qt"),
        ('["drm_connector", "DPI-1"]', "drm-qt"),
        ('{"drm_connector": "DPI-1"', "drm-qt"),
    ],
    ids=["dpi", "card-dpi", "hdmi", "nested", "null", "not-an-object", "invalid-json"],
)
def test_output_saved_in_settings_controls_migration(tmp_path, drm_installer, settings, expected):
    _, hdmi, _, install = drm_installer
    hdmi.write_text("connected\n")
    add_output(hdmi, "card1-DPI-1")
    (tmp_path / ".env").write_text("RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=HDMI-A-1\n")
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data/settings.json").write_text(settings)
    updated = install()
    assert updated["RELAYTV_MODE"] == expected
    # Settings decide compatibility only. The .env selection stays as it was.
    assert updated["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-1"


def test_explicit_drm_qt_is_kept_on_unsupported_output(tmp_path, drm_installer):
    installer, hdmi, env, install = drm_installer
    add_output(hdmi, "card1-DPI-1")
    # A custom KMS configuration can make this work, so warn without overriding it.
    result = subprocess.run(
        [str(installer), "--mode", "drm-qt"], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "drm-qt cannot select output DPI-1" in result.stderr
    updated = install()
    assert updated["RELAYTV_MODE"] == "drm-qt"
    assert updated["RELAYTV_DRM_CONNECTOR"] == "DPI-1"


@pytest.mark.parametrize("image", [OLD_IMAGE, "ghcr.io/mcgeezy/relaytv:0.15", f"{OLD_IMAGE}-rc.1"])
@pytest.mark.parametrize(
    ("saved", "args", "state"),
    [
        ("", [], "connected"),
        ("drm", [], "connected"),
        ("drm", ["--mode", "auto"], "connected"),
        ("drm-qt", [], "connected"),
        ("drm-qt", [], "disconnected"),
        ("drm-qt", ["--mode", "auto"], "connected"),
    ],
)
def test_old_image_gets_classic_drm(tmp_path, drm_installer, image, saved, args, state):
    _, hdmi, _, install = drm_installer
    hdmi.write_text("connected\n")
    if saved == "drm-qt":
        assert install("--mode", "drm-qt")["RELAYTV_MODE"] == "drm-qt"
    elif saved:
        (tmp_path / ".env").write_text("RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=HDMI-A-1\n")
    hdmi.write_text(f"{state}\n")
    classic = install(*args, RELAYTV_IMAGE_REF=image)
    assert classic["RELAYTV_MODE"] == "drm"
    assert classic["RELAYTV_PLAYER_BACKEND"] == "mpv"
    assert classic["RELAYTV_DRM_CONNECTOR"] == "HDMI-A-1"
    assert not any(key.startswith("RELAYTV_QT_") for key in classic)
    # The old image is a temporary limit, not an operator preference.
    assert "RELAYTV_DRM_CLASSIC" not in classic
    upgraded = install(RELAYTV_IMAGE_REF="ghcr.io/mcgeezy/relaytv:v0.16.0")
    assert DRM_QT_ENV.items() <= upgraded.items()


@pytest.mark.parametrize(
    "image",
    ["ghcr.io/mcgeezy/relaytv:v0.16.0", "ghcr.io/mcgeezy/relaytv:latest", "example.test/tv:v0.15.0"],
)
def test_other_images_are_left_to_the_startup_probe(drm_installer, image):
    _, hdmi, _, install = drm_installer
    hdmi.write_text("connected\n")
    assert install(RELAYTV_IMAGE_REF=image)["RELAYTV_MODE"] == "drm-qt"


def test_explicit_drm_qt_is_kept_with_old_image(drm_installer):
    _, hdmi, _, install = drm_installer
    hdmi.write_text("connected\n")
    settings = install("--mode", "drm-qt", RELAYTV_IMAGE_REF=OLD_IMAGE)
    assert settings["RELAYTV_MODE"] == "drm-qt"


# Mode selection and dotenv ownership from v0.15.0's scripts/install.sh. Kept
# here because CI checkouts have no release tags to read the original from.
LEGACY_INSTALLER = r"""#!/usr/bin/env bash
set -euo pipefail
INSTALL_MODE_EXPLICIT="0"
if [ -n "${RELAYTV_INSTALL_MODE:-}" ]; then
  INSTALL_MODE_EXPLICIT="1"
fi
INSTALL_MODE="${RELAYTV_INSTALL_MODE:-auto}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) shift; INSTALL_MODE="$1"; INSTALL_MODE_EXPLICIT="1" ;;
    --clean-autodetect) ;;
    *) exit 2 ;;
  esac
  shift
done
case "$INSTALL_MODE" in
  auto|wayland|x11|drm|headless) ;;
  *) echo "ERROR: Invalid install mode: $INSTALL_MODE" >&2; exit 2 ;;
esac
cp .env "$FIXTURE_SEEN_ENV"
printf '%s:%s\n' "$INSTALL_MODE_EXPLICIT" "$INSTALL_MODE" >> "$FIXTURE_ATTEMPTS"
SAVED_RELAYTV_MODE="$(sed -n 's/^RELAYTV_MODE=//p' .env)"
SAVED_DRM_CONNECTOR="$(sed -n 's/^RELAYTV_DRM_CONNECTOR=//p' .env)"
DRM_CONNECTED="$FIXTURE_CONNECTED"
MODE=""
if [ "$INSTALL_MODE" != "auto" ]; then
  MODE="$INSTALL_MODE"
elif [ "$INSTALL_MODE_EXPLICIT" = "0" ] && [ "$SAVED_RELAYTV_MODE" = "headless" ]; then
  MODE="headless"
elif [ -n "$FIXTURE_SESSION" ]; then
  MODE="$FIXTURE_SESSION"
elif [ "$DRM_CONNECTED" = "1" ]; then
  MODE="drm"
elif [ "$INSTALL_MODE_EXPLICIT" = "0" ] && [ "$SAVED_RELAYTV_MODE" = "drm" ]; then
  MODE="drm"
fi
if [ -z "$MODE" ]; then
  echo "ERROR: No active display session or connected DRM/KMS output detected." >&2
  exit 3
fi
if [ "$MODE" = "drm" ] && [ "$DRM_CONNECTED" != "1" ]; then
  if [ "$INSTALL_MODE_EXPLICIT" != "0" ] || [ "$SAVED_RELAYTV_MODE" != "drm" ]; then
    echo "ERROR: DRM/KMS mode requested, but no connected DRM output was detected." >&2
    exit 3
  fi
fi
{
  grep -Ev '^(RELAYTV_MODE|RELAYTV_IMAGE_REF|RELAYTV_DRM_CONNECTOR|RELAYTV_PLAYER_BACKEND)=' .env || true
  echo "RELAYTV_MODE=$MODE"
  echo "RELAYTV_IMAGE_REF=$RELAYTV_IMAGE_REF"
  echo "RELAYTV_DRM_CONNECTOR=$SAVED_DRM_CONNECTOR"
  [ "$MODE" != drm ] || echo "RELAYTV_PLAYER_BACKEND=mpv"
} > .env.new
mv .env.new .env
exit "$FIXTURE_EXIT"
"""

OPERATOR_LINES = [
    "RELAYTV_API_TOKEN='s3cret $value # \"quoted\"'",
    "RELAYTV_QT_NATIVE_TOASTS=1",
    "RELAYTV_DRM_CONNECTOR=HDMI-A-1",
]


@pytest.fixture
def downgrade(tmp_path):
    deployed = tmp_path / "relaytv"
    (deployed / "scripts").mkdir(parents=True)
    (deployed / "data").mkdir()
    shutil.copyfile(ROOT / "docker-compose.release.yml", deployed / "docker-compose.yml")
    shutil.copyfile(ROOT / "scripts/install.sh", deployed / "scripts/install.sh")
    release = tmp_path / "release"
    (release / "scripts").mkdir(parents=True)
    for name in ("install.sh", "docker-compose.release.yml", "scripts/doctor.sh", "scripts/host-ops.sh"):
        shutil.copyfile(ROOT / name, release / name)
    (release / "scripts/install.sh").write_text(LEGACY_INSTALLER)

    tools = tmp_path / "bin"
    tools.mkdir()
    # Limit PATH so no real Docker, sudo or session manager is reachable.
    for name in (
        "awk basename bash cat chmod chown cp date dirname grep head id "
        "mkdir mktemp mv paste python3 rm sed sort stat tr uname xargs"
    ).split():
        command = shutil.which(name)
        assert command, f"Missing installer utility: {name}"
        (tools / name).symlink_to(command)
    stubs = {
        "curl": """#!/bin/bash
url="${@: -1}"
case "$url" in
  https://release.invalid/*) cat "$FIXTURE_RELEASE/${url#https://release.invalid/}" ;;
  http://127.0.0.1:8787/health) exit 0 ;;
  *) exit 1 ;;
esac
""",
        "docker": r"""#!/bin/sh
case "$*" in
  "compose version") exit 0 ;;
  info) printf 'Runtimes: runc\n' ;;
  "inspect -f {{.State.Running}} relaytv") printf 'true\n' ;;
  "compose pull"|"compose up "*|"run "*) printf '%s\n' "$*" >> "$FIXTURE_DOCKER_CALLS" ;;
  *) exit 1 ;;
esac
""",
    }
    for name, text in stubs.items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)

    def write_env(mode: str) -> bytes:
        lines = [f"RELAYTV_MODE={mode}", "RELAYTV_CEC_ENABLED=0", *OPERATOR_LINES]
        if mode == "drm-qt":
            # Generated values, except the operator's native toast setting.
            lines += [
                "RELAYTV_DRM_QT_AUTOMATIC=1",
                "RELAYTV_PLAYER_BACKEND=qt",
                "QT_QPA_EGLFS_INTEGRATION=eglfs_kms",
                "RELAYTV_QT_LIBMPV=1",
                "RELAYTV_QT_OVERLAY_ENABLED=1",
                "RELAYTV_QT_OVERLAY_TOPLEVEL=0",
                "RELAYTV_QT_NATIVE_IDLE=0",
                "RELAYTV_QT_RUNTIME_MODE=embed",
                "RELAYTV_X11_OVERLAY=0",
                "RELAYTV_HEADLESS_REMOTE_ENABLED=0",
            ]
        (deployed / ".env").write_text("\n".join(lines) + "\n")
        return (deployed / ".env").read_bytes()

    def run(*args, connected=False, session="", exit_status=0, **env):
        return subprocess.run(
            ["bash", str(ROOT / "install.sh"), "--branch", "v0.15.0", *args],
            cwd=deployed,
            env={
                "PATH": str(tools),
                "HOME": str(tmp_path),
                "TMPDIR": str(tmp_path),
                "FIXTURE_RELEASE": str(release),
                "FIXTURE_DOCKER_CALLS": str(tmp_path / "docker-calls"),
                "FIXTURE_ATTEMPTS": str(tmp_path / "attempts"),
                "FIXTURE_SEEN_ENV": str(tmp_path / "seen.env"),
                "FIXTURE_CONNECTED": "1" if connected else "0",
                "FIXTURE_SESSION": session,
                "FIXTURE_EXIT": str(exit_status),
                "RELAYTV_BOOTSTRAP_RAW_BASE": "https://release.invalid",
                "RELAYTV_BOOTSTRAP_DISCOVER_DOCKER": "0",
                **env,
            },
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            capture_output=True,
            text=True,
            timeout=30,
        )

    return deployed, write_env, run, tmp_path


@pytest.mark.parametrize("saved", ["drm", "drm-qt"])
@pytest.mark.parametrize("connected", [False, True], ids=["tv-off", "tv-on"])
@pytest.mark.parametrize("request_mode", ["flagless", "flag", "environment", "passthrough"])
def test_downgrade_from_saved_drm(downgrade, saved, connected, request_mode):
    deployed, write_env, run, tmp_path = downgrade
    write_env(saved)
    args, env = {
        "flagless": ([], {}),
        "flag": (["--mode", "drm", "--clean-autodetect"], {}),
        "environment": ([], {"RELAYTV_INSTALL_MODE": "drm"}),
        "passthrough": (["--", "--mode", "drm"], {}),
    }[request_mode]
    result = run(*args, connected=connected, **env)
    assert result.returncode == 0, result.stdout + result.stderr
    config = (deployed / ".env").read_text().splitlines()
    assert [line for line in config if line.startswith("RELAYTV_MODE=")] == ["RELAYTV_MODE=drm"]
    assert f"RELAYTV_IMAGE_REF={OLD_IMAGE}" in config
    assert set(OPERATOR_LINES) <= set(config)
    # Old scripts would keep drm-qt's generated values as operator settings.
    keys = {line.split("=", 1)[0] for line in config}
    assert not keys & {
        "RELAYTV_DRM_QT_AUTOMATIC",
        "QT_QPA_EGLFS_INTEGRATION",
        "RELAYTV_QT_LIBMPV",
        "RELAYTV_QT_RUNTIME_MODE",
        "RELAYTV_X11_OVERLAY",
    }
    attempts = (tmp_path / "attempts").read_text().splitlines()
    if request_mode == "flagless":
        assert attempts == ["0:auto"]
    else:
        assert attempts == (["1:drm"] if connected else ["1:drm", "0:auto"])
    # Classic playback needs no drm-qt library probe.
    assert (tmp_path / "docker-calls").read_text().splitlines() == ["compose pull", "compose up -d"]


@pytest.mark.parametrize(
    ("args", "options"),
    [
        ([], {"exit_status": 1}),
        (["--mode", "drm"], {"exit_status": 1}),
        (["--mode", "auto"], {}),
        (["--mode", "drm-qt"], {}),
        # The older script would substitute the live desktop for the requested mode.
        (["--mode", "drm"], {"session": "wayland"}),
    ],
    ids=["flagless", "explicit", "redetect", "unsupported-mode", "desktop-session"],
)
def test_failed_downgrade_restores_drm_qt(downgrade, args, options):
    deployed, write_env, run, tmp_path = downgrade
    original = write_env("drm-qt")
    (deployed / ".env").chmod(0o640)
    files = ["docker-compose.yml", "scripts/install.sh"]
    before = {name: (deployed / name).read_bytes() for name in files}
    result = run(*args, **options)
    assert result.returncode != 0
    assert "rolling back RelayTV" in result.stderr
    assert (deployed / ".env").read_bytes() == original
    assert os.stat(deployed / ".env").st_mode & 0o777 == 0o640
    assert {name: (deployed / name).read_bytes() for name in files} == before
    assert not (tmp_path / "docker-calls").exists()
    if args != ["--mode", "drm-qt"]:
        # The older script really ran against the translated file before restoration.
        assert re.search(r"^RELAYTV_MODE=drm$", (tmp_path / "seen.env").read_text(), re.M)


@pytest.mark.parametrize(
    ("command", "target"),
    [
        ("printf", "RELAYTV_API_TOKEN=*"),
        ("mktemp", "*/.env.tmp.XXXXXX"),
        ("cp", "*/.env.tmp.*"),
        ("chmod", "*/.env.tmp.*"),
        ("mv", "*/.env"),
        ("mv", "*/scripts/doctor.sh"),
    ],
)
def test_downgrade_staging_failure_preserves_operator_env(downgrade, command, target):
    deployed, write_env, run, tmp_path = downgrade
    original = write_env("drm-qt")
    # Fail once, allowing rollback to run normally. A connected TV lets the
    # old installer succeed even if a failed copy emptied the entire dotenv.
    hook = tmp_path / "fail.sh"
    hook.write_text(f"""\
{command}() {{
  if [[ "${{@: -1}}" == {target} && ! -e "$HOME/injected" ]]; then
    : > "$HOME/injected"
    # Even a temp path printed before failure must not be used.
    if [[ {command} == mktemp ]]; then echo "$HOME/invalid-stage"; fi
    return 1
  fi
  command {command} "$@"
}}
""")
    result = run(connected=True, BASH_ENV=str(hook))
    assert (tmp_path / "injected").exists()
    assert result.returncode != 0
    assert (deployed / ".env").read_bytes() == original
    assert not list(deployed.glob(".env.tmp.*"))
    assert not (tmp_path / "attempts").exists()
    assert not (tmp_path / "docker-calls").exists()


def test_downgrade_retains_backup_if_restore_fails(downgrade):
    deployed, write_env, run, tmp_path = downgrade
    original = write_env("drm-qt")
    hook = tmp_path / "fail.sh"
    hook.write_text('cp() { [[ "$1" != */backup/.env ]] && command cp "$@"; }\n')
    result = run(connected=True, exit_status=1, BASH_ENV=str(hook))
    assert result.returncode != 0
    backups = list(tmp_path.glob("*/backup/.env"))
    assert len(backups) == 1
    backup = backups[0]
    assert str(backup.parent) in result.stderr
    assert backup.read_bytes() == original
    assert OPERATOR_LINES[0] in (deployed / ".env").read_text()
    assert not (tmp_path / "docker-calls").exists()


@pytest.mark.parametrize("connected", [False, True], ids=["tv-off", "tv-on"])
@pytest.mark.parametrize(
    ("args", "settings", "custom"),
    [
        ([], '{"video_mode":"x11"}', False),
        (["--mode", "drm"], '{"schema_version":1,"settings":{"video_mode":" X11 "}}', True),
    ],
)
@pytest.mark.parametrize("linked_data", [False, True])
def test_legacy_classic_rejects_saved_x11(downgrade, args, settings, custom, connected, linked_data):
    deployed, write_env, run, tmp_path = downgrade
    if linked_data:
        data = deployed / "data"
        data.rename(tmp_path / "mounted-data")
        data.symlink_to(tmp_path / "mounted-data", target_is_directory=True)
    write_env("drm-qt")
    dotenv = deployed / ".env"
    path = deployed / "data/settings.json"
    if custom:
        with dotenv.open("a") as f:
            f.write("RELAYTV_STATE_DIR=/data/tv\nRELAYTV_SETTINGS_FILE='display.json'\n")
        path.write_text('{"video_mode":"drm"}')
        path = deployed / "data/tv/display.json"
        path.parent.mkdir()
    original = dotenv.read_bytes()
    path.write_text(settings)
    result = run(*args, connected=connected)
    assert result.returncode != 0
    assert "video_mode=x11" in result.stderr and "video_mode to drm" in result.stderr
    assert dotenv.read_bytes() == original
    assert path.read_text() == settings
    assert not (tmp_path / "docker-calls").exists()


@pytest.mark.parametrize("case", ["custom", "symlink", "fifo", "no-python"])
def test_legacy_classic_only_checks_the_effective_regular_settings_file(downgrade, case):
    deployed, write_env, run, tmp_path = downgrade
    write_env("drm-qt")
    path = deployed / "data/settings.json"
    if case == "symlink":
        outside = tmp_path / "outside.json"
        outside.write_text('{"video_mode":"x11"}')
        path.symlink_to(outside)
    elif case == "fifo":
        os.mkfifo(path)
    else:
        path.write_text('{"video_mode":"x11"}')
        if case == "custom":
            with (deployed / ".env").open("a") as f:
                f.write("RELAYTV_SETTINGS_FILE=/data/custom.json\n")
            (path.parent / "custom.json").write_text('{"ui":{"video_mode":"x11"}}')
        else:
            (tmp_path / "bin/python3").unlink()
    result = run(connected=True)
    assert result.returncode == 0, result.stderr
    if case == "no-python":
        assert "WARN" in result.stderr and "video_mode" in result.stderr


@pytest.mark.parametrize("mode", ["headless", "x11"])
def test_downgrade_honors_other_explicit_modes(downgrade, mode):
    deployed, write_env, run, _ = downgrade
    write_env("drm-qt")
    (deployed / "data/settings.json").write_text('{"video_mode":"x11"}')
    result = run("--mode", mode)
    assert result.returncode == 0, result.stdout + result.stderr
    config = (deployed / ".env").read_text().splitlines()
    assert f"RELAYTV_MODE={mode}" in config
    assert "RELAYTV_QT_RUNTIME_MODE=embed" not in config
