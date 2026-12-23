# SPDX-License-Identifier: GPL-3.0-only
"""Drive relaytv_notify.lua inside a real mpv on a private Xvfb display."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import time
import zlib
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "app/relaytv_app/static/overlay/relaytv_notify.lua"
WIDTH, HEIGHT = 1280, 720
# Overlay metrics at its lowest scale, 0.75, which applies below 1440x810.
EDGE_X, EDGE_Y, STACK_GAP, MIN_WIDTH, MAX_WIDTH = 42, 33, 11, 315, 465
SHADOW = 48
MAGENTA = (255, 0, 255)

pytestmark = pytest.mark.skipif(
    not all(shutil.which(name) for name in ("mpv", "xvfb-run", "xauth")),
    reason="requires mpv and Xvfb",
)


class Mpv:
    def __init__(self, root: Path, width: int, height: int, *options: str):
        self.root = root
        self.size = width
        self.log = root / "mpv.log"
        self.path = str(root / "ipc.sock")
        self._output = (root / "output.txt").open("wb")
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        env["TMPDIR"] = str(root)
        self.process = subprocess.Popen(
            [
                "xvfb-run", "-a", "-s", f"-screen 0 {width}x{height}x24",
                "mpv", "--no-config", "--load-scripts=no", "--vo=gpu", "--gpu-context=x11egl",
                "--ao=null", "--osc=no", "--osd-level=0", "--no-border", "--pause",
                "--keep-open=yes", "--idle=yes", f"--geometry={width}x{height}+0+0",
                "--screenshot-png-filter=0", "--screenshot-high-bit-depth=no",
                f"--input-ipc-server={self.path}", f"--log-file={self.log}",
                f"--script={SCRIPT}", *options, f"av://lavfi:color=c=gray:s={width}x{height}:d=60",
            ],
            env=env, stdout=self._output, stderr=subprocess.STDOUT, start_new_session=True,
        )

    def start(self, timeout=30.0):
        try:
            self.wait(lambda: self.get("osd-dimensions/w") == self.size
                      and self.state("count") == 0, timeout)
        except BaseException:
            self.close()
            raise
        return self

    def command(self, *args):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(10)
            client.connect(self.path)
            client.sendall(json.dumps({"command": args, "request_id": 7}).encode() + b"\n")
            for line in client.makefile("rb"):
                reply = json.loads(line)
                if reply.get("request_id") == 7:
                    return reply
        raise AssertionError("mpv closed its IPC connection")

    def get(self, name):
        return self.command("get_property", name).get("data")

    def state(self, name):
        return self.get(f"user-data/relaytv_notify/{name}")

    def wait(self, ready, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert self.process.poll() is None, self.tail()
            try:
                value = ready()
            except OSError:
                value = None
            if value:
                return value
            time.sleep(0.05)
        raise AssertionError("mpv did not reach the expected state\n" + self.tail())

    def tail(self):
        return self.log.read_text(errors="replace")[-3000:] if self.log.exists() else "no log"

    def send(self, payload):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        reply = self.command("script-message-to", "relaytv_notify", "toast", raw)
        assert reply["error"] == "success"

    def toast(self, **fields):
        """Send a toast and return the visible stack, newest first."""
        fields.setdefault("duration_ms", 30000)
        self.deliver(fields)
        return self.state("visible") or []

    def deliver(self, *payloads):
        """Send messages and wait until the script has handled every one."""
        target = self.state("received") + len(payloads)
        for payload in payloads:
            self.send(payload)
        self.wait(lambda: self.state("received") == target)

    def expired(self, remaining=0):
        self.wait(lambda: self.state("count") == remaining)

    def screenshot(self):
        target = self.root / "shot.png"
        reply = self.command("screenshot-to-file", str(target), "window")
        assert reply["error"] == "success", self.tail()
        return Image(target.read_bytes())

    def reset(self):
        if self.state("count"):
            # Four short toasts evict everything else, then expire on their own.
            self.deliver(*[{"title": "reset", "duration_ms": 1}] * 4)
            self.expired()

    def alive(self):
        self.process.poll()  # reap the group leader
        try:
            os.killpg(self.process.pid, 0)
        except ProcessLookupError:
            return False
        return True

    def close(self):
        """Stop mpv, xvfb-run and Xvfb, which share one process group."""
        try:
            self.command("quit")
        except (OSError, AssertionError):
            pass
        for sent in (None, signal.SIGTERM, signal.SIGKILL):
            if sent and self.alive():
                os.killpg(self.process.pid, sent)
            deadline = time.monotonic() + 3
            while self.alive() and time.monotonic() < deadline:
                time.sleep(0.02)
        self._output.close()


class Image:
    """An 8-bit RGB PNG written with filter 0 on every row."""

    def __init__(self, data: bytes):
        offset, idat = 8, b""
        while offset < len(data):
            size, kind = struct.unpack(">I4s", data[offset:offset + 8])
            body = data[offset + 8:offset + 8 + size]
            if kind == b"IHDR":
                self.width, self.height, depth, color = struct.unpack(">IIBB", body[:10])
                assert depth == 8 and color in (2, 6)
                self.channels = 3 if color == 2 else 4
            elif kind == b"IDAT":
                idat += body
            offset += size + 12
        raw, stride = zlib.decompress(idat), self.width * self.channels + 1
        assert not any(raw[::stride])
        self.rows = [raw[y * stride + 1:(y + 1) * stride] for y in range(self.height)]

    def pixel(self, x, y):
        return tuple(self.rows[y][x * self.channels:x * self.channels + 3])

    def brightest_outside(self, box, margin=3):
        """The panel's shadow is dark, so escaped text shows up as light."""
        left = max(0, box["x"] - margin) * self.channels
        right = (box["x"] + box["w"] + margin) * self.channels
        inside = range(box["y"] - margin, box["y"] + box["h"] + margin)
        return max(
            max(row[:left] + row[right:]) if y in inside else max(row)
            for y, row in enumerate(self.rows)
        )

    def changed_box(self, other):
        rows, left, right = [], self.width, -1
        for y, (mine, theirs) in enumerate(zip(self.rows, other.rows)):
            if mine != theirs:
                delta = int.from_bytes(mine, "big") ^ int.from_bytes(theirs, "big")
                size = len(mine)
                rows.append(y)
                left = min(left, (size - (delta.bit_length() + 7) // 8) // self.channels)
                low = ((delta & -delta).bit_length() - 1) // 8
                right = max(right, (size - 1 - low) // self.channels)
        return (left, rows[0], right, rows[-1]) if rows else None


@pytest.fixture(scope="module")
def player(tmp_path_factory):
    mpv = Mpv(tmp_path_factory.mktemp("mpv"), WIDTH, HEIGHT).start()
    yield mpv
    mpv.close()


@pytest.fixture
def mpv(player):
    player.reset()
    yield player
    assert player.process.poll() is None, player.tail()
    log = player.log.read_text(errors="replace")
    assert "toast failed" not in log and "Lua error" not in log


@pytest.fixture
def bitmap(tmp_path):
    folder = tmp_path / "relaytv-drm-test"
    folder.mkdir()
    path = folder / "thumb.bgra"
    path.write_bytes(bytes((255, 0, 255, 255)) * 96 * 96)
    return {"path": str(path), "w": 96, "h": 96}


def bitmap_pixels(image, box):
    return [
        x for x in range(box["x"], box["x"] + box["w"])
        if image.pixel(x, box["y"] + box["h"] // 2) == MAGENTA
    ]


@pytest.mark.parametrize("position", [
    "top-left", "top-right", "top-center", "bottom-left", "bottom-right",
    "bottom-center", "nonsense",
])
def test_position_is_drawn_where_it_is_reported(mpv, position):
    blank = mpv.screenshot()
    (box,) = mpv.toast(title="Added to Queue", text="Big Buck Bunny", position=position)
    assert MIN_WIDTH <= box["w"] <= MAX_WIDTH and box["h"] >= 84
    right = WIDTH - EDGE_X - box["w"]
    center = (WIDTH - box["w"]) // 2
    x = {"top-right": right, "bottom-right": right, "top-center": center,
         "bottom-center": center}.get(position, EDGE_X)
    y = HEIGHT - EDGE_Y - box["h"] if position.startswith("bottom") else EDGE_Y
    assert (box["x"], box["y"]) == (x, y)

    left, top, right, bottom = mpv.screenshot().changed_box(blank)
    assert x - SHADOW <= left <= x and y - SHADOW <= top <= y
    assert x + box["w"] - 2 <= right <= x + box["w"] + SHADOW
    assert y + box["h"] - 2 <= bottom <= y + box["h"] + SHADOW


def test_layout_scales_with_the_display(tmp_path):
    big = Mpv(tmp_path, 2560, 1440).start()
    try:
        (box,) = big.toast(title="Hi", position="top-left")
        scale = 2560 / 1920
        assert (box["x"], box["y"]) == (round(56 * scale), round(44 * scale))
        assert abs(box["w"] - 420 * scale) <= 1 and abs(box["h"] - 112 * scale) <= 2
    finally:
        big.close()


def test_failed_startup_leaves_no_display_server(tmp_path):
    # Without a real output there are no OSD dimensions, so startup times out.
    broken = Mpv(tmp_path, 320, 240, "--vo=null")
    with pytest.raises(AssertionError, match="expected state"):
        broken.start(timeout=2)
    assert not broken.alive() and broken._output.closed


def test_toast_expires_while_playback_is_paused(mpv):
    blank = mpv.screenshot()
    assert mpv.get("pause") is True
    started = time.monotonic()
    assert len(mpv.toast(title="Short", duration_ms=1200)) == 1
    assert mpv.screenshot().changed_box(blank)
    mpv.expired()
    assert 1.0 <= time.monotonic() - started < 3
    assert mpv.screenshot().changed_box(blank) is None


def test_stack_is_bounded_and_newest_first(mpv):
    for level in ("info", "info", "success", "warn", "error", "info"):
        stack = mpv.toast(title="Toast", level=level)
    assert [toast["level"] for toast in stack] == ["info", "error", "warn", "success"]
    for upper, lower in zip(stack, stack[1:]):
        assert lower["y"] == upper["y"] + upper["h"] + STACK_GAP


def test_markup_in_text_is_shown_literally(mpv):
    # Short enough to survive truncation, so an unescaped tag would be complete.
    (box,) = mpv.toast(title=r"{\1c&H0000FF&}XXXX", text=r"a\N{\1c&H0000FF&}XXXX")
    shot = mpv.screenshot()
    assert lines(box) == (1, 1)
    red = [
        (x, y) for y in range(box["y"], box["y"] + box["h"])
        for x in range(box["x"], box["x"] + box["w"])
        if shot.pixel(x, y)[0] > 180 and max(shot.pixel(x, y)[1:]) < 80
    ]
    assert not red


@pytest.mark.parametrize("text", [
    "W\u200d" * 200, "A" + "\u0301" * 200, "A" + "\u0323" * 200, "A\u0301\u0323" * 100,
    "A" + "\u0301\u0323" * 2000,
], ids=["joined", "marks-above", "marks-below", "marks-each", "marks-flood"])
@pytest.mark.parametrize("direction", ["ltr", "rtl"])
def test_unbreakable_text_is_clipped_to_the_toast(mpv, text, direction):
    blank = mpv.screenshot()
    background = max(max(row) for row in blank.rows)
    # Centred, so that text has room to escape in every direction.
    (box,) = mpv.toast(title=text, text="x" + text, dir=direction, position="top-center")
    shot = mpv.screenshot()
    assert shot.changed_box(blank)
    assert shot.brightest_outside(box) < background + 40


def lines(box):
    return box["title_lines"], box["body_lines"]


@pytest.mark.parametrize(("title", "text", "expected"), [
    ("Title\nstill title", "one\r\ntwo\u2028three", (1, 2)),
    ("Title", "one\n\n \ntwo", (1, 2)),
    ("title " * 60, "word " * 60, (1, 2)),
    ("word " * 60, "", (2, 0)),
    ("Title", "長い日本語の通知" * 20, (1, 2)),
    ("Title", "x" * 5000, (1, 2)),
])
def test_text_wraps_and_is_clamped(mpv, title, text, expected):
    blank = mpv.screenshot()
    (box,) = mpv.toast(title=title, text=text)
    assert lines(box) == expected and box["w"] <= MAX_WIDTH
    _, _, right, bottom = mpv.screenshot().changed_box(blank)
    assert right <= box["x"] + box["w"] + SHADOW and bottom <= box["y"] + box["h"] + SHADOW


@pytest.mark.parametrize(("text", "expected"), [
    ("Playing Now: Big Buck Bunny", (1, 1)),
    ("First\nsecond\nthird", (1, 1)),
    ("Living Room — now casting", (1, 1)),
    ("https://example.com/x", (1, 0)),
])
def test_untitled_text_gets_a_headline(mpv, text, expected):
    (box,) = mpv.toast(title=None, text=text)
    assert lines(box) == expected


def test_published_state_never_contains_text(mpv):
    mpv.toast(title="Secret title", text="Secret body")
    assert "Secret" not in json.dumps(mpv.get("user-data"))


def test_rtl_mirrors_the_layout(mpv, bitmap):
    copy = {"title": "YouTube: تمت الإضافة", "text": "فيديو جديد", "bitmap": bitmap}
    (ltr,) = mpv.toast(**copy, dir="ltr")
    pixels = bitmap_pixels(mpv.screenshot(), ltr)
    assert len(pixels) > 40 and max(pixels) < ltr["x"] + ltr["w"] / 3
    mpv.reset()
    (rtl,) = mpv.toast(**copy, dir="rtl", locale="ar")
    pixels = bitmap_pixels(mpv.screenshot(), rtl)
    assert len(pixels) > 40 and min(pixels) > rtl["x"] + rtl["w"] * 2 / 3


def test_bitmap_is_shown_and_removed_with_its_toast(mpv, bitmap):
    blank = mpv.screenshot()
    (box,) = mpv.toast(title="Thumb", bitmap=bitmap, duration_ms=1500)
    assert box["bitmap"] is True
    assert bitmap_pixels(mpv.screenshot(), box)
    mpv.expired()
    assert mpv.screenshot().changed_box(blank) is None
    assert Path(bitmap["path"]).exists()


def test_restacked_bitmap_moves_and_expires_without_an_orphan(mpv, bitmap):
    blank = mpv.screenshot()
    (first,) = mpv.toast(title="First", bitmap=bitmap, position="top-left", duration_ms=5000)
    assert bitmap_pixels(mpv.screenshot(), first)

    newest, moved = mpv.toast(title="Second", position="bottom-right")
    shot = mpv.screenshot()
    assert moved["bitmap"] is True and newest["bitmap"] is False
    assert bitmap_pixels(shot, moved) and not bitmap_pixels(shot, newest)
    assert shot.changed_box(blank)[0] > WIDTH / 2, "bitmap left behind at the old position"

    mpv.expired(remaining=1)
    assert not any(MAGENTA == shot.pixel(x, y) for shot in [mpv.screenshot()]
                   for y in range(HEIGHT) for x in range(0, WIDTH, 8))


def test_evicted_bitmaps_leave_no_residue(mpv, bitmap):
    blank = mpv.screenshot()
    for _ in range(7):
        stack = mpv.toast(title="Toast", bitmap=bitmap)
    assert [toast["bitmap"] for toast in stack] == [True] * 4
    mpv.reset()
    assert mpv.screenshot().changed_box(blank) is None


def test_expired_bitmap_file_falls_back_to_the_icon(mpv, bitmap):
    mpv.toast(title="First", bitmap=bitmap)
    Path(bitmap["path"]).unlink()
    # A second toast pushes the first one down, which needs the file again.
    newest, oldest = mpv.toast(title="Second")
    assert oldest["bitmap"] is False
    assert not bitmap_pixels(mpv.screenshot(), newest)


@pytest.mark.parametrize("change", [
    {"w": 97}, {"h": 4096}, {"w": 0}, {"w": 95.5}, {"w": "96"}, {"path": 5},
    {"path": "&4096"}, {"path": "@0"}, {"path": "/dev/zero"},
    {"path": "/tmp/relaytv-drm-missing/none.bgra"},
])
def test_invalid_bitmap_is_rejected_but_the_toast_survives(mpv, bitmap, change):
    (box,) = mpv.toast(title="Still here", bitmap={**bitmap, **change})
    assert box["bitmap"] is False


def test_bitmap_outside_the_private_directory_is_rejected(mpv, bitmap, tmp_path):
    other = tmp_path / "thumb.bgra"
    other.write_bytes(Path(bitmap["path"]).read_bytes())
    (box,) = mpv.toast(title="Still here", bitmap={**bitmap, "path": str(other)})
    assert box["bitmap"] is False


def test_truncated_bitmap_does_not_crash_mpv(mpv, bitmap):
    Path(bitmap["path"]).write_bytes(b"\xff" * 64)
    (box,) = mpv.toast(title="Still here", bitmap=bitmap)
    assert box["bitmap"] is False
    mpv.screenshot()


@pytest.mark.parametrize("raw", [
    "", "not json", "[]", "null", "{}", '{"title": 5, "text": {}}', '{"title": " \\n "}',
    '{"title": "' + "x" * 70000 + '"}',
])
def test_malformed_payload_is_ignored(mpv, raw):
    mpv.deliver(raw)
    assert mpv.state("count") == 0
    (box,) = mpv.toast(title="After", level=5, icon=[], position={}, duration_ms="x")
    assert box["level"] == "info" and lines(box) == (1, 0)


@pytest.mark.parametrize(("level", "icon", "shown"), [
    ("success", None, "success"), ("warning", "camera", "warn"), ("error", "play", "error"),
    ("info", "check", "success"), ("bogus", "share", "info"),
])
def test_severity(mpv, level, icon, shown):
    (box,) = mpv.toast(title="Severity", level=level, icon=icon)
    assert box["level"] == shown
