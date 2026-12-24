# SPDX-License-Identifier: GPL-3.0-only
"""Stable identity for this RelayTV install.

``device_name`` is a display string an operator can rename at any time, so it
cannot identify a device. Multi-device features need something stable:
discovery must filter this device out of its own browse results, a manually
added peer must de-duplicate against the same box found over mDNS, and queue
import must recognize its own items to avoid forwarding loops.

The id is generated once and persisted next to the other state files. It is
deliberately not part of ``settings.json`` so that it survives a settings
reset and is not user-editable. ``RELAYTV_DEVICE_ID`` lets an operator pin it
(useful for cloned images and tests).
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import re
import socket
import struct
import tempfile
import threading
import time
import uuid

from . import config, host_topology, state
from .config import env_str, runtime_config
from .debug import get_logger


DEVICE_ID_FILE = "device_id"

_LOCK = threading.Lock()
_CACHED_ID = ""
_IPV4_CACHE_TTL_SEC = 15.0
_CACHED_IPV4 = ""
_CACHED_IPV4_TS = 0.0
_CACHED_IPV4_KEY: tuple[object, ...] | None = None
_FIB_TRIE_PATH = Path("/proc/net/fib_trie")
_SYS_CLASS_NET_PATH = Path("/sys/class/net")
_VIRTUAL_IFACE_RE = re.compile(r"^(?:lo|docker\d*|br-|veth|virbr|cni|flannel|podman|cali|tunl)")
_SIOCGIFADDR = 0x8915
_FIB_TRIE_IPV4_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})\s*$")
_UDP_PROBE_TARGETS: tuple[tuple[str, int], ...] = (
    ("8.8.8.8", 80),
    ("192.168.0.1", 80),
    ("10.0.0.1", 80),
    ("172.16.0.1", 80),
)
_INVALID_ID_CHARS = re.compile(r"[^A-Za-z0-9._:-]")

logger = get_logger("device_identity")


def _normalize_device_id(value: object) -> str:
    text = _INVALID_ID_CHARS.sub("", str(value or "").strip())
    return text[:64]


def _identity_path() -> str:
    return state._state_path(DEVICE_ID_FILE)


def _read_persisted_id() -> str:
    try:
        with open(_identity_path(), "r", encoding="utf-8") as handle:
            return _normalize_device_id(handle.read())
    except Exception:
        return ""


def _write_persisted_id(value: str) -> None:
    path = _identity_path()
    fd: int | None = None
    tmp: str | None = None
    try:
        state._ensure_state_dir()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            dir=parent,
        )
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
    except Exception as exc:
        logger.warning("device_id_write_failed path=%s error=%s", path, exc)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def device_id() -> str:
    """Return this install's stable device id, generating it on first use."""
    override = _normalize_device_id(env_str("RELAYTV_DEVICE_ID", ""))
    if override:
        return override
    global _CACHED_ID
    with _LOCK:
        if _CACHED_ID:
            return _CACHED_ID
        persisted = _read_persisted_id()
        if persisted:
            _CACHED_ID = persisted
            return _CACHED_ID
        generated = uuid.uuid4().hex
        _write_persisted_id(generated)
        # Persistence is best effort: an unwritable state dir must not break
        # playback, so keep the process-local id and re-generate on restart.
        _CACHED_ID = generated
        return _CACHED_ID


def reset_cache_for_tests() -> None:
    global _CACHED_ID, _CACHED_IPV4, _CACHED_IPV4_TS, _CACHED_IPV4_KEY
    with _LOCK:
        _CACHED_ID = ""
        _CACHED_IPV4 = ""
        _CACHED_IPV4_TS = 0.0
        _CACHED_IPV4_KEY = None


def device_name() -> str:
    """Return the operator-facing display name for this device."""
    try:
        settings = state.get_settings() if hasattr(state, "get_settings") else {}
    except Exception:
        settings = {}
    name = str((settings or {}).get("device_name") or "").strip()
    if not name:
        name = runtime_config.snapshot().text("RELAYTV_DEVICE_NAME") or "RelayTV"
    return name[:80].strip() or "RelayTV"


def _is_usable_ipv4(ip: str, *, allow_link_local: bool = False) -> bool:
    addr = str(ip or "").strip()
    if not addr or addr == "0.0.0.0" or addr.startswith("127."):
        return False
    if not allow_link_local and addr.startswith("169.254."):
        return False
    try:
        socket.inet_aton(addr)
    except OSError:
        return False
    return "." in addr


