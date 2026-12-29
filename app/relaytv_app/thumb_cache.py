# SPDX-License-Identifier: GPL-3.0-only
import os
import stat
import hashlib
import threading
import tempfile
import subprocess
import queue
import time
import shutil
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlparse

from . import media_identity, url_boundary


def _read_max_total_bytes() -> int:
    raw_mb = (os.getenv("RELAYTV_THUMB_MAX_TOTAL_MB") or "").strip()
    if raw_mb:
        try:
            return max(0, int(float(raw_mb) * 1024 * 1024))
        except Exception:
            pass
    raw_bytes = (os.getenv("RELAYTV_THUMB_MAX_TOTAL_BYTES") or "").strip()
    if raw_bytes:
        try:
            return max(0, int(float(raw_bytes)))
        except Exception:
            pass
    return 100 * 1024 * 1024


# Where to store normalized thumbnails (persisted via ./data:/data)
THUMB_DIR = os.getenv("RELAYTV_THUMB_DIR") or os.getenv("BRAVECAST_THUMB_DIR", "/data/thumbs")
THUMB_WIDTH = int(os.getenv("RELAYTV_THUMB_WIDTH") or os.getenv("BRAVECAST_THUMB_WIDTH", "480"))
THUMB_JPEG_Q = int(
    os.getenv("RELAYTV_THUMB_JPEG_Q") or os.getenv("BRAVECAST_THUMB_JPEG_Q", "5")
)  # ffmpeg qscale (2=best, 31=worst)
THUMB_MAX_BYTES = int(
    os.getenv("RELAYTV_THUMB_MAX_BYTES")
    or os.getenv("BRAVECAST_THUMB_MAX_BYTES", str(2 * 1024 * 1024))
)  # raw download cap
THUMB_MAX_FILES = max(1, int(os.getenv("RELAYTV_THUMB_MAX_FILES") or "2000"))
THUMB_MAX_TOTAL_BYTES = _read_max_total_bytes()
THUMB_RETENTION_SEC = max(0, int(os.getenv("RELAYTV_THUMB_RETENTION_SEC") or str(14 * 24 * 3600)))
THUMB_PRUNE_INTERVAL_SEC = max(0, int(os.getenv("RELAYTV_THUMB_PRUNE_INTERVAL_SEC") or "120"))
THUMB_SRC_MAP_MAX = max(1, int(os.getenv("RELAYTV_THUMB_SRC_MAP_MAX") or "4096"))

# The work queue was unbounded and had no de-duplication, so every /status
# poll re-enqueued the same ids for any thumbnail that had not landed yet: a
# history page of items whose provider was down grew the queue without limit
# and re-requested the same failing URLs forever.
THUMB_QUEUE_MAX = max(16, int(os.getenv("RELAYTV_THUMB_QUEUE_MAX") or "512"))
# How long a failed thumbnail is left alone before it may be retried.
THUMB_FAILURE_BACKOFF_SEC = max(0, int(os.getenv("RELAYTV_THUMB_FAILURE_BACKOFF_SEC") or "900"))
THUMB_FAILURE_MAP_MAX = max(1, int(os.getenv("RELAYTV_THUMB_FAILURE_MAP_MAX") or "2048"))

_Q: "queue.Queue[tuple[str, str] | None]" = queue.Queue(maxsize=THUMB_QUEUE_MAX)
_STARTED = False
_LOCK = threading.Lock()
_WORKER_GENERATION = 0
_STOP_EVENT: threading.Event | None = None
_WORKER_THREAD: threading.Thread | None = None
_WORKER_POLL_SEC = 0.25
_PRUNE_LOCK = threading.Lock()
_SRC_LOCK = threading.Lock()
_SRC_BY_ID: dict[str, str] = {}
_ALLOW_PRIVATE_BY_ID: dict[str, bool] = {}
_LAST_PRUNE_TS = 0.0
_LOCAL_MEDIA_THUMB_PROVIDERS = frozenset({"jellyfin", "emby", "plex", "iptv"})
# Ids queued or being fetched right now, and ids whose last fetch failed.
_INFLIGHT_LOCK = threading.Lock()
_THUMB_FINISHED = threading.Condition(_INFLIGHT_LOCK)
_INFLIGHT: set[str] = set()
_FAILED_AT: dict[str, float] = {}


