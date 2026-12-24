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
COMPACT_HEIGHT, MEDIA_WIDTH, MEDIA_GAP, PAD_X, PICTURE = 85, 405, 11, 12, (381, 214)
SHADOW = 48
MAGENTA = (255, 0, 255)

pytestmark = pytest.mark.skipif(
    not all(shutil.which(name) for name in ("mpv", "xvfb-run", "xauth")),
    reason="requires mpv and Xvfb",
)


class Mpv:
    def __init__(self, root: Path, width: int, height: int, *options: str, idle_qr=None):
        self.root = root
        self.size = width
        self.log = root / "mpv.log"
        self.path = str(root / "ipc.sock")
        self._output = (root / "output.txt").open("wb")
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        env["TMPDIR"] = str(root)
        env.pop("RELAYTV_MPV_IDLE_QR", None)
        if idle_qr is not None:
            env["RELAYTV_MPV_IDLE_QR"] = json.dumps(idle_qr)
        self.process = subprocess.Popen(
            [
                "xvfb-run", "-a", "-s", f"-screen 0 {width}x{height}x24",
                "mpv", "--no-config", "--load-scripts=no", "--vo=gpu", "--gpu-context=x11egl",
                "--ao=null", "--osc=no", "--osd-level=0", "--no-border", "--pause",
                "--keep-open=yes", "--idle=yes", f"--geometry={width}x{height}+0+0",
                # mpv 0.41 redraws in a busy loop when Xvfb reports no refresh rate.
                "--override-display-fps=60", "--screenshot-png-filter=0", "--screenshot-high-bit-depth=no",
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

    def send(self, payload, message="toast"):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        reply = self.command("script-message-to", "relaytv_notify", message, raw)
        assert reply["error"] == "success"

    def show_qr(self, payload):
        """Replace the idle QR code and return its visible card, if any."""
        self.deliver(payload, message="idle-qr")
        return self.state("qr")

    def toast(self, **fields):
        """Send a toast and return the visible stack, newest first."""
        fields.setdefault("duration_ms", 30000)
        self.deliver(fields)
        return self.state("visible") or []

    def deliver(self, *payloads, message="toast"):
        """Send messages and wait until the script has handled every one."""
        target = self.state("received") + len(payloads)
        for payload in payloads:
            self.send(payload, message)
        self.wait(lambda: self.state("received") == target)

    def expired(self, remaining=0):
        self.wait(lambda: self.state("count") == remaining)

    def screenshot(self):
        target = self.root / "shot.png"
        reply = self.command("screenshot-to-file", str(target), "window")
        assert reply["error"] == "success", self.tail()
        return Image(target.read_bytes())

    def reset(self):
        # Four short toasts evict everything else, then expire on their own. On a
        # stalled machine some may expire before the last arrives, so try again.
        deadline = time.monotonic() + 10
        while self.state("count"):
            assert time.monotonic() < deadline, self.tail()
            self.deliver(*[{"title": "reset", "duration_ms": 1}] * 4)
            retry = time.monotonic() + 0.6
            while self.state("count") and time.monotonic() < retry:
                time.sleep(0.03)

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
    if player.state("qr"):
        player.show_qr({})
    yield player
    assert player.process.poll() is None, player.tail()
    log = player.log.read_text(errors="replace")
    assert "toast failed" not in log and "Lua error" not in log


@pytest.fixture
def bitmap(tmp_path):
    folder = tmp_path / "relaytv-drm-test"
    folder.mkdir()
    path = folder / "thumb.bgra"
    # Magenta, with a green mark that would move if stride or scale were wrong.
    magenta, green = bytes((255, 0, 255, 255)), bytes((0, 255, 0, 255))
    path.write_bytes((green * 64 + magenta * 448) * 36 + magenta * 512 * 252)
    return {"path": str(path), "w": 512, "h": 288}


def painted_picture(image):
    """Bounding box of the magenta artwork, or None when none is on screen."""
    color = bytes(MAGENTA) + (b"\xff" if image.channels == 4 else b"")
    rows = [y for y, row in enumerate(image.rows) if color in row]
    if not rows:
        return None
    left = min(image.rows[y].find(color) for y in rows) // image.channels
    right = max(image.rows[y].rfind(color) for y in rows) // image.channels
    return {"x": left, "y": rows[0], "w": right - left + 1, "h": rows[-1] - rows[0] + 1}


def assert_painted(image, picture):
    painted = painted_picture(image)
    assert painted and all(abs(painted[k] - picture[k]) <= 2 for k in picture), (painted, picture)
    mark = image.pixel(picture["x"] + picture["w"] // 16, picture["y"] + picture["h"] // 16)
    assert mark[1] > 200 and max(mark[0], mark[2]) < 60


def assert_on_screen(stack, width=WIDTH, height=HEIGHT):
    for box in stack:
        for area in filter(None, (box, box.get("picture"))):
            assert area["x"] >= EDGE_X and area["x"] + area["w"] <= width - EDGE_X
            assert area["y"] >= EDGE_Y and area["y"] + area["h"] <= height - EDGE_Y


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


def test_layout_scales_with_the_display(tmp_path, bitmap):
    big = Mpv(tmp_path, 2560, 1440).start()
    try:
        (box,) = big.toast(title="Hi", position="top-left")
        scale = 2560 / 1920
        assert (box["x"], box["y"]) == (round(56 * scale), round(44 * scale))
        assert abs(box["w"] - 420 * scale) <= 1 and abs(box["h"] - 112 * scale) <= 2
        (box, _) = big.toast(title="Hi", bitmap=bitmap)
        assert abs(box["w"] - 540 * scale) <= 1 and abs(box["picture"]["w"] - 508 * scale) <= 2
        assert abs(box["picture"]["h"] - 286 * scale) <= 2
        assert_painted(big.screenshot(), box["picture"])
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


@pytest.mark.parametrize("position", ["top-left", "bottom-right", "bottom-center"])
@pytest.mark.parametrize("direction", ["ltr", "rtl"])
def test_picture_fills_the_width_below_the_text(mpv, bitmap, position, direction):
    copy = {"title": "YouTube: تمت الإضافة", "text": "فيديو جديد " * 20, "dir": direction,
            "position": position}
    (box,) = mpv.toast(**copy, bitmap=bitmap)
    shot = mpv.screenshot()
    picture = box["picture"]
    assert (box["w"], box["h"]) == (MEDIA_WIDTH, COMPACT_HEIGHT + MEDIA_GAP + PICTURE[1])
    assert all(abs(picture[k] - size) <= 1 for k, size in zip("wh", PICTURE))
    assert (picture["x"], picture["y"]) == (
        box["x"] + PAD_X, box["y"] + COMPACT_HEIGHT)
    assert_on_screen([box])
    assert_painted(shot, picture)

    # The icon tile leads the header row and the copy takes the rest of it.
    def light(left, right):
        return sum(
            min(shot.pixel(x, y)) > 170
            for y in range(box["y"] + 8, picture["y"] - 4) for x in range(left, right))

    tile, middle = 80, box["x"] + box["w"] // 2
    near = light(box["x"] + 85, middle) if direction == "ltr" else light(
        middle, box["x"] + box["w"] - 85)
    gutter = (box["x"] + tile, box["x"] + tile + 8) if direction == "ltr" else (
        box["x"] + box["w"] - tile - 8, box["x"] + box["w"] - tile)
    assert near > 50 and light(*gutter) == 0


def test_toast_without_a_picture_stays_compact(mpv):
    (box,) = mpv.toast(title="Added to Queue", text="Big Buck Bunny")
    assert box["h"] == COMPACT_HEIGHT and "picture" not in box


def test_bitmap_is_shown_and_removed_with_its_toast(mpv, bitmap):
    blank = mpv.screenshot()
    (box,) = mpv.toast(title="Thumb", bitmap=bitmap, duration_ms=1500)
    assert box["bitmap"] is True
    assert_painted(mpv.screenshot(), box["picture"])
    mpv.expired()
    assert mpv.screenshot().changed_box(blank) is None
    assert Path(bitmap["path"]).exists()


def test_restacked_bitmap_moves_and_expires_without_an_orphan(mpv, bitmap):
    blank = mpv.screenshot()
    (first,) = mpv.toast(title="First", bitmap=bitmap, position="top-left", duration_ms=3000)
    assert_painted(mpv.screenshot(), first["picture"])

    newest, moved = mpv.toast(title="Second", position="bottom-right")
    shot = mpv.screenshot()
    assert moved["bitmap"] is True and newest["bitmap"] is False
    assert_painted(shot, moved["picture"])
    assert shot.changed_box(blank)[0] > WIDTH / 2, "bitmap left behind at the old position"

    mpv.expired(remaining=1)
    assert painted_picture(mpv.screenshot()) is None


@pytest.mark.parametrize("position", ["top-left", "bottom-right"])
def test_pictures_yield_space_before_older_toasts_are_dropped(mpv, bitmap, position):
    blank = mpv.screenshot()
    long = {"bitmap": bitmap, "position": position}
    for level in ("info", "success", "warn"):
        stack = mpv.toast(title="Picture", level=level, **long)
    # Two full pictures fill the height; a third toast cannot fit at all.
    assert [(box["level"], box["bitmap"]) for box in stack] == [("warn", True), ("success", True)]
    assert_on_screen(stack)

    for _ in range(2):
        stack = mpv.toast(title="Text", position=position, duration_ms=1500)
    assert [box["bitmap"] for box in stack] == [False, False, True, False]
    assert stack[3]["h"] == COMPACT_HEIGHT
    assert_on_screen(stack)
    for upper, lower in zip(stack, stack[1:]):
        assert lower["y"] == upper["y"] + upper["h"] + STACK_GAP
    assert_painted(mpv.screenshot(), stack[2]["picture"])  # and no picture elsewhere

    mpv.expired(remaining=2)
    assert [box["bitmap"] for box in mpv.state("visible")] == [True, True]
    mpv.reset()
    assert mpv.screenshot().changed_box(blank) is None


@pytest.mark.parametrize(("height", "picture_height"), [(300, 138), (240, None)])
def test_short_displays_shrink_or_drop_the_picture(tmp_path, bitmap, height, picture_height):
    short = Mpv(tmp_path, WIDTH, height).start()
    try:
        (box,) = short.toast(title="Hi", bitmap=bitmap, position="bottom-left")
        shot = short.screenshot()
        assert_on_screen([box], height=height)
        if picture_height:
            picture = box["picture"]
            assert picture["h"] == picture_height
            assert abs(picture["w"] - picture_height * 16 / 9) <= 1
            assert abs(2 * picture["x"] + picture["w"] - 2 * box["x"] - box["w"]) <= 1
            assert_painted(shot, picture)
        else:
            assert box["h"] == COMPACT_HEIGHT and painted_picture(shot) is None
    finally:
        short.close()


def test_expired_bitmap_file_falls_back_to_a_compact_toast(mpv, bitmap):
    mpv.toast(title="First", bitmap=bitmap)
    Path(bitmap["path"]).unlink()
    # A second toast pushes the first one down, which needs the file again.
    _, oldest = mpv.toast(title="Second")
    assert oldest["bitmap"] is False and oldest["h"] == COMPACT_HEIGHT
    assert painted_picture(mpv.screenshot()) is None


def test_lost_picture_does_not_evict_an_older_toast_that_fits(mpv, bitmap):
    lost = Path(bitmap["path"]).with_name("lost.bgra")
    shutil.copyfile(bitmap["path"], lost)
    mpv.toast(title="Oldest", level="error")
    mpv.toast(title="Lost picture", level="warn", bitmap={**bitmap, "path": str(lost)})
    lost.unlink()
    # Two full pictures would leave no room for the oldest toast, but one does.
    stack = mpv.toast(title="Newest", bitmap=bitmap)
    assert [(box["level"], box["bitmap"]) for box in stack] == [
        ("info", True), ("warn", False), ("error", False)]
    assert_on_screen(stack)
    assert_painted(mpv.screenshot(), stack[0]["picture"])


@pytest.mark.parametrize("change", [
    {"w": 511}, {"w": 513}, {"w": 288, "h": 512}, {"w": 0}, {"w": 511.5}, {"w": "512"}, {"path": 5},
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


def qr_code(modules, size=168):
    """A dense stand-in for a QR code, with its four-module quiet zone."""
    quiet = range(4, modules - 4)
    return {"size": size, "rows": [
        "".join(
            str(int(x in quiet and y in quiet and (x in (4, modules - 5) or (x * y + x + y) % 3 == 0)))
            for x in range(modules))
        for y in range(modules)
    ]}


def assert_scannable(image, card, code, pad=7):
    """Every pixel of every module has the right colour, so nothing is blurred."""
    rows = code["rows"]
    pitch, rest = divmod(card["w"] - 2 * pad, len(rows))
    assert pitch >= 2 and rest == 0
    for r, row in enumerate(rows):
        for c, module in enumerate(row):
            if all(min(i, len(rows) - 1 - i) < 2 for i in (r, c)):
                continue  # the panel's rounded corners, inside the quiet zone
            corner = card["x"] + pad + c * pitch, card["y"] + pad + r * pitch
            for x, y in ((0, 0), (pitch - 1, 0), (0, pitch - 1), (pitch - 1, pitch - 1)):
                pixel = image.pixel(corner[0] + x, corner[1] + y)
                assert max(pixel) < 60 if module == "1" else min(pixel) > 250, (r, c, pixel)
    return pitch


def separated(first, second, gap=STACK_GAP):
    return (first["x"] + first["w"] + gap <= second["x"] or second["x"] + second["w"] + gap <= first["x"]
            or first["y"] + first["h"] + gap <= second["y"] or second["y"] + second["h"] + gap <= first["y"])


def test_qr_from_the_environment_outlasts_toasts(tmp_path):
    code = qr_code(41)
    splash = Mpv(tmp_path, 1920, 1080, idle_qr=code).start()
    try:
        card = splash.wait(lambda: splash.state("qr"))
        before = splash.screenshot()
        assert (card["x"] + card["w"], card["y"] + card["h"]) == (1920 - 56, 1080 - 44)
        assert assert_scannable(before, card, code, pad=9) == 168 // 41
        assert splash.state("count") == 0

        (box,) = splash.toast(title="Doorbell", position="bottom-right", duration_ms=1000)
        assert splash.state("qr") == card and separated(box, card, 14)
        assert_scannable(splash.screenshot(), card, code, pad=9)
        splash.expired()
        assert splash.screenshot().changed_box(before) is None

        text = json.dumps(splash.get("user-data"))
        assert set(card) == {"x", "y", "w", "h"} and code["rows"][5] not in text
    finally:
        splash.close()


@pytest.mark.parametrize(("modules", "size"), [(29, 96), (41, 168), (57, 96), (57, 280)])
def test_qr_is_crisp_replaceable_and_removable(mpv, modules, size):
    blank = mpv.screenshot()
    old = mpv.show_qr(qr_code(33, 200))
    code = qr_code(modules, size)
    card = mpv.show_qr(code)
    assert card != old
    assert_on_screen([card])
    shot = mpv.screenshot()
    assert_scannable(shot, card, code)
    left, top, _, _ = shot.changed_box(blank)
    assert left >= card["x"] - SHADOW and top >= card["y"] - SHADOW
    assert mpv.show_qr({}) is None
    assert mpv.screenshot().changed_box(blank) is None


@pytest.mark.parametrize("size", [168, 280])
@pytest.mark.parametrize("position", ["top-right", "bottom-right", "bottom-center", "bottom-left"])
def test_toasts_and_qr_never_overlap(mpv, bitmap, position, size):
    code = qr_code(41, size)
    plain = mpv.toast(title="Without", position=position)
    card = mpv.show_qr(code)
    mpv.toast(title="Picture", text="word " * 60, position=position, bitmap=bitmap)
    stack = mpv.toast(title="Newest", text="word " * 60, position=position)
    # A large code leaves a column of its own only room for the newer two here.
    crowded = size == 280 and position.endswith("right")
    assert len(stack) == (2 if crowded else 3) and mpv.state("qr") == card
    assert_on_screen(stack)
    assert all(separated(box, card) for box in stack)
    assert_scannable(mpv.screenshot(), card, code)

    mpv.reset()
    mpv.show_qr({})
    assert mpv.toast(title="Without", position=position) == plain


@pytest.mark.parametrize(("height", "shares"), [(480, True), (260, False)])
def test_qr_on_small_displays(tmp_path, height, shares):
    code = qr_code(41)
    small = Mpv(tmp_path, 640, height, idle_qr=code).start()
    try:
        card = small.wait(lambda: small.state("qr"))
        assert_on_screen([card], 640, height)
        before = small.screenshot()
        assert_scannable(before, card, code)
        for position in ("bottom-right", "top-right", "bottom-center"):
            (box,) = small.toast(title="Doorbell", position=position)
            assert_on_screen([box], 640, height)
            # With no room for both, the notification wins for as long as it lasts.
            assert small.state("qr") == (card if shares else None)
            assert not shares or separated(box, card)
            small.reset()
        assert small.state("qr") == card
        assert small.screenshot().changed_box(before) is None
    finally:
        small.close()


GOOD = qr_code(29)


@pytest.mark.parametrize("payload", [
    "", "nope", "[]", "null", "7", {"size": 168}, {"rows": GOOD["rows"]}, {**GOOD, "size": 95},
    {**GOOD, "size": 281}, {**GOOD, "size": "168"}, {**GOOD, "rows": []}, {**GOOD, "rows": "0101"},
    {**GOOD, "rows": GOOD["rows"][1:]}, {**GOOD, "rows": [*GOOD["rows"][1:], 5]},
    {**GOOD, "rows": [*GOOD["rows"][1:], "0" * 28 + "}"]}, qr_code(58), " " * 70000 + "{}",
])
def test_malformed_qr_leaves_everything_as_it_was(mpv, payload):
    card = mpv.show_qr(GOOD)
    mpv.toast(title="Unrelated")
    before = mpv.screenshot()
    assert mpv.show_qr(payload) == card and mpv.state("count") == 1
    assert mpv.screenshot().changed_box(before) is None
