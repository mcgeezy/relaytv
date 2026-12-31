# SPDX-License-Identifier: GPL-3.0-only
"""HDMI-CEC controller subprocess loop, traffic parsers, probe cache, and policy.

Keeps CEC transport, process supervision, and input/standby event parsing
separated from ``player.py`` while delegating playback/mpv control and atomic
session-state persistence back to explicit hooks supplied by the caller.
"""

from __future__ import annotations

from collections import deque
import copy
from dataclasses import dataclass
import os
import re
import subprocess
import threading
import time
from time import monotonic_ns
from typing import Any, Callable

from . import cec_commands, devices
from .config import runtime_config
from .debug import get_logger

logger = get_logger("cec_controller")

CEC_TV_ADDR = os.getenv("CEC_TV_ADDR", "0")  # logical address for TV is usually 0

CEC_OPCODE_FEATURE_ABORT = "00"
CEC_OPCODE_STANDBY = "36"
CEC_OPCODE_ROUTING_CHANGE = "80"
CEC_OPCODE_ROUTING_INFORMATION = "81"
CEC_OPCODE_ACTIVE_SOURCE = "82"
CEC_OPCODE_SET_STREAM_PATH = "86"
CEC_OPCODE_REPORT_POWER_STATUS = "90"
CEC_OPCODE_INACTIVE_SOURCE = "9d"

# cec-client -d is a log-level bitmask (ERROR=1 WARNING=2 NOTICE=4 TRAFFIC=8). The
# monitor needs TRAFFIC lines (">> ..") to see standby/source events and the
# NOTICE registration line to learn our logical and physical addresses.
CEC_MONITOR_LOG_LEVEL = "15"
_TRAFFIC_LIMIT = 100

_DEFAULT_CONTROLLER_STATUS: dict[str, Any] = {
    "running": False,
    "pid": None,
    "last_error": "",
    "last_decision": "",
    "last_decision_ts": 0.0,
    "last_command": "",
    "last_command_ok": None,
    "last_command_state": "",
    "last_command_ts": 0.0,
    "last_event": "",
    "last_event_ts": 0.0,
    "restart_count": 0,
    "last_restart_ts": 0.0,
    "phys_addr": "",
    "logical_addr": "",
    "last_tx": "",
    "last_tx_ts": 0.0,
    "last_wake_tx": "",
    "last_wake_tx_ts": 0.0,
    "last_feature_abort": "",
    "last_feature_abort_ts": 0.0,
}

_DEFAULT_AVAILABILITY_STATUS: dict[str, Any] = {
    "available": False,
    "cec_client_available": False,
    "devices": [],
    "adapters_reported": [],
    "selected_adapter": "",
    "client_port": "",
    "permission_ok": False,
    "last_probe_ts": 0.0,
    "last_error": "",
}


def default_controller_status() -> dict[str, Any]:
    return dict(_DEFAULT_CONTROLLER_STATUS)


def default_availability_status() -> dict[str, Any]:
    out = dict(_DEFAULT_AVAILABILITY_STATUS)
    out["devices"] = []
    out["adapters_reported"] = []
    return out


