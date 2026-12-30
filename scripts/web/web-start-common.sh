#!/usr/bin/env bash

# Web 发布指纹与当前启动器的子进程监督。

web_info() {
  printf '[%s] %s\n' "${WEB_SERVICE}" "$*"
}

web_fail() {
  printf '[%s] ERROR: %s\n' "${WEB_SERVICE}" "$*" >&2
  exit 1
}

# 安装进程可使用用户指定的下载入口。源码包不依赖维护者的主机配置。
web_install_direct() {
  local direct="${QRS_DOWNLOAD_LAUNCHER:-}"
  if [[ -z "$direct" ]]; then
    direct="$(git -C "$PROJECT_ROOT" config --get qrs.downloadLauncher || test "$?" = 1)"
  fi
  if [[ -n "${direct}" && "$direct" != none ]]; then
    [[ -x "${direct}" ]] || web_fail "配置的下载启动器不可执行"
    "${direct}" "$@"
  else
    "$@"
  fi
}

web_sync_backend() {
  command -v uv >/dev/null || web_fail "未找到 uv"
  # 保留用户自行安装的可选扩展，浏览研究结果不需要安装券商网关。
  UV_PROJECT_ENVIRONMENT="$1/backend/.venv" web_install_direct uv sync --project "$1/backend" --locked --python 3.13 --extra vnpy --no-dev --inexact
}

validate_web_port() {
  [[ "$1" =~ ^[0-9]{4,5}$ ]] && ((10#$1 >= 1024 && 10#$1 <= 65535)) \
    || web_fail "端口必须在 1024 到 65535 之间：$1"
}

refuse_occupied_port() {
  python3 - "$1" "$2" <<'PY' || web_fail "无法监听 $1:$2，请检查地址和端口占用"
"""以服务实际监听地址检查端口，最小 Linux 环境无需另外安装 lsof。"""
import socket
import sys

host, port = sys.argv[1:]
try:
    with socket.create_server((host, int(port)), family=socket.AF_INET6 if ":" in host else socket.AF_INET):
        pass
except OSError as exc:
    sys.exit(str(exc))
PY
}

# 校验 PID 仍是本启动器的直属子进程，只向该进程组发信号。
signal_web_child() {
  local signal="$1" child="$2" ppid pgid
  read -r ppid pgid < <(ps -o ppid=,pgid= -p "${child}" 2>/dev/null) || return 0
  [[ "${ppid}" == "$$" ]] || return 0
  if [[ "${pgid}" == "${child}" ]]; then
    kill -"${signal}" -- "-${child}" 2>/dev/null || true
  else
    kill -"${signal}" "${child}" 2>/dev/null || true
  fi
}

stop_web_children() {
  local pid attempt alive
  for pid in "$@"; do
    if [[ -n "${pid}" ]]; then signal_web_child TERM "${pid}"; fi
  done
  for ((attempt = 0; attempt < 100; attempt++)); do
    alive=0
    for pid in "$@"; do
      if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then alive=1; fi
    done
    ((alive)) || break
    sleep 0.1
  done
  for pid in "$@"; do
    if [[ -n "${pid}" ]]; then
      signal_web_child KILL "${pid}"
      wait "${pid}" 2>/dev/null || true
    fi
  done
}

wait_web_url() {
  local url="$1" child="$2" timeout="$3" expected="${4:-}"
  local deadline=$((SECONDS + timeout)) body
  while ((SECONDS < deadline)); do
    if body="$(curl --silent --fail --max-time 2 "${url}" 2>/dev/null)" &&
        [[ -z "${expected}" || "${body}" == *"${expected}"* ]]; then
      return 0
    fi
    kill -0 "${child}" 2>/dev/null || web_fail "服务在就绪检查期间退出：${url}"
    sleep 0.25
  done
  web_fail "服务在 ${timeout} 秒内没有就绪：${url}"
}

# 每个输入路径按相对当前目录的名称和内容进入指纹。
web_tree_hashes() {
  find "$@" -type f ! -name '*.pyc' ! -name '*.tsbuildinfo' ! -path '*/.git/*' -print0 |
    LC_ALL=C sort -z |
    xargs -0 -r sha256sum
}

fingerprint_stamp() {
  local action="$1" path="$2" preparation="$3" value
  shift 3
  value="$("$@")" || web_fail "无法计算准备指纹，请运行 ${preparation}"
  "${action}" "${path}" "${value}" "${preparation}"
}

write_web_stamp() {
  local path="$1" value="$2" temporary
  mkdir -p "$(dirname "${path}")"
  temporary="$(mktemp "${path}.XXXXXX")"
  printf '%s\n' "${value}" > "${temporary}"
  mv -f "${temporary}" "${path}"
}

check_web_stamp() {
  local path="$1" value="$2" preparation="$3"
  [[ -f "${path}" && "$(<"${path}")" == "${value}" ]] \
    || web_fail "准备产物缺失或输入发生变化，请运行 ${preparation}"
}

# 网页与运维复用命令行的工作区选择，实际路径决定服务归属。
web_select_paths() {
  local project="$1" action="${2:-start}"
  local PYTHONPATH="$project/backend/src"
  export PYTHONPATH
  if [[ -z "${QRS_STORAGE_ROOT:-}" ]]; then
    QRS_WORKSPACE="$(python3 -c 'from qrs.config import default_workspace_path; print(default_workspace_path())')"
    export QRS_WORKSPACE
    if [[ ! -f "$QRS_WORKSPACE/qrs-workspace.json" ]]; then
      [[ "$action" == prepare ]] || web_fail "工作区未初始化，请先执行 scripts/web/start-web-stack.sh prepare"
      web_sync_backend "$project"
      "$project/backend/.venv/bin/qrs" init --dir "$QRS_WORKSPACE" --with-examples
    fi
  fi
  QRS_RUNTIME_ROOT="$(python3 -c 'from qrs.config import get_settings; print(get_settings(read_only=True).runtime_root)')"
  export QRS_RUNTIME_ROOT
}
