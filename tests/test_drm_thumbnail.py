# SPDX-License-Identifier: GPL-3.0-only
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import threading
from unittest.mock import Mock

import pytest

from relaytv_app import drm_thumbnail as drm, thumb_cache


def test_bitmap_cache_keys_only(tmp_path, monkeypatch):
    monkeypatch.setattr(thumb_cache, "THUMB_DIR", str(tmp_path))
    url = "https://example.com/art.png?token=private"
    tid = thumb_cache.thumb_id(url)
    cache_path = tmp_path / f"{tid}.jpg"
    data = b"cached image"
    cache_path.write_bytes(data)
    assert drm._artwork(url) == data
    assert drm._artwork(thumb_cache.local_rel_path(tid)) == data
    for bad in (
        str(cache_path),
        cache_path.as_uri(),
        f"/thumbs/../{tid}.jpg",
        "data:image/svg+xml,<svg>",
    ):
        assert drm._artwork(bad) is None
    alias = tmp_path / ("f" * 20 + ".jpg")
    alias.symlink_to(cache_path)
    monkeypatch.setattr(drm, "_convert", lambda _: pytest.fail("read through a symlink"))
    assert drm.prepare_bitmap("/thumbs/" + alias.name) is None


def test_bitmap_decoder_rejects_bad_or_oversized_input(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected ffmpeg"))
    for data in (b"invalid", b"\xff\xd8\xff" + b"." * drm._MAX_BYTES):
        assert (
            drm.prepare_bitmap("data:image/jpeg;base64," + base64.b64encode(data).decode()) is None
        )
    assert drm.prepare_bitmap("data:image/png;base64,!") is None


def test_bitmap_expiry_preserves_newer_toasts(monkeypatch):
    timers = []
    monkeypatch.setattr(drm, "_FILES", set())
    monkeypatch.setattr(drm, "_DIRECTORY", None)
    monkeypatch.setattr(drm, "_MAX_FILES", 2)
    monkeypatch.setattr(drm.threading.Timer, "start", lambda t: timers.append(t))
    bitmap = drm._publish(b"first")
    assert (bitmap["w"], bitmap["h"]) == (512, 288)
    first = Path(bitmap["path"])
    second = Path(drm._publish(b"second")["path"])
    assert first.parent.stat().st_mode & 0o077 == 0
    assert drm._publish(b"overflow") is None
    assert len(timers) == 1
    timer = timers.pop()
    timer.function(*timer.args)
    assert not first.exists()
    assert second.read_bytes() == b"second"
    timer = timers.pop()
    timer.function(*timer.args)
    assert not second.parent.exists()
    assert not timers


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")
def test_bitmap_real_ffmpeg_premultiplied_bgra():
    png = subprocess.check_output(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red@0.5:size=16x8,format=rgba",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-c:v",
            "png",
            "pipe:1",
        ]
    )
    pixels = drm._convert(png)
    assert len(pixels) == 512 * 288 * 4
    assert pixels[:4] == pixels[-4:] == bytes(4)
    center = (144 * 512 + 256) * 4
    blue, green, red, alpha = pixels[center:center + 4]
    assert blue == green == 0
    assert 126 <= alpha <= 128 and abs(red - alpha) <= 1


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")
def test_transparent_png_color_does_not_bleed_into_scaled_edges():
    def convert(hidden):
        # Change only the RGB channels of the fully transparent half.
        row = bytes([255, 0, 0, 255]) * 8 + bytes([*hidden, 0]) * 8
        png = subprocess.check_output([
            "ffmpeg", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgba",
            "-s", "16x9", "-i", "pipe:0", "-frames:v", "1", "-threads", "1",
            "-f", "image2pipe", "-c:v", "png", "pipe:1",
        ], input=row * 9)
        return drm._convert(png)

    pixels = convert((0, 0, 255))
    assert pixels == convert((0, 255, 0))
    middle = pixels[144 * 512 * 4:145 * 512 * 4]
    assert any(0 < a < 255 for a in middle[3::4])
    assert middle[-4:] == bytes(4)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires ffmpeg")
@pytest.mark.parametrize(
    ("size", "box"),
    [("160x160", "0:35:160:90"), ("320x90", "80:0:160:90")],
)
def test_bitmap_covers_widescreen_and_rounds_corners(monkeypatch, size, box):
    # Only the central 16:9 region is blue. A stretch or off-center crop
    # includes red at an edge. White side markers expose a square crop.
    source = (
        f"color=red:size={size},drawbox={box}:blue:t=fill,"
        "drawbox=iw/2-68:ih/2-8:12:16:white:t=fill,"
        "drawbox=iw/2+56:ih/2-8:12:16:white:t=fill"
    )
    jpeg = subprocess.check_output([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", source,
        "-frames:v", "1", "-threads", "1", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1",
    ])
    monkeypatch.setattr(drm, "_publish", lambda pixels, tid: pixels)
    pixels = drm.prepare_bitmap("data:image/jpeg;base64," + base64.b64encode(jpeg).decode())
    assert len(pixels) == 512 * 288 * 4

    def pixel(x, y):
        start = (512 * y + x) * 4
        return pixels[start:start + 4]

    for x, y in ((256, 12), (256, 275), (12, 144), (499, 144)):
        blue, green, red, alpha = pixel(x, y)
        assert alpha == 255 and blue > 190 and red < 50
    for x in (58, 453):
        assert min(pixel(x, 144)) > 220
    for x in (0, 511):
        for y in (0, 287):
            assert pixel(x, y) == bytes(4)
    assert any(0 < pixel(x, 0)[3] < 255 for x in range(16))


