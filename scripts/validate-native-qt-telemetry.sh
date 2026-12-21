#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

export PYTHONPATH="${PYTHONPATH:-app}"
BASE_URL="${BASE_URL:-http://127.0.0.1:8787}"
REBUILD_APP="${REBUILD_APP:-0}"
RUN_LIVE_CHECKS="${RUN_LIVE_CHECKS:-1}"
CONTROL_DELTA="${CONTROL_DELTA:-1}"
STARTUP_WAIT_SEC="${STARTUP_WAIT_SEC:-20}"
STARTUP_POLL_SEC="${STARTUP_POLL_SEC:-0.5}"
TELEMETRY_WAIT_SEC="${TELEMETRY_WAIT_SEC:-45}"
TELEMETRY_POLL_SEC="${TELEMETRY_POLL_SEC:-0.5}"
export BASE_URL CONTROL_DELTA STARTUP_WAIT_SEC STARTUP_POLL_SEC TELEMETRY_WAIT_SEC TELEMETRY_POLL_SEC

if [[ -z "${PYTHON_BIN:-}" ]]; then
  if [[ -x "$ROOT_DIR/.venv/bin/python3" ]]; then
    PYTHON_BIN="$ROOT_DIR/.venv/bin/python3"
  else
    PYTHON_BIN="python3"
  fi
fi
# An array, so a PYTHON_BIN path with spaces or metacharacters stays one word.
if [[ -n "${PYTEST_BIN:-}" ]]; then
  read -r -a pytest_cmd <<<"$PYTEST_BIN"
else
  pytest_cmd=("$PYTHON_BIN" -m pytest)
fi

