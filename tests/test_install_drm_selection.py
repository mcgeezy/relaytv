# SPDX-License-Identifier: GPL-3.0-only
"""Runtime settings and output matching in automatic DRM selection."""

import json
import os
import shutil
import subprocess

import pytest

from relaytv_app import drm_qt, state_schema
from test_install_review_fixes import drm_installer as drm_installer


OLD_IMAGE = "ghcr.io/mcgeezy/relaytv:v0.15.0"
CLASSIC = "RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=HDMI-A-1\n"


@pytest.fixture
def console(tmp_path, drm_installer):
    installer, hdmi, env, install = drm_installer
    shutil.rmtree(hdmi.parent)
    (tmp_path / "data").mkdir(exist_ok=True)

    def outputs(**states):
        for name, status in states.items():
            path = hdmi.parents[1] / name.replace("_", "-") / "status"
            path.parent.mkdir(exist_ok=True)
            path.write_text(f"{status}\n")

    def fail(*args, **overrides):
        return subprocess.run(
            [str(installer), *args],
            cwd=tmp_path,
            env={**env, **overrides},
            capture_output=True,
            text=True,
        )

    return tmp_path, outputs, install, fail


@pytest.mark.parametrize(
    "payload",
    [
        {"drm_connector": "DPI-1"},
        {"schema_version": 1, "drm_connector": "DPI-1"},
        {"settings": {"drm_connector": "DPI-1"}},
        {"schema_version": 1, "settings": {"drm_connector": " DPI-1 "}},
        {"settings": {"drm_connector": "DPI-1"}, "drm_connector": "HDMI-A-1"},
        {"settings": {"drm_connector": "DPI-1"}, "volume": 50},
        {"drm_connector": "-DPI-1"},
        {"drm_connector": True},
    ],
)
def test_settings_payload_matches_state_schema(console, payload):
    root, outputs, install, _ = console
    outputs(card1_HDMI_A_1="connected", card1_DPI_1="connected")
    (root / ".env").write_text(CLASSIC)
    text = json.dumps(payload)
    (root / "data/settings.json").write_text(text)
    decoded = state_schema.decode_state_envelope("settings", payload).payload
    expected = "drm" if decoded.get("drm_connector") == "DPI-1" else "drm-qt"
    assert install()["RELAYTV_MODE"] == expected
    assert (root / "data/settings.json").read_text() == text


@pytest.mark.parametrize(
    ("env", "used"),
    [
        ("RELAYTV_SETTINGS_FILE=tv.json", "tv.json"),
        ("RELAYTV_SETTINGS_FILE='/data/config/tv.json'", "config/tv.json"),
        ("RELAYTV_STATE_DIR=/data/state", "state/settings.json"),
        ("BRAVECAST_STATE_DIR=/data/old\nBRAVECAST_SETTINGS_FILE=tv.json", "old/tv.json"),
        ("RELAYTV_SETTINGS_FILE=\nBRAVECAST_SETTINGS_FILE=tv.json", "tv.json"),
        # Neither path is on the data mount, so the default file is not in use.
        ("RELAYTV_STATE_DIR=/state", None),
        ("RELAYTV_SETTINGS_FILE=../etc/tv.json", None),
    ],
)
def test_configured_settings_path_is_used(console, env, used):
    root, outputs, install, _ = console
    outputs(card1_HDMI_A_1="connected", card1_DPI_1="connected")
    (root / ".env").write_text(f"{CLASSIC}{env}\n")
    # Every file except the one in use names the opposite output.
    for name in {"settings.json", used or "settings.json"}:
        path = root / "data" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        connector = "DPI-1" if name == used or used is None else "HDMI-A-1"
        path.write_text(json.dumps({"drm_connector": connector}))
    assert install()["RELAYTV_MODE"] == ("drm" if used else "drm-qt")


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("inside-link", "drm"), ("outside-link", "drm-qt"), ("outside-dir", "drm-qt"), ("pipe", "drm-qt")],
)
def test_settings_must_be_a_regular_file_on_the_data_mount(console, kind, expected):
    root, outputs, install, _ = console
    outputs(card1_HDMI_A_1="connected", card1_DPI_1="connected")
    (root / ".env").write_text(f"{CLASSIC}RELAYTV_SETTINGS_FILE=config/tv.json\n")
    path = root / "data/config/tv.json"
    # A sibling sharing the mount's name prefix is still outside it.
    target = root / ("data/real" if kind == "inside-link" else "data-other") / "tv.json"
    target.parent.mkdir()
    target.write_text('{"drm_connector": "DPI-1"}')
    if kind == "outside-dir":
        path.parent.symlink_to(target.parent)
    else:
        path.parent.mkdir()
        if kind == "pipe":
            os.mkfifo(path)
        else:
            path.symlink_to(target)
    assert install()["RELAYTV_MODE"] == expected


def test_automatic_drm_qt_follows_new_dvi_ambiguity(console):
    root, outputs, install, _ = console
    outputs(card1_DVI_D_1="connected", card1_DVI_I_1="disconnected")
    assert install()["RELAYTV_MODE"] == "drm-qt"
    # The automatic origin must survive an unremarkable update.
    assert install()["RELAYTV_MODE"] == "drm-qt"
    outputs(card1_DVI_I_1="connected")
    classic = install()
    assert classic["RELAYTV_MODE"] == "drm"
    assert classic["RELAYTV_DRM_CONNECTOR"] == "DVI-D-1"
    assert not {"RELAYTV_DRM_CLASSIC", "RELAYTV_DRM_QT_AUTOMATIC"} & classic.keys()
    outputs(card1_DVI_I_1="disconnected")
    assert install()["RELAYTV_MODE"] == "drm-qt"
    outputs(card1_DVI_D_1="disconnected")
    assert install()["RELAYTV_MODE"] == "drm-qt"


