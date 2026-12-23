# SPDX-License-Identifier: GPL-3.0-only
from __future__ import annotations

import fcntl
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import config, host_topology
from .debug import configure_logging, get_logger, access_logging_enabled
from .display_credentials import refresh_display_credentials


configure_logging()
_ENTRY_LOGGER = get_logger("entrypoint")


def _eprint(*parts: object) -> None:
    _ENTRY_LOGGER.info(" ".join(str(part) for part in parts))


def _is_true(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "enable", "enabled")


_TEMP_VNC_PASSWORD_FILES: list[Path] = []


def _wait_for_socket(
    path: Path,
    timeout_sec: float = 12.0,
    proc: subprocess.Popen | None = None,
) -> bool:
    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    while time.monotonic() < deadline:
        if path.exists():
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.1)
    return path.exists()


def _sync_legacy_brand_assets() -> None:
    """Ensure legacy /data/assets files exist when /data is a bind-mounted volume."""
    src_dir = Path("/app/relaytv_app/static/brand")
    dst_dir = Path("/data/assets")
    if not src_dir.is_dir():
        return
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        _eprint(f"entrypoint: failed to create {dst_dir}: {exc}")
        return

    for name in ("splash.png", "logo.svg", "banner.svg", "banner.png"):
        src = src_dir / name
        dst = dst_dir / name
        if not src.is_file():
            continue
        if dst.is_file():
            continue
        try:
            dst.write_bytes(src.read_bytes())
            _eprint(f"entrypoint: seeded legacy asset {dst}")
        except Exception as exc:
            _eprint(f"entrypoint: failed to seed legacy asset {dst}: {exc}")


def _ytdlp_update_dir(env: dict[str, str]) -> Path:
    """Where auto-updated yt-dlp lives.

    Deliberately on the data volume, not ``$HOME/.local``: ``HOME`` is ``/tmp``
    and ``/tmp`` is tmpfs, so a user-site install evaporated on every container
    recreate. The update state file already lives on ``/data``, so the old
    split meant state said "checked recently" while the binary had silently
    reverted to the image's copy — and the interval gate then suppressed a
    re-check for hours.
    """
    raw = (env.get("RELAYTV_YTDLP_UPDATE_DIR") or "").strip() or "/data/ytdlp"
    return Path(raw)


def _normalize_path_env(env: dict[str, str]) -> None:
    """Make the persisted yt-dlp install callable by the server and its workers."""
    update_dir = _ytdlp_update_dir(env)
    # PYTHONUSERBASE steers `pip install --user` here, and the same variable
    # makes the interpreter import from it, so the console script and the
    # package always come from one place.
    env["PYTHONUSERBASE"] = str(update_dir)
    user_bin = str(update_dir / "bin")
    cur = env.get("PATH") or ""
    parts = [p for p in cur.split(":") if p]
    if user_bin not in parts:
        env["PATH"] = f"{user_bin}:{cur}" if cur else user_bin


def _version_key(raw: str) -> tuple:
    """Comparable form of a yt-dlp version, for "is the image newer?" checks."""
    text = str(raw or "").strip()
    if not text:
        return ()
    try:
        from pip._vendor.packaging.version import parse as _parse  # type: ignore

        return (1, _parse(text))
    except Exception:
        pass
    parts: list[int] = []
    for chunk in text.replace("-", ".").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return (0, tuple(parts))


def _path_without(env: dict[str, str], drop: str) -> str:
    return ":".join(p for p in (env.get("PATH") or "").split(":") if p and p != drop)


def _host_model() -> str:
    return host_topology.host_model()


def _host_profile(env: dict[str, str]) -> str:
    explicit = (env.get("RELAYTV_HOST_PROFILE") or "").strip().lower()
    if explicit:
        return explicit
    model = _host_model()
    if host_topology.pi_generation(model) is not None or "raspberry pi" in model.lower():
        return "raspi"
    machine = ""
    try:
        machine = os.uname().machine.lower()
    except Exception:
        pass
    if machine in ("aarch64", "arm64") or machine.startswith(("armv6", "armv7", "armv8")):
        return "arm"
    if machine in ("x86_64", "amd64"):
        return "amd64"
    return "generic"


def _has_dri() -> bool:
    return Path("/dev/dri").exists()


_PI_FFMPEG = Path("/opt/relaytv-pi-ffmpeg")


