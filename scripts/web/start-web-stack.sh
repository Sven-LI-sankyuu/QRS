#!/usr/bin/env bash

# 并行准备或启动前后端，使用同源代理检查完整的 Web 入口。

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
WEB_SERVICE=web-stack
export QRS_SERVE_MODE="${QRS_SERVE_MODE:-workspace}"
source "${SCRIPT_DIR}/web-start-common.sh"
web_select_paths "$PROJECT_ROOT" "${1:-start}"

RUNTIME_DIR="${QRS_RUNTIME_ROOT}"
API_HOST="${QRS_BACKEND_HOST:-127.0.0.1}"
API_PORT="${QRS_BACKEND_PORT:-18999}"
WEB_HOST="${QRS_FRONTEND_HOST:-127.0.0.1}"
WEB_PORT="${QRS_FRONTEND_PORT:-16888}"
STARTUP_TIMEOUT="${QRS_STACK_STARTUP_TIMEOUT:-180}"
API_PID=
WEB_PID=

cleanup_stack() {
  stop_web_children "${WEB_PID}" "${API_PID}"
}

main() {
  local action="${1:-start}" status=0
  [[ "${action}" == start || "${action}" == prepare ]] || web_fail "用法：scripts/web/start-web-stack.sh [prepare|start]"
  if [[ "${action}" == start ]]; then
    validate_web_port "${API_PORT}"
    validate_web_port "${WEB_PORT}"
    [[ "${STARTUP_TIMEOUT}" =~ ^[1-9][0-9]*$ ]] || web_fail "启动超时必须是正整数秒"
    [[ "${API_PORT}" != "${WEB_PORT}" ]] || web_fail "前后端需要使用不同的端口"
    refuse_occupied_port "${API_HOST}" "${API_PORT}"
    refuse_occupied_port "${WEB_HOST}" "${WEB_PORT}"
  fi

  mkdir -p "${RUNTIME_DIR}"
  exec 9>"${QRS_WEB_STACK_LOCK:-${RUNTIME_DIR}/web-stack.lock}"
  flock -n 9 || web_fail "已有 Web Stack 启动或准备进程"
  trap cleanup_stack EXIT
  trap 'exit 130' INT TERM
  "${SCRIPT_DIR}/start-backend.sh" "${action}" 9>&- &
  API_PID=$!
  "${SCRIPT_DIR}/start-frontend.sh" "${action}" 9>&- &
  WEB_PID=$!

  if [[ "${action}" == prepare ]]; then
    wait "${API_PID}" || status=1
    wait "${WEB_PID}" || status=1
    ((status == 0)) || web_fail "Web Stack 准备失败，请查看对应进程日志"
    web_info "已准备前后端，可执行 scripts/web/start-web-stack.sh start"
    return
  fi

  wait_web_url "http://${API_HOST}:${API_PORT}/health" "${API_PID}" "${STARTUP_TIMEOUT}" '"status":"ok"'
  wait_web_url "http://${WEB_HOST}:${WEB_PORT}/" "${WEB_PID}" "${STARTUP_TIMEOUT}" 'QRS'
  wait_web_url "http://${WEB_HOST}:${WEB_PORT}/health" "${WEB_PID}" "${STARTUP_TIMEOUT}" '"status":"ok"'
  web_info "前后端和同源代理已就绪：http://${WEB_HOST}:${WEB_PORT}"
  while true; do
    kill -0 "${API_PID}" && kill -0 "${WEB_PID}" || web_fail "Web Stack 子进程已经退出"
    if ! curl --silent --fail --max-time 2 "http://${WEB_HOST}:${WEB_PORT}/health" >/dev/null 2>&1; then
      web_info "等待同源代理恢复"
      wait_web_url "http://${WEB_HOST}:${WEB_PORT}/health" "${API_PID}" "${STARTUP_TIMEOUT}" '"status":"ok"'
    fi
    sleep 5
  done
}

main "$@"
