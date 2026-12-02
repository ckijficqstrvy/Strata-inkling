#!/usr/bin/env bash
# Portable Tailscale client helper (macOS / Linux / WSL) to inspect or switch
# Scenario 1 (LM Studio Bonsai 2.5 :1234) and Scenario 2 (Strata Inkling :11435)
# on a remote Windows GPU workstation.
set -euo pipefail

WIN_LLM_HOST="${WIN_LLM_HOST:-}"
WIN_LLM_SSH="${WIN_LLM_SSH:-}"
WIN_LLM_SWITCH_PS1="${WIN_LLM_SWITCH_PS1:-G:\\AI\\Strata-inkling\\.agents\\skills\\local-llm-routing\\scripts\\switch-local-llm.ps1}"

usage() {
  cat <<'EOF'
Usage:
  WIN_LLM_HOST=<tailscale-ip-or-host> [WIN_LLM_SSH=<user>@<host>] win-llm.sh <command> [args]

Commands:
  status                      Check Scenario 1 (:1234) and Scenario 2 (:11435) over Tailscale HTTP
  bonsai [64k-q4|32k-q8] [--force]
                              Ensure Scenario 1 (ternary-bonsai-2.5-27b) is loaded cleanly on Windows
  inkling [fast|dspark] [--force]
                              Ensure Scenario 2 (Inkling-2-Mini) is loaded and ready on Windows
  stop                        Unload both models on Windows to free 100% GPU VRAM
EOF
}

require_host() {
  if [[ -z "$WIN_LLM_HOST" ]]; then
    echo "ERROR: WIN_LLM_HOST is not set (set to Windows Tailscale IP or MagicDNS hostname)." >&2
    exit 2
  fi
}

require_ssh() {
  if [[ -z "$WIN_LLM_SSH" ]]; then
    echo "ERROR: WIN_LLM_SSH is not set (e.g. export WIN_LLM_SSH=\"user@${WIN_LLM_HOST}\")." >&2
    exit 2
  fi
}

http_status() {
  require_host
  local lm_json="" gw_json=""
  lm_json="$(curl -sf --connect-timeout 3 "http://${WIN_LLM_HOST}:1234/api/v1/models" 2>/dev/null || true)"
  gw_json="$(curl -sf --connect-timeout 3 "http://${WIN_LLM_HOST}:11435/health" 2>/dev/null || true)"

  python3 - "$WIN_LLM_HOST" "$lm_json" "$gw_json" <<'PY'
import json, sys

host, lm_raw, gw_raw = sys.argv[1], sys.argv[2], sys.argv[3]
out = {
    "host": host,
    "scenario1_bonsai": {"reachable": False, "loaded": False, "endpoint": f"http://{host}:1234"},
    "scenario2_inkling": {"reachable": False, "engineReady": False, "endpoint": f"http://{host}:11435"},
}

if lm_raw:
    try:
        data = json.loads(lm_raw)
        out["scenario1_bonsai"]["reachable"] = True
        for m in data.get("models", []):
            if m.get("key") == "ternary-bonsai-2.5-27b" and m.get("loaded_instances"):
                cfg = m["loaded_instances"][0].get("config", {})
                out["scenario1_bonsai"]["loaded"] = True
                out["scenario1_bonsai"]["contextLength"] = cfg.get("context_length")
                out["scenario1_bonsai"]["parallel"] = cfg.get("parallel")
                warnings = []
                if (cfg.get("context_length") or 0) > 65536:
                    warnings.append("context_length > 65536 (likely GUI reset / VRAM spill)")
                if (cfg.get("parallel") or 1) > 1:
                    warnings.append("parallel > 1 (likely GUI reset / VRAM spill)")
                out["scenario1_bonsai"]["warnings"] = warnings
    except Exception:
        pass

if gw_raw:
    try:
        g = json.loads(gw_raw)
        state = str(g.get("model_state") or "").lower()
        out["scenario2_inkling"]["reachable"] = True
        out["scenario2_inkling"]["modelState"] = state or "unknown"
        out["scenario2_inkling"]["autoWake"] = bool(g.get("auto_wake", False))
        out["scenario2_inkling"]["engineReady"] = state in ("running", "ready", "online")
        out["scenario2_inkling"]["vramActive"] = state not in ("", "stopped", "unknown")
        out["scenario2_inkling"]["rawHealth"] = g
    except Exception:
        pass

print(json.dumps(out, indent=2, ensure_ascii=False))
PY
}

