#!/usr/bin/env bash

# 准备前端依赖与站点产物，常规启动复用验证过的发布。

set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
WEB_SERVICE=frontend
source "${SCRIPT_DIR}/web-start-common.sh"
web_select_paths "$PROJECT_ROOT" "${1:-start}"

WEB_HOST="${QRS_FRONTEND_HOST:-127.0.0.1}"
WEB_PORT="${QRS_FRONTEND_PORT:-16888}"
STARTUP_TIMEOUT="${QRS_FRONTEND_STARTUP_TIMEOUT:-120}"
FRONTEND_MODE="${QRS_FRONTEND_MODE:-production}"
PREPARED="${QRS_RUNTIME_ROOT}/web-prepared"
WEB_LOG="${QRS_RUNTIME_ROOT}/logs/frontend.log"
WEB_PID=
FRONTEND_DIST=

setup_frontend() {
  command -v node >/dev/null || web_fail "未找到 Node.js"
  node -e '
    const [major, minor] = process.versions.node.split(".").map(Number)
    if (!((major === 22 && minor >= 19) || major >= 24)) process.exit(1)
  ' || web_fail "项目要求 Node.js ^22.19.0 或 >=24.0.0"
  cd "${PROJECT_ROOT}/frontend"
}

# 锁、运行时版本和安装清单变化后，旧依赖准备失效。
frontend_dependencies() {
  test -f node_modules/.pnpm/lock.yaml && test -x node_modules/.bin/vite &&
      test -x node_modules/.bin/tsc || web_fail "前端依赖缺失，请运行 scripts/web/start-frontend.sh prepare"
  { node --version && sha256sum package.json pnpm-lock.yaml .npmrc node_modules/.pnpm/lock.yaml; } |
    sha256sum | cut -d' ' -f1
}

# 构建前后核对输入，避免把编译期间的源码修改记成已构建。
frontend_sources() {
  {
    frontend_dependencies || return 1
    web_tree_hashes src vendor server || return 1
    web_tree_hashes "${PROJECT_ROOT}/docs/manual" "${PROJECT_ROOT}/release/licenses" || return 1
    sha256sum "${PROJECT_ROOT}"/{LICENSE,COMMERCIAL.md,THIRD_PARTY_NOTICES.md} || return 1
    sha256sum index.html vite.config.ts tsconfig*.json || return 1
    local file
    for file in .env .env.local .env.production .env.production.local; do
      if [[ -f "${file}" ]]; then sha256sum "${file}" || return 1; fi
    done
    if [[ -d public ]]; then web_tree_hashes public || return 1; fi
  } | sha256sum | cut -d' ' -f1
}

frontend_build() {
  local directory="$1"
  test -s "${directory}/index.html" && test -d "${directory}/assets" ||
    web_fail "缺少前端构建产物 ${directory}，请执行对应 prepare"
  { frontend_sources && (cd "${directory}" && web_tree_hashes .); } |
    sha256sum | cut -d' ' -f1
}

prepare_frontend() {
  local mode="$1"
  command -v pnpm >/dev/null || web_fail "未找到 pnpm"
  [[ "$(pnpm --version)" == "11.7.0" ]] || web_fail "项目固定使用 pnpm 11.7.0"
  mkdir -p "${PREPARED}"
  (
    flock 9
    web_install_direct pnpm install --frozen-lockfile
    fingerprint_stamp write_web_stamp "${PREPARED}/frontend-dependencies" "scripts/web/start-frontend.sh prepare" frontend_dependencies
    if [[ "${mode}" != development ]]; then
      local artifact digest before
      artifact="$(mktemp -d "${PREPARED}/site-${mode}-XXXXXX")"
      before="$(frontend_sources)"
      QRS_FRONTEND_BUILD_DIR="${artifact}" pnpm build
      [[ "$(frontend_sources)" == "${before}" ]] || web_fail "构建期间输入变化，请重新准备前端"
      digest="$(frontend_build "${artifact}")"
      write_web_stamp "${PREPARED}/frontend-${mode}" "$(basename "${artifact}") ${digest}"
    fi
  ) 9>"${PREPARED}/frontend.lock"
}

verify_frontend() {
  local mode="$1" artifact expected current preparation="scripts/web/start-frontend.sh prepare"
  fingerprint_stamp check_web_stamp "${PREPARED}/frontend-dependencies" "scripts/web/start-frontend.sh prepare" frontend_dependencies
  [[ "${mode}" != development ]] || return 0
  if [[ ! -f "${PREPARED}/frontend-${mode}" ]] ||
    ! read -r artifact expected < "${PREPARED}/frontend-${mode}" ||
    [[ ! "${artifact}" =~ ^site-${mode}-[A-Za-z0-9]+$ ]]; then
    web_fail "前端发布准备缺失，请运行 ${preparation}"
  fi
  FRONTEND_DIST="${PREPARED}/${artifact}"
  current="$(frontend_build "${FRONTEND_DIST}")" ||
    web_fail "无法核验前端发布，请运行 ${preparation}"
  [[ "${current}" == "${expected}" ]] || web_fail "前端输入或产物已变化，请运行 ${preparation}"
}

cleanup_frontend() {
  stop_web_children "${WEB_PID}"
}

main() {
  setup_frontend
  [[ "${FRONTEND_MODE}" == production || "${FRONTEND_MODE}" == development ]] ||
    web_fail "QRS_FRONTEND_MODE 必须是 production 或 development"
  case "${1:-start}" in
    prepare) prepare_frontend "${FRONTEND_MODE}"; return ;;
    verify-production) verify_frontend production; printf '%s\n' "${FRONTEND_DIST}"; return ;;
    start) ;;
    *) web_fail "用法：scripts/web/start-frontend.sh [prepare|start]" ;;
  esac
  validate_web_port "${WEB_PORT}"
  [[ "${STARTUP_TIMEOUT}" =~ ^[1-9][0-9]*$ ]] || web_fail "启动超时必须是正整数秒"
  verify_frontend "${FRONTEND_MODE}"
  refuse_occupied_port "${WEB_HOST}" "${WEB_PORT}"
  mkdir -p "$(dirname "${WEB_LOG}")"
  trap cleanup_frontend EXIT
  trap 'exit 130' INT TERM
  if [[ "${FRONTEND_MODE}" == production ]]; then
    QRS_FRONTEND_DIST="${FRONTEND_DIST}" setsid node server/serve.mjs > >(tee -a "${WEB_LOG}") 2>&1 &
  else
    setsid node_modules/.bin/vite --host "${WEB_HOST}" --port "${WEB_PORT}" > >(tee -a "${WEB_LOG}") 2>&1 &
  fi
  WEB_PID=$!
  wait_web_url "http://${WEB_HOST}:${WEB_PORT}/" "${WEB_PID}" "${STARTUP_TIMEOUT}" 'QRS'
  web_info "前端已就绪：http://${WEB_HOST}:${WEB_PORT}/"
  wait "${WEB_PID}"
}

main "$@"
