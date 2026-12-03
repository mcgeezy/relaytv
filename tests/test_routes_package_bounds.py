# SPDX-License-Identifier: GPL-3.0-only
"""Structural guardrails for the decomposed ``relaytv_app.routes`` package."""

from __future__ import annotations

import ast
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app" / "relaytv_app"
ROUTES_DIR = APP_DIR / "routes"
STATIC_DIR = APP_DIR / "static"

MAX_ROUTES_INIT_LINES = 300

REQUIRED_EXTRACTED_STATIC_FILES = (
    "ui/index.html",
    "idle/idle.html",
    "idle/idle.css",
    "idle/idle.js",
    "overlay/x11_overlay.html",
    "overlay/x11_overlay.js",
)

REQUIRED_CHECKED_ROUTERS = {
    "_shared.py",
    "assets.py",
    "capabilities.py",
    "idle.py",
    "overlay.py",
    "peers.py",
    "playback.py",
    "queue.py",
    "realtime.py",
    "status.py",
    "ui.py",
    "uploads.py",
}

# Only legacy untouched sibling modules with pending parallel roadmap work may
# still perform deferred ``from . import ...`` lookups into routes/__init__.py.
TEMPORARY_REVERSE_IMPORT_ALLOWLIST = {
    "__init__.py",
    "jellyfin.py",
    "settings.py",
}


def _find_router_decorators(tree: ast.AST) -> list[tuple[int, str, str]]:
    hits: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            text = ast.unparse(dec)
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                if target.value.id == "router":
                    hits.append((node.lineno, node.name, text))
    return hits


def _count_include_router_calls(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "router"
            and node.func.attr == "include_router"
        ):
            count += 1
    return count


def test_routes_init_stays_thin_and_registers_zero_direct_endpoints() -> None:
    init_path = ROUTES_DIR / "__init__.py"
    source = init_path.read_text(encoding="utf-8")
    lines = source.splitlines()
    assert 1 <= len(lines) <= MAX_ROUTES_INIT_LINES, (
        f"routes/__init__.py has {len(lines)} lines (limit {MAX_ROUTES_INIT_LINES}); "
        "place new endpoints and helpers in domain route modules instead."
    )

    tree = ast.parse(source, filename=str(init_path))
    decorators = _find_router_decorators(tree)
    assert decorators == [], (
        f"routes/__init__.py must only aggregate domain routers, found direct endpoints: {decorators}"
    )

    # Guard the scan itself against passing vacuously if router aggregation moves.
    assert _count_include_router_calls(tree) >= 1, "expected router.include_router(...) in routes/__init__.py"


def test_extracted_static_surfaces_exist_and_all_js_assets_pass_node_check() -> None:
    node = shutil.which("node")
    assert node is not None, "node is required to syntax-check static JavaScript surfaces"

    for rel_path in REQUIRED_EXTRACTED_STATIC_FILES:
        full_path = STATIC_DIR / rel_path
        assert full_path.is_file(), f"missing extracted static surface: {rel_path}"
        assert full_path.stat().st_size > 0, f"extracted static surface is empty: {rel_path}"

    js_files = sorted(STATIC_DIR.rglob("*.js"))
    rel_js = {str(path.relative_to(STATIC_DIR)) for path in js_files}
    for expected in (
        "ui/app.js",
        "ui/realtime_transport.js",
        "idle/idle.js",
        "overlay/x11_overlay.js",
    ):
        assert expected in rel_js, f"expected {expected} in static JS scan"

    failures: list[str] = []
    for js_path in js_files:
        proc = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            rel = js_path.relative_to(REPO_ROOT)
            failures.append(f"{rel}:\n{proc.stderr.strip()}")
    assert not failures, "Static JavaScript syntax check failed:\n" + "\n\n".join(failures)


def test_domain_routers_do_not_reverse_import_routes_init() -> None:
    route_files = sorted(ROUTES_DIR.glob("*.py"))
    discovered_names = {path.name for path in route_files}
    assert REQUIRED_CHECKED_ROUTERS <= discovered_names

    checked = [path for path in route_files if path.name not in TEMPORARY_REVERSE_IMPORT_ALLOWLIST]
    assert len(checked) >= len(REQUIRED_CHECKED_ROUTERS)

    violations: list[str] = []
    for path in checked:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 1 and node.module is None:
                    names = ", ".join(alias.name for alias in node.names)
                    violations.append(f"routes/{path.name}:{node.lineno}: from . import {names}")
                elif node.module == "relaytv_app.routes":
                    names = ", ".join(alias.name for alias in node.names)
                    violations.append(
                        f"routes/{path.name}:{node.lineno}: from relaytv_app.routes import {names}"
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "relaytv_app.routes":
                        violations.append(
                            f"routes/{path.name}:{node.lineno}: import relaytv_app.routes"
                        )

    assert violations == [], (
        "Domain route modules must import downwards from routes._shared or sibling "
        "domain modules, never upwards from routes/__init__.py:\n" + "\n".join(violations)
    )
