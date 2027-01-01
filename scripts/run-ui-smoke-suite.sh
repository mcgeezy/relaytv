#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Hermetic browser smoke runner: starts two throwaway RelayTV servers (the
# second is the receiving peer for the send-to-device smoke) on free local
# ports with temp state dirs, runs every Playwright smoke script, cleans up.
#
# Needs: python with the project deps, node + the `playwright` package with
# chromium installed. Override PYTHON, NODE_PATH, SMOKE_ONLY (space-separated
# script names, e.g. "core-ui-smoke") and SMOKE_RETRIES (default 1) as needed.
# Set SMOKE_SHARED_BROWSER=0 to launch Chromium separately for each script.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
TMP="$(mktemp -d)"
PIDS=()

cleanup() {
  for pid in "${PIDS[@]:-}"; do
    [ -n "$pid" ] && kill "$pid" 2>/dev/null
  done
  wait 2>/dev/null
  rm -rf "$TMP"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

free_port() {
  "$PYTHON" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'
}

# Without mpv the server would otherwise retry starting it for every queued
# item (churning the queue and delaying API calls), so start with a closed
# session. Enable IPTV and seed the fixture the iptv smoke expects: three
# channels in a "RelayTV UI smoke" source.
prepare_server() {
  local base="$1" json=(-H 'Content-Type: application/json')
  curl -fsS -X POST "${json[@]}" -d '{}' "$base/close" >/dev/null || return 1
  curl -fsS -X POST "${json[@]}" -d '{"iptv_enabled":true}' "$base/settings" >/dev/null \
    || { echo "failed to enable IPTV" >&2; return 1; }
  curl -fsS -X POST "${json[@]}" "$base/iptv/sources" \
    -d '{"name":"RelayTV UI smoke","refresh_now":true,"content":"#EXTM3U\n#EXTINF:-1 group-title=\"News\",Smoke News\nhttps://example.com/smoke-news.m3u8\n#EXTINF:-1 group-title=\"Music\",Smoke Music\nhttps://example.com/smoke-music.m3u8\n#EXTINF:-1 group-title=\"Sports\",Smoke Sports\nhttps://example.com/smoke-sports.m3u8\n"}' \
    >/dev/null || { echo "failed to seed the IPTV fixture" >&2; return 1; }
}

start_server() { # name port [extra env as KEY=VAL...]
  local name="$1" port="$2"; shift 2
  mkdir -p "$TMP/$name"
  (
    cd "$ROOT/app" || exit 1
    exec env "$@" \
      PYTHONPATH="$ROOT/app" \
      RELAYTV_STATE_DIR="$TMP/$name" \
      RELAYTV_THUMB_DIR="$TMP/$name/thumbs" \
      RELAYTV_UPLOADS_DIR="$TMP/$name/uploads" \
      RELAYTV_SNAPSHOT_DIR="$TMP/$name/snapshots" \
      RELAYTV_IPTV_DB_PATH="$TMP/$name/iptv.sqlite3" \
      DISPLAY="" \
      WAYLAND_DISPLAY="" \
      XDG_SESSION_TYPE="x11" \
      RELAYTV_HOST_SESSION_TYPE="x11" \
      RELAYTV_MDNS_ENABLED=0 \
      RELAYTV_CEC_ENABLED=0 \
      RELAYTV_IDLE_DASHBOARD_ENABLED=0 \
      RELAYTV_IDLE_NOTIFICATIONS_ENABLED=0 \
      RELAYTV_YTDLP_AUTO_UPDATE=0 \
      "$PYTHON" -m uvicorn relaytv_app.main:app --host 127.0.0.1 --port "$port" \
        --log-level warning >"$TMP/$name.log" 2>&1
  ) &
  PIDS+=("$!")
  for _ in $(seq 1 120); do
    if curl -fsS "http://127.0.0.1:$port/health" >/dev/null 2>&1; then
      prepare_server "http://127.0.0.1:$port"
      return $?
    fi
    sleep 0.5
  done
  echo "server $name failed to become healthy; log:" >&2
  cat "$TMP/$name.log" >&2
  return 1
}

PORT="$(free_port)"
PEER_PORT="$(free_port)"
start_server main "$PORT" || exit 1
start_server peer "$PEER_PORT" || exit 1
BASE="http://127.0.0.1:$PORT"
PEER="http://127.0.0.1:$PEER_PORT"
# Some flows (peer sends, queue clears) reopen the session, after which the
# autoplay worker tries to start the missing mpv for queued items. Keep both
# servers closed for the whole run; /close is a no-op on an idle session.
(
  while true; do
    curl -fsS -m 2 -X POST -H 'Content-Type: application/json' -d '{}' "$BASE/close" >/dev/null 2>&1
    curl -fsS -m 2 -X POST -H 'Content-Type: application/json' -d '{}' "$PEER/close" >/dev/null 2>&1
    sleep 0.3
  done
) &
PIDS+=("$!")
echo "main=$BASE peer=$PEER"

# Each script connects with its own contexts. Closing a connected browser
# disconnects that client, leaving the server alive until the EXIT trap.
unset WS  # The harness otherwise inherits a remote endpoint on local fallback.
WS_ENDPOINT=""
if [[ "${SMOKE_SHARED_BROWSER:-1}" == 1 ]]; then
  node - "$ROOT/scripts" <<'JS' >"$TMP/browser.ws" &
// Resolve from the same directory as the smoke clients, even for node stdin.
const { chromium } = require(require.resolve('playwright', { paths: [process.argv[2]] }));
chromium.launchServer({ headless: true, host: '127.0.0.1' }).then((server) => {
  server.once('close', () => process.exit(0));
  process.once('SIGTERM', () => server.close());
  console.log(server.wsEndpoint());
}).catch((error) => {
  console.error(error);
  process.exit(1);
});
JS
  browser_pid=$!
  PIDS+=("$browser_pid")
  for _ in {1..300}; do
    if [[ -s "$TMP/browser.ws" ]] && read -r WS_ENDPOINT <"$TMP/browser.ws"; then break; fi
    kill -0 "$browser_pid" 2>/dev/null || break
    sleep 0.1
  done
  if [[ -z "$WS_ENDPOINT" ]]; then
    echo "Shared Chromium unavailable, falling back to local launches" >&2
    kill "$browser_pid" 2>/dev/null || true
  fi
fi

# Chromium can exit before its Node launcher does. Check the loopback listener
# as well as the PID before every attempt, including retries.
shared_browser_alive() {
  kill -0 "$browser_pid" 2>/dev/null &&
    curl -s --noproxy '*' --max-time 1 -o /dev/null "${WS_ENDPOINT/ws:/http:}"
}

# jellyfin/plex drive a real media-server catalog (libraries, posters, detail
# pages) that an empty hermetic server cannot provide, so they only run when
# the operator opts in with SMOKE_MEDIA_SERVERS=1 (after configuring the
# hermetic servers for a real media server). Otherwise they are reported as
# skipped rather than silently dropped.
LIVE_ONLY=" jellyfin-ui-smoke plex-ui-smoke "
SCRIPTS=(${SMOKE_ONLY:-core-ui-smoke tv-surfaces-smoke jellyfin-ui-smoke plex-ui-smoke iptv-ui-smoke catalog-pagination-smoke seerr-ui-smoke playlist-ui-smoke peers-ui-smoke})
FAILED=()
SKIPPED=()
START=$(date +%s)
for name in "${SCRIPTS[@]}"; do
  if [[ "$LIVE_ONLY" == *" $name "* && "${SMOKE_MEDIA_SERVERS:-0}" != "1" ]]; then
    echo "=== $name"
    echo "--- $name SKIPPED (needs a live Jellyfin/Plex catalog; set SMOKE_MEDIA_SERVERS=1 to run)"
    SKIPPED+=("$name")
    continue
  fi
  args=("--base=$BASE")
  [ "$name" = "peers-ui-smoke" ] && args+=("--peer=$PEER")
  echo "=== $name"
  t0=$(date +%s)
  ok=0
  for attempt in $(seq 0 "${SMOKE_RETRIES:-1}"); do
    if [[ -n "$WS_ENDPOINT" ]] && ! shared_browser_alive; then
      echo "Shared Chromium stopped, falling back to local launches" >&2
      WS_ENDPOINT=""
    fi
    if [[ -n "$WS_ENDPOINT" ]]; then
      browser_arg="--ws=$WS_ENDPOINT"
    elif [[ "$name" == "plex-ui-smoke" ]]; then
      browser_arg="--ws=launch"
    else
      browser_arg="--local=1"
    fi
    if node "$ROOT/scripts/$name.js" "${args[@]}" "$browser_arg"; then ok=1; break; fi
    [ "$attempt" -lt "${SMOKE_RETRIES:-1}" ] && echo "--- $name failed on attempt $((attempt + 1)); retrying once (set SMOKE_RETRIES=0 to disable)" >&2
  done
  if [ "$ok" = 1 ]; then
    echo "--- $name ok ($(( $(date +%s) - t0 ))s)"
  else
    echo "--- $name FAILED" >&2
    FAILED+=("$name")
  fi
done
echo "suite finished in $(( $(date +%s) - START ))s"
[ "${#SKIPPED[@]}" -gt 0 ] && echo "skipped: ${SKIPPED[*]}"
if [ "${#FAILED[@]}" -gt 0 ]; then
  echo "FAILED: ${FAILED[*]}" >&2
  echo "--- main server log tail" >&2; tail -n 30 "$TMP/main.log" >&2
  exit 1
fi