def _activate_pi_ffmpeg(env: dict[str, str]) -> None:
    """Test the optional libraries once before starting the server or any players."""
    env.pop("_RELAYTV_PI_HEVC_VERIFIED", None)
    if not _PI_FFMPEG.is_dir() or _host_profile(env) != "raspi":
        return
    if host_topology.pi_generation(_host_model(), override=env.get("RELAYTV_PI_GENERATION")) != 4:
        return
    hwdec = env.get("RELAYTV_MPV_HWDEC", "").strip() or "auto-safe"
    if hwdec not in {"auto-safe", "auto", "drm", "drm-copy"}:
        return
    for key in (
        "MPV_ARGS",
        "MPV_EXTRA_ARGS",
        "RELAYTV_QT_SHELL_MPV_ARGS",
        "RELAYTV_QT_EXTERNAL_MPV_ARGS",
    ):
        if "hwdec" in env.get(key, ""):
            return
    if "rpi-hevc-dec" not in host_topology.probe_gpu_topology()["v4l2_decoders"]:
        return

    # A visible decoder and a compiled DRM backend alone don't demonstrate
    # Request API support. Require actual hardware output for both profiles.
    candidate = env.copy()
    for key, directory in (("LD_LIBRARY_PATH", "lib"), ("PATH", "bin")):
        prefix = str(_PI_FFMPEG / directory)
        candidate[key] = prefix + (os.pathsep + env[key] if env.get(key) else "")
    for depth in (8, 10):
        try:
            probe = subprocess.run(
                [
                    "mpv",
                    "--no-config",
                    "--vo=null",
                    "--no-audio",
                    "--untimed",
                    "--hwdec=drm-copy",
                    "--term-playing-msg=decoder=${hwdec-current}",
                    str(_PI_FFMPEG / f"{depth}.hevc"),
                ],
                env=candidate,
                capture_output=True,
                timeout=4,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            _eprint(f"Pi HEVC {depth}-bit probe failed, keeping system FFmpeg")
            return
        if b"decoder=drm-copy" not in probe.stdout.splitlines():
            _eprint(f"Pi HEVC {depth}-bit hardware decode unavailable, keeping system FFmpeg")
            return
    env.update(candidate)
    env["_RELAYTV_PI_HEVC_VERIFIED"] = "1"
    _eprint("Pi HEVC Main and Main 10 hardware decoding verified")


def _normalize_runtime_defaults(env: dict[str, str]) -> None:
    """Fill app-policy defaults that do not need installer-generated .env rows."""
    mode = (env.get("RELAYTV_MODE") or "").strip().lower()
    if mode == "drm-qt":
        # Switching only RELAYTV_MODE must also work with a previous install's
        # .env and Compose overrides. EGLFS owns the sole fullscreen surface.
        env["RELAYTV_VIDEO_MODE"] = "drm"
        env["RELAYTV_PLAYER_BACKEND"] = "qt"
        env["QT_QPA_PLATFORM"] = "eglfs"
        env["QT_QPA_EGLFS_INTEGRATION"] = "eglfs_kms"
        env["XDG_SESSION_TYPE"] = env["RELAYTV_HOST_SESSION_TYPE"] = "tty"
        env["RELAYTV_QT_SHELL_MODULE"] = "relaytv_app.qt_shell_app"
        env["RELAYTV_QT_RUNTIME_MODE"] = "embed"
        env["RELAYTV_QT_LIBMPV"] = "1"
        env["RELAYTV_QT_OVERLAY_ENABLED"] = "1"
        env["RELAYTV_QT_OVERLAY_TOPLEVEL"] = "0"
        env["RELAYTV_QT_NATIVE_TOASTS"] = "0"
        env["RELAYTV_QT_NATIVE_IDLE"] = "0"
        env["RELAYTV_QT_OVERLAY_URL"] = f"http://127.0.0.1:{config.server_port()}/x11/overlay"
        env["RELAYTV_HEADLESS_REMOTE_ENABLED"] = "0"
        env["RELAYTV_X11_OVERLAY"] = "0"
        env["RELAYTV_SPLASH"] = "0"
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "WAYLAND_SOCKET", "XAUTHORITY"):
            env.pop(key, None)
            os.environ.pop(key, None)
        return

    qpa = (env.get("QT_QPA_PLATFORM") or "").strip().lower()
    host_profile = _host_profile(env)
    qt_shell_module = (env.get("RELAYTV_QT_SHELL_MODULE") or "relaytv_app.qt_shell_app").strip()

    if mode == "headless" and not (env.get("RELAYTV_HEADLESS_REMOTE_ENABLED") or "").strip():
        env["RELAYTV_HEADLESS_REMOTE_ENABLED"] = "1"

    if mode == "drm" or (
        mode == "headless" and not _is_true(env.get("RELAYTV_HEADLESS_REMOTE_ENABLED"), False)
    ):
        for key in ("DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
            os.environ.pop(key, None)
        if mode == "headless":
            for key in ("XDG_SESSION_TYPE", "RELAYTV_HOST_SESSION_TYPE"):
                env.pop(key, None)
                os.environ.pop(key, None)

    if not (env.get("RELAYTV_QT_RUNTIME_MODE") or "").strip() and mode in ("wayland", "x11"):
        env["RELAYTV_QT_RUNTIME_MODE"] = "embed"

    if (
        host_profile == "raspi"
        and mode == "wayland"
        and qt_shell_module == "relaytv_app.qt_shell_app"
        and (qpa in ("xcb", "x11") or qpa.startswith("xcb:"))
        and _has_dri()
    ):
        env.setdefault("RELAYTV_QT_SHELL_MPV_ARGS", "--gpu-api=opengl --opengl-es=yes")


def _parse_float_env(env: dict[str, str], name: str, default: float) -> float:
    try:
        return float((env.get(name) or "").strip())
    except Exception:
        return float(default)


def _read_json_file(path: Path) -> dict:
    try:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8")
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    return {}


def _write_json_file(path: Path, payload: dict) -> None:
    tmp = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True))
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        tmp = ""
    except Exception as exc:
        _eprint(f"entrypoint: failed to write {path}: {exc}")
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _yt_dlp_version(env: dict[str, str], *, path: str | None = None, user_site: bool = True) -> str:
    run_env = dict(env)
    if path is not None:
        run_env["PATH"] = path
    if not user_site:
        # Dropping the persisted bin from PATH is not enough to see the image's
        # copy: PYTHONUSERBASE still steers the import, so the console script in
        # /usr/local/bin would load the persisted package and report its version.
        run_env.pop("PYTHONUSERBASE", None)
    try:
        p = subprocess.run(
            ["yt-dlp", "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=run_env,
        )
    except Exception:
        return ""
    if p.returncode != 0:
        return ""
    return (p.stdout or "").strip().splitlines()[0] if (p.stdout or "").strip() else ""


# Slot layout for the persisted yt-dlp (dedicated update dir):
#
#   <update_dir>/.ytdlp-slots/slot-<ms>-<pid>-<attempt>/{bin,lib,share}
#   <update_dir>/.ytdlp-current -> .ytdlp-slots/<active slot>
#   <update_dir>/bin -> .ytdlp-current/bin
#   <update_dir>/lib -> .ytdlp-current/lib
#
# pip installs each upgrade into a fresh slot, and promotion is one
# os.replace of .ytdlp-current, which switches bin and lib together. The old
# in-place `pip install --upgrade` uninstalled the live package before
# unpacking the new one, so every yt-dlp started during that window — a
# resolve, mpv's ytdl hook, a post-live relay — failed on a half-written tree.
_SLOTS_DIRNAME = ".ytdlp-slots"
_CURRENT_NAME = ".ytdlp-current"
_LEGACY_SLOT_NAME = "slot-legacy"
_SITE_PACKAGE_PATTERNS = (
    "yt_dlp",
    "yt_dlp-*.dist-info",
    "yt_dlp-*.egg-info",
    "yt_dlp_ejs",
    "yt_dlp_ejs-*.dist-info",
    "yt_dlp_ejs-*.egg-info",
    "curl_cffi",
    "curl_cffi-*.dist-info",
    "curl_cffi-*.egg-info",
    "curl_cffi.libs",
)
# Marker for the import pin written into each slot's console scripts.
_SLOT_PIN_MARKER = "# relaytv-ytdlp-slot-pin"


def _is_slot_link(path: Path) -> bool:
    """True for a top-level bin/lib symlink that routes through .ytdlp-current."""
    try:
        if not path.is_symlink():
            return False
        target = os.readlink(path)
    except OSError:
        return False
    return target == _CURRENT_NAME or target.startswith(f"{_CURRENT_NAME}/")


def _active_slot_name(update_dir: Path) -> str:
    """Name of the slot .ytdlp-current points at, or "" when not slot-managed."""
    current = update_dir / _CURRENT_NAME
    try:
        if not current.is_symlink():
            return ""
        target = os.readlink(current)
    except OSError:
        return ""
    prefix = f"{_SLOTS_DIRNAME}/"
    if not target.startswith(prefix):
        return ""
    name = target[len(prefix) :].strip("/")
    if not name or "/" in name:
        return ""
    return name if (update_dir / _SLOTS_DIRNAME / name).is_dir() else ""


def _persisted_ytdlp_paths(update_dir: Path) -> list[Path]:
    """Exactly what pip (and slot promotion) put there for yt-dlp, and nothing else.

    Ordered for removal: entry points first, so a concurrent caller stops
    finding the persisted copy before the slot trees behind it disappear.
    """
    found: list[Path] = []
    slot_links: list[Path] = []
    for name in ("bin", "lib"):
        link = update_dir / name
        if _is_slot_link(link):
            # Remove the link itself, never glob through it: that would
            # delete files inside a slot that may still be executing.
            slot_links.append(link)
    found.extend(slot_links)
    bin_dir = update_dir / "bin"
    if not _is_slot_link(bin_dir):
        try:
            found.extend(sorted(bin_dir.glob("yt-dlp*")))
        except Exception:
            pass
    if not _is_slot_link(update_dir / "lib"):
        try:
            for site in update_dir.glob("lib/python*/site-packages"):
                for pattern in _SITE_PACKAGE_PATTERNS:
                    found.extend(sorted(site.glob(pattern)))
        except Exception:
            pass
    try:
        found.extend(sorted(update_dir.glob(f"{_CURRENT_NAME}.tmp.*")))
    except Exception:
        pass
    for name in (_CURRENT_NAME, _SLOTS_DIRNAME):
        path = update_dir / name
        if os.path.lexists(path):
            found.append(path)
    return found


def _discard_persisted_ytdlp(update_dir: Path, reason: str) -> None:
    """Remove the persisted yt-dlp — only ever yt-dlp's own files.

    This deliberately does not rmtree ``update_dir``. It is operator-supplied,
    and pointing it at a shared directory is an easy mistake to make: with
    ``RELAYTV_YTDLP_UPDATE_DIR=/data``, pip happily creates ``/data/bin`` and
    one failed probe would otherwise delete settings, history, peers, the
    device id and every upload.
    """
    removed = 0
    for target in _persisted_ytdlp_paths(update_dir):
        try:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
            removed += 1
        except FileNotFoundError:
            continue
        except Exception as exc:
            _eprint(f"entrypoint: yt-dlp persisted copy could not be removed ({reason}): {exc}")
            return
    if removed:
        _eprint(f"entrypoint: yt-dlp persisted copy discarded ({reason})")


def _atomic_symlink(target: str, link: Path) -> None:
    """Point ``link`` at ``target`` with a single rename (never a missing link)."""
    tmp = link.with_name(f"{link.name}.tmp.{os.getpid()}")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    os.symlink(target, tmp)
    try:
        os.replace(tmp, link)
    except Exception:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise


def _dir_holds_only_ytdlp(update_dir: Path, name: str) -> bool:
    """True when ``update_dir/name`` contains nothing but yt-dlp's own files."""
    root = update_dir / name
    owned = set(_persisted_ytdlp_paths(update_dir))
    try:
        if name == "bin":
            return all(child in owned for child in root.iterdir())
        for pydir in root.iterdir():
            if not (pydir.is_dir() and not pydir.is_symlink() and pydir.name.startswith("python")):
                return False
            for sub in pydir.iterdir():
                if sub.name != "site-packages" or sub.is_symlink() or not sub.is_dir():
                    return False
                if not all(child in owned for child in sub.iterdir()):
                    return False
        return True
    except Exception:
        return False


def _can_use_top_level_slot_symlinks(update_dir: Path) -> bool:
    """May bin/ and lib/ become symlinks into .ytdlp-current?

    Only when doing so cannot hide anything but yt-dlp: each is absent,
    already a slot link, or a real directory holding only yt-dlp's files. A
    shared directory (``RELAYTV_YTDLP_UPDATE_DIR=/data`` next to other
    packages) keeps its real directories and gets per-entry links instead.
    """
    for name in ("bin", "lib"):
        path = update_dir / name
        if not os.path.lexists(path) or _is_slot_link(path):
            continue
        if path.is_symlink() or not path.is_dir():
            return False
        if not _dir_holds_only_ytdlp(update_dir, name):
            return False
    return True


def _migrate_legacy_flat_install(update_dir: Path) -> str:
    """Move a pre-slot flat install into ``slot-legacy``; return its name or ""."""
    real = [
        name
        for name in ("bin", "lib")
        if (update_dir / name).is_dir() and not (update_dir / name).is_symlink()
    ]
    if not real:
        return ""
    legacy = update_dir / _SLOTS_DIRNAME / _LEGACY_SLOT_NAME
    if os.path.lexists(legacy):
        shutil.rmtree(legacy, ignore_errors=True)
    legacy.mkdir(parents=True)
    _atomic_symlink(f"{_SLOTS_DIRNAME}/{_LEGACY_SLOT_NAME}", update_dir / _CURRENT_NAME)
    for name in real:
        # A directory cannot be renamed over, so this is the only non-atomic
        # step: one rename-out, one rename-in, once per device lifetime.
        os.rename(update_dir / name, legacy / name)
        _atomic_symlink(f"{_CURRENT_NAME}/{name}", update_dir / name)
    return _LEGACY_SLOT_NAME


def _site_package_dirs(root: Path) -> list[Path]:
    try:
        return sorted(p for p in root.glob("lib/python*/site-packages") if p.is_dir())
    except Exception:
        return []


def _link_shared_slot_entries(update_dir: Path, stage_dir: Path) -> None:
    """Shared update dir: link yt-dlp's own entries into ``stage_dir`` one by one."""
    wanted: set[Path] = set()
    links: list[tuple[str, Path]] = []
    stage_bin = stage_dir / "bin"
    if stage_bin.is_dir():
        for entry in sorted(stage_bin.glob("yt-dlp*")):
            links.append((str(entry), update_dir / "bin" / entry.name))
    for stage_site in _site_package_dirs(stage_dir):
        rel = stage_site.relative_to(stage_dir)
        for pattern in _SITE_PACKAGE_PATTERNS:
            for entry in sorted(stage_site.glob(pattern)):
                links.append((str(entry), update_dir / rel / entry.name))
    for target, link in links:
        link.parent.mkdir(parents=True, exist_ok=True)
        wanted.add(link)
        if link.is_dir() and not link.is_symlink():
            # A flat pre-slot package directory cannot be renamed over.
            trash = link.with_name(f".{link.name}.old.{os.getpid()}")
            os.rename(link, trash)
            _atomic_symlink(target, link)
            shutil.rmtree(trash, ignore_errors=True)
        else:
            _atomic_symlink(target, link)
    # Drop entries the new slot does not carry (an old dist-info would leave
    # two versions visible to importlib.metadata).
    for stale in _persisted_ytdlp_paths(update_dir):
        if stale in wanted or stale.name in (_CURRENT_NAME, _SLOTS_DIRNAME):
            continue
        if stale.parent == update_dir:
            continue
        try:
            if stale.is_dir() and not stale.is_symlink():
                shutil.rmtree(stale)
            else:
                stale.unlink()
        except FileNotFoundError:
            pass


_MAX_RETAINED_SLOTS = 4


def _gc_ytdlp_slots(update_dir: Path, keep: set[str]) -> None:
    """Remove old slots beyond ``keep`` and ``_MAX_RETAINED_SLOTS``.

    Retaining recent predecessors lets any yt-dlp already running (including
    multi-hour post-live relay downloaders) finish importing from its own slot.
    """
    slots_root = update_dir / _SLOTS_DIRNAME
    try:
        children = [c for c in slots_root.iterdir() if c.name.startswith("slot-")]
        all_children = list(slots_root.iterdir())
    except Exception:
        return
    max_keep = max(1, int(_MAX_RETAINED_SLOTS))
    preserved = set(keep)
    if len(preserved) < max_keep:
        def _slot_mtime(p: Path) -> int:
            try:
                return p.lstat().st_mtime_ns
            except OSError:
                return 0

        for candidate in sorted(children, key=_slot_mtime, reverse=True):
            if len(preserved) >= max_keep:
                break
            preserved.add(candidate.name)
    for child in all_children:
        if child.name in preserved:
            continue
        try:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        except FileNotFoundError:
            pass
        except Exception as exc:
            _eprint(f"entrypoint: yt-dlp slot {child.name} could not be removed: {exc}")


def _promote_staged_ytdlp_slot(update_dir: Path, stage_dir: Path) -> str:
    """Make ``stage_dir`` the live yt-dlp; returns "slot" or "shared"."""
    slots_root = update_dir / _SLOTS_DIRNAME
    if stage_dir.parent != slots_root:
        raise ValueError(f"{stage_dir} is not a slot under {slots_root}")
    previous = _active_slot_name(update_dir)
    if _can_use_top_level_slot_symlinks(update_dir):
        mode = "slot"
        legacy = _migrate_legacy_flat_install(update_dir)
        previous = legacy or previous
        _atomic_symlink(f"{_SLOTS_DIRNAME}/{stage_dir.name}", update_dir / _CURRENT_NAME)
        for name in ("bin", "lib"):
            link = update_dir / name
            if not _is_slot_link(link):
                _atomic_symlink(f"{_CURRENT_NAME}/{name}", link)
    else:
        mode = "shared"
        _link_shared_slot_entries(update_dir, stage_dir)
        # Still recorded, so retention knows which slot is live.
        _atomic_symlink(f"{_SLOTS_DIRNAME}/{stage_dir.name}", update_dir / _CURRENT_NAME)
    keep = {stage_dir.name}
    if previous and previous != stage_dir.name:
        keep.add(previous)
    _gc_ytdlp_slots(update_dir, keep)
    return mode


def _pin_slot_console_scripts(stage_dir: Path) -> None:
    """Make a slot's console scripts import from their own slot.

    Promotion switches the path atomically, but Python resolves every module
    file through it separately, so a yt-dlp mid-import during a switch could
    otherwise mix modules from two versions. Pinning the user-site entry to
    the slot the script really lives in (realpath through the links) keeps
    every process on one version. The user-site entry is replaced in place,
    so import precedence is unchanged; a script pip did not generate in the
    expected shape is left alone.
    """
    bin_dir = stage_dir / "bin"
    try:
        scripts = sorted(bin_dir.glob("yt-dlp*"))
    except Exception:
        return
    pin = (
        f"{_SLOT_PIN_MARKER}\n"
        "import os as _rtv_os, site as _rtv_site, sys as _rtv_sys\n"
        "_rtv_pin = _rtv_os.path.join(\n"
        "    _rtv_os.path.dirname(_rtv_os.path.dirname(_rtv_os.path.realpath(__file__))),\n"
        '    "lib", "python%d.%d" % _rtv_sys.version_info[:2], "site-packages")\n'
        "try:\n"
        "    _rtv_user = _rtv_site.getusersitepackages()\n"
        "except Exception:\n"
        "    _rtv_user = None\n"
        "if _rtv_user in _rtv_sys.path and _rtv_os.path.isdir(_rtv_pin):\n"
        "    _rtv_sys.path[_rtv_sys.path.index(_rtv_user)] = _rtv_pin\n"
    )
    for script in scripts:
        try:
            if script.is_symlink() or not script.is_file():
                continue
            text = script.read_text(encoding="utf-8")
        except Exception:
            continue
        if (
            _SLOT_PIN_MARKER in text
            or not text.startswith("#!")
            or "python" not in text.split("\n", 1)[0]
        ):
            continue
        if "from yt_dlp import main" not in text:
            continue
        lines = text.splitlines(keepends=True)
        insert_at = 1
        if len(lines) > 1 and lines[1].lstrip().startswith("#") and "coding" in lines[1]:
            insert_at = 2
        lines.insert(insert_at, pin)
        try:
            mode = script.stat().st_mode
            tmp = script.with_name(f".{script.name}.pin.{os.getpid()}")
            tmp.write_text("".join(lines), encoding="utf-8")
            os.chmod(tmp, mode)
            os.replace(tmp, script)
        except Exception as exc:
            _eprint(f"entrypoint: yt-dlp console script pin skipped ({script.name}): {exc}")


def _new_stage_dir(update_dir: Path, now: float, attempt: str) -> Path:
    base = f"slot-{int(now * 1000)}-{os.getpid()}-{attempt}"
    slots_root = update_dir / _SLOTS_DIRNAME
    stage_dir = slots_root / base
    n = 1
    while os.path.lexists(stage_dir):
        stage_dir = slots_root / f"{base}.{n}"
        n += 1
    stage_dir.mkdir(parents=True)
    return stage_dir


def _remove_stage_dir(update_dir: Path, stage_dir: Path | None) -> None:
    if stage_dir is None:
        return
    shutil.rmtree(stage_dir, ignore_errors=True)
    slots_root = update_dir / _SLOTS_DIRNAME
    if not _active_slot_name(update_dir):
        try:
            slots_root.rmdir()  # only when empty; never a populated tree
        except OSError:
            pass


def _stage_has_install(stage_dir: Path) -> bool:
    return (stage_dir / "bin").exists() or (stage_dir / "lib").exists()


def _prune_persisted_ytdlp(env: dict[str, str]) -> None:
    """Drop the persisted install when it is unusable or older than the image.

    A tree on ``/data`` outlives the image around it. Two ways that goes wrong:
    the console script's shebang names an interpreter a rebuilt image no longer
    ships, or a newer image ships a yt-dlp ahead of what we once installed. In
    both cases the persisted copy is first on PATH and would win, so it has to
    be removed rather than merely ignored.
    """
    update_dir = _ytdlp_update_dir(env)
    if not (update_dir / "bin" / "yt-dlp").exists():
        return

    persisted = _yt_dlp_version(env)
    if not persisted:
        _discard_persisted_ytdlp(update_dir, "not executable")
        return

    image = _yt_dlp_version(env, path=_path_without(env, str(update_dir / "bin")), user_site=False)
    if not image:
        return
    if _version_key(image) > _version_key(persisted):
        _discard_persisted_ytdlp(update_dir, f"image {image} is newer than persisted {persisted}")


def _yt_dlp_auto_update(env: dict[str, str]) -> None:
    if not _is_true(env.get("RELAYTV_YTDLP_AUTO_UPDATE"), False):
        return
    run_yt_dlp_update(env)


# pip runs third-party build and install code and talks to the network, so it
# gets an allowlist rather than the server's environment (API token included).
_PIP_ENV_ALLOWLIST = frozenset(
    {
        "PATH", "HOME", "PYTHONUSERBASE", "TMPDIR", "LANG", "LC_ALL",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "no_proxy", "all_proxy",
        "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_CERT",
        "PIP_CONFIG_FILE", "PIP_DEFAULT_TIMEOUT", "PIP_BREAK_SYSTEM_PACKAGES",
    }
)


def _pip_env(env: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in env.items() if key in _PIP_ENV_ALLOWLIST}


def _update_state_path(env: dict[str, str]) -> Path:
    raw = (
        env.get("RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE") or "/data/.relaytv-ytdlp-update.json"
    ).strip()
    path = Path(raw)
    return path if path.is_absolute() else Path("/data") / path


def run_yt_dlp_update(env: dict[str, str], *, force: bool = False) -> bool:
    """Run one yt-dlp pip-upgrade check; returns True when the check ran ok.

    Shared by the backend's settings-driven background worker
    (``relaytv_app.ytdlp_update``, which performs the initial post-startup
    check asynchronously once the server starts) and ``_yt_dlp_auto_update``;
    the interval gate lives in the state file so all callers share one
    schedule. ``force`` bypasses the interval (used when the settings toggle is
    switched on).

    pip installs into a fresh slot directory, never over the live copy; the
    slot is probed and only then promoted with one atomic rename, so callers
    running yt-dlp concurrently see either the old version or the new one.

    A lock file serializes callers across processes; the one that waited then
    reads the state its predecessor wrote and skips.
    """
    state_path = _update_state_path(env)
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    lock_fd = -1
    try:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError as exc:
            # An unwritable state volume must not disable updates altogether.
            _eprint(f"entrypoint: yt-dlp update lock unavailable ({lock_path}): {exc}")
        return _run_yt_dlp_update_locked(env, force=force)
    finally:
        if lock_fd >= 0:
            os.close(lock_fd)


def _run_yt_dlp_update_locked(env: dict[str, str], *, force: bool) -> bool:
    interval_hours = max(
        0.0, _parse_float_env(env, "RELAYTV_YTDLP_AUTO_UPDATE_INTERVAL_HOURS", 6.0)
    )
    timeout_sec = max(10.0, _parse_float_env(env, "RELAYTV_YTDLP_AUTO_UPDATE_TIMEOUT_SEC", 180.0))
    state_path = _update_state_path(env)

    _prune_persisted_ytdlp(env)

    now = float(time.time())
    state = _read_json_file(state_path)
    last_ts = float(state.get("last_check_ts") or 0.0)
    next_due_ts = last_ts + (interval_hours * 3600.0)
    before = _yt_dlp_version(env)
    # The interval alone is not a safe gate. The state file lives on /data and
    # survives anything, so if the installed copy has moved out from under it —
    # a rebuilt image, a discarded persisted tree — "checked recently" would
    # keep us on a stale yt-dlp for hours. Trust the gate only while the
    # version we are looking at is the one the state describes.
    channel = (env.get("RELAYTV_YTDLP_UPDATE_CHANNEL") or "nightly").strip().lower()
    if channel not in ("nightly", "stable"):
        channel = "nightly"

    stale_reason = ""
    if bool(state.get("after_version")) and before != str(state.get("after_version")):
        stale_reason = f"installed={before or 'unknown'} state={state.get('after_version')}"
    elif bool(state.get("last_check_ts")) and str(state.get("channel") or "stable") != channel:
        # The recorded check answered a different question. Switching to the
        # nightly channel must not wait out an interval that was satisfied by a
        # stable-only check — that is the whole reason for switching.
        stale_reason = f"channel={channel} state_channel={state.get('channel') or 'stable'}"

    if (
        (not force)
        and (not stale_reason)
        and interval_hours > 0
        and last_ts > 0
        and now < next_due_ts
    ):
        _eprint(f"entrypoint: yt-dlp auto-update skipped (next check in {int(next_due_ts - now)}s)")
        return False
    if stale_reason:
        _eprint(f"entrypoint: yt-dlp auto-update forced ({stale_reason})")

    _eprint(f"entrypoint: yt-dlp auto-update check start (current={before or 'unknown'})")

    update_dir = _ytdlp_update_dir(env)

    def _stage_env(stage_dir: Path) -> dict[str, str]:
        stage_env = _pip_env(env)
        # An empty user base: pip installs a complete copy from scratch and
        # never uninstalls anything from the live directory.
        stage_env["PYTHONUSERBASE"] = str(stage_dir)
        rest = _path_without(env, str(update_dir / "bin"))
        stage_bin = str(stage_dir / "bin")
        stage_env["PATH"] = f"{stage_bin}:{rest}" if rest else stage_bin
        return stage_env

    def _pip_install(pre: bool, stage_env: dict[str, str]) -> tuple[int, str]:
        cmd = [sys.executable, "-m", "pip", "install", "--user", "--upgrade", "--no-cache-dir"]
        # Wheels only: no sdist build scripts run on the device.
        cmd += ["--only-binary", ":all:"]
        if pre:
            cmd.append("--pre")
        # Keep the browser impersonation transport alongside yt-dlp across
        # persisted updates; Rumble's Cloudflare challenge requires it.
        cmd.append("yt-dlp[default,curl-cffi]")
        try:
            proc = subprocess.run(
                cmd, check=False, capture_output=True, text=True, timeout=timeout_sec, env=stage_env
            )
        except Exception as exc:
            return -1, str(exc)
        if proc.returncode != 0:
            return int(proc.returncode), (proc.stderr or proc.stdout or "").strip()[:600]
        return 0, ""

    def _attempt(pre: bool, attempt: str) -> tuple[int, str, Path | None, dict[str, str]]:
        try:
            stage_dir = _new_stage_dir(update_dir, now, attempt)
        except Exception as exc:
            return -1, f"could not create yt-dlp staging dir: {exc}", None, dict(env)
        stage_env = _stage_env(stage_dir)
        rc_, err_ = _pip_install(pre, stage_env)
        if rc_ != 0:
            _remove_stage_dir(update_dir, stage_dir)
            return rc_, err_, None, stage_env
        return rc_, err_, stage_dir, stage_env

    used_channel = channel
    rc, err, stage_dir, stage_env = _attempt(channel == "nightly", channel)
    if rc != 0 and channel == "nightly":
        # A broken nightly must not leave the device worse off than the stable
        # channel it would otherwise have been running.
        _eprint(f"entrypoint: yt-dlp nightly install failed (rc={rc}); falling back to stable")
        used_channel = "stable"
        rc, err, stage_dir, stage_env = _attempt(False, "stable")

    if rc == 0 and stage_dir is not None:
        has_install = _stage_has_install(stage_dir)
        if has_install:
            _pin_slot_console_scripts(stage_dir)
        after = _yt_dlp_version(stage_env)
        if not after:
            # Installed but not runnable: almost always a console-script
            # shebang pointing at an interpreter this image no longer ships.
            # The staged copy never went live, so the live copy is untouched;
            # it is only discarded if it cannot run either.
            _remove_stage_dir(update_dir, stage_dir)
            after = _yt_dlp_version(env)
            if not after and (update_dir / "bin" / "yt-dlp").exists():
                _discard_persisted_ytdlp(update_dir, "installed copy did not run")
                after = _yt_dlp_version(env)
            rc = 1
            if _active_slot_name(update_dir):
                err = err or "installed yt-dlp did not execute; kept the active copy"
            else:
                err = err or "installed yt-dlp did not execute; reverted to the image copy"
        elif not has_install or after == before:
            # pip found nothing newer than what is visible (nothing staged),
            # or staged the version already live: no promotion, no churn.
            _remove_stage_dir(update_dir, stage_dir)
            after = before or after
        else:
            try:
                mode = _promote_staged_ytdlp_slot(update_dir, stage_dir)
                _eprint(f"entrypoint: yt-dlp {after} promoted ({mode} slot {stage_dir.name})")
            except Exception as exc:
                _remove_stage_dir(update_dir, stage_dir)
                rc = 1
                err = f"yt-dlp slot promotion failed: {exc}"
                after = _yt_dlp_version(env)
    else:
        after = _yt_dlp_version(env)

    changed = bool(before and after and before != after)
    ok = rc == 0
    _write_json_file(
        state_path,
        {
            "last_check_ts": now,
            "ok": ok,
            "rc": rc,
            "before_version": before,
            "after_version": after,
            "updated": changed,
            # The channel we were asked to track, which is what the staleness
            # check compares against. A stable fallback must not read as a
            # channel switch, or an unavailable nightly gets retried on every
            # poll instead of once per interval.
            "channel": channel,
            "installed_channel": used_channel,
            "install_dir": str(update_dir),
            "error": err,
        },
    )
    if ok:
        _eprint(
            f"entrypoint: yt-dlp auto-update done (before={before or 'unknown'} after={after or 'unknown'} updated={1 if changed else 0})"
        )
    else:
        _eprint(
            f"entrypoint: yt-dlp auto-update failed (before={before or 'unknown'} rc={rc} error={err or 'unknown'})"
        )
    return ok


_XDPYINFO_TIMEOUT_SEC = 3.0


def _display_alive(display: str) -> bool:
    if not display:
        return False
    if not shutil_which("xdpyinfo"):
        return False
    try:
        rc = subprocess.run(
            ["xdpyinfo", "-display", display],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=_XDPYINFO_TIMEOUT_SEC,
        ).returncode
    except Exception:
        return False
    return rc == 0


def shutil_which(name: str) -> str | None:
    for base in os.getenv("PATH", "").split(":"):
        if not base:
            continue
        cand = Path(base) / name
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except Exception:
            continue
    return None


def _usable_vnc_password_file(path_str: str) -> bool:
    path = Path(path_str)
    try:
        st = path.stat()
        if not path.is_file() or (st.st_mode & 0o444) == 0 or not os.access(path, os.R_OK):
            return False
        with path.open("rb") as fh:
            return bool(fh.read(64).strip())
    except OSError:
        return False


def _open_private_log(path: str):
    """Append to a 0600 log, never through a symlink; discard if unsafe."""
    fd = -1
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "ab")
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        _eprint(f"entrypoint: not logging to {path}: {exc}")
        return open(os.devnull, "ab")