def _claim_thumb(tid: str) -> bool:
    """Return True when this caller should enqueue ``tid``.

    False when it is already queued or in flight, or when its last attempt
    failed recently enough that retrying would just hammer a dead provider.
    """
    now = time.time()
    with _INFLIGHT_LOCK:
        if tid in _INFLIGHT:
            return False
        failed_at = _FAILED_AT.get(tid)
        if failed_at is not None and (now - failed_at) < THUMB_FAILURE_BACKOFF_SEC:
            return False
        _INFLIGHT.add(tid)
        return True


def _release_thumb(tid: str, *, failed: bool) -> None:
    now = time.time()
    with _THUMB_FINISHED:
        _INFLIGHT.discard(tid)
        _THUMB_FINISHED.notify_all()
        if failed:
            if len(_FAILED_AT) >= THUMB_FAILURE_MAP_MAX:
                # Drop the oldest failures rather than growing without bound.
                for stale, _ts in sorted(_FAILED_AT.items(), key=lambda kv: kv[1])[:64]:
                    _FAILED_AT.pop(stale, None)
            _FAILED_AT[tid] = now
        else:
            _FAILED_AT.pop(tid, None)


def wait_for_pending_thumbnail(tid: str, timeout_s: float) -> None:
    """Wait only for existing cache work. Never claim a download or retry it."""
    with _THUMB_FINISHED:
        _THUMB_FINISHED.wait_for(lambda: tid not in _INFLIGHT, timeout=timeout_s)


_PRESENCE_LOCK = threading.Lock()
_PRESENT_UNTIL: dict[str, float] = {}
_PRESENCE_GENERATION = 0


