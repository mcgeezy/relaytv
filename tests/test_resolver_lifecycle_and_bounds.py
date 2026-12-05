# SPDX-License-Identifier: GPL-3.0-only
"""Atomic yt-dlp slot upgrades, the coalesced update worker, and post-live disk bounds."""

from __future__ import annotations

import collections
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from relaytv_app import container_entrypoint, postlive_relay, ytdlp_update
from smoke_support import _patch_relay_popen

PYDIR = "python3.13"
V1, V2, V3 = "2026.07.01", "2026.08.19", "2026.09.01"
IMAGE_VERSION = "2026.01.01"

# A stand-in console script that, like the real one, finds its package by
# walking from its own location. `$0/../lib` resolves physically, so through
# the bin -> .ytdlp-current/bin -> slot links it reads whichever slot the
# kernel resolved — exactly the exposure a real yt-dlp has.
_FAKE_YTDLP = """#!/bin/sh
d=$(dirname "$0")
v=$(sed -n 's/^VERSION = "\\(.*\\)"$/\\1/p' "$d/../lib/{pydir}/site-packages/yt_dlp/__init__.py" 2>/dev/null)
[ -n "$v" ] || exit 3
echo "$v"
"""


def _write_install(base: Path, version: str, *, runnable: bool = True) -> None:
    """Lay out what `pip install --user` writes under a PYTHONUSERBASE."""
    site = base / "lib" / PYDIR / "site-packages"
    (site / "yt_dlp").mkdir(parents=True, exist_ok=True)
    (site / "yt_dlp" / "__init__.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
    (site / f"yt_dlp-{version}.dist-info").mkdir(exist_ok=True)
    (base / "bin").mkdir(parents=True, exist_ok=True)
    script = base / "bin" / "yt-dlp"
    script.write_text(
        _FAKE_YTDLP.format(pydir=PYDIR) if runnable else "#!/bin/sh\nexit 127\n",
        encoding="utf-8",
    )
    script.chmod(0o755)


def _image_bin(tmp_path: Path) -> Path:
    image = tmp_path / "image-bin"
    image.mkdir(exist_ok=True)
    script = image / "yt-dlp"
    script.write_text(f"#!/bin/sh\necho {IMAGE_VERSION}\n", encoding="utf-8")
    script.chmod(0o755)
    return image


def _env(tmp_path: Path, update_dir: Path) -> dict[str, str]:
    env = {
        "PATH": f"{_image_bin(tmp_path)}:/usr/bin:/bin",
        "RELAYTV_YTDLP_UPDATE_DIR": str(update_dir),
        "RELAYTV_YTDLP_AUTO_UPDATE_STATE_FILE": str(tmp_path / "update-state.json"),
        "RELAYTV_YTDLP_UPDATE_CHANNEL": "stable",
    }
    container_entrypoint._normalize_path_env(env)
    return env


def _promote_initial(update_dir: Path, version: str) -> Path:
    slot = update_dir / ".ytdlp-slots" / f"slot-1-{version}"
    _write_install(slot, version)
    container_entrypoint._promote_staged_ytdlp_slot(update_dir, slot)
    return slot


def _active_slot(update_dir: Path) -> str:
    return container_entrypoint._active_slot_name(update_dir)


def _slots(update_dir: Path) -> set[str]:
    return {p.name for p in (update_dir / ".ytdlp-slots").iterdir()}


class _FakePip:
    """Patches subprocess.run: pip behaves like pip, everything else is real.

    Like real `pip install --upgrade`, it first uninstalls whatever yt_dlp
    already sits under its PYTHONUSERBASE, then unpacks the new one. When
    ``pause`` is set it stops between the two, which is the window that broke
    concurrent yt-dlp runs while pip upgraded the live directory in place.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.real_run = subprocess.run
        self.version = V2
        self.runnable = True
        self.pause = False
        self.mid_install = threading.Event()
        self.release = threading.Event()
        self.bases: list[str] = []
        monkeypatch.setattr(container_entrypoint.subprocess, "run", self)

    def __call__(self, cmd, *args, **kwargs):
        if "pip" not in list(cmd):
            return self.real_run(cmd, *args, **kwargs)
        base = Path(kwargs["env"]["PYTHONUSERBASE"])
        self.bases.append(str(base))
        site = base / "lib" / PYDIR / "site-packages"
        if (site / "yt_dlp").exists():
            shutil.rmtree(site / "yt_dlp")
        if self.pause:
            self.mid_install.set()
            assert self.release.wait(10), "test never released the paused install"
        _write_install(base, self.version, runnable=self.runnable)
        return subprocess.CompletedProcess(cmd, 0, "", "")


def _run_live_ytdlp(update_dir: Path, env: dict[str, str]) -> tuple[int, str]:
    # Popen, not subprocess.run: run is patched by _FakePip.
    proc = subprocess.Popen(
        [str(update_dir / "bin" / "yt-dlp"), "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True,
    )
    out, _ = proc.communicate(timeout=10)
    return proc.returncode, out.strip()


# --- 1. atomic slot staging under concurrent readers -------------------------


def test_slot_upgrade_never_exposes_a_half_installed_yt_dlp(monkeypatch, tmp_path) -> None:
    update_dir = tmp_path / "ytdlp"
    env = _env(tmp_path, update_dir)
    v1_slot = _promote_initial(update_dir, V1)
    assert _run_live_ytdlp(update_dir, env) == (0, V1)

    pip = _FakePip(monkeypatch)
    pip.pause = True

    results: list[tuple[int, str]] = []
    during_pause: list[tuple[int, str]] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            res = _run_live_ytdlp(update_dir, env)
            results.append(res)
            if pip.mid_install.is_set() and not pip.release.is_set():
                during_pause.append(res)

    readers = [threading.Thread(target=reader, daemon=True) for _ in range(3)]
    for t in readers:
        t.start()

    outcome: list[bool] = []
    updater = threading.Thread(
        target=lambda: outcome.append(container_entrypoint.run_yt_dlp_update(env, force=True)),
        daemon=True,
    )
    updater.start()
    assert pip.mid_install.wait(10), "pip never started"
    # Hold the install half-done until readers have demonstrably run inside it.
    deadline = time.monotonic() + 5
    while len(during_pause) < 6 and time.monotonic() < deadline:
        time.sleep(0.01)
    pip.release.set()
    updater.join(15)
    assert not updater.is_alive()
    time.sleep(0.1)
    stop.set()
    for t in readers:
        t.join(10)

    assert outcome == [True]
    assert len(during_pause) >= 6, "no reader ran while pip was mid-install"
    bad = [r for r in results if r[0] != 0 or r[1] not in (V1, V2)]
    assert bad == [], f"readers saw a broken yt-dlp: {bad[:5]}"
    assert all(r == (0, V1) for r in during_pause)

    # pip staged into a fresh slot, never the live directory.
    assert pip.bases and all(".ytdlp-slots" in b for b in pip.bases)
    v2_slot = Path(pip.bases[-1]).name
    assert os.readlink(update_dir / ".ytdlp-current") == f".ytdlp-slots/{v2_slot}"
    assert os.readlink(update_dir / "bin") == ".ytdlp-current/bin"
    assert os.readlink(update_dir / "lib") == ".ytdlp-current/lib"
    assert _run_live_ytdlp(update_dir, env) == (0, V2)
    # The previous generation is retained for readers that resolved it just
    # before the switch.
    assert _slots(update_dir) == {v1_slot.name, v2_slot}

    # A third upgrade retires v1 when _MAX_RETAINED_SLOTS == 2.
    monkeypatch.setattr(container_entrypoint, "_MAX_RETAINED_SLOTS", 2)
    time.sleep(0.005)  # distinct millisecond slot name
    pip.pause = False
    pip.version = V3
    assert container_entrypoint.run_yt_dlp_update(env, force=True) is True
    v3_slot = Path(pip.bases[-1]).name
    assert _active_slot(update_dir) == v3_slot
    assert _slots(update_dir) == {v2_slot, v3_slot}
    assert _run_live_ytdlp(update_dir, env) == (0, V3)


def test_legacy_flat_install_migrates_into_a_retained_slot(monkeypatch, tmp_path) -> None:
    update_dir = tmp_path / "ytdlp"
    env = _env(tmp_path, update_dir)
    _write_install(update_dir, V1)  # pre-slot layout: real bin/ and lib/
    assert _run_live_ytdlp(update_dir, env) == (0, V1)

    pip = _FakePip(monkeypatch)
    assert container_entrypoint.run_yt_dlp_update(env, force=True) is True

    assert (update_dir / "bin").is_symlink() and (update_dir / "lib").is_symlink()
    assert _run_live_ytdlp(update_dir, env) == (0, V2)
    assert _slots(update_dir) == {"slot-legacy", Path(pip.bases[-1]).name}


# --- 2. a broken staged upgrade never reaches the live slot -------------------


def test_unrunnable_staged_upgrade_keeps_the_live_slot(monkeypatch, tmp_path) -> None:
    update_dir = tmp_path / "ytdlp"
    env = _env(tmp_path, update_dir)
    v1_slot = _promote_initial(update_dir, V1)

    pip = _FakePip(monkeypatch)
    pip.runnable = False
    assert container_entrypoint.run_yt_dlp_update(env, force=True) is False

    assert not Path(pip.bases[-1]).exists(), "the broken staging dir was left behind"
    assert _active_slot(update_dir) == v1_slot.name
    assert _slots(update_dir) == {v1_slot.name}
    assert _run_live_ytdlp(update_dir, env) == (0, V1)
    state = (tmp_path / "update-state.json").read_text(encoding="utf-8")
    assert "did not execute" in state and f'"after_version":"{V1}"' in state


# --- 3. shared /data directory --------------------------------------------------


def _shared_data(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    _write_install(data, V1)  # a flat yt-dlp install pip dropped into /data
    site = data / "lib" / PYDIR / "site-packages"
    (site / "unrelated_pkg").mkdir()
    (site / "unrelated_pkg" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    (data / "settings.json").write_text('{"keep": true}', encoding="utf-8")
    (data / "uploads").mkdir()
    (data / "uploads" / "movie.mp4").write_bytes(b"movie")
    return data


def _assert_precious_intact(data: Path) -> None:
    assert (data / "settings.json").read_text(encoding="utf-8") == '{"keep": true}'
    assert (data / "uploads" / "movie.mp4").read_bytes() == b"movie"
    site = data / "lib" / PYDIR / "site-packages"
    assert (site / "unrelated_pkg" / "__init__.py").read_text(encoding="utf-8") == "x = 1\n"


def test_shared_data_dir_upgrade_and_discard_touch_only_yt_dlp(monkeypatch, tmp_path) -> None:
    data = _shared_data(tmp_path)
    env = _env(tmp_path, data)
    assert container_entrypoint._can_use_top_level_slot_symlinks(data) is False

    pip = _FakePip(monkeypatch)
    assert container_entrypoint.run_yt_dlp_update(env, force=True) is True

    # Real directories stay real; only yt-dlp's own entries became links.
    assert not (data / "bin").is_symlink() and not (data / "lib").is_symlink()
    site = data / "lib" / PYDIR / "site-packages"
    assert (data / "bin" / "yt-dlp").is_symlink()
    assert (site / "yt_dlp").is_symlink()
    assert not (site / f"yt_dlp-{V1}.dist-info").exists(), "stale dist-info left visible"
    assert _run_live_ytdlp(data, env) == (0, V2)
    _assert_precious_intact(data)

    container_entrypoint._discard_persisted_ytdlp(data, "test")

    assert data.is_dir()
    assert not (data / "bin" / "yt-dlp").exists()
    assert not os.path.lexists(site / "yt_dlp")
    assert not os.path.lexists(data / ".ytdlp-current")
    assert not os.path.lexists(data / ".ytdlp-slots")
    assert Path(pip.bases[-1]).exists() is False
    _assert_precious_intact(data)


def test_discard_removes_slot_links_without_reaching_through_them(tmp_path) -> None:
    data = tmp_path / "data"
    (data / "uploads").mkdir(parents=True)
    (data / "uploads" / "movie.mp4").write_bytes(b"movie")
    (data / "settings.json").write_text('{"keep": true}', encoding="utf-8")
    site = data / "lib" / PYDIR / "site-packages"
    _promote_initial(data, V1)
    assert (data / "bin" / "yt-dlp").exists()

    container_entrypoint._discard_persisted_ytdlp(data, "test")

    assert not (data / "bin" / "yt-dlp").exists()
    for name in ("bin", "lib", ".ytdlp-current", ".ytdlp-slots"):
        assert not os.path.lexists(data / name), name
    assert not site.exists()
    assert (data / "settings.json").read_text(encoding="utf-8") == '{"keep": true}'
    assert (data / "uploads" / "movie.mp4").read_bytes() == b"movie"


# --- 4. wake-coalesced, stoppable update worker ---------------------------------


@pytest.fixture
def _clean_worker(monkeypatch):
    ytdlp_update.stop_worker(timeout=2.0)
    monkeypatch.setenv("RELAYTV_YTDLP_AUTO_UPDATE_POLL_SEC", "3600")
    monkeypatch.delenv("RELAYTV_YTDLP_AUTO_UPDATE", raising=False)
    yield
    ytdlp_update.stop_worker(timeout=2.0)


def test_worker_coalesces_kicks_and_stops_promptly(monkeypatch, _clean_worker) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[bool] = []
    second_done = threading.Event()

    def fake_check(*, force: bool = False) -> bool:
        calls.append(force)
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        else:
            second_done.set()
        return True

    monkeypatch.setattr(ytdlp_update, "run_update_check", fake_check)

    ytdlp_update.start_worker()
    thread = ytdlp_update._WORKER_THREAD
    assert thread is not None and thread.is_alive()
    time.sleep(0.05)
    assert calls == [], "the disabled worker ran a check on its own"

    ytdlp_update.kick_async(force=True)
    assert entered.wait(2), "a kick did not wake the worker"
    threads_before = threading.active_count()
    for _ in range(10):
        ytdlp_update.kick_async(force=True)
    assert threading.active_count() == threads_before, "kicks spawned threads"
    release.set()

    assert second_done.wait(2), "kicks during a run were dropped"
    time.sleep(0.2)
    assert calls == [True, True], "ten kicks must coalesce into one extra pass"

    started = time.monotonic()
    ytdlp_update.stop_worker(timeout=2.0)
    assert time.monotonic() - started < 0.5
    assert not thread.is_alive()
    assert ytdlp_update._WORKER_STARTED is False

    gen = ytdlp_update._WORKER_GENERATION
    ytdlp_update.start_worker()
    fresh = ytdlp_update._WORKER_THREAD
    assert fresh is not None and fresh is not thread and fresh.is_alive()
    assert ytdlp_update._WORKER_GENERATION == gen + 1
    ytdlp_update.stop_worker(timeout=2.0)
    assert not fresh.is_alive()


def test_kicks_without_a_worker_share_one_runner(monkeypatch, _clean_worker) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls: list[bool] = []
    done = threading.Event()

    def fake_check(*, force: bool = False) -> bool:
        calls.append(force)
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        else:
            done.set()
        return True

    monkeypatch.setattr(ytdlp_update, "run_update_check", fake_check)
    ytdlp_update.kick_async(force=True)
    assert entered.wait(2)
    threads_before = threading.active_count()
    for _ in range(10):
        ytdlp_update.kick_async(force=True)
    assert threading.active_count() == threads_before
    release.set()
    assert done.wait(2)
    deadline = time.monotonic() + 2
    while ytdlp_update._ASYNC_KICK_INFLIGHT and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == [True, True]
    assert ytdlp_update._ASYNC_KICK_INFLIGHT is False


# --- 5. post-live spool disk bounds and log scrubbing ---------------------------


def _complete_a_spool(procs) -> postlive_relay.RelaySession:
    session = postlive_relay.create_session("https://youtube.com/watch?v=a", "best", ("yt-dlp",))
    with open(session.spool_path, "wb") as spool:
        spool.write(b"done")
    procs[-1].returncode = 0
    postlive_relay.close_session(session.token, reason="reader closed")
    assert postlive_relay.spool_ready_path(session.token) == session.spool_path
    return session


def test_preflight_evicts_kept_spools_before_refusing(monkeypatch) -> None:
    procs = _patch_relay_popen(monkeypatch)
    try:
        kept = _complete_a_spool(procs)
        # Low until the kept spool is gone: eviction is what frees the room.
        monkeypatch.setattr(
            postlive_relay,
            "_disk_free_bytes",
            lambda path: (
                postlive_relay._MIN_FREE_DISK_BYTES - 1
                if postlive_relay._COMPLETED_SPOOLS
                else postlive_relay._MIN_FREE_DISK_BYTES
            ),
        )
        session = postlive_relay.create_session(
            "https://youtube.com/watch?v=b", "best", ("yt-dlp",)
        )
        assert not os.path.exists(kept.spool_path)
        assert postlive_relay.get_session(session.token) is session
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_preflight_refuses_before_spawning_when_disk_stays_low(monkeypatch) -> None:
    procs = _patch_relay_popen(monkeypatch)
    try:
        kept = _complete_a_spool(procs)
        spawned = len(procs)
        monkeypatch.setattr(postlive_relay, "_disk_free_bytes", lambda path: 1024)
        made: list[str] = []
        real_mkdtemp = postlive_relay.tempfile.mkdtemp
        monkeypatch.setattr(
            postlive_relay.tempfile,
            "mkdtemp",
            lambda *a, **k: made.append("x") or real_mkdtemp(*a, **k),
        )

        with pytest.raises(postlive_relay.RelayError):
            postlive_relay.create_session("https://youtube.com/watch?v=b", "best", ("yt-dlp",))

        assert len(procs) == spawned, "processes were spawned on a full disk"
        assert made == [], "a workdir was created on a full disk"
        assert not os.path.exists(kept.spool_path), "kept spool was not evicted first"
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_reaper_tears_down_an_oversized_spool(monkeypatch) -> None:
    _patch_relay_popen(monkeypatch)
    monkeypatch.setattr(postlive_relay, "_MAX_SPOOL_BYTES", 8)
    try:
        session = postlive_relay.create_session(
            "https://youtube.com/watch?v=x", "bv+ba", ("yt-dlp",)
        )
        session.reader_attached = True
        with open(session.spool_path, "wb") as spool:
            spool.write(b"1234")
        postlive_relay._reap_once(time.time())
        assert postlive_relay.get_session(session.token) is session, "reaped under the cap"

        with open(session.spool_path, "ab") as spool:
            spool.write(b"56789")
        postlive_relay._reap_once(time.time())

        assert session.closed
        assert session.close_reason == "spool_disk_limit_exceeded"
        assert all(p.terminated for p in [*session.ytdlp_procs, session.ffmpeg_proc])
        assert not os.path.exists(session.spool_path)
        assert postlive_relay.spool_ready_path(session.token) is None
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_reaper_tears_down_when_free_space_drops_under_the_floor(monkeypatch) -> None:
    _patch_relay_popen(monkeypatch)
    try:
        session = postlive_relay.create_session(
            "https://youtube.com/watch?v=x", "best", ("yt-dlp",)
        )
        session.reader_attached = True
        with open(session.spool_path, "wb") as spool:
            spool.write(b"growing")
        monkeypatch.setattr(postlive_relay, "_disk_free_bytes", lambda path: 1024)
        postlive_relay._reap_once(time.time())
        assert session.close_reason == "spool_disk_limit_exceeded"
        assert not os.path.exists(session.spool_path)
    finally:
        postlive_relay.close_all(reason="test teardown")


def test_reaper_leaves_a_finished_spool_alone(monkeypatch) -> None:
    procs = _patch_relay_popen(monkeypatch)
    monkeypatch.setattr(postlive_relay, "_MAX_SPOOL_BYTES", 1)
    try:
        session = postlive_relay.create_session(
            "https://youtube.com/watch?v=x", "best", ("yt-dlp",)
        )
        session.reader_attached = True
        with open(session.spool_path, "wb") as spool:
            spool.write(b"complete")
        procs[-1].returncode = 0
        postlive_relay._reap_once(time.time())
        assert not session.closed
    finally:
        postlive_relay.close_all(reason="test teardown")


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_session_logs_scrub_signed_urls_and_cookie_paths(monkeypatch) -> None:
    _patch_relay_popen(monkeypatch)
    capture = _Capture()
    logger = postlive_relay.logger
    old_level = logger.level
    logger.addHandler(capture)
    logger.setLevel(logging.DEBUG)
    try:
        page = "https://www.youtube.com/watch?v=abc&token=PAGESECRET"
        session = postlive_relay.create_session(page, "best", ("yt-dlp",))
        session.stderr_tails["ytdlp0"] = collections.deque(
            [
                "ERROR: unable to download "
                "https://rr1---sn.googlevideo.com/videoplayback?expire=123&sig=SECRET",
                "invoked with --cookies /data/youtube-cookies.txt",
            ]
        )
        postlive_relay.close_session(session.token, reason="test")
    finally:
        logger.removeHandler(capture)
        logger.setLevel(old_level)
        postlive_relay.close_all(reason="test teardown")

    created = [m for m in capture.messages if "session_created" in m]
    closed = [m for m in capture.messages if "session_closed" in m]
    assert created and closed
    text = "\n".join(capture.messages)
    for secret in ("PAGESECRET", "SECRET", "googlevideo", "youtube-cookies.txt", "/data/"):
        assert secret not in text, secret
    assert "[redacted-url]" in closed[0]
    assert "[redacted-path]" in closed[0]
    assert "[redacted-url]" in created[0]


def _system_python_with_user_site() -> str | None:
    """A non-venv interpreter that honours PYTHONUSERBASE, like the image's."""
    for candidate in ("/usr/bin/python3", "/usr/local/bin/python3"):
        if not os.access(candidate, os.X_OK):
            continue
        probe = subprocess.run(
            [candidate, "-c", "import site; print(site.ENABLE_USER_SITE)"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.stdout.strip() == "True":
            return candidate
    return None


def test_pinned_console_script_imports_from_its_own_slot(tmp_path) -> None:
    """Promotion swaps the path atomically, but Python resolves each module
    file through it separately; the pin keeps one process on one slot."""
    python = _system_python_with_user_site()
    if python is None:
        pytest.skip("no system python3 with user site enabled")
    pyver = subprocess.run(
        [python, "-c", "import sys; print('python%d.%d' % sys.version_info[:2])"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    update_dir = tmp_path / "ytdlp"

    def make_slot(name: str, version: str) -> Path:
        slot = update_dir / ".ytdlp-slots" / name
        pkg = slot / "lib" / pyver / "site-packages" / "yt_dlp"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text(
            f"def main():\n    print({version!r} + ' ' + __file__)\n    return 0\n",
            encoding="utf-8",
        )
        (slot / "bin").mkdir()
        script = slot / "bin" / "yt-dlp"
        # The shape pip generates for a console_scripts entry point.
        script.write_text(
            f"#!{python}\n# -*- coding: utf-8 -*-\nimport re\nimport sys\n"
            "from yt_dlp import main\nif __name__ == '__main__':\n"
            "    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
            "    sys.exit(main())\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        container_entrypoint._pin_slot_console_scripts(slot)
        container_entrypoint._pin_slot_console_scripts(slot)  # idempotent
        return slot

    v1 = make_slot("slot-1", V1)
    assert (v1 / "bin" / "yt-dlp").read_text().count(container_entrypoint._SLOT_PIN_MARKER) == 1
    container_entrypoint._promote_staged_ytdlp_slot(update_dir, v1)
    v2 = make_slot("slot-2", V2)

    env = {"PATH": "/usr/bin:/bin", "PYTHONUSERBASE": str(update_dir), "HOME": str(tmp_path)}
    out = subprocess.run(
        [str(update_dir / "bin" / "yt-dlp")], capture_output=True, text=True, env=env, check=True
    ).stdout.split()
    assert out[0] == V1 and out[1].startswith(str(v1)), out

    # Run v2's script while v1 is still current: without the pin it would
    # import v1's package through the PYTHONUSERBASE links.
    out = subprocess.run(
        [str(v2 / "bin" / "yt-dlp")], capture_output=True, text=True, env=env, check=True
    ).stdout.split()
    assert out[0] == V2 and out[1].startswith(str(v2)), out


def test_noop_pip_when_persisted_is_ahead_of_channel_preserves_interval_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When pip stages nothing (persisted > channel), state must keep before_version and not loop."""
    update_dir = tmp_path / "ytdlp"
    env = _env(tmp_path, update_dir)
    _promote_initial(update_dir, V3)

    real_run = subprocess.run
    pip_calls: list[list[str]] = []

    def _noop_pip(cmd, *args, **kwargs):
        if "pip" in list(cmd):
            pip_calls.append(list(cmd))
            # Simulate pip deciding nothing needs to be written into empty stage_dir.
            return subprocess.CompletedProcess(cmd, 0, "Requirement already satisfied\n", "")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(container_entrypoint.subprocess, "run", _noop_pip)

    # First check runs pip (no state file yet), keeps V3 live, and records V3 in state.
    assert container_entrypoint.run_yt_dlp_update(env, force=False) is True
    assert len(pip_calls) == 1
    assert _run_live_ytdlp(update_dir, env) == (0, V3)

    # Subsequent unforced polls within the 6h interval must skip without re-running pip!
    assert container_entrypoint.run_yt_dlp_update(env, force=False) is False
    assert container_entrypoint.run_yt_dlp_update(env, force=False) is False
    assert len(pip_calls) == 1


def test_default_slot_retention_keeps_up_to_four_generations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    update_dir = tmp_path / "ytdlp"
    env = _env(tmp_path, update_dir)
    _promote_initial(update_dir, "2026.06.01")
    pip = _FakePip(monkeypatch)
    for ver in ("2026.07.01", "2026.08.01", "2026.09.01", "2026.10.01"):
        time.sleep(0.005)
        pip.version = ver
        assert container_entrypoint.run_yt_dlp_update(env, force=True) is True
    assert len(_slots(update_dir)) == container_entrypoint._MAX_RETAINED_SLOTS == 4
    assert _run_live_ytdlp(update_dir, env) == (0, "2026.10.01")