def test_unsupported_or_oversized_images_never_enter_url_cache(monkeypatch):
    def unexpected_parse(value):
        pytest.fail("unexpected URL parsing")

    monkeypatch.setattr(drm.url_boundary, "parse_url", unexpected_parse)
    for value in ("data:image/webp;base64,AAAA", "https://example.test/" + "a" * 8192):
        assert drm.prepare_bitmap(value) is None


@pytest.mark.parametrize("reschedule", [False, True])
def test_timer_start_failure_releases_files_and_allows_recovery(monkeypatch, reschedule):
    timers = []
    monkeypatch.setattr(drm, "_FILES", set())
    monkeypatch.setattr(drm, "_DIRECTORY", None)
    monkeypatch.setattr(drm, "_convert", lambda data: b"pixels")
    image = "data:image/png;base64,AA=="
    with monkeypatch.context() as patch:
        patch.setattr(drm.threading.Timer, "start", lambda t: timers.append(t))
        if reschedule:
            first = Path(drm.prepare_bitmap(image)["path"])
            second = Path(drm.prepare_bitmap(image)["path"])

        def failed_start(timer):
            raise RuntimeError("could not start a thread")

        patch.setattr(drm.threading.Timer, "start", failed_start)
        if reschedule:
            timer = timers.pop()
            timer.function(*timer.args)
            assert not first.exists() and not second.exists()
        else:
            assert drm.prepare_bitmap(image) is None
        assert not drm._FILES and drm._DIRECTORY is None

    monkeypatch.setattr(drm.threading.Timer, "start", lambda t: timers.append(t))
    path = Path(drm.prepare_bitmap(image)["path"])
    timer = timers.pop()
    timer.function(*timer.args)
    assert not path.parent.exists()


@pytest.fixture
def bitmap_timers(monkeypatch):
    timers = []
    monkeypatch.setattr(drm, "_FILES", set())
    monkeypatch.setattr(drm, "_DIRECTORY", None)
    monkeypatch.setattr(drm, "_BY_ID", {})
    monkeypatch.setattr(drm, "_EXPIRING", set())
    monkeypatch.setattr(drm.threading.Timer, "start", lambda t: timers.append(t))
    yield timers
    if drm._DIRECTORY:
        drm._DIRECTORY.cleanup()


def test_bitmap_write_allows_expiry_and_reserves_capacity(bitmap_timers, monkeypatch):
    monkeypatch.setattr(drm, "_MAX_FILES", 2)
    first = Path(drm._publish(b"old")["path"])
    writing, release = threading.Event(), threading.Event()
    create = drm.tempfile.NamedTemporaryFile

    @contextmanager
    def slow_file(**kwargs):
        with create(**kwargs) as f:
            def write(data):
                writing.set()
                assert release.wait(5)
                return f.write(data)

            writer = Mock(write=write)
            writer.name = f.name
            yield writer

    monkeypatch.setattr(drm.tempfile, "NamedTemporaryFile", slow_file)
    pixels = bytes(512 * 288 * 4)
    with ThreadPoolExecutor(2) as pool:
        publish = pool.submit(drm._publish, pixels)
        try:
            assert writing.wait(3)
            assert pool.submit(drm._publish, b"overflow").result(timeout=2) is None
            timer = bitmap_timers.pop()
            pool.submit(timer.function, *timer.args).result(timeout=2)
            assert not first.exists() and first.parent.exists()
        finally:
            release.set()
        path = Path(publish.result(timeout=3)["path"])
    assert path.read_bytes() == pixels
    timer = bitmap_timers.pop()
    timer.function(*timer.args)
    assert not path.parent.exists()


def test_bitmap_write_failure_discards_partial_file_and_slot(bitmap_timers, monkeypatch):
    monkeypatch.setattr(drm, "_MAX_FILES", 2)
    first = Path(drm._publish(b"keep")["path"])
    with pytest.raises(TypeError):
        drm._publish(None)
    assert list(first.parent.iterdir()) == [first]
    assert drm._publish(b"retry")


def test_bitmap_reuse_is_bounded_and_survives_original_expiry(
    tmp_path, monkeypatch, bitmap_timers,
):
    monkeypatch.setattr(thumb_cache, "THUMB_DIR", str(tmp_path))
    url = "https://example.com/art.jpg"
    tid = thumb_cache.thumb_id(url)
    (tmp_path / f"{tid}.jpg").write_bytes(b"\xff\xd8\xffdata")
    result = subprocess.CompletedProcess([], 0, stdout=b"\xff" * (512 * 288 * 4))
    run = Mock(return_value=result)
    monkeypatch.setattr(drm.subprocess, "run", run)
    monkeypatch.setattr(drm.math, "hypot", lambda *_: pytest.fail("recomputed corner radius"))
    first = drm.prepare_bitmap(url)
    assert first and drm.prepare_bitmap(thumb_cache.local_rel_path(tid)) == first
    run.assert_called_once()
    path = Path(first["path"])
    timer = bitmap_timers.pop()
    timer.function(*timer.args)
    assert path.read_bytes()[:4] == bytes(4)
    path.unlink()
    second = drm.prepare_bitmap(url)
    assert second and second != first and run.call_count == 2
    second_path = Path(second["path"])
    drm._FILES.remove(second_path)
    third = drm.prepare_bitmap(url)
    assert third and third != second and run.call_count == 3
    with monkeypatch.context() as patch:
        patch.setattr(drm.time, "monotonic", lambda: float("inf"))
        assert drm.prepare_bitmap(url) != third
    assert run.call_count == 4
