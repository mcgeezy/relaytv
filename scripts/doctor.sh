#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

say() { printf "\n\033[1m%s\033[0m\n" "$*"; }
kv() { printf "  %-24s %s\n" "$1" "$2"; }

say "RelayTV doctor"
kv "Date (UTC):" "$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
kv "Kernel:" "$(uname -srmo 2>/dev/null || true)"
kv "Arch:" "$(uname -m)"
kv "User:" "$(id -un) (uid=$(id -u), gid=$(id -g))"
kv "Session type:" "${XDG_SESSION_TYPE:-unknown}"
kv "DISPLAY:" "${DISPLAY:-<unset>}"

# Show GDM Wayland/X11 config hints when present (Ubuntu/Debian GNOME common case)
if command -v dpkg-query >/dev/null 2>&1; then
  if dpkg-query -W -f='${Status}' gdm3 2>/dev/null | grep -q "install ok installed"; then
    if [[ -f /etc/gdm3/custom.conf ]]; then
      wl_line="$(grep -E '^[[:space:]]*WaylandEnable=' /etc/gdm3/custom.conf 2>/dev/null | tail -n 1 || true)"
      say "GDM (X11/Wayland)"
      if [[ -n "$wl_line" ]]; then
        echo "  /etc/gdm3/custom.conf: $wl_line"
      else
        echo "  /etc/gdm3/custom.conf: WaylandEnable not set (default behavior applies)"
      fi
    fi
  fi
fi


SESSION="${XDG_SESSION_TYPE:-unknown}"
if [[ "$SESSION" == "wayland" ]]; then
  say "Overlay status"
  echo "  Wayland session detected — the host X11 overlay fallback is disabled under Wayland."
  echo "  Native Qt overlay/toast remains the primary path."
  echo "  Ubuntu/Debian GNOME: choose \"*on Xorg\" at login (gear icon), or disable Wayland in GDM."
fi


is_secret_env_key() {
  local key_uc
  key_uc="$(printf '%s' "$1" | tr '[:lower:]' '[:upper:]')"
  case "$key_uc" in
    *_FILE|*_PATH|*_DIR|*_ENABLED|*_MODE) return 1 ;;
  esac
  [[ "$key_uc" =~ (^|_)(TOKEN|KEY|PASSWORD|PASSWD|SECRET)($|_) ]]
}