def _ipv4_from_net_interfaces(net_dir: Path | None = None) -> list[str]:
    target = net_dir if net_dir is not None else _SYS_CLASS_NET_PATH
    out: list[str] = []
    try:
        if not target.is_dir():
            return out
        names = sorted(os.listdir(target))
    except Exception:
        return out
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for name in names:
            if not name or _VIRTUAL_IFACE_RE.match(name):
                continue
            try:
                ifreq = struct.pack("256s", name[:15].encode("utf-8", errors="ignore"))
                res = fcntl.ioctl(sock.fileno(), _SIOCGIFADDR, ifreq)
                ip = socket.inet_ntoa(res[20:24])
                if ip and ip not in out:
                    out.append(ip)
            except Exception:
                continue
    except Exception:
        return out
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
    return out


def _ipv4_from_fib_trie(path: Path | None = None) -> list[str]:
    target = path if path is not None else _FIB_TRIE_PATH
    out: list[str] = []
    seen: set[str] = set()
    try:
        if not target.is_file():
            return out
        prev_ip = ""
        for raw in target.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "/32 host LOCAL" in raw and prev_ip:
                if prev_ip not in seen:
                    seen.add(prev_ip)
                    out.append(prev_ip)
                continue
            match = _FIB_TRIE_IPV4_RE.search(raw)
            prev_ip = match.group(1) if match else ""
    except Exception:
        return out
    # Deprioritize default Docker bridge subnet (172.17.0.0/16) behind LAN subnets.
    out.sort(key=lambda ip: 1 if ip.startswith("172.17.") else 0)
    return out


def _resolve_local_ipv4() -> str:
    link_local_fallback = ""

    for target in _UDP_PROBE_TARGETS:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect(target)
            ip = str(sock.getsockname()[0] or "").strip()
            if _is_usable_ipv4(ip):
                return ip
            if not link_local_fallback and _is_usable_ipv4(ip, allow_link_local=True):
                link_local_fallback = ip
        except OSError:
            continue
        except Exception:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for info in infos:
            sockaddr = info[4] if len(info) > 4 else ()
            ip = str(sockaddr[0] if sockaddr else "").strip()
            if _is_usable_ipv4(ip):
                return ip
            if not link_local_fallback and _is_usable_ipv4(ip, allow_link_local=True):
                link_local_fallback = ip
    except Exception:
        pass

    for ip in _ipv4_from_net_interfaces():
        if _is_usable_ipv4(ip):
            return ip
        if not link_local_fallback and _is_usable_ipv4(ip, allow_link_local=True):
            link_local_fallback = ip

    for ip in _ipv4_from_fib_trie():
        if _is_usable_ipv4(ip):
            return ip
        if not link_local_fallback and _is_usable_ipv4(ip, allow_link_local=True):
            link_local_fallback = ip

    return link_local_fallback or "127.0.0.1"


def local_ipv4(*, cached_only: bool = False) -> str:
    """Return the advertised address, or an empty cache miss if discovery is unsafe."""
    host_override = env_str("RELAYTV_MDNS_HOST", "").strip()
    if host_override:
        return host_override
    global _CACHED_IPV4, _CACHED_IPV4_TS, _CACHED_IPV4_KEY
    key = (
        host_topology.ObjIdentityToken(socket.socket),
        host_topology.ObjIdentityToken(socket.getaddrinfo),
        host_topology.ObjIdentityToken(socket.gethostname),
        host_topology.ObjIdentityToken(_SYS_CLASS_NET_PATH),
        host_topology.ObjIdentityToken(_FIB_TRIE_PATH),
    )
    now = time.monotonic()
    with _LOCK:
        if (
            _CACHED_IPV4
            and _CACHED_IPV4_KEY == key
            and (now - _CACHED_IPV4_TS) <= _IPV4_CACHE_TTL_SEC
        ):
            return _CACHED_IPV4
    if cached_only:
        return ""
    resolved = _resolve_local_ipv4()
    with _LOCK:
        _CACHED_IPV4 = resolved
        _CACHED_IPV4_TS = time.monotonic()
        _CACHED_IPV4_KEY = key
    return resolved


def local_base_url() -> str:
    """Return the base URL a peer should use to reach this device."""
    host = local_ipv4()
    if ":" in host and not host.startswith("["):
        return f"http://[{host}]:{config.server_port()}"
    return f"http://{host}:{config.server_port()}"


def app_version() -> str:
    return str(env_str("RELAYTV_IMAGE_VERSION", "") or "").strip() or "local"


def identity_payload() -> dict[str, str]:
    """Public identity advertised to peers (no secrets, safe for anonymous GET)."""
    return {
        "device_id": device_id(),
        "device_name": device_name(),
        "base_url": local_base_url(),
        "version": app_version(),
    }
