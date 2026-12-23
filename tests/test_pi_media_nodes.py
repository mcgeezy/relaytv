# SPDX-License-Identifier: GPL-3.0-only
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess

import pytest


INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install.sh"


def _video_class_entry(host: Path, node: str, name: str, platform: str, *media_nodes: str) -> Path:
    controller = host / "sys/devices/platform/scb" / platform
    video = controller / "video4linux" / node
    video.mkdir(parents=True)
    (video / "name").write_text(f"{name}\n")
    (video / "device").symlink_to("../..")
    for media in media_nodes:
        (controller / media).mkdir()
    video_class = host / "sys/class/video4linux"
    video_class.mkdir(parents=True, exist_ok=True)
    (video_class / node).symlink_to(video)
    return controller


def _install(tmp_path: Path, *device_nodes: str) -> tuple[list[str], str]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    installer = scripts / "install.sh"
    # Redirect hardware paths in a disposable copy and restrict executable
    # lookup so the real installer cannot query host daemons or control devices.
    source = INSTALLER.read_text()
    source = re.sub(r"/dev/(?!null\b|tty\b)", "host/dev/", source)
    source = source.replace("/sys", "host/sys").replace("/proc/", "host/proc/")
    installer.write_text(source)

    host = tmp_path / "host"
    dev = host / "dev"
    dev.mkdir(parents=True, exist_ok=True)
    for node in device_nodes:
        (dev / node).touch()
    model = host / "proc/device-tree/model"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"Raspberry Pi 4 Model B Rev 1.4\0")

    commands = tmp_path / "commands"
    commands.mkdir()
    for command in (
        "awk",
        "bash",
        "cat",
        "chmod",
        "chown",
        "date",
        "dirname",
        "echo",
        "getent",
        "grep",
        "head",
        "id",
        "mkdir",
        "mktemp",
        "mv",
        "paste",
        "rm",
        "sed",
        "sort",
        "stat",
        "tr",
        "uname",
        "xargs",
    ):
        executable = shutil.which(command, path=os.defpath)
        assert executable is not None, command
        (commands / command).symlink_to(executable)

    result = subprocess.run(
        ["bash", str(installer), "--mode", "headless"],
        env={
            "PATH": str(commands),
            "RELAYTV_TARGET_USER": pwd.getpwuid(os.getuid()).pw_name,
            "RELAYTV_TARGET_HOME": str(host / "home"),
            "RELAYTV_CEC_ENABLED": "0",
            "RELAYTV_IMAGE_REF": "ghcr.io/mcgeezy/relaytv:latest",
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    override = (tmp_path / "docker-compose.override.yml").read_text()
    mappings = re.findall(r"^      - host/dev/([^:]+):host/dev/\1$", override, re.MULTILINE)
    return mappings, result.stdout


@pytest.mark.parametrize(("video", "media"), [("video19", "media1"), ("video27", "media6")])
def test_installer_maps_decoder_and_only_its_media_controller(
    tmp_path: Path, video: str, media: str
) -> None:
    host = tmp_path / "host"
    controller = _video_class_entry(host, video, "rpi-hevc-dec", "feb00000.codec", media)
    _video_class_entry(host, "video22", "bcm2835-isp", "isp", "media0")
    _video_class_entry(host, "video23", "rpi-hevc-dec-other", "other", "media2")
    (controller / "media4").touch()  # Ordinary files are not media devices in sysfs.
    (controller / "media5extra").mkdir()
    (controller / "media7").mkdir()  # sysfs entry with no corresponding /dev node.

    noise = ["video22", "video23", "media0", "media2", "media4", "media5extra"]
    if video != "video19":
        noise.append("video19")
    mappings, _ = _install(tmp_path, video, media, *noise)

    assert set(mappings) == {video, media}
    assert len(mappings) == 2


@pytest.mark.parametrize("decoder_name", [None, "rpi-hevc-dec", "camera"])
def test_installer_does_not_use_historical_media_number_with_sysfs(
    tmp_path: Path, decoder_name: str | None
) -> None:
    host = tmp_path / "host"
    _video_class_entry(host, "video22", "bcm2835-isp", "isp", "media0")
    _video_class_entry(host, "video19", decoder_name or "", "codec")
    if decoder_name is None:
        (host / "sys/class/video4linux/video19/name").unlink()

    mappings, _ = _install(tmp_path, "video19", "video22", "media0")

    assert mappings == (["video19"] if decoder_name == "rpi-hevc-dec" else [])


def test_installer_does_not_map_media_when_the_decoder_dev_node_is_missing(tmp_path: Path) -> None:
    _video_class_entry(tmp_path / "host", "video27", "rpi-hevc-dec", "codec", "media6")

    mappings, output = _install(tmp_path, "media6")

    assert mappings == []
    assert "RELAYTV_PI_VIDEO_DEVICES_ENABLED: 0" in output


@pytest.mark.parametrize("legacy_video_present", [True, False])
def test_installer_uses_legacy_pair_only_when_the_video_node_exists(
    tmp_path: Path, legacy_video_present: bool
) -> None:
    nodes = ["media0", "media1"]
    if legacy_video_present:
        nodes.append("video19")

    mappings, _ = _install(tmp_path, *nodes)

    assert set(mappings) == ({"video19", "media0"} if legacy_video_present else set())