parse_dotenv_scalar() {
  local raw="${1#*=}"
  raw="${raw%$'\r'}"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  local dq_pattern='^"(([^"\\]|\\.)*)"[[:space:]]*(#.*)?$'
  if [[ "$raw" =~ $dq_pattern ]]; then
    local inner="${BASH_REMATCH[1]}" out="" i=0 len="${#BASH_REMATCH[1]}" ch next
    while (( i < len )); do
      ch="${inner:i:1}"
      if [[ "$ch" == "\\" ]] && (( i + 1 < len )); then
        next="${inner:i+1:1}"
        case "$next" in
          \"|\\|\$)
            out+="$next"
            (( i += 2 ))
            continue
            ;;
        esac
      fi
      out+="$ch"
      (( i += 1 ))
    done
    printf '%s' "$out"
  elif [[ "$raw" =~ ^\'([^\']*)\'[[:space:]]*(#.*)?$ ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  else
    if [[ "$raw" =~ ^#.*$ ]]; then
      raw=""
    elif [[ "$raw" =~ ^(.*[^[:space:]])[[:space:]]+#.*$ ]]; then
      raw="${BASH_REMATCH[1]}"
    else
      raw="${raw%"${raw##*[![:space:]]}"}"
    fi
    printf '%s' "$raw"
  fi
}

read_env_value() {
  local key="$1"
  local env_file="$ROOT_DIR/.env"
  local line found=""
  [[ -f "$env_file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)= ]] && [[ "${BASH_REMATCH[2]}" == "$key" ]]; then
      found="$line"
    fi
  done < "$env_file"
  if [[ -n "$found" ]]; then
    parse_dotenv_scalar "$found"
  fi
}

resolve_api_token() {
  local token="${RELAYTV_API_TOKEN:-}"
  if [[ -z "$token" ]]; then
    token="$(read_env_value RELAYTV_API_TOKEN || true)"
  fi
  printf '%s' "$token"
}


RELAYTV_API_TOKEN="$(resolve_api_token)"
export RELAYTV_API_TOKEN


say() {
  printf '%s\n' "$*"
}

run_cmd() {
  say
  say "+ $*"
  "$@"
}

say "validate-native-qt-telemetry"
say " - root=$ROOT_DIR"
say " - base_url=$BASE_URL"
say " - rebuild_app=$REBUILD_APP"
say " - run_live_checks=$RUN_LIVE_CHECKS"
say " - startup_wait_sec=$STARTUP_WAIT_SEC"
say " - startup_poll_sec=$STARTUP_POLL_SEC"
say " - telemetry_wait_sec=$TELEMETRY_WAIT_SEC"
say " - telemetry_poll_sec=$TELEMETRY_POLL_SEC"

shopt -s nullglob
compile_files=(app/relaytv_app/player.py)
compile_files+=(app/relaytv_app/qt_shell_*.py app/relaytv_app/routes/*.py tests/test_qt_shell_*.py)
shopt -u nullglob
run_cmd "$PYTHON_BIN" -m py_compile "${compile_files[@]}"

run_cmd env PYTHONPATH="$PYTHONPATH" "${pytest_cmd[@]}" -q \
  tests/test_qt_shell_*.py tests/test_qt_window_mapping.py tests/test_player_lifecycle_and_status.py

if [[ "$REBUILD_APP" == "1" ]]; then
  run_cmd docker compose up -d --build relaytv
fi

if [[ "$RUN_LIVE_CHECKS" != "1" ]]; then
  say
  say "Live checks skipped (RUN_LIVE_CHECKS=$RUN_LIVE_CHECKS)."
  exit 0
fi

run_cmd "$PYTHON_BIN" - <<'PY'
import json
import os
import sys
import time
import urllib.error
import urllib.request

base = os.environ.get("BASE_URL", "http://127.0.0.1:8787").rstrip("/")
control_delta = float(os.environ.get("CONTROL_DELTA", "1"))
startup_wait_sec = max(0.0, float(os.environ.get("STARTUP_WAIT_SEC", "20")))
startup_poll_sec = max(0.1, float(os.environ.get("STARTUP_POLL_SEC", "0.5")))
telemetry_wait_sec = max(0.0, float(os.environ.get("TELEMETRY_WAIT_SEC", "45")))
telemetry_poll_sec = max(0.1, float(os.environ.get("TELEMETRY_POLL_SEC", "0.5")))


def req(path, body=None, *, method=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {} if body is None else {"Content-Type": "application/json"}
    if method is None:
        method = "POST" if body is not None else "GET"
    token = os.environ.get("RELAYTV_API_TOKEN", "").strip()
    if method != "GET" and token:
        headers["Authorization"] = f"Bearer {token}"
    req_obj = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req_obj, timeout=8) as resp:
        return json.load(resp)


def wait_for_ready(path="/runtime/capabilities"):
    deadline = time.time() + startup_wait_sec
    last_exc = None
    while True:
        try:
            req(path)
            return
        except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
            last_exc = exc
            if time.time() >= deadline:
                raise SystemExit(f"service not ready at {base}{path}: {exc}") from exc
            time.sleep(startup_poll_sec)


def native_telemetry_ok(caps, status, fast):
    if caps.get("player_runtime_engine") != "qt_shell":
        return False, f"engine={caps.get('player_runtime_engine')!r}"
    if caps.get("native_qt_telemetry_source") != "qt_runtime":
        return False, f"source={caps.get('native_qt_telemetry_source')!r}"
    if not caps.get("native_qt_telemetry_selected"):
        return False, "selected=false"
    if not caps.get("native_qt_telemetry_available"):
        return False, "available=false"
    if status.get("playing"):
        if status.get("playback_telemetry_source") != "qt_runtime":
            return False, f"status_source={status.get('playback_telemetry_source')!r}"
        if fast.get("playback_telemetry_source") != "qt_runtime":
            return False, f"fast_source={fast.get('playback_telemetry_source')!r}"
        if not any(
            caps.get(key) is True
            for key in (
                "native_qt_mpv_runtime_playback_active",
                "native_qt_mpv_runtime_stream_loaded",
                "native_qt_mpv_runtime_playback_started",
            )
        ):
            return False, "runtime playback not active yet"
    return True, "ok"


def wait_for_native_telemetry():
    deadline = time.time() + telemetry_wait_sec
    last = None
    while True:
        caps = req("/runtime/capabilities")
        status = req("/status")
        fast = req("/playback/state")
        ok, reason = native_telemetry_ok(caps, status, fast)
        if ok:
            return caps, status, fast
        last = (caps, status, fast, reason)
        if time.time() >= deadline:
            caps, status, fast, reason = last
            raise SystemExit(
                "native Qt telemetry not ready: "
                f"{reason}; source={caps.get('native_qt_telemetry_source')!r} "
                f"selected={caps.get('native_qt_telemetry_selected')!r} "
                f"available={caps.get('native_qt_telemetry_available')!r} "
                f"status_playing={status.get('playing')!r} "
                f"fast_source={fast.get('playback_telemetry_source')!r}. "
                "If you rebuilt the container, start playback and rerun with REBUILD_APP=0."
            )
        time.sleep(telemetry_poll_sec)


wait_for_ready()
caps, status, fast = wait_for_native_telemetry()

print("runtime.player_runtime_engine", caps.get("player_runtime_engine"))
print("runtime.native_qt_telemetry_contract_version", caps.get("native_qt_telemetry_contract_version"))
print("runtime.native_qt_telemetry_source", caps.get("native_qt_telemetry_source"))
print("runtime.native_qt_telemetry_selected", caps.get("native_qt_telemetry_selected"))
print("runtime.native_qt_telemetry_available", caps.get("native_qt_telemetry_available"))
print("runtime.native_qt_telemetry_freshness", caps.get("native_qt_telemetry_freshness"))
print("runtime.native_qt_telemetry_last_control_request_id", caps.get("native_qt_telemetry_last_control_request_id"))
print("runtime.native_qt_telemetry_last_control_ok", caps.get("native_qt_telemetry_last_control_ok"))
print("runtime.native_qt_mpv_runtime_current_vo", caps.get("native_qt_mpv_runtime_current_vo"))
print("runtime.native_qt_mpv_runtime_current_ao", caps.get("native_qt_mpv_runtime_current_ao"))
print("runtime.native_qt_mpv_runtime_aid", caps.get("native_qt_mpv_runtime_aid"))
print("status.playback_telemetry_source", status.get("playback_telemetry_source"))
print("status.playback_telemetry_freshness", status.get("playback_telemetry_freshness"))
print("fast.playback_telemetry_source", fast.get("playback_telemetry_source"))
print("fast.playback_telemetry_freshness", fast.get("playback_telemetry_freshness"))
print("fast.playing", fast.get("playing"))
print("fast.position", fast.get("position"))
print("fast.duration", fast.get("duration"))
print("fast.volume", fast.get("volume"))
print("fast.mute", fast.get("mute"))
print("status.playing", status.get("playing"))
print("status.position", status.get("position"))
print("status.duration", status.get("duration"))
print("status.volume", status.get("volume"))
print("status.mute", status.get("mute"))

engine = caps.get("player_runtime_engine")
if engine != "qt_shell":
    raise SystemExit(f"expected player_runtime_engine=qt_shell, got {engine!r}")
if caps.get("native_qt_telemetry_contract_version") != "v1":
    raise SystemExit("native Qt telemetry contract version mismatch")
if caps.get("native_qt_telemetry_source") != "qt_runtime":
    raise SystemExit("native Qt telemetry source is not qt_runtime")
if not caps.get("native_qt_telemetry_selected"):
    raise SystemExit("native Qt telemetry is not selected")
if not caps.get("native_qt_telemetry_available"):
    raise SystemExit("native Qt telemetry is not available")
if status.get("playback_telemetry_source") not in ("qt_runtime", "none"):
    raise SystemExit(f"unexpected playback telemetry source: {status.get('playback_telemetry_source')!r}")
if status.get("playing") and fast.get("playback_telemetry_source") != "qt_runtime":
    raise SystemExit(f"unexpected fast playback telemetry source: {fast.get('playback_telemetry_source')!r}")

def assert_ack_response(name, resp, *, expect_action=None):
    if resp.get("ok") is not True:
        raise SystemExit(f"{name} route failed: {resp!r}")
    request_id = str(resp.get("request_id") or "")
    if not request_id.startswith("qtctl-"):
        raise SystemExit(f"{name} route missing native Qt request id: {resp!r}")
    if resp.get("ack_observed") is not True:
        raise SystemExit(f"{name} route did not observe native Qt ack: {resp!r}")
    if expect_action is not None and expect_action != str(resp.get("ack_reason") or ""):
        raise SystemExit(f"{name} route ack reason mismatch: {resp!r}")
    return request_id


def assert_runtime_ack(request_id, *, action):
    time.sleep(0.9)
    post_caps = req("/runtime/capabilities")
    print(f"post.{action}.native_qt_telemetry_last_control_action", post_caps.get("native_qt_telemetry_last_control_action"))
    print(f"post.{action}.native_qt_telemetry_last_control_request_id", post_caps.get("native_qt_telemetry_last_control_request_id"))
    print(f"post.{action}.native_qt_telemetry_last_control_ok", post_caps.get("native_qt_telemetry_last_control_ok"))
    print(f"post.{action}.native_qt_telemetry_last_control_error", post_caps.get("native_qt_telemetry_last_control_error"))
    post_req_id = str(post_caps.get("native_qt_telemetry_last_control_request_id") or "")
    if post_req_id != request_id:
        raise SystemExit(f"native Qt runtime ack mismatch after {action}: expected {request_id!r}, got {post_req_id!r}")
    if post_caps.get("native_qt_telemetry_last_control_ok") is not True:
        raise SystemExit(f"native Qt runtime ack failed after {action}: {post_caps.get('native_qt_telemetry_last_control_error')!r}")
    return post_caps


volume_resp = req("/volume", {"delta": control_delta})
print("control.volume_up", volume_resp)
volume_req_id = assert_ack_response("volume", volume_resp, expect_action="control_acknowledged")
post_caps = assert_runtime_ack(volume_req_id, action="volume")
print("post.volume.native_qt_mpv_runtime_volume", post_caps.get("native_qt_mpv_runtime_volume"))

active_for_pause = bool(status.get("playing")) and fast.get("position") is not None
if active_for_pause:
    pause_resp = req("/pause", method="POST")
    print("control.pause", pause_resp)
    pause_req_id = assert_ack_response("pause", pause_resp, expect_action="control_acknowledged")
    if pause_resp.get("paused") is not True:
        raise SystemExit(f"pause route did not report paused=true: {pause_resp!r}")
    assert_runtime_ack(pause_req_id, action="pause")

    resume_resp = req("/resume", method="POST")
    print("control.resume", resume_resp)
    resume_req_id = assert_ack_response("resume", resume_resp, expect_action="control_acknowledged")
    if resume_resp.get("paused") is not False:
        raise SystemExit(f"resume route did not report paused=false: {resume_resp!r}")
    assert_runtime_ack(resume_req_id, action="resume")
else:
    print("control.pause_resume_skipped", "playback_not_active")

req("/volume", {"delta": -control_delta})
print("validate-native-qt-telemetry: PASS")
PY
