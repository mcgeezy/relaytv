# SPDX-License-Identifier: GPL-3.0-only
"""Closed set of TV commands and diagnostic frames for the registered client."""

from __future__ import annotations

import re

# HDMI-CEC opcodes and UI command operands from Linux uapi/linux/cec.h.
# Each suffix starts at the destination nibble. The initiator is always ours.
_COMMANDS = {
    "wake": ("0:04",),
    "standby": ("0:36",),
    "volume_up": ("0:44:41", "0:45"),
    "volume_down": ("0:44:42", "0:45"),
    "mute": ("0:44:43", "0:45"),
    "refresh": ("0:8f", "f:85"),
}


def valid_path(path: str) -> bool:
    """HDMI input paths have a nonzero prefix followed only by padding zeros."""
    return len(path) == 4 and path != "ffff" and re.fullmatch("[1-9a-f]+0*", path) is not None


def encode(action: str, logical: str, ours: str | None, physical_address: str | None) -> str | None:
    """Return one complete cec-client write, or None for an invalid request."""
    if not re.fullmatch("[1-9a-e]", logical):
        return None
    if action == "select_input":
        if not isinstance(physical_address, str) or not re.fullmatch(
            r"(?:[\da-f]{4}|[\da-f]{2}:[\da-f]{2}|[\da-f](?:\.[\da-f]){3})",
            physical_address,
            re.ASCII | re.IGNORECASE,
        ):
            return None
        path = physical_address.lower().replace(".", "").replace(":", "")
        if not valid_path(path):
            return None
        # Only claim Active Source for our own path. Other devices may ignore
        # a Set Stream Path broadcast from a non-TV initiator.
        opcode = "82" if path == ours else "86"
        frames = (f"f:{opcode}:{path[:2]}:{path[2:]}",)
    else:
        if not isinstance(action, str) or physical_address is not None:
            return None
        frames = _COMMANDS.get(action)
        if not frames:
            return None
    return "".join(f"tx {logical}{frame}\n" for frame in frames)


# Only fixed-size control, status and routing messages. No vendor data, OSD,
# names, arbitrary operands or numeric key sequences (e.g. PIN entry).
_OPERAND_COUNTS = {
    "00": 2,
    "04": 0,
    "0d": 0,
    "36": 0,
    "44": 1,
    "45": 0,
    "80": 4,
    "81": 2,
    "82": 2,
    "83": 0,
    "84": 3,
    "85": 0,
    "86": 2,
    "8f": 0,
    "90": 1,
    "9d": 2,
}


def safe_for_history(opcode: str, operands: list[str]) -> bool:
    if _OPERAND_COUNTS.get(opcode) != len(operands):
        return False
    return opcode != "44" or not ("1d" <= operands[0] <= "2c")