def _nonempty_file(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _thumbnail_present(path: str) -> bool:
    # Only cache positive annotation checks. Downloads must be visible immediately.
    now = time.monotonic()
    with _PRESENCE_LOCK:
        if _PRESENT_UNTIL.get(path, 0) > now:
            return True
        generation = _PRESENCE_GENERATION
    if not _nonempty_file(path):
        return False
    with _PRESENCE_LOCK:
        if generation != _PRESENCE_GENERATION:
            return False
        if len(_PRESENT_UNTIL) >= 512:
            _PRESENT_UNTIL.pop(next(iter(_PRESENT_UNTIL)))
        _PRESENT_UNTIL[path] = now + 1.0
    return True


def reset_thumb_tracking_for_tests() -> None:
    with _PRESENCE_LOCK:
        _PRESENT_UNTIL.clear()
    with _INFLIGHT_LOCK:
        _INFLIGHT.clear()
        _FAILED_AT.clear()
    with _SRC_LOCK:
        _SRC_BY_ID.clear()
        _ALLOW_PRIVATE_BY_ID.clear()


def _ensure_dir() -> None:
    try:
        os.makedirs(THUMB_DIR, exist_ok=True)
    except Exception:
        pass


def _safe_rm(path: str) -> None:
    global _PRESENCE_GENERATION
    try:
        os.remove(path)
    except Exception:
        pass
    if str(path).endswith(".jpg"):
        with _PRESENCE_LOCK:
            _PRESENCE_GENERATION += 1
            _PRESENT_UNTIL.pop(str(path), None)


def _touch(path: str) -> None:
    try:
        os.utime(path, None)
    except Exception:
        pass


def _remember_src(tid: str, src: str, *, allow_private: bool = False) -> None:
    with _SRC_LOCK:
        _SRC_BY_ID[tid] = src
        if allow_private:
            if not _ALLOW_PRIVATE_BY_ID.get(tid):
                # A prior public-only lookup may have failed on this LAN host.
                with _INFLIGHT_LOCK:
                    _FAILED_AT.pop(tid, None)
            _ALLOW_PRIVATE_BY_ID[tid] = True
        else:
            _ALLOW_PRIVATE_BY_ID.setdefault(tid, False)
        overflow = len(_SRC_BY_ID) - THUMB_SRC_MAP_MAX
        if overflow > 0:
            # dict preserves insertion order; trim oldest ids first.
            for k in list(_SRC_BY_ID.keys())[:overflow]:
                _SRC_BY_ID.pop(k, None)
                _ALLOW_PRIVATE_BY_ID.pop(k, None)


def _thumb_allows_private(tid: str) -> bool:
    with _SRC_LOCK:
        return bool(_ALLOW_PRIVATE_BY_ID.get(tid, False))


def _item_allows_private_thumb(item: object, thumb_url: str) -> bool:
    if not isinstance(item, dict):
        return False
    provider = str(item.get("provider") or "").strip().lower()
    if provider:
        return provider in _LOCAL_MEDIA_THUMB_PROVIDERS
    browse_stype = str(item.get("browse_server_type") or "").strip().lower()
    if browse_stype in _LOCAL_MEDIA_THUMB_PROVIDERS:
        return True
    if (
        item.get("jellyfin_item_id")
        or item.get("plex_item_id")
        or item.get("iptv_source_id")
        or item.get("iptv_channel_id")
    ):
        return True
    if media_identity.is_sentinel_media_url(item.get("url")) in _LOCAL_MEDIA_THUMB_PROVIDERS:
        return True
    if (
        item.get("item_id") or item.get("series_id") or item.get("season_id")
    ) and media_identity.has_jellyfin_media_path(thumb_url):
        return True
    return False


def _commit_file(src: str, dst: str) -> bool:
    dst_dir = os.path.dirname(dst) or "."
    try:
        os.makedirs(dst_dir, exist_ok=True)
    except OSError:
        pass
    try:
        os.replace(src, dst)
        return _nonempty_file(dst)
    except OSError:
        pass
    staging = ""
    try:
        fd, staging = tempfile.mkstemp(prefix=".thumb-", suffix=".tmp", dir=dst_dir)
        os.close(fd)
        shutil.copyfile(src, staging)
        try:
            os.chmod(staging, 0o644)
        except OSError:
            pass
        os.replace(staging, dst)
        staging = ""
        _safe_rm(src)
        return _nonempty_file(dst)
    except Exception:
        return False
    finally:
        if staging:
            _safe_rm(staging)


def _prune_thumb_dir(*, force: bool = False) -> None:
    global _LAST_PRUNE_TS
    now = time.time()
    with _PRUNE_LOCK:
        if (
            not force
            and THUMB_PRUNE_INTERVAL_SEC > 0
            and (now - _LAST_PRUNE_TS) < THUMB_PRUNE_INTERVAL_SEC
        ):
            return
        _LAST_PRUNE_TS = now

    _ensure_dir()
    try:
        entries: list[tuple[str, float, int]] = []
        with os.scandir(THUMB_DIR) as it:
            for ent in it:
                if not ent.is_file():
                    continue
                if not ent.name.endswith(".jpg"):
                    continue
                try:
                    st = ent.stat()
                except Exception:
                    continue
                entries.append((ent.path, float(st.st_mtime), int(st.st_size)))
    except Exception:
        return

    if THUMB_RETENTION_SEC > 0:
        cutoff = now - THUMB_RETENTION_SEC
        for path, mtime, _size in entries:
            if mtime < cutoff:
                _safe_rm(path)
        entries = [(p, m, s) for (p, m, s) in entries if m >= cutoff]

    if THUMB_MAX_FILES > 0 and len(entries) > THUMB_MAX_FILES:
        entries.sort(key=lambda x: x[1], reverse=True)  # newest first
        for path, _mtime, _size in entries[THUMB_MAX_FILES:]:
            _safe_rm(path)
        entries = entries[:THUMB_MAX_FILES]

    if THUMB_MAX_TOTAL_BYTES > 0 and entries:
        # `st_mtime` is touched on local use, so this approximates oldest-accessed-first eviction.
        entries.sort(key=lambda x: x[1])  # oldest first for eviction
        total = sum(max(0, int(s)) for _p, _m, s in entries)
        if total > THUMB_MAX_TOTAL_BYTES:
            for path, _mtime, size in entries:
                _safe_rm(path)
                total -= max(0, int(size))
                if total <= THUMB_MAX_TOTAL_BYTES:
                    break


def thumb_id(url: str) -> str:
    h = hashlib.sha1(url.encode("utf-8", "ignore")).hexdigest()
    return h[:20]


def local_rel_path(tid: str) -> str:
    return f"/thumbs/{tid}.jpg"


def local_abs_path(tid: str) -> str:
    return os.path.join(THUMB_DIR, f"{tid}.jpg")


def _headers_for(url: str) -> dict[str, str]:
    # Some CDNs behave better with a browser-y UA and a referer.
    headers: dict[str, str] = {
        "User-Agent": "Mozilla/5.0 (compatible; RelayTV/1.0)",
        "Accept": "image/*,*/*;q=0.8",
    }
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("ytimg.com"):
        headers["Referer"] = "https://www.youtube.com/"
    elif host.endswith("bitchute.com"):
        headers["Referer"] = "https://www.bitchute.com/"
    elif (
        host.endswith("rumble.com")
        or host.endswith("rumblecdn.com")
        or host.endswith("1a-1791.com")
    ):
        headers["Referer"] = "https://rumble.com/"
    return headers


def _is_syntactically_allowed_thumb_url(
    url: object, *, allow_private: bool = False
) -> bool:
    return url_boundary.is_syntactically_allowed_outbound_http_url(
        url, allow_private=allow_private, allow_loopback=False
    )


def _is_allowed_thumb_url(url: object, *, allow_private: bool = False) -> bool:
    return url_boundary.is_allowed_outbound_http_url(
        url, allow_private=allow_private, allow_loopback=False
    )


class _SafeThumbRedirectHandler(url_boundary.SafeHttpRedirectHandler):
    def __init__(self, *, allow_private: bool = False) -> None:
        super().__init__(allow_private=allow_private, allow_loopback=False)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urljoin(req.full_url, str(newurl or ""))
        if not _is_allowed_thumb_url(resolved, allow_private=self._allow_private):
            raise urllib.error.URLError("blocked thumbnail redirect target")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


_PUBLIC_THUMB_OPENER = url_boundary.safe_http_opener(
    _SafeThumbRedirectHandler(allow_private=False),
    allow_private=False,
    allow_loopback=False,
)
_PRIVATE_LAN_THUMB_OPENER = url_boundary.safe_http_opener(
    _SafeThumbRedirectHandler(allow_private=True),
    allow_private=True,
    allow_loopback=False,
)


def _is_raster_image_file(path: str) -> bool:
    """Return True when ``path`` begins with a supported raster image header."""
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return False
    if head.startswith(b"\xff\xd8\xff"):
        return True
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if head.startswith((b"GIF87a", b"GIF89a")):
        return True
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return False


def _download_to(url: str, fp: str, *, allow_private: bool = False) -> bool:
    if not _is_allowed_thumb_url(url, allow_private=allow_private):
        return False
    req = urllib.request.Request(url, headers=_headers_for(url))
    opener = _PRIVATE_LAN_THUMB_OPENER if allow_private else _PUBLIC_THUMB_OPENER
    with opener.open(req, timeout=15) as r:
        total = 0
        with open(fp, "wb") as f:
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > THUMB_MAX_BYTES:
                    return False
                f.write(chunk)
    return True


def _invoke_download_to(url: str, fp: str, *, allow_private: bool) -> bool:
    if allow_private:
        try:
            return _download_to(url, fp, allow_private=True)
        except TypeError:
            return _download_to(url, fp)
    return _download_to(url, fp)


def _normalize_to_jpg(src_fp: str, dst_fp: str) -> bool:
    if not _is_raster_image_file(src_fp):
        return False
    # Use ffmpeg to normalize any input image type to a consistent jpg size.
    # -vf scale=WIDTH:-2 preserves aspect ratio and ensures even height.
    # -frames:v 1 handles multi-frame GIF/WebP inputs cleanly into a single JPEG.
    w = max(64, int(THUMB_WIDTH))
    q = max(2, min(31, int(THUMB_JPEG_Q)))
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-i",
        src_fp,
        "-frames:v",
        "1",
        "-vf",
        f"scale={w}:-2",
        "-q:v",
        str(q),
        dst_fp,
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        _safe_rm(dst_fp)
        return False
    return p.returncode == 0 and _nonempty_file(dst_fp)


def _owns_worker_generation(generation: int | None) -> bool:
    if generation is None:
        return True
    with _LOCK:
        return _WORKER_GENERATION == generation


def _worker(
    generation: int | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    _ensure_dir()
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        if not _owns_worker_generation(generation):
            return
        try:
            item = _Q.get(timeout=max(0.01, float(_WORKER_POLL_SEC)))
        except queue.Empty:
            continue
        if item is None:
            try:
                _Q.task_done()
            except Exception:
                pass
            if (stop_event is not None and stop_event.is_set()) or (
                not _owns_worker_generation(generation)
            ):
                return
            continue
        url, tid = item
        if (stop_event is not None and stop_event.is_set()) or (
            not _owns_worker_generation(generation)
        ):
            _release_thumb(tid, failed=False)
            try:
                _Q.task_done()
            except Exception:
                pass
            return
        failed = True
        try:
            dst = local_abs_path(tid)
            if _nonempty_file(dst):
                _touch(dst)
                _prune_thumb_dir()
                failed = False
                continue
            with tempfile.TemporaryDirectory() as td:
                raw_fp = os.path.join(td, "in")
                ok = _invoke_download_to(
                    url, raw_fp, allow_private=_thumb_allows_private(tid)
                )
                if not ok:
                    # Stays failed: the backoff is what stops a dead provider
                    # from being re-requested on every status poll.
                    continue
                tmp_out = os.path.join(td, "out.jpg")
                if _normalize_to_jpg(raw_fp, tmp_out):
                    committed = _commit_file(tmp_out, dst)
                elif _is_raster_image_file(raw_fp):
                    # Fallback: persist verified raster image bytes when ffmpeg is unavailable.
                    committed = _commit_file(raw_fp, dst)
                else:
                    committed = False
                if not committed:
                    # A full/read-only disk is a failed thumbnail attempt too;
                    # clearing backoff here hammers storage on every status poll.
                    continue
                _touch(dst)
                _prune_thumb_dir()
                failed = False
        except Exception:
            pass
        finally:
            _release_thumb(tid, failed=failed)
            try:
                _Q.task_done()
            except Exception:
                pass


def start_worker() -> None:
    global _STARTED, _WORKER_GENERATION, _STOP_EVENT, _WORKER_THREAD
    with _LOCK:
        if _STARTED:
            return
        _WORKER_GENERATION += 1
        gen = _WORKER_GENERATION
        stop_ev = threading.Event()
        t = threading.Thread(
            target=_worker,
            args=(gen, stop_ev),
            name=f"relaytv-thumb-worker-{gen}",
            daemon=True,
        )
        _STOP_EVENT = stop_ev
        _WORKER_THREAD = t
        _STARTED = True
        try:
            t.start()
        except Exception:
            _STARTED = False
            _STOP_EVENT = None
            _WORKER_THREAD = None
            raise
    _prune_thumb_dir(force=True)


def stop_worker(timeout: float = 2.0) -> None:
    """Retire the thumbnail worker generation and wait briefly for exit."""
    global _STARTED, _WORKER_GENERATION, _STOP_EVENT, _WORKER_THREAD
    with _LOCK:
        _WORKER_GENERATION += 1
        _STARTED = False
        stop_ev = _STOP_EVENT
        thread = _WORKER_THREAD
        _STOP_EVENT = None
        _WORKER_THREAD = None
        if stop_ev is not None:
            stop_ev.set()
    if stop_ev is not None or thread is not None:
        try:
            _Q.put_nowait(None)
        except queue.Full:
            pass
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=max(0.0, float(timeout)))


def attach_local_thumbnail(item: dict) -> dict:
    """Best-effort local thumbnail caching.

    - Always enqueues generation when a remote thumbnail is present.
    - Only exposes `thumbnail_local` once the normalized file exists, so callers won't
      hammer /thumbs/*.jpg with 404s.
    """
    try:
        thumb = item.get("thumbnail")
        if not isinstance(thumb, str) or not thumb.strip():
            return item

        clean_thumb = thumb.strip()
        allow_private = _item_allows_private_thumb(item, clean_thumb)
        if not _is_syntactically_allowed_thumb_url(
            clean_thumb, allow_private=allow_private
        ):
            item.pop("thumbnail_local", None)
            return item

        start_worker()
        tid = thumb_id(clean_thumb)
        dst = local_abs_path(tid)
        # Remember source URL for best-effort synchronous materialization fallback.
        _remember_src(tid, clean_thumb, allow_private=allow_private)

        # Enqueue generation if missing, once.
        if not _thumbnail_present(dst):
            item.pop("thumbnail_local", None)
            if _claim_thumb(tid):
                try:
                    _Q.put_nowait((clean_thumb, tid))
                except queue.Full:
                    # Saturated: drop this request rather than grow. The next
                    # poll re-offers it, so nothing is permanently lost.
                    _release_thumb(tid, failed=False)
                except Exception:
                    _release_thumb(tid, failed=False)
            return item  # don't advertise local until ready

        _touch(dst)
        item["thumbnail_local"] = local_rel_path(tid)
    except Exception:
        pass
    return item


def sync_local_thumbnail(item: dict) -> dict:
    """Synchronize `thumbnail_local` with known source URLs and on-disk cache state.

    - Registers `thumbnail` in `_SRC_BY_ID` so `/thumbs/<id>.jpg` can materialize
      evicted or persisted thumbnails on demand via `ensure_cached_sync`.
    - Populates `thumbnail_local` as soon as the normalized file exists on disk.
    """
    if not isinstance(item, dict):
        return item
    try:
        thumb = item.get("thumbnail")
        if isinstance(thumb, str) and thumb.strip():
            clean_thumb = thumb.strip()
            allow_private = _item_allows_private_thumb(item, clean_thumb)
            if not _is_syntactically_allowed_thumb_url(
                clean_thumb, allow_private=allow_private
            ):
                item.pop("thumbnail_local", None)
                return item
            tid = thumb_id(clean_thumb)
            _remember_src(tid, clean_thumb, allow_private=allow_private)
            expected_rel = local_rel_path(tid)
            dst = local_abs_path(tid)
            if _thumbnail_present(dst):
                item["thumbnail_local"] = expected_rel
            else:
                item.pop("thumbnail_local", None)
    except Exception:
        pass
    return item


def get_thumb_src(thumb_id: str) -> str | None:
    """Return the original source URL for a cached thumbnail id, if known."""
    with _SRC_LOCK:
        return _SRC_BY_ID.get(thumb_id)


def thumb_path_for_id(thumb_id: str) -> str:
    return os.path.join(THUMB_DIR, f"{thumb_id}.jpg")


def ensure_cached_sync(thumb_id: str, timeout_s: float = 3.0) -> bool:
    """Best-effort: ensure the given thumbnail exists on disk.

    If it's already present, returns True. If we know the source URL, we download/normalize it
    synchronously (used by the /thumbs endpoint when HA requests a file that's not ready yet).
    """
    p = thumb_path_for_id(thumb_id)
    if _nonempty_file(p):
        _touch(p)
        _prune_thumb_dir()
        return True
    src = get_thumb_src(thumb_id)
    if not src:
        return False
    if not _claim_thumb(thumb_id):
        # Another worker already owns this id, or a recent failure is in
        # backoff. Wait only for a real in-flight owner; never start a duplicate
        # download and never bypass the failure budget.
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            if _nonempty_file(p):
                _touch(p)
                return True
            with _INFLIGHT_LOCK:
                in_flight = thumb_id in _INFLIGHT
            if not in_flight or time.monotonic() >= deadline:
                return False
            time.sleep(0.025)

    # Try a direct, synchronous download + normalize so a first request can
    # succeed, while owning the same claim/backoff state as the queue worker.
    failed = True
    try:
        _ensure_dir()
        with tempfile.TemporaryDirectory() as td:
            raw_fp = os.path.join(td, "in")
            if not _invoke_download_to(
                src, raw_fp, allow_private=_thumb_allows_private(thumb_id)
            ):
                return False
            out_fp = os.path.join(td, "out.jpg")
            if _normalize_to_jpg(raw_fp, out_fp):
                committed = _commit_file(out_fp, p)
            elif _is_raster_image_file(raw_fp):
                committed = _commit_file(raw_fp, p)
            else:
                return False
            if not committed:
                return False
        _touch(p)
        _prune_thumb_dir()
        failed = not _nonempty_file(p)
        return not failed
    except Exception:
        return False
    finally:
        _release_thumb(thumb_id, failed=failed)
