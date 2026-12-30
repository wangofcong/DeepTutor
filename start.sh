#!/usr/bin/env bash
# One-click lifecycle script for the local DeepTutor development checkout.
#
# Usage:
#   ./start.sh [start]   # start dependencies and DeepTutor in the background
#   ./start.sh restart   # restart DeepTutor and ensure dependencies are running
#   ./start.sh stop      # stop DeepTutor and the local SearXNG container
#
# The browser is NOT opened by default. Pass --browser to open it after startup.

set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

log() { printf '[DeepTutor] %s\n' "$*"; }
warn() { printf '[DeepTutor] WARN: %s\n' "$*" >&2; }

usage() {
  cat <<'EOF'
用法: ./start.sh [start|restart|stop] [选项]

命令:
  start      启动 Ollama、SearXNG、SenseVoice 和 DeepTutor（默认命令）
  restart    重启 DeepTutor（并确保 Ollama、SearXNG、SenseVoice 处于运行状态）
  stop       停止 DeepTutor、本地 SearXNG 和 SenseVoice 容器

选项:
  --dev            使用前端开发模式
  --browser        启动完成后打开浏览器（默认不打开）
  --no-browser     不打开浏览器（默认行为，保留以兼容旧用法）
  --detach         后台运行（默认行为，保留以兼容旧用法）
  -h, --help       显示本帮助
EOF
}

ACTION="start"
DEV=0
OPEN_BROWSER=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    start|restart|stop)
      ACTION="$1"
      ;;
    --dev)
      DEV=1
      ;;
    --browser|--open-browser)
      OPEN_BROWSER=1
      ;;
    --no-browser)
      OPEN_BROWSER=0
      ;;
    --detach)
      # Always detached so stop/restart work from any terminal.
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[DeepTutor] ERROR: 未知参数: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

# Pick the source-checkout CLI first, then fall back to an installed command.
if [[ -x "$ROOT/.venv/bin/deeptutor" ]]; then
  DEEPTUTOR=("$ROOT/.venv/bin/deeptutor")
elif [[ -x "$ROOT/.venv/bin/python" ]]; then
  DEEPTUTOR=("$ROOT/.venv/bin/python" -m deeptutor_cli.main)
elif command -v deeptutor >/dev/null 2>&1; then
  DEEPTUTOR=(deeptutor)
else
  echo "[DeepTutor] ERROR: 找不到 deeptutor CLI。请先创建 .venv 并安装项目依赖。" >&2
  exit 1
fi

PYTHON_BIN="$ROOT/.venv/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3 || true)"
fi

mkdir -p "$ROOT/data/user/runtime"
STATE_FILE="$ROOT/data/user/runtime/launcher.json"
LOG_FILE="$ROOT/data/user/runtime/launcher.log"

wait_for_http() {
  local url="$1" tries="${2:-30}" i
  for ((i = 0; i < tries; i++)); do
    if curl -sS --max-time 1 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  return 1
}

show_gpu_status() {
  if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
    local gpu
    gpu="$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 1)"
    log "GPU 可用: ${gpu:-NVIDIA GPU}"
  else
    warn "nvidia-smi 不可用，Ollama 将使用 CPU 运行（语音合成会较慢）。"
  fi
}

start_ollama() {
  if wait_for_http "http://127.0.0.1:11434/api/tags" 1; then
    log "Ollama 已在运行。"
    return 0
  fi

  log "启动 Ollama..."
  if command -v systemctl >/dev/null 2>&1 \
    && systemctl --user list-unit-files 2>/dev/null | grep -q '^ollama\.service'; then
    systemctl --user start ollama >/dev/null 2>&1 || true
  fi

  if ! wait_for_http "http://127.0.0.1:11434/api/tags" 3; then
    if command -v ollama >/dev/null 2>&1; then
      nohup ollama serve >"$ROOT/data/user/runtime/ollama.log" 2>&1 &
    else
      warn "找不到 ollama 命令；本地语音/embedding 可能不可用。"
    fi
  fi

  if wait_for_http "http://127.0.0.1:11434/api/tags" 30; then
    log "Ollama 已就绪。"
  else
    warn "Ollama 未在 30 秒内就绪，请检查 data/user/runtime/ollama.log。"
  fi
}

start_searxng() {
  if ! command -v docker >/dev/null 2>&1 \
    || ! docker container inspect deeptutor-searxng >/dev/null 2>&1; then
    return 0
  fi

  local running
  running="$(docker inspect -f '{{.State.Running}}' deeptutor-searxng 2>/dev/null || true)"
  if [[ "$running" != "true" ]]; then
    log "启动 SearXNG 容器 (deeptutor-searxng)..."
    docker start deeptutor-searxng >/dev/null || warn "SearXNG 容器启动失败。"
  fi

  if wait_for_http "http://127.0.0.1:8888/" 20; then
    log "SearXNG 已就绪 (http://127.0.0.1:8888)。"
  else
    warn "SearXNG 未在 20 秒内响应 (http://127.0.0.1:8888)。"
  fi
}