@pytest.mark.parametrize("choice", ["explicit", "custom-kms"])
def test_dvi_ambiguity_respects_operator_choice(console, choice):
    root, outputs, install, _ = console
    outputs(card1_DVI_D_1="connected", card1_DVI_I_1="disconnected")
    assert install()["RELAYTV_MODE"] == "drm-qt"
    if choice == "explicit":
        assert "RELAYTV_DRM_QT_AUTOMATIC" not in install("--mode", "drm-qt")
    else:
        with (root / ".env").open("a") as env:
            env.write("QT_QPA_EGLFS_KMS_CONFIG=/data/kms.json\n")
    outputs(card1_DVI_I_1="connected")
    assert install()["RELAYTV_MODE"] == "drm-qt"
    assert install()["RELAYTV_MODE"] == "drm-qt"


@pytest.mark.parametrize("requested", ["card0-DVI-D-1", "card1-DVI-D-1", "DVI-D-1"])
@pytest.mark.parametrize("ambiguous", [("card0",), ("card1",), ("card0", "card1")])
def test_alias_matching_agrees_with_runtime(console, monkeypatch, requested, ambiguous):
    root, outputs, install, _ = console
    outputs(card0_DVI_D_1="connected", card1_DVI_D_1="connected")
    outputs(**{f"{card}_DVI_I_1": "connected" for card in ambiguous})
    (root / ".env").write_text("RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR=DVI-D-1\n")
    (root / "data/settings.json").write_text(json.dumps({"drm_connector": requested}))

    scan = drm_qt.devices.list_drm_connectors
    base = str(root / "sys/class/drm")
    monkeypatch.setattr(drm_qt.devices, "list_drm_connectors", lambda **kw: scan(base=base, **kw))
    monkeypatch.delenv("QT_QPA_EGLFS_KMS_CONFIG", raising=False)
    exists = os.path.exists
    monkeypatch.setattr(
        drm_qt.os.path, "exists", lambda p: str(p).startswith("/dev/dri/card") or exists(p)
    )
    expected = "drm-qt" if drm_qt.connected({"drm_connector": requested}) else "drm"
    assert expected == ("drm" if requested[:5] in ambiguous or len(ambiguous) == 2 else "drm-qt")
    assert install()["RELAYTV_MODE"] == expected


@pytest.mark.parametrize("saved", ["card0-DVI-D-1", "card1-DVI-D-1", "DVI-D-1"])
@pytest.mark.parametrize("ambiguous", [None, "card0", "card1"])
def test_saved_card_is_kept_for_a_connected_output(console, saved, ambiguous):
    root, outputs, install, _ = console
    outputs(card0_DVI_D_1="connected", card1_DVI_D_1="connected")
    if ambiguous:
        outputs(**{f"{ambiguous}_DVI_I_1": "connected"})
    (root / ".env").write_text(f"RELAYTV_MODE=drm\nRELAYTV_DRM_CONNECTOR={saved}\n")
    expected = "drm" if ambiguous and saved.startswith(ambiguous) else "drm-qt"
    for _ in range(2):
        settings = install()
        assert settings["RELAYTV_MODE"] == expected
        assert settings["RELAYTV_DRM_CONNECTOR"] == saved


@pytest.mark.parametrize("args", [[], ["--mode", "auto"], ["--mode", "drm"]])
@pytest.mark.parametrize("nested", [False, True])
def test_old_image_stops_on_saved_x11_video_mode(console, args, nested):
    root, outputs, install, fail = console
    outputs(card1_HDMI_A_1="connected")
    assert install()["RELAYTV_MODE"] == "drm-qt"
    before = (root / ".env").read_bytes()
    body = {"video_mode": "x11", "device_name": "TV"}
    settings = json.dumps({"settings": body} if nested else body)
    (root / "data/settings.json").write_text(settings)

    result = fail(*args, RELAYTV_IMAGE_REF=OLD_IMAGE)
    assert result.returncode == 1
    assert "video_mode=x11" in result.stderr and "change video_mode to drm" in result.stderr
    assert (root / ".env").read_bytes() == before
    assert (root / "data/settings.json").read_text() == settings

    # Staying on drm-qt is fine, and following the guidance unblocks the downgrade.
    assert install()["RELAYTV_MODE"] == "drm-qt"
    (root / "data/settings.json").write_text(settings.replace("x11", "drm"))
    assert install(*args, RELAYTV_IMAGE_REF=OLD_IMAGE)["RELAYTV_MODE"] == "drm"


@pytest.mark.parametrize("video_mode", ["auto", "drm", "wayland", None])
def test_other_video_modes_allow_old_image(console, video_mode):
    root, outputs, install, _ = console
    outputs(card1_HDMI_A_1="connected")
    assert install()["RELAYTV_MODE"] == "drm-qt"
    (root / "data/settings.json").write_text(json.dumps({"video_mode": video_mode}))
    assert install(RELAYTV_IMAGE_REF=OLD_IMAGE)["RELAYTV_MODE"] == "drm"