print_redacted_env() {
  local file="$1" line prefix key rhs
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    if [[ "$line" =~ ^([[:space:]]*(export[[:space:]]+)?)([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      prefix="${BASH_REMATCH[1]}"
      key="${BASH_REMATCH[3]}"
      rhs="${BASH_REMATCH[4]}"
      if is_secret_env_key "$key" && [[ ! "$rhs" =~ ^[[:space:]]*(\"\"|\'\')?[[:space:]]*(#.*)?$ ]]; then
        printf "  %s%s=<redacted>\n" "$prefix" "$key"
        continue
      fi
    fi
    printf "  %s\n" "$line"
  done < "$file"
}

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

read_configured_port() {
  local port="${RELAYTV_PORT:-}" line matched_key raw
  if [[ -z "$port" && -f .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%$'\r'}"
      if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?(RELAYTV_PORT|PORT)=(.*)$ ]]; then
        matched_key="${BASH_REMATCH[2]}"
        raw="$(parse_dotenv_scalar "$line")"
        if [[ "$matched_key" == "RELAYTV_PORT" || -z "$port" ]]; then
          port="$raw"
        fi
      fi
    done < .env
  fi
  if [[ ! "$port" =~ ^[0-9]+$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); then
    port="8787"
  fi
  printf '%d\n' "$((10#$port))"
}

read_env_scalar() {
  local target_key="$1" val="" line
  if [[ -n "${!target_key:-}" ]]; then
    printf '%s' "${!target_key}"
    return 0
  fi
  if [[ -f .env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%$'\r'}"
      if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] && [[ "${BASH_REMATCH[2]}" == "$target_key" ]]; then
        val="$(parse_dotenv_scalar "$line")"
      fi
    done < .env
  fi
  printf '%s' "$val"
}

map_pci_vendor() {
  local raw
  raw="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
  case "$raw" in
    0x8086) printf "Intel (0x8086)" ;;
    0x1002) printf "AMD (0x1002)" ;;
    0x10de) printf "NVIDIA (0x10de)" ;;
    *) printf "%s" "$raw" ;;
  esac
}

CONTAINER_NAME="${CONTAINER_NAME:-relaytv}"

if [[ -f .env ]]; then
  say ".env"
  if command -v stat >/dev/null 2>&1; then
    env_mode="$(stat -c '%a' .env 2>/dev/null || true)"
    if [[ -n "$env_mode" && "$env_mode" != "600" ]]; then
      echo "  WARN: .env mode is ${env_mode} (expected 600)"
    fi
  fi
  print_redacted_env .env
else
  say ".env"
  echo "  (missing) — run ./scripts/install.sh"
fi

say "Host devices"
host_model=""
for model_path in /proc/device-tree/model /sys/firmware/devicetree/base/model; do
  if [[ -r "$model_path" ]]; then
    host_model="$(tr -d '\0\r\n' < "$model_path" 2>/dev/null || true)"
    [[ -n "$host_model" ]] && break
  fi
done
if [[ -n "$host_model" ]]; then
  kv "Host model:" "$host_model"
fi

drm_vendors=""
for vf in /sys/class/drm/renderD*/device/vendor /sys/class/drm/card*/device/vendor; do
  if [[ -r "$vf" ]]; then
    raw_vendor="$(tr -d '[:space:]' < "$vf" 2>/dev/null || true)"
    if [[ -n "$raw_vendor" ]]; then
      mapped_vendor="$(map_pci_vendor "$raw_vendor")"
      case ",$drm_vendors," in
        *,"$mapped_vendor",*) ;;
        *) drm_vendors="${drm_vendors:+${drm_vendors}, }${mapped_vendor}" ;;
      esac
    fi
  fi
done
kv "DRM GPU vendor(s):" "${drm_vendors:-none detected}"

for p in /dev/dri /dev/dri/renderD* /dev/snd /dev/cec0 /sys/class/drm /dev/tty0; do
  if [[ -e "$p" ]]; then
    kv "$p" "✓ present"
  else
    kv "$p" "- missing"
  fi
done

arch_name="$(uname -m)"
if [[ "$arch_name" == "aarch64" || "$arch_name" == arm* || "${host_model,,}" == *raspberry*pi* ]]; then
  for p in /dev/video10 /dev/video19 /dev/dma_heap; do
    if [[ -e "$p" ]]; then
      kv "$p" "✓ present"
    else
      kv "$p" "- missing"
    fi
  done
fi

say "Docker"
DOCKER_CMD=(docker)
if command -v docker >/dev/null 2>&1; then
  kv "docker:" "$(docker --version 2>/dev/null || true)"
  if ! docker info >/dev/null 2>&1; then
    docker_info_err="$(docker info 2>&1 || true)"
    if [[ "${docker_info_err,,}" == *"permission denied"* ]] && command -v sudo >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
      DOCKER_CMD=(sudo -n docker)
      kv "docker access:" "via sudo -n docker"
    fi
  fi
else
  kv "docker:" "NOT FOUND"
fi
if command -v docker >/dev/null 2>&1; then
  if "${DOCKER_CMD[@]}" compose version >/dev/null 2>&1; then
    kv "docker compose:" "$("${DOCKER_CMD[@]}" compose version 2>/dev/null | head -n 1)"
  else
    kv "docker compose:" "NOT FOUND (use docker-compose v1 or install plugin)"
  fi
fi

say "Compose config sanity"
if command -v docker >/dev/null 2>&1 && "${DOCKER_CMD[@]}" compose version >/dev/null 2>&1; then
  if "${DOCKER_CMD[@]}" compose config >/dev/null 2>&1; then
    echo "  ✓ docker compose config OK"
  else
    echo "  ✗ docker compose config FAILED"
    "${DOCKER_CMD[@]}" compose config >/dev/null || true
  fi
else
  echo "  (skipped)"
fi

say "Container status"
if command -v docker >/dev/null 2>&1; then
  "${DOCKER_CMD[@]}" ps --filter "name=relaytv" --format "  {{.Names}}\t{{.Status}}\t{{.Ports}}" || true
else
  echo "  (docker not installed)"
fi

say "Container VAAPI"
for render_node in /dev/dri/renderD*; do
  if [[ ! -e "$render_node" ]] || ! command -v docker >/dev/null 2>&1; then
    kv "VAAPI ($CONTAINER_NAME):" "skipped (no render node or Docker)"
    break
  fi
  vendor_file="/sys/class/drm/${render_node##*/}/device/vendor"
  if [[ -r "$vendor_file" && "$(cat "$vendor_file")" == 0x10de ]]; then
    kv "$render_node" "NVIDIA (see NVDEC results below)"
    continue
  fi
  kv "Render node:" "$render_node"
  if "${DOCKER_CMD[@]}" inspect -f '{{.State.Running}}' "${CONTAINER_NAME}" 2>/dev/null | grep -qx 'true'; then
    vainfo_rc=0
    vainfo_out="$("${DOCKER_CMD[@]}" exec "${CONTAINER_NAME}" vainfo --display drm --device "$render_node" 2>&1)" || vainfo_rc=$?
    driver_line="$(printf '%s\n' "$vainfo_out" | grep -iE 'Driver version:|Trying to open' | tail -n 1 || true)"
    if (( vainfo_rc == 0 )) || printf '%s\n' "$vainfo_out" | grep -qE 'VAProfile|Driver version:'; then
      kv "VAAPI (${CONTAINER_NAME}):" "ok (${driver_line:-vainfo succeeded})"
    elif (( vainfo_rc == 127 )) || printf '%s\n' "$vainfo_out" | grep -qiE 'executable file not found|vainfo: not found'; then
      kv "VAAPI (${CONTAINER_NAME}):" "skipped (vainfo not installed in container)"
    else
      first_err="$(printf '%s\n' "$vainfo_out" | grep -v '^[[:space:]]*$' | head -n 1 || true)"
      kv "VAAPI (${CONTAINER_NAME}):" "warn (${first_err:-vainfo exited ${vainfo_rc}})"
    fi
  else
    kv "VAAPI (${CONTAINER_NAME}):" "skipped (container ${CONTAINER_NAME} not running)"
  fi
done

port="$(read_configured_port)"
say "HTTP health checks"
if command -v curl >/dev/null 2>&1; then
  base="${RELAYTV_BASE:-http://127.0.0.1:${port}}"
  for ep in /health /status /ui /x11/overlay; do
    code="$(curl -s -o /dev/null -w "%{http_code}" "$base$ep" || true)"
    kv "$base$ep" "$code"
  done
else
  echo "  curl not installed; skipping HTTP checks"
fi

say "Runtime capabilities"
if command -v curl >/dev/null 2>&1; then
  base="${RELAYTV_BASE:-http://127.0.0.1:${port}}"
  api_token="$(read_env_scalar RELAYTV_API_TOKEN)"
  caps_json=""
  caps_rc=0
  if [[ -n "$api_token" ]]; then
    caps_token_clean="${api_token//$'\r'/}"
    caps_token_clean="${caps_token_clean//$'\n'/}"
    caps_token_escaped="${caps_token_clean//\\/\\\\}"
    caps_token_escaped="${caps_token_escaped//\"/\\\"}"
    caps_json="$(
      printf 'header = "Authorization: Bearer %s"\n' "$caps_token_escaped" \
        | curl -fsS --max-time 3 -K - "${base}/runtime/capabilities" 2>/dev/null
    )" || caps_rc=$?
    unset caps_token_clean caps_token_escaped
  else
    caps_json="$(curl -fsS --max-time 3 "${base}/runtime/capabilities" 2>/dev/null)" || caps_rc=$?
  fi
  if (( caps_rc == 0 )) && [[ -n "$caps_json" ]]; then
    if command -v python3 >/dev/null 2>&1; then
      caps_summary="$(
        CAPS_JSON="$caps_json" python3 - <<'PYEOF' 2>/dev/null || true