def _start_headless_remote(env: dict[str, str]) -> list[subprocess.Popen]:
    if not shutil_which("Xvfb"):
        raise RuntimeError("RELAYTV_HEADLESS_REMOTE_ENABLED=1 but Xvfb is not installed")
    if not shutil_which("x11vnc"):
        raise RuntimeError("RELAYTV_HEADLESS_REMOTE_ENABLED=1 but x11vnc is not installed")

    display = (env.get("RELAYTV_HEADLESS_REMOTE_DISPLAY") or env.get("DISPLAY") or ":99").strip()
    env["DISPLAY"] = display
    env.setdefault("XDG_SESSION_TYPE", "x11")
    relay_mode = (env.get("RELAYTV_MODE") or "headless-remote").strip().lower()
    if relay_mode in ("", "headless"):
        env["RELAYTV_MODE"] = "headless-remote"
    qpa = (env.get("QT_QPA_PLATFORM") or "").strip().lower()
    if qpa in ("", "offscreen", "minimal", "vnc"):
        env["QT_QPA_PLATFORM"] = "xcb"

    if _is_true(env.get("RELAYTV_HEADLESS_REMOTE_SOFTWARE"), True):
        env.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
        env.setdefault("QT_QUICK_BACKEND", "software")
        env.setdefault("QT_OPENGL", "software")

    if not display.startswith(":"):
        raise RuntimeError(f"Unsupported DISPLAY format for headless remote: {display}")
    display_num = display[1:].split(".", 1)[0].strip()
    if not display_num.isdigit():
        raise RuntimeError(f"Unsupported DISPLAY format for headless remote: {display}")
    socket_path = Path(f"/tmp/.X11-unix/X{display_num}")

    procs: list[subprocess.Popen] = []
    try:
        if socket_path.exists() and not _display_alive(display):
            _eprint(f"entrypoint: stale X socket at {socket_path}; restarting Xvfb")
            try:
                socket_path.unlink()
            except Exception:
                pass

        if (not socket_path.exists()) or (not _display_alive(display)):
            screen = (env.get("RELAYTV_HEADLESS_REMOTE_RESOLUTION") or "1920x1080x24").strip()
            _eprint(f"entrypoint: starting Xvfb display={display} screen={screen}")
            with _open_private_log("/tmp/xvfb.log") as xvfb_log:
                xvfb = subprocess.Popen(
                    [
                        "Xvfb",
                        display,
                        "-screen",
                        "0",
                        screen,
                        "-ac",
                        "+extension",
                        "GLX",
                        "+render",
                        "-noreset",
                    ],
                    stdout=xvfb_log,
                    stderr=subprocess.STDOUT,
                    env=env,
                )
            procs.append(xvfb)
            if not _wait_for_socket(socket_path, timeout_sec=12.0, proc=xvfb):
                raise RuntimeError(f"Xvfb socket did not appear at {socket_path}")
        else:
            _eprint(f"entrypoint: reusing existing X display at {display}")

        if _is_true(env.get("RELAYTV_HEADLESS_VNC_ENABLED"), True):
            listen = (env.get("RELAYTV_HEADLESS_VNC_LISTEN") or "127.0.0.1").strip()
            port = (env.get("RELAYTV_HEADLESS_VNC_PORT") or "5900").strip()
            vnc_pw = (env.get("RELAYTV_HEADLESS_VNC_PASSWORD_FILE") or "").strip()
            pass_file = vnc_pw
            plain_pass_file = ""

            if vnc_pw and not _usable_vnc_password_file(vnc_pw):
                _eprint(
                    f"entrypoint: ERROR: RELAYTV_HEADLESS_VNC_PASSWORD_FILE={vnc_pw} "
                    "does not exist or is empty/unreadable; refusing to start x11vnc"
                )
                return procs

            if not pass_file:
                raw_pass = (env.get("RELAYTV_HEADLESS_VNC_PASSWORD") or "").strip()
                if raw_pass:
                    fd, plain_pass_file = tempfile.mkstemp(
                        prefix="relaytv-x11vnc-",
                        suffix=".pass",
                        dir="/tmp",
                    )
                    try:
                        os.fchmod(fd, 0o600)
                        with os.fdopen(fd, "wb") as fh:
                            fh.write(f"{raw_pass}\n".encode("utf-8"))
                    except Exception:
                        try:
                            os.unlink(plain_pass_file)
                        except OSError:
                            pass
                        raise
                    _TEMP_VNC_PASSWORD_FILES.append(Path(plain_pass_file))

            cmd = [
                "x11vnc",
                "-display",
                display,
                "-rfbport",
                port,
                "-listen",
                listen,
                "-forever",
                "-shared",
                "-xkb",
                "-noxrecord",
                "-noxfixes",
                "-noxdamage",
            ]
            if pass_file and _usable_vnc_password_file(pass_file):
                cmd.extend(["-rfbauth", pass_file])
            elif plain_pass_file and _usable_vnc_password_file(plain_pass_file):
                cmd.extend(["-passwdfile", plain_pass_file])
            else:
                cmd.append("-nopw")
            vnc_env = dict(env)
            vnc_env.pop("WAYLAND_DISPLAY", None)
            _eprint(f"entrypoint: starting x11vnc listen={listen} port={port}")
            with _open_private_log("/tmp/x11vnc.log") as vnc_log:
                x11vnc = subprocess.Popen(cmd, stdout=vnc_log, stderr=subprocess.STDOUT, env=vnc_env)
            procs.append(x11vnc)

        return procs
    except BaseException:
        # The caller never receives ``procs``, so nothing else can stop them.
        for proc in reversed(procs):
            _terminate(proc)
        raise


