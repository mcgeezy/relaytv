# SPDX-License-Identifier: GPL-3.0-only
"""Isolated regression and seeded-catalog checks for scripts/jellyfin-ui-smoke.js."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterator
from urllib.parse import parse_qs, unquote, urlsplit
import urllib.request

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
SMOKE_SCRIPT = ROOT_DIR / "scripts" / "jellyfin-ui-smoke.js"
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_json(url: str, *, method: str = "GET", payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8") or "{}")


def _playwright_available() -> bool:
    return (
        subprocess.run(
            ["node", "-e", "require.resolve('playwright')"],
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )


def _start_fake_jellyfin(
    *,
    server_name: str,
    include_continue_watching: bool,
    broken_image_ids: set[str],
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    movies = [
        {
            "Id": f"jf-movie-{i:02d}",
            "Name": f"Crimson Beacon {i:02d}" if i == 1 else f"Harbor Movie {i:02d}",
            "Type": "Movie",
            "ProductionYear": 2020 + (i % 6),
            "RunTimeTicks": 54_000_000_000,
            "Overview": f"Seeded overview {i}.",
            "ImageTags": {"Primary": f"p-{i}"},
            "BackdropImageTags": [f"b-{i}"],
            "UserData": {"PlaybackPositionTicks": 6_000_000_000 if (include_continue_watching and i == 1) else 0},
        }
        for i in range(1, 61)
    ]
    series = [
        {
            "Id": f"jf-series-{i:02d}",
            "Name": f"Orbit Signal {i:02d}",
            "Type": "Series",
            "ProductionYear": 2022,
            "Overview": f"Series {i} overview.",
            "ImageTags": {"Primary": f"ps-{i}"},
            "BackdropImageTags": [f"bs-{i}"],
        }
        for i in range(1, 5)
    ]
    seasons_by_sid = {
        s["Id"]: [
            {
                "Id": f"{s['Id']}-s{n}",
                "Name": f"Season {n}",
                "Type": "Season",
                "SeriesId": s["Id"],
                "IndexNumber": n,
                "ImageTags": {"Primary": f"p-{s['Id']}-s{n}"},
            }
            for n in (1, 2)
        ]
        for s in series
    }
    episodes_by_sid = {
        s["Id"]: [
            {
                "Id": f"{s['Id']}-s{n}e{e}",
                "Name": f"Episode {e}",
                "Type": "Episode",
                "SeriesId": s["Id"],
                "SeriesName": s["Name"],
                "SeasonId": f"{s['Id']}-s{n}",
                "ParentIndexNumber": n,
                "IndexNumber": e,
                "RunTimeTicks": 27_000_000_000,
                "ImageTags": {"Primary": f"p-{s['Id']}-s{n}e{e}"},
                "BackdropImageTags": [f"b-{s['Id']}-s{n}e{e}"],
                "UserData": {
                    "PlaybackPositionTicks": 3_000_000_000 if (include_continue_watching and s["Id"] == "jf-series-01" and n == 1 and e == 1) else 0
                },
            }
            for n in (1, 2)
            for e in (1, 2)
        ]
        for s in series
    }
    by_id = {x["Id"]: x for x in movies + series}
    for lst in (*seasons_by_sid.values(), *episodes_by_sid.values()):
        for x in lst:
            by_id[x["Id"]] = x
    resume = [movies[0], episodes_by_sid["jf-series-01"][0]] if include_continue_watching else []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def _json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path, qs = parsed.path, parse_qs(parsed.query)
            if path == "/System/Info/Public":
                self._json(200, {"ServerName": server_name, "ProductName": "Jellyfin", "Version": "10.10.0"})
            elif "/Images/" in path:
                parts = [p for p in path.split("/") if p]
                item_id = unquote(parts[1]) if len(parts) >= 2 and parts[0] == "Items" else ""
                if item_id in broken_image_ids:
                    self._json(502, {"detail": "broken smoke image"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(_TINY_PNG)))
                self.end_headers()
                self.wfile.write(_TINY_PNG)
            elif path.endswith("/Items/Resume"):
                self._json(200, {"Items": resume, "TotalRecordCount": len(resume)})
            elif path.startswith("/Shows/") and path.endswith("/Seasons"):
                items = seasons_by_sid.get(unquote(path.split("/")[2]), [])
                self._json(200, {"Items": items, "TotalRecordCount": len(items)})
            elif path.startswith("/Shows/") and path.endswith("/Episodes"):
                items = episodes_by_sid.get(unquote(path.split("/")[2]), [])
                self._json(200, {"Items": items, "TotalRecordCount": len(items)})
            elif "/Items/" in path:
                item = by_id.get(unquote(path.rsplit("/", 1)[-1]))
                self._json(200 if item else 404, item or {"detail": "Not found"})
            elif path.endswith("/Items"):
                types = {t.strip() for t in str((qs.get("IncludeItemTypes") or [""])[0]).split(",") if t.strip()}
                term = str((qs.get("SearchTerm") or [""])[0]).strip().lower()
                sid = str((qs.get("SeriesId") or [""])[0]).strip()
                pidx = (qs.get("ParentIndexNumber") or [None])[0]
                start, limit = int((qs.get("StartIndex") or ["0"])[0]), int((qs.get("Limit") or ["60"])[0])
                if types == {"Episode"} and sid:
                    pool = [e for e in episodes_by_sid.get(sid, []) if pidx is None or str(e["ParentIndexNumber"]) == str(pidx)]
                elif types == {"Season"}:
                    pool = seasons_by_sid.get(str((qs.get("ParentId") or [""])[0]), [])
                else:
                    pool = (movies if (not types or "Movie" in types) else []) + (series if (not types or "Series" in types) else [])
                    if term:
                        pool = [x for x in pool if term in x["Name"].lower()]
                self._json(200, {"Items": pool[start : start + limit], "TotalRecordCount": len(pool)})
            else:
                self._json(404, {"detail": path})

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


@contextmanager
def _seeded_smoke_server(
    *,
    include_continue_watching: bool = True,
    server_count: int = 1,
    broken_image_ids: set[str] | None = None,
) -> Iterator[str]:
    upstreams = [
        _start_fake_jellyfin(
            server_name=f"Smoke Jellyfin {i + 1}" if server_count > 1 else "Smoke Jellyfin",
            include_continue_watching=include_continue_watching,
            broken_image_ids=set(broken_image_ids or ()),
        )
        for i in range(server_count)
    ]
    tmpdir = tempfile.TemporaryDirectory(prefix="relaytv-jf-smoke-")
    tmp = Path(tmpdir.name)
    for d in ("state", "thumbs", "uploads", "snapshots"):
        (tmp / d).mkdir()
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT_DIR / "app"),
        "RELAYTV_STATE_DIR": str(tmp / "state"),
        "RELAYTV_THUMB_DIR": str(tmp / "thumbs"),
        "RELAYTV_UPLOADS_DIR": str(tmp / "uploads"),
        "RELAYTV_SNAPSHOT_DIR": str(tmp / "snapshots"),
        "RELAYTV_IPTV_DB_PATH": str(tmp / "iptv.sqlite3"),
        "DISPLAY": "",
        "WAYLAND_DISPLAY": "",
        "RELAYTV_MDNS_ENABLED": "0",
        "RELAYTV_CEC_ENABLED": "0",
        "RELAYTV_IDLE_DASHBOARD_ENABLED": "0",
        "RELAYTV_IDLE_NOTIFICATIONS_ENABLED": "0",
        "RELAYTV_YTDLP_AUTO_UPDATE": "0",
        "RELAYTV_UPDATE_CHECK_DISABLED": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "relaytv_app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT_DIR / "app"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                if _http_json(f"{base}/health").get("ok"):
                    break
            except Exception:
                time.sleep(0.15)
        else:
            raise RuntimeError("RelayTV smoke fixture server did not become healthy")
        _http_json(f"{base}/close", method="POST", payload={})
        for idx, (srv, _) in enumerate(upstreams):
            _http_json(
                f"{base}/browse/servers",
                method="POST",
                payload={
                    "name": f"Smoke Jellyfin {idx + 1}" if server_count > 1 else "Smoke Jellyfin",
                    "type": "jellyfin",
                    "server_url": f"http://127.0.0.1:{srv.server_port}",
                    "api_key": f"smoke-token-{idx + 1}",
                    "user_id": "smoke-user",
                    "enabled": True,
                },
            )
        _http_json(f"{base}/browse/servers/probe", method="POST", payload={})
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for srv, thread in upstreams:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)
        tmpdir.cleanup()


def test_jellyfin_smoke_script_contract_and_lazy_playwright_import() -> None:
    source = SMOKE_SCRIPT.read_text(encoding="utf-8")
    assert "**/browse/home*" in source
    assert "**/jellyfin/home*" not in source
    assert "waitForItems(page, 'continue_watching')" not in source
    assert "outageCalls >= 1" in source
    assert "recoveryCalls >= 1" in source
    assert "require('playwright')" in source
    assert source.index("async function main()") < source.index("require('playwright')")


@pytest.mark.parametrize(
    ("include_continue_watching", "server_count"),
    [(True, 1), (False, 1), (True, 2)],
)
def test_jellyfin_ui_smoke_passes_against_seeded_catalog(
    include_continue_watching: bool,
    server_count: int,
) -> None:
    if not _playwright_available():
        if os.environ.get("RELAYTV_REQUIRE_PLAYWRIGHT") == "1":
            pytest.fail("Playwright is required but not resolvable by node")
        pytest.skip("Playwright package not installed in node resolution path")

    with _seeded_smoke_server(
        include_continue_watching=include_continue_watching,
        server_count=server_count,
    ) as base:
        res = subprocess.run(
            ["node", str(SMOKE_SCRIPT), "--local=1", f"--base={base}"],
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        by_name = {entry["name"]: entry for entry in json.loads(res.stdout)["results"]}
        assert set(by_name) == {"phone-dark", "desktop-light", "offline-recovery", "no-continue-watching"}
        assert by_name["offline-recovery"]["outageCalls"] >= 1
        assert by_name["offline-recovery"]["recoveryCalls"] >= 1
        assert by_name["no-continue-watching"]["home"]["continueWatchingRows"] == []
        expected_cw = ["continue_watching_movies", "continue_watching_tv"] if include_continue_watching else []
        assert by_name["phone-dark"]["home"]["continueWatchingRows"] == expected_cw


def test_jellyfin_ui_smoke_fails_on_broken_artwork_http_error() -> None:
    if not _playwright_available():
        if os.environ.get("RELAYTV_REQUIRE_PLAYWRIGHT") == "1":
            pytest.fail("Playwright is required but not resolvable by node")
        pytest.skip("Playwright package not installed in node resolution path")

    with _seeded_smoke_server(include_continue_watching=True, broken_image_ids={"jf-movie-01"}) as base:
        res = subprocess.run(
            ["node", str(SMOKE_SCRIPT), "--local=1", f"--base={base}"],
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert res.returncode != 0
        assert "502" in res.stderr
