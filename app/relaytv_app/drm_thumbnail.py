# SPDX-License-Identifier: GPL-3.0-only
"""Convert artwork to private, short-lived mpv bitmap overlays."""

from __future__ import annotations

import base64
import math
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import thumb_cache, url_boundary

_WIDTH, _HEIGHT = 512, 288
_RADIUS = 16
_MAX_BYTES = 2 * 1024 * 1024
_CONVERTERS = threading.BoundedSemaphore(2)
_FILE_LOCK = threading.Lock()
# mpv consumes script messages asynchronously and can reread a bitmap on resize.
# Keep files beyond the 30s toast limit, including the final file in a quiet room.
_LIFETIME = 45
_MAX_FILES = 32  # 18 MiB maximum for 512x288 BGRA bitmaps.
_FILES: set[Path] = set()
_PENDING = 0
_BY_ID: dict[str, tuple[Path, float]] = {}
_EXPIRING: set[Path] = set()
_DIRECTORY: tempfile.TemporaryDirectory | None = None


def _discard(batch: set[Path]) -> None:
    for path in batch:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    for tid, (path, _) in list(_BY_ID.items()):
        if path in batch:
            del _BY_ID[tid]
    _FILES.difference_update(batch)


def _expire(batch: set[Path]) -> None:
    with _FILE_LOCK:
        _discard(batch)
        _schedule_or_release()


def _schedule_or_release() -> bool:
    # Called under _FILE_LOCK. Writers reserve a slot and keep the directory
    # alive even if the last published bitmap expires during their write.
    global _DIRECTORY, _EXPIRING
    if _FILES:
        _EXPIRING = _FILES.copy()
        timer = threading.Timer(_LIFETIME, _expire, args=(_EXPIRING,))
        timer.daemon = True
        try:
            timer.start()
            return True
        except RuntimeError:
            _discard(_EXPIRING)
    if _DIRECTORY and not _PENDING:
        _DIRECTORY.cleanup()
        _DIRECTORY = None
    return False


def _bitmap(path: Path) -> dict:
    return {"path": str(path), "w": _WIDTH, "h": _HEIGHT}


def _cached_bitmap(tid: str) -> dict | None:
    with _FILE_LOCK:
        cached = _BY_ID.get(tid)
        if cached is None:
            return None
        path, deadline = cached
        if path not in _FILES or time.monotonic() >= deadline or not path.is_file():
            del _BY_ID[tid]
            return None
        # A new toast needs a full lifetime, even just before the timer fires.
        _EXPIRING.discard(path)
        return _bitmap(path)


def _publish(pixels: bytes, tid: str | None = None) -> dict | None:
    global _DIRECTORY, _PENDING
    with _FILE_LOCK:
        if len(_FILES) + _PENDING >= _MAX_FILES:
            return None
        if _DIRECTORY is None:
            _DIRECTORY = tempfile.TemporaryDirectory(
                prefix="relaytv-drm-", ignore_cleanup_errors=True
            )
        directory = _DIRECTORY.name
        _PENDING += 1

    path = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".bgra", delete=False) as f:
            path = Path(f.name)
            f.write(pixels)
    except BaseException:
        with _FILE_LOCK:
            _PENDING -= 1
            if path is not None:
                _discard({path})
            if not _FILES:
                _schedule_or_release()
        raise

    with _FILE_LOCK:
        _PENDING -= 1
        _FILES.add(path)
        if len(_FILES) == 1 and not _schedule_or_release():
            return None
        if tid:
            _BY_ID[tid] = (path, time.monotonic() + _LIFETIME)
        return _bitmap(path)


def cache_id(image_url: str) -> str | None:
    """Resolve a cache key without ever fetching the supplied URL."""
    match = re.fullmatch(r"/thumbs/([0-9a-f]{20})\.jpg", image_url)
    if match:
        return match[1]
    # urlsplit caches its inputs. Never retain arbitrary data URLs there.
    if len(image_url) > 8192 or not image_url[:8].lower().startswith(("http://", "https://")):
        return None
    parsed = url_boundary.parse_url(image_url)
    if not parsed or parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return thumb_cache.thumb_id(image_url)


def _artwork(image_url: str, tid: str | None = None) -> bytes | None:
    if image_url.startswith(("data:image/png;base64,", "data:image/jpeg;base64,")):
        if len(image_url) > 4 * ((_MAX_BYTES + 2) // 3) + 32:
            return None
        return base64.b64decode(image_url.split(",", 1)[1], validate=True)

    tid = tid or cache_id(image_url)
    if not tid:
        return None
    path = thumb_cache.local_abs_path(tid)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        if stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            return f.read(_MAX_BYTES + 1)
    return None


def _corner_weights() -> list[tuple[int, float]]:
    weights = []
    for y in range(_RADIUS):
        for x in range(_RADIUS):
            distance = math.hypot(_RADIUS - x - 0.5, _RADIUS - y - 0.5)
            coverage = max(0, _RADIUS + 0.5 - distance)
            if coverage >= 1:
                continue
            for row in (y, _HEIGHT - 1 - y):
                for col in (x, _WIDTH - 1 - x):
                    offset = (row * _WIDTH + col) * 4
                    weights.append((offset, coverage))
    return weights


_CORNER_WEIGHTS = _corner_weights()


def _convert(data: bytes) -> bytes | None:
    if data.startswith(b"\xff\xd8\xff"):
        codec = "mjpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        codec = "png"
    else:
        return None

    # Match the web overlay's object-fit: cover. Crop before scaling so
    # unusually tall or wide input cannot generate a large intermediate image.
    filters = (
        "crop='max(1,min(iw,ih*16/9))':'max(1,min(ih,iw*9/16))':exact=1,"
    )
    if codec == "png":
        # Scale premultiplied channels so hidden RGB cannot bleed into
        # translucent edges. mpv also expects premultiplied BGRA.
        filters += "format=gbrap,premultiply=inplace=1,"
    filters += f"scale={_WIDTH}:{_HEIGHT}:flags=bilinear"
    # Force a single raster decoder and pipe-only input, even for cached files.
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "pipe",
            "-f", "image2pipe", "-c:v", codec, "-threads", "1", "-max_pixels", "16777216",
            "-i", "pipe:0", "-frames:v", "1", "-filter_threads", "1",
            "-vf", filters,
            "-pix_fmt", "bgra", "-f", "rawvideo", "pipe:1",
        ],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1.0,
    )
    if result.returncode or len(result.stdout) != _WIDTH * _HEIGHT * 4:
        return None
    pixels = bytearray(result.stdout)

    # mpv draws bitmaps independently of the ASS card. Round the bitmap
    # itself, fading all four premultiplied channels along the edge.
    for offset, coverage in _CORNER_WEIGHTS:
        for channel in range(offset, offset + 4):
            pixels[channel] = round(pixels[channel] * coverage)
    return bytes(pixels)


def prepare_bitmap(image_url: str | None) -> dict | None:
    """Best effort. Bad or missing artwork must never suppress a text toast."""
    if not isinstance(image_url, str) or not image_url or not _CONVERTERS.acquire(blocking=False):
        return None
    try:
        image_url = image_url.strip()
        tid = cache_id(image_url)
        if tid and (cached := _cached_bitmap(tid)):
            return cached
        data = _artwork(image_url, tid)
        if not data or len(data) > _MAX_BYTES:
            return None
        pixels = _convert(data)
        if not pixels:
            return None
        return _publish(pixels, tid)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    finally:
        _CONVERTERS.release()