_MAIN_TERMINATE_TIMEOUT_SEC = 12.0
_HELPER_TERMINATE_TIMEOUT_SEC = 3.0
_REAP_POLL_INTERVAL_SEC = 0.25


def _status_to_returncode(status: int) -> int:
    """Convert a raw os.waitpid status into a Popen-compatible returncode."""
    if hasattr(os, "waitstatus_to_exitcode"):
        try:
            return int(os.waitstatus_to_exitcode(status))
        except ValueError:
            pass
    if os.WIFEXITED(status):
        return int(os.WEXITSTATUS(status))
    if os.WIFSIGNALED(status):
        return -int(os.WTERMSIG(status))
    return 1


def _reap_children(tracked_procs: list[subprocess.Popen]) -> dict[int, int]:
    """Non-blockingly reap any terminated child/reparented grandchild processes.

    Preserves exit codes onto matching tracked ``subprocess.Popen`` instances so
    subsequent ``poll()`` / ``wait()`` calls do not hit ECHILD and lose status.
    """
    by_pid: dict[int, subprocess.Popen] = {}
    for proc in tracked_procs:
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int) and pid > 0:
            by_pid[pid] = proc
    reaped: dict[int, int] = {}
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except OSError:
            break
        if pid <= 0:
            break
        code = _status_to_returncode(status)
        reaped[pid] = code
        proc = by_pid.get(pid)
        if proc is not None and getattr(proc, "returncode", None) is None:
            proc.returncode = code
    return reaped


