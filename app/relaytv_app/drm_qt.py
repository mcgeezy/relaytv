# SPDX-License-Identifier: GPL-3.0-only
"""Select one connected KMS output for the fullscreen Qt shell."""

from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import tempfile

from . import config, cursor_policy, devices, host_topology


def enabled() -> bool:
    return os.getenv("RELAYTV_MODE", "").strip().lower() == "drm-qt"


def _qt_name(connector: str) -> str:
    # Qt's QKmsDevice uses e.g. HDMI1 and DP2, while sysfs uses HDMI-A-1 and DP-2.
    kind, _, number = connector.rpartition("-")
    if kind.startswith(("DVI-", "HDMI-")):
        kind = kind.split("-", 1)[0]
    elif kind == "DisplayPort":
        kind = "DP"
    return kind + number


def _card_name(entry: dict) -> str:
    return entry["sys_name"].split("-", 1)[0]


def _connected_aliases(entry: dict, outputs: list[dict]) -> list[dict]:
    card = _card_name(entry)
    qt_name = _qt_name(entry["connector"])
    return [
        other
        for other in outputs
        if other is not entry
        and other["status"] == "connected"
        and _card_name(other) == card
        and _qt_name(other["connector"]) == qt_name
    ]


def _select_output(settings: dict) -> tuple[dict | None, list[dict], str | None]:
    requested = config.normalize_drm_connector(
        settings.get("drm_connector")
        or config.runtime_config.snapshot().raw("RELAYTV_DRM_CONNECTOR")
    )
    outputs = devices.list_drm_connectors(include_vga=True)
    ambiguous_error: str | None = None
    for entry in outputs:
        if entry["status"] != "connected":
            continue
        if requested and requested not in (entry["sys_name"], entry["connector"]):
            continue
        card = _card_name(entry)
        if not (re.fullmatch(r"card[0-9]+", card) and os.path.exists(f"/dev/dri/{card}")):
            continue
        aliases = _connected_aliases(entry, outputs)
        if aliases:
            if ambiguous_error is None:
                names = ", ".join(item["sys_name"] for item in (entry, *aliases))
                ambiguous_error = (
                    f"Ambiguous connected KMS outputs for Qt name "
                    f"{_qt_name(entry['connector'])} on {card}: {names}"
                )
            continue
        return entry, outputs, None
    return None, outputs, ambiguous_error


def connected(settings: dict) -> bool:
    override = os.getenv("QT_QPA_EGLFS_KMS_CONFIG")
    return os.path.isfile(override) if override else _select_output(settings)[0] is not None


def _mode(settings: dict, output: dict) -> str:
    mode = config.normalize_drm_mode(
        settings.get("drm_mode") or config.runtime_config.snapshot().raw("RELAYTV_DRM_MODE")
    )
    # Compose the dashboard and video at 1080p on Pi UHD installations.
    # An explicit mode (including preferred) always wins.
    if (
        not mode
        and "1920x1080" in output["modes"]
        and host_topology.pi_generation(override=os.getenv("RELAYTV_PI_GENERATION")) is not None
    ):
        return "1920x1080"
    if mode == "highest":
        sizes = [
            tuple(map(int, m.split("x"))) for m in output["modes"] if re.fullmatch(r"\d+x\d+", m)
        ]
        if sizes:
            w, h = max(sizes, key=lambda size: size[0] * size[1])
            return f"{w}x{h}"
    # Numeric mpv mode indices have no equivalent in Qt.
    if "x" not in mode:
        return "preferred"
    cleaned = mode.rstrip("ip")
    size, sep, refresh = cleaned.partition("@")
    if not sep:
        return size
    # Qt EGLFS parses @refresh with an integer sscanf and matches drmModeModeInfo.vrefresh.
    rate = int(Decimal(refresh).to_integral_value(rounding=ROUND_HALF_UP))
    return f"{size}@{rate}" if rate > 0 else size


@lru_cache(maxsize=1)
def _config_dir() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="relaytv-kms-", ignore_cleanup_errors=True)


def configure_kms(env: dict[str, str], settings: dict) -> None:
    """Configure only this Qt child, under the shell launch lock."""
    env.setdefault("QT_QPA_EGLFS_HIDECURSOR", "1" if cursor_policy.cursor_mode(env) == "hidden" else "0")
    if env.get("QT_QPA_EGLFS_KMS_CONFIG"):
        return
    selected, outputs, error = _select_output(settings)
    if selected is None:
        raise RuntimeError(error or "No connected KMS output matches the DRM connector")
    card = _card_name(selected)
    selected_name = _qt_name(selected["connector"])
    entries = [
        {
            "name": selected_name,
            "primary": True,
            "mode": _mode(settings, selected),
        }
    ]
    seen_names = {selected_name}
    for entry in outputs:
        if entry is selected or _card_name(entry) != card:
            continue
        qt_name = _qt_name(entry["connector"])
        if qt_name in seen_names:
            continue
        seen_names.add(qt_name)
        entries.append({"name": qt_name, "mode": "skip"})
    kms = {"device": f"/dev/dri/{card}", "hwcursor": False, "outputs": entries}
    path = Path(_config_dir().name) / "kms.json"
    path.write_text(json.dumps(kms), encoding="utf-8")
    env["QT_QPA_EGLFS_KMS_CONFIG"] = str(path)
