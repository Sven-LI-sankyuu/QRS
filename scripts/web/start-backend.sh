#!/usr/bin/env bash

# 显式准备锁定环境，常规启动只运行已经验证的 API。

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
WEB_SERVICE=backend
source "${SCRIPT_DIR}/web-start-common.sh"
web_select_paths "$PROJECT_ROOT" "${1:-start}"

API_HOST="${QRS_BACKEND_HOST:-127.0.0.1}"
API_PORT="${QRS_BACKEND_PORT:-18999}"
STARTUP_TIMEOUT="${QRS_BACKEND_STARTUP_TIMEOUT:-120}"
API_RELOAD="${QRS_BACKEND_RELOAD:-0}"
API_LOG="${QRS_RUNTIME_ROOT}/logs/backend.log"
PREPARED="${QRS_RUNTIME_ROOT}/web-prepared"
API_PID=

backend_dependencies() {
  [[ -x .venv/bin/python && -x .venv/bin/qrs && -f .venv/pyvenv.cfg ]] ||
    web_fail "后端依赖缺失，请运行 scripts/web/start-backend.sh prepare"
  {
    .venv/bin/python - <<'PY' || return 1
"""标识已安装 Python 及其运行依赖，避免只凭虚拟环境目录判断。"""
from importlib.metadata import distributions
import sys

if sys.version_info[:2] != (3, 13):
    raise SystemExit("人工配置的 Python 环境必须使用 3.13")
print(sys.version)
for name, version in sorted((str(project.metadata["Name"]), project.version) for project in distributions()):
    print(name, version)
PY
    sha256sum pyproject.toml uv.lock .venv/pyvenv.cfg .venv/bin/qrs
  } | sha256sum | cut -d' ' -f1
}

backend_release() {
  { backend_dependencies && web_tree_hashes src; } | sha256sum | cut -d' ' -f1
}

prepare_backend() {
  mkdir -p "${PREPARED}"
  (
    flock 9
    web_sync_backend "$PROJECT_ROOT"
    fingerprint_stamp write_web_stamp "${PREPARED}/backend-dependencies" "scripts/web/start-backend.sh prepare" backend_dependencies
    fingerprint_stamp write_web_stamp "${PREPARED}/backend-production" "scripts/web/start-backend.sh prepare" backend_release
  ) 9>"${PREPARED}/backend.lock"
}

cleanup_backend() {
  stop_web_children "${API_PID}"
}

main() {
  cd "${PROJECT_ROOT}/backend"
  case "${1:-start}" in
    prepare) prepare_backend; return ;;
    start) ;;
    *) web_fail "用法：scripts/web/start-backend.sh [prepare|start]" ;;
  esac
  [[ "${API_RELOAD}" == 0 || "${API_RELOAD}" == 1 ]] || web_fail "QRS_BACKEND_RELOAD 必须为 0 或 1"
  [[ "${STARTUP_TIMEOUT}" =~ ^[1-9][0-9]*$ ]] || web_fail "启动超时必须是正整数秒"
  validate_web_port "${API_PORT}"
  fingerprint_stamp check_web_stamp "${PREPARED}/backend-dependencies" "scripts/web/start-backend.sh prepare" backend_dependencies
  local reload_flag=--no-reload
  if [[ "${API_RELOAD}" == 1 ]]; then
    reload_flag=--reload
  else
    fingerprint_stamp check_web_stamp "${PREPARED}/backend-production" "scripts/web/start-backend.sh prepare" backend_release
  fi
  refuse_occupied_port "${API_HOST}" "${API_PORT}"
  mkdir -p "$(dirname "${API_LOG}")"
  trap cleanup_backend EXIT
  trap 'exit 130' INT TERM
  setsid .venv/bin/qrs api serve --host "${API_HOST}" --port "${API_PORT}" "${reload_flag}" > >(tee -a "${API_LOG}") 2>&1 &
  API_PID=$!
  wait_web_url "http://${API_HOST}:${API_PORT}/health" "${API_PID}" "${STARTUP_TIMEOUT}" '"status":"ok"'
  web_info "后端已就绪：http://${API_HOST}:${API_PORT}/docs"
  wait "${API_PID}"
}

main "$@"