import json, os, sys
try:
    data = json.loads(os.environ.get("CAPS_JSON", ""))
except Exception:
    sys.exit(1)
vp = data.get("video_profile") if isinstance(data.get("video_profile"), dict) else {}
def pick(*vals):
    for v in vals:
        if v is not None and v != "":
            return v
    return "unknown"
print("decode_profile=" + str(pick(data.get("decode_profile"), vp.get("decode_profile"))))
hw = vp.get("hardware_decode") or {}
if hw:
    print("hardware_decode=" + str(hw.get("backend") or "-") + " " + str(hw.get("status") or "unknown")
          + (" (cached)" if hw.get("cached") else ""))
    codecs = hw.get("codecs") or {}
    if codecs:
        print("verified_codecs=" + (", ".join(k for k, v in codecs.items() if v is True) or "none"))
        if any(v is False for v in codecs.values()):
            print("unverified_codecs=" + ", ".join(k for k, v in codecs.items() if v is False))
    if hw.get("status") in ("failed", "unavailable"):
        if vp.get("gpu_vendor") == "nvidia":
            print("driver_check=Check nvidia-smi, NVIDIA Container Toolkit or CDI, and container video capability.")
        elif vp.get("gpu_vendor") in ("intel", "amd"):
            print("driver_check=Check /dev/dri/renderD* permissions and container vainfo output.")
print("av1_allowed=" + str(pick(data.get("av1_allowed"), vp.get("av1_allowed"))))
print("av1_hwdec=" + str(pick(data.get("av1_hwdec"), vp.get("av1_hwdec"))))
print("hwdec_current=" + str(pick(data.get("hwdec_current"), data.get("mpv_hwdec_current"), vp.get("hwdec_current"))))
PYEOF
      )"
    else
      caps_summary=""
    fi
    if [[ -n "$caps_summary" ]]; then
      while IFS='=' read -r ck cv; do
        [[ -n "$ck" ]] && kv "${ck}:" "$cv"
      done <<<"$caps_summary"
    else
      kv "/runtime/capabilities:" "ok (parse unavailable)"
    fi
  else
    kv "/runtime/capabilities:" "unavailable (endpoint unreachable or unauthorized)"
  fi
  unset api_token curl_auth_args
else
  echo "  curl not installed; skipping runtime capabilities check"
fi

say "Overlay runtime hints"
if [[ "${XDG_SESSION_TYPE:-}" == "x11" ]]; then
  echo "  X11 session detected."
  echo "  Host X11 overlay fallback is available if explicitly enabled (RELAYTV_X11_OVERLAY=1):"
  echo "    - Host overlay app: python3 app/relaytv_app/overlay_app.py --url http://127.0.0.1:${port}/x11/overlay"
  echo "    - In-container overlay requires X11 socket + Xauthority passthrough."
else
  echo "  Not an X11 session. Host X11 overlay fallback will not be active."
fi

echo
echo "Done."