start_sensevoice() {
  if ! command -v docker >/dev/null 2>&1 \
    || ! docker container inspect deeptutor-sensevoice >/dev/null 2>&1; then
    return 0
  fi

  local running
  running="$(docker inspect -f '{{.State.Running}}' deeptutor-sensevoice 2>/dev/null || true)"
  if [[ "$running" != "true" ]]; then
    log "启动 SenseVoice 语音识别容器 (deeptutor-sensevoice)..."
    docker start deeptutor-sensevoice >/dev/null || warn "SenseVoice 容器启动失败。"
  fi

  if wait_for_http "http://127.0.0.1:8002/v1/models" 30; then
    log "SenseVoice 已就绪 (http://127.0.0.1:8002)。"
  else
    warn "SenseVoice 未在 30 秒内响应 (http://127.0.0.1:8002)。"
  fi
}

stop_searxng() {
  if ! command -v docker >/dev/null 2>&1 \
    || ! docker container inspect deeptutor-searxng >/dev/null 2>&1; then
    return 0
  fi

  local running
  running="$(docker inspect -f '{{.State.Running}}' deeptutor-searxng 2>/dev/null || true)"
  if [[ "$running" == "true" ]]; then
    log "停止 SearXNG 容器 (deeptutor-searxng)..."
    docker stop deeptutor-searxng >/dev/null || warn "SearXNG 容器停止失败。"
    log "SearXNG 已停止。"
  fi
}

stop_sensevoice() {
  if ! command -v docker >/dev/null 2>&1 \
    || ! docker container inspect deeptutor-sensevoice >/dev/null 2>&1; then
    return 0
  fi

  local running
  running="$(docker inspect -f '{{.State.Running}}' deeptutor-sensevoice 2>/dev/null || true)"
  if [[ "$running" == "true" ]]; then
    log "停止 SenseVoice 容器 (deeptutor-sensevoice)..."
    docker stop deeptutor-sensevoice >/dev/null || warn "SenseVoice 容器停止失败。"
    log "SenseVoice 已停止。"
  fi
}

stop_deeptutor() {
  log "停止 DeepTutor..."
  if "${DEEPTUTOR[@]}" stop --home "$ROOT"; then
    log "DeepTutor 已停止。"
  else
    log "DeepTutor 未在运行。"
  fi
}

wait_deeptutor_ready() {
  local timeout="${1:-180}"
  local deadline=$((SECONDS + timeout))

  while (( SECONDS < deadline )); do
    if [[ -f "$STATE_FILE" ]] && "$PYTHON_BIN" - "$STATE_FILE" <<'PY'
import json, os, sys
try:
    state = json.loads(open(sys.argv[1], encoding="utf-8").read())
    pid = state.get("pid")
    if state.get("status") == "ready" and isinstance(pid, int):
        os.kill(pid, 0)
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
    then
      "$PYTHON_BIN" - "$STATE_FILE" <<'PY'
import json, sys
state = json.load(open(sys.argv[1], encoding="utf-8"))
print(
    "[DeepTutor] 已就绪: 前端 {frontend}  后端 http://127.0.0.1:{backend}".format(
        frontend=state.get("frontend_url", "http://localhost:3782"),
        backend=state.get("backend_port", 8001),
    )
)
PY
      log "日志: $LOG_FILE"
      return 0
    fi
    sleep 2
  done

  warn "DeepTutor 未在 ${timeout} 秒内就绪，最近日志如下："
  tail -n 25 "$LOG_FILE" 2>/dev/null || true
  return 1
}

running_launcher_mode() {
  [[ -f "$STATE_FILE" ]] || return 0
  "$PYTHON_BIN" - "$STATE_FILE" <<'PY' 2>/dev/null || true
import json, os, sys
try:
    state = json.loads(open(sys.argv[1], encoding="utf-8").read())
    pid = state.get("pid")
    if isinstance(pid, int):
        os.kill(pid, 0)
        print("dev" if state.get("dev") else "prod")
except Exception:
    pass
PY
}

start_deeptutor() {
  local desired_mode="prod"
  if (( DEV )); then
    desired_mode="dev"
  fi

  local current_mode
  current_mode="$(running_launcher_mode)"
  if [[ -n "$current_mode" && "$current_mode" != "$desired_mode" ]]; then
    log "当前以 ${current_mode} 模式运行，切换为 ${desired_mode} 模式..."
    stop_deeptutor
  fi

  local args=(start --home "$ROOT" --detach)
  if (( DEV )); then
    args+=(--dev)
  fi
  if (( OPEN_BROWSER )); then
    args+=(--open-browser)
  else
    args+=(--no-browser)
  fi

  log "启动 DeepTutor (home: $ROOT)..."
  "${DEEPTUTOR[@]}" "${args[@]}"
  wait_deeptutor_ready
}

case "$ACTION" in
  start)
    show_gpu_status
    start_ollama
    start_searxng
    start_sensevoice
    start_deeptutor
    ;;
  stop)
    stop_deeptutor
    stop_searxng
    stop_sensevoice
    ;;
  restart)
    stop_deeptutor
    show_gpu_status
    start_ollama
    start_searxng
    start_sensevoice
    start_deeptutor
    ;;
esac