def _terminate(proc: subprocess.Popen | None, *, timeout_sec: float | None = None) -> None:
    if proc is None:
        return
    budget = max(
        0.0,
        float(_HELPER_TERMINATE_TIMEOUT_SEC if timeout_sec is None else timeout_sec),
    )
    try:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=budget)
    except Exception:
        try:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        except Exception:
            pass


def _default_server_args() -> list[str]:
    """The stock uvicorn command, bound to the configured port.

    The bind port and every URL the app generates (mDNS, host URLs, the
    post-live relay loopback) must come from the same source —
    ``config.server_port()`` — or `RELAYTV_PORT` would move the generated
    URLs while the server keeps listening on the old port.
    """
    return [
        "uvicorn",
        "relaytv_app.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        str(config.server_port()),
    ]


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    args = list(argv if argv is not None else sys.argv[1:])
    if not args:
        args = _default_server_args()
    if (
        args
        and args[0] == "uvicorn"
        and (not access_logging_enabled())
        and "--no-access-log" not in args
    ):
        args.append("--no-access-log")

    env = dict(os.environ)
    helper_procs: list[subprocess.Popen] = []
    main_proc: subprocess.Popen | None = None
    wake_r: int | None = None
    wake_w: int | None = None
    signals_installed = False
    prev_sigterm = None
    prev_sigint = None
    prev_sigchld = None

    try:
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_r, False)
        os.set_blocking(wake_w, False)
        received_signal: int | None = None

        def _wake() -> None:
            if wake_w is None:
                return
            try:
                os.write(wake_w, b"\x01")
            except OSError:
                pass

        def _handle_shutdown(signum: int, _frame) -> None:
            nonlocal received_signal
            if received_signal is None:
                received_signal = int(signum)
            _wake()

        def _handle_sigchld(_signum: int, _frame) -> None:
            _wake()

        if threading.current_thread() is threading.main_thread():
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGTERM, _handle_shutdown)
            signal.signal(signal.SIGINT, _handle_shutdown)
            if hasattr(signal, "SIGCHLD"):
                prev_sigchld = signal.getsignal(signal.SIGCHLD)
                signal.signal(signal.SIGCHLD, _handle_sigchld)
            signals_installed = True

        _normalize_path_env(env)
        # Prune before the update toggle is consulted. The PATH prefix above is
        # unconditional, so an operator who enabled auto-update once, turned it
        # off, and then deployed an image with a newer yt-dlp would otherwise
        # keep running the old persisted copy forever — the update path, which
        # is where pruning used to live, never runs with the toggle off.
        _prune_persisted_ytdlp(env)
        _normalize_runtime_defaults(env)
        _activate_pi_ffmpeg(env)
        env = refresh_display_credentials(env)
        _sync_legacy_brand_assets()
        # Network yt-dlp auto-updates run asynchronously after uvicorn starts
        # via ytdlp_update.start_worker() so startup cannot stall port 8787.
        if received_signal is not None:
            return 128 + int(received_signal)
        if _is_true(env.get("RELAYTV_HEADLESS_REMOTE_ENABLED"), False):
            helper_procs = _start_headless_remote(env)
        if received_signal is not None:
            return 128 + int(received_signal)
        main_proc = subprocess.Popen(args, env=env)
        tracked_procs = [main_proc, *helper_procs]
        has_real_pid = isinstance(getattr(main_proc, "pid", None), int) and main_proc.pid > 0

        if received_signal is not None:
            return 128 + int(received_signal)
        rc = main_proc.poll()
        if rc is not None:
            if has_real_pid:
                _reap_children(tracked_procs)
            return int(rc)

        while True:
            if has_real_pid:
                reaped = _reap_children(tracked_procs)
                if main_proc.pid in reaped:
                    return int(reaped[main_proc.pid])
            rc = main_proc.poll()
            if rc is not None:
                return int(rc)
            if received_signal is not None:
                return 128 + int(received_signal)
            try:
                readable, _, _ = select.select(
                    [wake_r],
                    [],
                    [],
                    max(0.01, float(_REAP_POLL_INTERVAL_SEC)),
                )
            except InterruptedError:
                continue
            if readable:
                while True:
                    try:
                        if not os.read(wake_r, 64):
                            break
                    except OSError:
                        break
    finally:
        while _TEMP_VNC_PASSWORD_FILES:
            tmp_path = _TEMP_VNC_PASSWORD_FILES.pop()
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        _terminate(main_proc, timeout_sec=_MAIN_TERMINATE_TIMEOUT_SEC)
        for proc in reversed(helper_procs):
            _terminate(proc, timeout_sec=_HELPER_TERMINATE_TIMEOUT_SEC)
        reap_targets = [
            p
            for p in [main_proc, *helper_procs]
            if p is not None and isinstance(getattr(p, "pid", None), int) and p.pid > 0
        ]
        if reap_targets:
            _reap_children(reap_targets)
        if signals_installed:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            if hasattr(signal, "SIGCHLD") and prev_sigchld is not None:
                signal.signal(signal.SIGCHLD, prev_sigchld)
        for fd in (wake_r, wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


if __name__ == "__main__":
    raise SystemExit(main())
