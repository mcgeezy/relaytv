# SPDX-License-Identifier: GPL-3.0-only
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/mcgeezy/relaytv:latest"
IMAGE_PROBE = (
    "run --rm --pull=never --network=none --read-only --entrypoint /usr/bin/test "
    f"{IMAGE} -s /opt/relaytv/libmpv-drm-qt/libmpv.so.2"
)


@pytest.mark.parametrize("probe_status", [0, 1], ids=["supported-image", "missing-libmpv"])
def test_bootstrap_classic_drm_update(tmp_path: Path, probe_status: int) -> None:
    deployed = tmp_path / "relaytv"
    (deployed / "data").mkdir(parents=True)
    shutil.copyfile(ROOT / "docker-compose.release.yml", deployed / "docker-compose.yml")
    dotenv = deployed / ".env"
    legacy_config = f"RELAYTV_MODE=drm\nRELAYTV_CEC_ENABLED=0\nRELAYTV_IMAGE_REF={IMAGE}\n"
    dotenv.write_text(legacy_config)
    settings = deployed / "data" / "settings.json"
    saved_settings = '{"device_name":"Living Room"}\n'
    settings.write_text(saved_settings)

    connector = deployed / "host/sys/class/drm/card0-HDMI-A-1/status"
    connector.parent.mkdir(parents=True)
    connector.write_text("connected\n")

    release = tmp_path / "release"
    (release / "scripts").mkdir(parents=True)
    for name in (
        "install.sh", "docker-compose.release.yml", "scripts/doctor.sh", "scripts/host-ops.sh"
    ):
        shutil.copyfile(ROOT / name, release / name)
    # Redirect filesystem probes to the fixture. The installer still discovers
    # the connector, selects a mode and rewrites the deployed configuration.
    host_installer = (ROOT / "scripts/install.sh").read_text()
    (release / "scripts/install.sh").write_text(
        re.sub(r"/(?:dev/(?!null\b)|sys\b|proc/|run/|etc/|var/)", r"./host\g<0>", host_installer)
    )

    tools = tmp_path / "bin"
    tools.mkdir()
    # Limit PATH to local utilities. In particular, no session managers,
    # hardware tools, package managers or real Docker are available.
    for name in (
        "awk basename bash cat chmod chown cp date dirname grep head id "
        "mkdir mktemp mv paste rm sed sort stat tr uname xargs"
    ).split():
        command = shutil.which(name)
        assert command, f"Missing installer utility: {name}"
        (tools / name).symlink_to(command)

    def stub(name: str, script: str) -> None:
        executable = tools / name
        executable.write_text(script)
        executable.chmod(0o755)

    stub(
        "curl",
        """#!/bin/bash
url="${@: -1}"
case "$url" in
    https://release.invalid/*) cat "$FIXTURE_RELEASE/${url#https://release.invalid/}" ;;
    http://127.0.0.1:8787/health) exit 0 ;;
    *) exit 1 ;;
esac
""",
    )
    docker_calls = tmp_path / "docker-calls"
    stub(
        "docker",
        r"""#!/bin/sh
case "$*" in
    "compose version") exit 0 ;;
    info) printf 'Runtimes: runc\n' ;;
    "inspect -f {{.State.Running}} relaytv") printf 'true\n' ;;
    "compose pull"|"compose up "*|"compose down")
        printf '%s\n' "$*" >> "$FIXTURE_DOCKER_CALLS"
        ;;
    "run "*)
        printf '%s\n' "$*" >> "$FIXTURE_DOCKER_CALLS"
        exit "$FIXTURE_PROBE_STATUS"
        ;;
    *) exit 1 ;;
esac
""",
    )

    def bootstrap(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / "install.sh"), *args],
            cwd=deployed,
            env={
                "PATH": str(tools),
                "HOME": str(tmp_path),
                "FIXTURE_RELEASE": str(release),
                "FIXTURE_DOCKER_CALLS": str(docker_calls),
                "FIXTURE_PROBE_STATUS": str(probe_status),
                "RELAYTV_BOOTSTRAP_RAW_BASE": "https://release.invalid",
                "RELAYTV_HOST_PROFILE": "generic",
                "RELAYTV_TARGET_HOME": str(tmp_path),
            },
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            capture_output=True,
            text=True,
            timeout=15,
        )

    if probe_status:
        result = bootstrap("--no-pull")
        assert result.returncode != 0, result.stdout + result.stderr
        assert docker_calls.read_text().splitlines() == [IMAGE_PROBE]
        assert dotenv.read_text() == legacy_config

        staged = bootstrap("--no-pull", "--no-start")
        assert staged.returncode == 0, staged.stdout + staged.stderr
        staged_config = dotenv.read_text()
        assert "RELAYTV_MODE=drm-qt" in staged_config.splitlines()
        assert docker_calls.read_text().splitlines() == [IMAGE_PROBE]

        result = bootstrap("--no-pull")
        assert result.returncode != 0, result.stdout + result.stderr
        assert docker_calls.read_text().splitlines() == [IMAGE_PROBE, IMAGE_PROBE]
        assert dotenv.read_text() == staged_config
        assert settings.read_text() == saved_settings
        return

    def update(expected_mode: str, expected_backend: str, *args: str) -> None:
        result = bootstrap(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "RelayTV update complete." in result.stdout
        config = dotenv.read_text().splitlines()
        assert [line for line in config if line.startswith("RELAYTV_MODE=")] == [
            f"RELAYTV_MODE={expected_mode}"
        ]
        assert f"RELAYTV_PLAYER_BACKEND={expected_backend}" in config
        assert "RELAYTV_DRM_CONNECTOR=HDMI-A-1" in config
        opt_out = [line for line in config if line.startswith("RELAYTV_DRM_CLASSIC=")]
        assert opt_out == (["RELAYTV_DRM_CLASSIC=1"] if expected_mode == "drm" else [])
        assert settings.read_text() == saved_settings

    update("drm-qt", "qt")
    assert docker_calls.read_text().splitlines() == ["compose pull", IMAGE_PROBE, "compose up -d"]
    update("drm", "mpv", "--mode", "drm")
    update("drm", "mpv")
    assert docker_calls.read_text().splitlines().count(IMAGE_PROBE) == 1
    update("drm-qt", "qt", "--mode", "auto")