remote_switch() {
  require_ssh
  case "$WIN_LLM_SWITCH_PS1" in
    ""|*[!A-Za-z0-9_.:/\\ -]*)
      echo "ERROR: WIN_LLM_SWITCH_PS1 contains unsafe shell characters." >&2
      exit 2
      ;;
  esac
  local target="$1"
  shift || true
  local ps_args=""
  case "$target" in
    bonsai)
      local prof="${1:-64k-q4}"
      [[ "$prof" == "64k-q4" || "$prof" == "32k-q8" ]] || { echo "ERROR: invalid profile" >&2; exit 2; }
      ps_args="-Target bonsai -Profile ${prof}"
      ;;
    inkling)
      local mode="${1:-fast}"
      [[ "$mode" == "fast" || "$mode" == "dspark" ]] || { echo "ERROR: invalid mode" >&2; exit 2; }
      ps_args="-Target inkling -InklingMode ${mode}"
      ;;
    stop)
      ps_args="-Target stop"
      ;;
    *)
      echo "ERROR: invalid remote target" >&2
      exit 2
      ;;
  esac
  ssh -o BatchMode=yes -o ConnectTimeout=5 "$WIN_LLM_SSH" \
    "powershell -NoProfile -ExecutionPolicy Bypass -File \"${WIN_LLM_SWITCH_PS1}\" ${ps_args}"
}

cmd="${1:-}"
shift || true

case "$cmd" in
  status)
    http_status
    ;;
  bonsai)
    require_host
    profile="64k-q4"
    force=0
    for a in "$@"; do
      case "$a" in
        64k-q4|32k-q8) profile="$a" ;;
        --force) force=1 ;;
      esac
    done
    if [[ "$force" -eq 0 ]]; then
      st="$(http_status)"
      if python3 -c 'import json,sys; d=json.loads(sys.argv[1]); b=d["scenario1_bonsai"]; i=d["scenario2_inkling"]; sys.exit(0 if (b["loaded"] and not b.get("warnings") and not i.get("vramActive")) else 1)' "$st"; then
        echo "Scenario 1 (bonsai) is already loaded cleanly on ${WIN_LLM_HOST}:1234."
        exit 0
      fi
    fi
    remote_switch bonsai "${profile}"
    http_status
    ;;
  inkling)
    require_host
    mode="fast"
    force=0
    for a in "$@"; do
      case "$a" in
        fast|dspark) mode="$a" ;;
        --force) force=1 ;;
      esac
    done
    if [[ "$force" -eq 0 ]]; then
      st="$(http_status)"
      if python3 -c 'import json,sys; d=json.loads(sys.argv[1]); b=d["scenario1_bonsai"]; i=d["scenario2_inkling"]; sys.exit(0 if (i["reachable"] and i["engineReady"] and not b["loaded"]) else 1)' "$st"; then
        echo "Scenario 2 (inkling) is already ready on ${WIN_LLM_HOST}:11435."
        exit 0
      fi
      if [[ "$mode" == "fast" ]] && python3 -c 'import json,sys; d=json.loads(sys.argv[1]); b=d["scenario1_bonsai"]; i=d["scenario2_inkling"]; sys.exit(0 if (i["reachable"] and i.get("autoWake") and not b["loaded"]) else 1)' "$st"; then
        echo "Scenario 2 (inkling) Gateway is reachable on ${WIN_LLM_HOST}:11435 with auto_wake=true and Bonsai is unloaded; direct API calls will wake Inkling automatically (~8.6s) with no SSH required."
        exit 0
      fi
    fi
    remote_switch inkling "${mode}"
    http_status
    ;;
  stop)
    remote_switch stop
    ;;
  *)
    usage
    exit 1
    ;;
esac