def env_enabled(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def env_any_flag(names: tuple[str, ...]) -> bool | None:
    for name in names:
        raw = runtime_config.snapshot().raw(name)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return None


def setting_enabled(
    name: str,
    default: bool,
    *,
    get_settings: Callable[[], dict[str, Any]],
) -> bool:
    settings = get_settings()
    if not isinstance(settings, dict):
        return default
    v = str(settings.get(name, "")).strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def setting_or_env_enabled(
    setting_name: str,
    env_name: str | tuple[str, ...],
    default: bool = False,
    *,
    get_settings: Callable[[], dict[str, Any]],
) -> bool:
    names = (env_name,) if isinstance(env_name, str) else env_name
    env_value = env_any_flag(names)
    if env_value is not None:
        return env_value
    settings = get_settings()
    raw = str(settings.get(setting_name, "")).strip().lower() if isinstance(settings, dict) else ""
    if raw:
        return raw in ("1", "true", "yes", "on")
    return bool(default)


def normalize_phys_value(val: object) -> str | None:
    """Normalize a physical address ("1.0.0.0", "10:00", "1000") to 4 hex chars."""
    raw = str(val or "").strip().lower().replace(".", "").replace(":", "")
    if len(raw) == 4 and all(c in "0123456789abcdef" for c in raw):
        return raw
    return None


def detect_phys_addr_line(line: str) -> str | None:
    """Extract our physical address from cec-client registration output.

    Matches the libcec NOTICE line:
    "CEC client registered: ... , physical address: 1.0.0.0"
    """
    low = (line or "").strip().lower()
    if "physical address" not in low:
        return None
    m = re.search(r"physical address[:=]\s*([0-9a-f](?:[.:][0-9a-f]){3}|[0-9a-f]{4})", low)
    if not m:
        return None
    return normalize_phys_value(m.group(1))


def detect_logical_addr_line(line: str) -> str | None:
    """Use the first registered device, never the base device or unregistered F."""
    match = re.search(
        r"cec client registered:.*?logical address\(es\)\s*=\s*[^,(]*\(([0-9a-e])\)",
        line.lower(),
    )
    return match.group(1) if match else None


def _tv_addr(bindings: CecRuntimeBindings) -> str | None:
    # cec-client's "on" also takes hex. Never interpolate unchecked input into stdin.
    addr = bindings.get_tv_addr().strip().lower().removeprefix("0x")
    return addr if re.fullmatch("[0-9a-f]", addr) else None


def _traffic_frame(line: str) -> tuple[str, str] | None:
    match = re.search(r"(>>|<<)\s*([0-9a-f]{2}(?::[0-9a-f]{2})+)\s*$", line.lower())
    return match.groups() if match else None


def parse_cec_traffic(line: str) -> tuple[str, list[str]] | None:
    frame = _traffic_frame(line)
    if not frame or frame[0] != ">>":
        return None
    _, opcode, *operands = frame[1].split(":")
    return opcode, operands


def normalize_phys_addr(a: str, b: str) -> str:
    """Two CEC operand bytes ("10", "00") -> 4-hex-char physical address ("1000")."""
    return f"{a}{b}"


def cec_device_nodes() -> list[str]:
    return devices.list_cec_devices()


def _coerce_pos(pos: object) -> float | None:
    if pos is None:
        return None
    try:
        return float(pos)
    except Exception:
        return None


@dataclass
class CecRuntimeBindings:
    """Dynamic hooks into the host playback adapter (preserves monkeypatch seams)."""

    controller_lock: threading.Lock
    write_lock: threading.Lock
    monitor_stop: threading.Event
    controller_status: dict[str, Any]
    availability_status: dict[str, Any]
    get_proc: Callable[[], subprocess.Popen | None]
    set_proc: Callable[[subprocess.Popen | None], None]
    get_monitor_thread: Callable[[], threading.Thread | None]
    set_monitor_thread: Callable[[threading.Thread | None], None]
    get_settings: Callable[[], dict[str, Any]]
    get_tv_addr: Callable[[], str]
    get_monitor_log_level: Callable[[], str]
    run_subprocess: Callable[..., subprocess.CompletedProcess]
    popen_subprocess: Callable[..., subprocess.Popen]
    probe_status: Callable[..., dict[str, Any]]
    start_monitor: Callable[[], None]
    send_cmds: Callable[[str], None]
    on_tv_state: Callable[..., None]
    on_playback_event: Callable[[str], None]
    reset_playback_events: Callable[[], None]
    intent_current: Callable[[], bool] | None = None
    # Like on_playback_event, this is a nonblocking enqueue hook on the reader.
    on_remote_key: Callable[[int | None], None] | None = None


def _phys_addr_override() -> str | None:
    return normalize_phys_value(os.getenv("RELAYTV_CEC_PHYS_ADDR"))


def our_phys_addr(bindings: CecRuntimeBindings) -> str | None:
    explicit = _phys_addr_override()
    if explicit:
        return explicit
    with bindings.controller_lock:
        detected = bindings.controller_status.get("phys_addr")
    return normalize_phys_value(detected)


def cec_enabled(
    bindings: CecRuntimeBindings,
    request_flag: bool | None = None,
) -> bool:
    enabled = setting_or_env_enabled(
        "cec_enabled",
        ("RELAYTV_CEC", "RELAYTV_CEC_ENABLED"),
        False,
        get_settings=bindings.get_settings,
    )
    if enabled:
        return True
    if request_flag and env_enabled("RELAYTV_CEC_ALLOW_REQUEST_OVERRIDE", False):
        return True
    return False


def cec_auto_on_switch(
    bindings: CecRuntimeBindings,
    request_flag: bool | None = None,
) -> bool:
    if request_flag:
        return cec_enabled(bindings, True)
    raw = (os.getenv("RELAYTV_CEC_AUTO_ON_SWITCH") or "").strip()
    if raw:
        return raw.lower() in ("1", "true", "yes", "on") and cec_enabled(bindings, False)
    return cec_enabled(bindings, False)


def cec_monitor_enabled(bindings: CecRuntimeBindings) -> bool:
    raw = (os.getenv("RELAYTV_CEC_MONITOR") or "").strip()
    if raw:
        return raw.lower() in ("1", "true", "yes", "on") and cec_enabled(bindings, False)
    return cec_enabled(bindings, False)


def cec_probe_status(bindings: CecRuntimeBindings, force: bool = False) -> dict[str, Any]:
    status = devices.cec_client_probe(force_refresh=force)
    with bindings.controller_lock:
        bindings.availability_status.update(copy.deepcopy(status))
    return status


def _client_command(
    bindings: CecRuntimeBindings,
    *options: str,
    adapter: str | None = None,
    refresh: bool = False,
) -> list[str] | None:
    cmd = ["cec-client", *options]
    requested = devices.configured_cec_adapter() if adapter is None else adapter
    if requested:
        status = bindings.probe_status(force=refresh)
        if not status.get("available") or status.get("selected_adapter") != requested:
            _skip_command(bindings, status.get("last_error") or "cec_adapter_not_found")
            return None
        cmd.append(status.get("client_port") or requested)
    elif refresh:
        # Automatic selection also needs fresh inventory after a disconnect.
        bindings.probe_status(force=True)
    return cmd


def update_controller_status(bindings: CecRuntimeBindings, **patch: Any) -> None:
    with bindings.controller_lock:
        bindings.controller_status.update(patch)


def cec_controller_status(bindings: CecRuntimeBindings) -> dict[str, Any]:
    with bindings.controller_lock:
        status = dict(bindings.controller_status)
        status.pop("_traffic", None)
        registration = status.pop("_registration", None)
        proc = bindings.get_proc()
        # Registration is retired on unregister and EOF, before process teardown.
        # Only reuse a successful probe for the adapter this monitor owns.
        cached = bindings.availability_status
        if (
            proc is not None
            and registration is not None
            and not bindings.monitor_stop.is_set()
            and cached.get("available")
            and cached.get("selected_adapter") == devices.configured_cec_adapter()
            and _adapter_matches(proc)
        ):
            status["availability"] = copy.deepcopy(cached)
    if proc is not None:
        status["running"] = proc.poll() is None
        status["pid"] = proc.pid
    if not status["running"] or "availability" not in status:
        status["availability"] = bindings.probe_status()
    return status


def controller_running(bindings: CecRuntimeBindings) -> bool:
    with bindings.controller_lock:
        proc = bindings.get_proc()
    return proc is not None and proc.poll() is None and proc.stdin is not None


def wait_for_controller(bindings: CecRuntimeBindings, timeout_sec: float = 2.0) -> bool:
    deadline = time.time() + max(0.0, float(timeout_sec))
    while time.time() < deadline:
        if controller_running(bindings):
            return True
        time.sleep(0.05)
    return controller_running(bindings)


def _skip_command(bindings: CecRuntimeBindings, reason: str) -> None:
    update_controller_status(
        bindings,
        last_command="",
        last_command_ok=False,
        last_command_state="skipped",
        last_command_ts=time.time(),
        last_error=reason,
    )


def _superseded(bindings: CecRuntimeBindings) -> bool:
    """Check the issuing play after any waits, without holding its lock during I/O."""
    if bindings.intent_current is None or bindings.intent_current():
        return False
    _skip_command(bindings, "cec_intent_superseded")
    return True


def _adapter_matches(proc: subprocess.Popen) -> bool:
    requested = devices.configured_cec_adapter()
    port = getattr(proc, "args", [])[-1:]
    return not requested or port == [requested] or (requested == "/dev/cec0" and port == ["Linux"])


def send_tv_command(
    bindings: CecRuntimeBindings,
    action: str,
    *,
    physical_address: str | None = None,
    ready_to_write: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Submit a fixed command to this registration. Success means stdin flushed."""

    def failed(reason: str) -> dict[str, Any]:
        return {"ok": False, "reason": reason}

    with bindings.controller_lock:
        proc = bindings.get_proc()
        status = bindings.controller_status
        registration = status.get("_registration")
        logical = status.get("logical_addr") or ""
        phys = normalize_phys_value(status.get("phys_addr"))
        ours = _phys_addr_override() or phys

    def current_locked() -> bool:
        return (
            bindings.get_proc() is proc
            and not bindings.monitor_stop.is_set()
            and status.get("_registration") is registration
            and status.get("logical_addr") == logical
            and normalize_phys_value(status.get("phys_addr")) == phys
            and (action != "select_input" or (_phys_addr_override() or phys) == ours)
        )

    if not cec_monitor_enabled(bindings):
        return failed("cec_monitor_disabled")
    if (
        proc is None
        or proc.stdin is None
        or proc.poll() is not None
        or bindings.monitor_stop.is_set()
    ):
        return failed("cec_controller_unavailable")
    if not isinstance(logical, str) or not re.fullmatch("[1-9a-e]", logical):
        return failed("cec_source_address_unavailable")
    cmds = cec_commands.encode(action, logical, ours, physical_address)
    if cmds is None:
        return failed(
            "cec_invalid_physical_address" if action == "select_input" else "cec_invalid_action"
        )

    # Avoid queueing stale work, then check again after any waits. The hook
    # may consult playback state and must run outside controller_lock.
    if bindings.intent_current is not None and not bindings.intent_current():
        return failed("cec_intent_superseded")
    with bindings.write_lock:
        if not cec_monitor_enabled(bindings):
            return failed("cec_monitor_disabled")
        if not _adapter_matches(proc):
            return failed("cec_adapter_mismatch")
        if proc.poll() is not None:
            return failed("cec_controller_unavailable")
        if bindings.intent_current is not None and not bindings.intent_current():
            return failed("cec_intent_superseded")
        # Re-registration can reuse the same process and both addresses.
        with bindings.controller_lock:
            if not current_locked():
                return failed("cec_controller_changed")

        # Only nonblocking checks here. Acquiring controller_lock can itself
        # wait behind the reader after the last full intent check.
        if ready_to_write is not None and not ready_to_write():
            return failed("cec_intent_superseded")

        # Never block the reader or stop path on a full subprocess pipe.
        try:
            proc.stdin.write(cmds)
            proc.stdin.flush()
            ok = True
        except Exception:
            ok = False
        with bindings.controller_lock:
            if not current_locked():
                return failed("cec_controller_changed")
            status.update(
                last_command=cmds.strip(),
                last_command_ok=ok,
                last_command_state="sent" if ok else "failed",
                last_command_ts=time.time(),
            )
            if not ok:
                status["last_error"] = "cec_write_failed"
                return failed("cec_write_failed")
            # Retire pre-command evidence before the next writer can use it.
            # Only the monitor can confirm what the TV actually did.
            if action in ("select_input", "wake", "standby"):
                bindings.on_tv_state(
                    invalidate_source=True, invalidate_power=action != "select_input"
                )
    return {"ok": True}


def send_via_controller(
    bindings: CecRuntimeBindings,
    cmds: str,
    *,
    wake_addr: str | None = None,
    switch_only: bool = False,
) -> bool:
    with bindings.write_lock:
        # Snapshot both addresses with their owner after waiting for earlier writes.
        with bindings.controller_lock:
            proc = bindings.get_proc()
            logical = bindings.controller_status.get("logical_addr") or ""
            phys = normalize_phys_value(bindings.controller_status.get("phys_addr"))
        if proc is None or proc.poll() is not None or proc.stdin is None:
            _skip_command(bindings, "cec_controller_unavailable")
            return False
        if not _adapter_matches(proc):
            _skip_command(bindings, "cec_adapter_mismatch")
            return False

        # libCEC's "as" also sends Image View On. Where both addresses
        # are registered, issue each requested opcode exactly once.
        active_source = ""
        if re.fullmatch("[1-9a-e]", logical) and phys and cec_commands.valid_path(phys):
            active_source = f"tx {logical}f:82:{phys[:2]}:{phys[2:]}\n"
        if switch_only:
            if not active_source:
                _skip_command(bindings, "cec_source_address_unavailable")
                return False
            cmds = active_source
        elif wake_addr == "0" and re.fullmatch("[0-9a-e]", logical):
            followup = cmds.partition("\n")[2]
            if followup == "as\n" and active_source:
                followup = active_source
            cmds = f"tx {logical}0:04\n" + followup
        normalized = cmds if cmds.endswith("\n") else f"{cmds}\n"
        if _superseded(bindings):
            return False
        try:
            proc.stdin.write(normalized)
            proc.stdin.flush()
            update_controller_status(
                bindings,
                last_command=cmds.strip(),
                last_command_ok=True,
                last_command_state="sent",
                last_command_ts=time.time(),
            )
            return True
        except Exception as exc:
            update_controller_status(
                bindings,
                last_command=cmds.strip(),
                last_command_ok=False,
                last_command_state="failed",
                last_command_ts=time.time(),
                last_error=str(exc),
            )
            logger.warning("cec_controller_send_failed error=%s", exc)
            return False


def send_one_shot(bindings: CecRuntimeBindings, cmds: str) -> None:
    # Serialize short-lived clients with each other and with monitor startup.
    # Never hold controller_lock across the probe or the subprocess.
    with bindings.write_lock:
        with bindings.controller_lock:
            proc = bindings.get_proc()
            thread = bindings.get_monitor_thread()
        if _superseded(bindings):
            return
        if (proc is not None and proc.poll() is None) or (thread and thread.is_alive()):
            _skip_command(bindings, "cec_controller_busy")
            return
        _run_one_shot(bindings, cmds)


def _run_one_shot(bindings: CecRuntimeBindings, cmds: str) -> None:
    # -s exits after one command. Multi-command sessions need an explicit quit.
    payload = cmds.rstrip("\n") + "\n"
    single = payload.count("\n") == 1
    options = ["-s"] if single else []
    cmd = _client_command(bindings, *options, "-d", "1")
    if cmd is None or _superseded(bindings):
        return
    try:
        p = bindings.run_subprocess(
            cmd,
            input=payload if single else payload + "q\n",
            text=True,
            capture_output=True,
            timeout=6,
        )
        update_controller_status(
            bindings,
            last_command=cmds.strip(),
            last_command_ok=(p.returncode == 0),
            last_command_state=("completed" if p.returncode == 0 else "failed"),
            last_command_ts=time.time(),
        )
        # Some adapters return non-zero even if it worked; be tolerant but log.
        if p.returncode != 0:
            logger.warning("cec_send_nonzero rc=%s", p.returncode)
            if (p.stderr or "").strip():
                logger.warning("cec_send_stderr %s", (p.stderr or "").strip())
            if (p.stdout or "").strip():
                logger.warning("cec_send_stdout %s", (p.stdout or "").strip())
    except FileNotFoundError:
        logger.info("cec_unavailable cec-client_not_installed")
        update_controller_status(
            bindings,
            last_command=cmds.strip(),
            last_command_ok=False,
            last_command_state="failed",
            last_command_ts=time.time(),
            last_error="cec-client_not_installed",
        )
    except Exception as exc:
        logger.warning("cec_send_failed error=%s", exc)
        update_controller_status(
            bindings,
            last_command=cmds.strip(),
            last_command_ok=False,
            last_command_state="failed",
            last_command_ts=time.time(),
            last_error=str(exc),
        )


def cec_send(
    bindings: CecRuntimeBindings, cmds: str, *, wake_addr: str | None = None
) -> None:
    """Send high-level commands, reserving raw wake for the controller."""
    if cec_monitor_enabled(bindings):
        if not controller_running(bindings):
            bindings.start_monitor()
            if bindings.get_monitor_thread() is not None:
                wait_for_controller(bindings)
            if _superseded(bindings):
                return
        if controller_running(bindings):
            send_via_controller(bindings, cmds, wake_addr=wake_addr)
            return
    send_one_shot(bindings, cmds)


def tv_on_and_switch(
    bindings: CecRuntimeBindings, *, wake: bool = True, switch: bool = True
) -> None:
    """Wake and/or select this input without implicitly waking on switch-only."""
    if wake:
        tv = _tv_addr(bindings)
        cmds = f"on {tv or '0'}\n" + ("as\n" if switch else "")
        cec_send(bindings, cmds, wake_addr=tv)
    elif switch:
        if cec_monitor_enabled(bindings):
            send_via_controller(bindings, "", switch_only=True)
        else:
            _skip_command(bindings, "cec_monitor_disabled")


def handle_tv_source_switch(
    bindings: CecRuntimeBindings, phys: str, *, event: str, received_ns: int | None = None
) -> None:
    """Publish the observation immediately, even when playback is idle or busy."""
    bindings.on_tv_state(active_source_phys_addr=phys, last_event=event, received_ns=received_ns)
    ours = our_phys_addr(bindings)
    if ours:
        bindings.on_playback_event("returned" if phys == ours else "input_changed")


def _reset_observations_locked(bindings: CecRuntimeBindings) -> None:
    """Forget registration and TV observations together under controller_lock."""
    bindings.reset_playback_events()
    bindings.controller_status.update(logical_addr="", phys_addr="")
    bindings.controller_status.pop("_traffic", None)
    bindings.controller_status.pop("_registration", None)
    # update_tv_state ignores None. A new power report must not revive an old input.
    bindings.on_tv_state(tv_power_status="unknown", active_source_phys_addr="")


def recent_traffic(bindings: CecRuntimeBindings) -> list[dict[str, Any]]:
    """Return independent copies of observed frames, oldest first."""
    with bindings.controller_lock:
        return [dict(entry) for entry in bindings.controller_status.get("_traffic", ())]


def _observe_frame(
    bindings: CecRuntimeBindings,
    direction: str,
    raw: str,
    now: float,
    header: str,
    opcode: str,
    operands: list[str],
) -> None:
    with bindings.controller_lock:
        status = bindings.controller_status
        if cec_commands.safe_for_history(opcode, operands):
            if "_traffic" not in status:
                status["_traffic"] = deque(maxlen=_TRAFFIC_LIMIT)
            status["_traffic"].append(
                {"ts": now, "direction": "rx" if direction == ">>" else "tx", "frame": raw}
            )
        if (
            bindings.on_remote_key is None
            or direction != ">>"
            or header[0] != "0"
            or header[1] in "0f"
            or header[1] != status.get("logical_addr")
            or bindings.monitor_stop.is_set()
        ):
            return
        if opcode == "44" and len(operands) == 1:
            key = int(operands[0], 16)
        elif opcode == "45" and not operands:
            key = None
        else:
            return
        try:
            bindings.on_remote_key(key)
        except Exception as exc:
            logger.warning("cec_remote_key_failed error=%s", type(exc).__name__)


def _handle_monitor_line(bindings: CecRuntimeBindings, line: str) -> None:
    received_ns = monotonic_ns()
    line = line.strip()
    low = line.lower()
    if low.startswith("error:"):
        update_controller_status(bindings, last_error=line)
        logger.error("cec_client_error %s", line)
        return
    if low.startswith("warning:"):
        logger.warning("cec_client_warning %s", line)
        return
    if "unregistering client:" in low:
        with bindings.controller_lock:
            _reset_observations_locked(bindings)
        return
    if "cec client registered:" in low:
        logical = detect_logical_addr_line(line) or ""
        phys = detect_phys_addr_line(line) or ""
        with bindings.controller_lock:
            _reset_observations_locked(bindings)
            bindings.controller_status.update(
                logical_addr=logical, phys_addr=phys, _registration=object()
            )
        logger.info("cec_registered logical_addr=%s phys_addr=%s", logical, phys)
        return

    frame = _traffic_frame(line)
    if frame:
        direction, raw = frame
        header, opcode, *operands = raw.split(":")
        now = time.time()
        # Ignore strings embedded in free-form log messages.
        if not re.fullmatch(r"(?:traffic:\s*(?:\[\s*\d+\s*\]\s*)?)?(?:>>|<<)\s*[0-9a-f:]+", low):
            return
        _observe_frame(bindings, direction, raw, now, header, opcode, operands)
        if direction == "<<":
            tx = {"last_tx": raw, "last_tx_ts": now}
            if opcode == "04":
                tx.update(last_wake_tx=raw, last_wake_tx_ts=now)
            update_controller_status(bindings, **tx)
            return

        update_controller_status(bindings, last_event=opcode, last_event_ts=now)
        if opcode == CEC_OPCODE_FEATURE_ABORT:
            update_controller_status(bindings, last_feature_abort=raw, last_feature_abort_ts=now)
            logger.warning("cec_feature_abort frame=%s", raw)
            return
        if opcode == CEC_OPCODE_STANDBY:
            if operands or header[0] == "f":
                return
            # Only a TV broadcast implies TV standby. A direct request asks
            # its recipient to pause, even when sent by another device.
            with bindings.controller_lock:
                ours = bindings.controller_status.get("logical_addr")
            if header == "0f":
                bindings.on_tv_state(
                    tv_power_status="standby", last_event="standby", received_ns=received_ns
                )
                bindings.on_playback_event("tv_standby")
            elif header[1] == ours:
                bindings.on_playback_event("tv_standby")
            return

        # A TV's Set Stream Path is an early playback hint. Only a source
        # report or the TV's Routing Information confirms the selected path.
        if opcode in (CEC_OPCODE_ACTIVE_SOURCE, CEC_OPCODE_SET_STREAM_PATH):
            if len(operands) != 2 or header[1] != "f" or header[0] == "f":
                return
            path = normalize_phys_addr(*operands)
            if opcode == CEC_OPCODE_SET_STREAM_PATH:
                if header != "0f" or not cec_commands.valid_path(path):
                    return
            elif (header[0] == "0" and path != "0000") or (
                header[0] != "0" and not cec_commands.valid_path(path)
            ):
                return
            handle_tv_source_switch(
                bindings,
                path,
                event="active_source" if opcode == CEC_OPCODE_ACTIVE_SOURCE else "set_stream_path",
                received_ns=received_ns,
            )
            return

        if opcode in (
            CEC_OPCODE_ROUTING_CHANGE, CEC_OPCODE_ROUTING_INFORMATION, CEC_OPCODE_INACTIVE_SOURCE,
        ):
            if opcode == CEC_OPCODE_ROUTING_INFORMATION and header == "0f" and len(operands) == 2:
                path = normalize_phys_addr(*operands)
                if cec_commands.valid_path(path):
                    bindings.on_tv_state(
                        active_source_phys_addr=path,
                        last_event="routing_information",
                        received_ns=received_ns,
                    )
                    return
            # The previous input may no longer be selected. Wait for a
            # source report before trusting it for idle standby or takeover.
            bindings.on_tv_state(
                active_source_phys_addr="", last_event="routing_change", received_ns=received_ns
            )
            return

        # CEC_TV_ADDR customizes the wake destination, not the TV's identity.
        if (
            opcode == CEC_OPCODE_REPORT_POWER_STATUS
            and len(operands) == 1
            and header[0] == "0"
            and header[1] != "0"
        ):
            status_map = {
                "00": "on",
                "01": "standby",
                "02": "in_transition_standby_to_on",
                "03": "in_transition_on_to_standby",
            }
            bindings.on_tv_state(
                tv_power_status=status_map.get(operands[0], "unknown"),
                last_event="power_status",
                received_ns=received_ns,
            )
            return

    detected_phys = detect_phys_addr_line(line)
    if detected_phys:
        update_controller_status(bindings, phys_addr=detected_phys)
        logger.info("cec_phys_addr_detected phys_addr=%s", detected_phys)
        return

    if "standby" in low and ("broadcast" in low or "received" in low or "traffic" in low):
        update_controller_status(bindings, last_event="standby_text", last_event_ts=time.time())


def _release_controller(
    bindings: CecRuntimeBindings, proc: subprocess.Popen | None, error: str = ""
) -> bool:
    """An old monitor or delayed stop must never clear its replacement's state."""
    with bindings.controller_lock:
        if bindings.get_proc() is not proc:
            return False
        bindings.set_proc(None)
        bindings.controller_status.update(running=False, pid=None)
        if error:
            bindings.controller_status["last_error"] = error
        _reset_observations_locked(bindings)
        return True


def monitor_loop(bindings: CecRuntimeBindings) -> None:
    """Own cec-client for both event monitoring and command writes."""
    adapter = devices.configured_cec_adapter()
    restart_count = 0
    while not bindings.monitor_stop.is_set():
        if restart_count:
            update_controller_status(
                bindings, restart_count=restart_count, last_restart_ts=time.time()
            )
            if bindings.monitor_stop.wait(min(30.0, 1.0 + restart_count * 2.0)):
                break
        # A fallback already in flight must release the port before we open it.
        with bindings.write_lock:
            cmd = _client_command(
                bindings,
                "-d",
                bindings.get_monitor_log_level(),
                adapter=adapter,
                refresh=restart_count > 0,
            )
        if bindings.monitor_stop.is_set():
            break
        if cmd is None:
            # A disconnected adapter can disappear from the inventory for
            # several probes. Keep waiting for that port, never another one.
            restart_count += 1
            continue
        logger.info("cec_controller_start cmd=%s", " ".join(cmd))
        proc = None
        error = ""
        try:
            with bindings.popen_subprocess(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            ) as proc:
                with bindings.controller_lock:
                    bindings.set_proc(proc)
                    _reset_observations_locked(bindings)
                    bindings.controller_status.update(running=True, pid=proc.pid, last_error="")
                while not bindings.monitor_stop.is_set():
                    line = proc.stdout.readline() if proc.stdout else ""
                    if not line:
                        break
                    with bindings.controller_lock:
                        if bindings.get_proc() is not proc or bindings.monitor_stop.is_set():
                            break
                        _handle_monitor_line(bindings, line)

                with bindings.controller_lock:
                    if bindings.get_proc() is proc:
                        # EOF retires registration before potentially slow termination.
                        _reset_observations_locked(bindings)
                _terminate_cec_proc(proc)
        except FileNotFoundError:
            logger.info("cec_controller_unavailable cec-client_not_installed")
            error = "cec-client_not_installed"
            break
        except Exception as exc:
            logger.warning("cec_controller_crashed error=%s", exc)
            error = str(exc)
        finally:
            released = _release_controller(bindings, proc, error)
        if not released or bindings.monitor_stop.is_set():
            break
        restart_count += 1
        update_controller_status(bindings, last_error="controller_exited")
    logger.info("cec_controller_stopped")


def _terminate_cec_proc(
    proc: Any,
    *,
    term_timeout: float = 1.5,
    kill_timeout: float = 1.0,
) -> None:
    if proc is None:
        return
    poll_fn = getattr(proc, "poll", None)
    wait_fn = getattr(proc, "wait", None)
    kill_fn = getattr(proc, "kill", None)
    try:
        if callable(poll_fn) and poll_fn() is not None:
            return
    except Exception:
        pass
    try:
        proc.terminate()
    except Exception:
        pass
    timed_out = False
    if callable(wait_fn):
        try:
            wait_fn(timeout=term_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        except Exception:
            pass
    still_alive = timed_out
    if not still_alive and callable(poll_fn) and callable(wait_fn):
        try:
            still_alive = poll_fn() is None
        except Exception:
            still_alive = False
    if still_alive and callable(kill_fn):
        try:
            kill_fn()
        except Exception:
            pass
        if callable(wait_fn):
            try:
                wait_fn(timeout=kill_timeout)
            except Exception:
                pass


def stop_cec_monitor(bindings: CecRuntimeBindings) -> None:
    with bindings.controller_lock:
        bindings.monitor_stop.set()
        bindings.reset_playback_events()
        proc = bindings.get_proc()
        thread = bindings.get_monitor_thread()
    if proc is not None:
        _terminate_cec_proc(proc)
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=2.0)
    _release_controller(bindings, proc)
    with bindings.controller_lock:
        cur_thread = bindings.get_monitor_thread()
        if cur_thread is not None and not cur_thread.is_alive():
            bindings.set_monitor_thread(None)


def start_cec_monitor(
    bindings: CecRuntimeBindings,
    *,
    loop_target: Callable[[], None] | None = None,
    available_fn: Callable[[], bool] | None = None,
) -> None:
    """Start background CEC monitor thread if enabled and available."""
    with bindings.controller_lock:
        thread = bindings.get_monitor_thread()
        if thread and thread.is_alive():
            return
    if not cec_monitor_enabled(bindings):
        return
    is_avail = (
        available_fn()
        if callable(available_fn)
        else bool(bindings.probe_status().get("available"))
    )
    if not is_avail:
        logger.info("cec_monitor_enabled_but_client_unavailable")
        return

    with bindings.controller_lock:
        thread = bindings.get_monitor_thread()
        if thread and thread.is_alive():
            return
        if not cec_monitor_enabled(bindings):
            return
        bindings.monitor_stop.clear()
        target = loop_target if callable(loop_target) else (lambda: monitor_loop(bindings))
        t = threading.Thread(target=target, name="cec-monitor", daemon=True)
        bindings.set_monitor_thread(t)
        t.start()
