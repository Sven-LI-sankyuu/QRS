#!/usr/bin/env bash
# 本地与 Actions 共用作业；每次保留独立日志，依赖和业务输出错误直接失败。
set -Eeuo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
job="${1:-all}"
case "$job" in python-style|core-tests|minimal-wheel|frontend|all) ;; *) echo "未知作业：$job" >&2; exit 2 ;; esac
output="${QRS_CI_OUTPUT:-$(mktemp -d "$root/temp/ci-XXXXXXXX" 2>/dev/null || { mkdir -p "$root/temp"; mktemp -d "$root/temp/ci-XXXXXXXX"; })}"
if [[ -d "$output" && -n "$(ls -A "$output")" ]]; then
  echo "证据目录已有内容，请使用新目录：$output" >&2
  exit 2
fi
mkdir -p "$output"
output="$(cd "$output" && pwd)"
cd "$root"
launcher=()
selected="${QRS_DOWNLOAD_LAUNCHER:-$(git config --get qrs.downloadLauncher || test "$?" = 1)}"
if [[ -n "$selected" && "$selected" != none ]]; then
  [[ -x "$selected" ]] || { echo "下载启动器不可执行：$selected" >&2; exit 2; }
  launcher=("$selected")
fi
export QRS_DOWNLOAD_LAUNCHER="${launcher[0]:-none}"
# 清除个人路径、插件和传输设置；检查仅使用新建目录。
for key in ${!QRS_@}; do
  case "$key" in QRS_DOWNLOAD_LAUNCHER|QRS_CI_OUTPUT|QRS_CI_ENV_ROOT|QRS_CI_DOCKER_NETWORK) ;; *) unset "$key" ;; esac
done
export QRS_WORKSPACE="$output/uninitialized-workspace" QRS_STORAGE_ROOT="$output/storage"
export XDG_STATE_HOME="$output/host-state" QRS_RUNTIME_ROOT="$output/runtime"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
export UV_PYTHON_DOWNLOADS=never
run() {
  local name="$1"; shift
  echo "[$job] $name"
  "$@" > "$output/$name.log" 2>&1 || { local status=$?; tail -60 "$output/$name.log" >&2; return "$status"; }
}
prepare_python() {
  command -v uv >/dev/null
  export UV_PROJECT_ENVIRONMENT="${QRS_CI_ENV_ROOT:-$root/temp/ci-environments}/$1"
  python="$UV_PROJECT_ENVIRONMENT/bin/python"
  shift
  run sync "${launcher[@]}" uv sync --project backend --locked "$@"
}
python_style() {
  prepare_python style
  run ruff-check "$python" -m ruff check backend/src backend/tests scripts/ci
  run ruff-format "$python" -m ruff format --check backend/src backend/tests scripts/ci
  run shell-syntax bash -n scripts/check-ci.sh scripts/install/ibapi.sh .githooks/pre-push
}
core_tests() {
  prepare_python core --extra ibkr --extra ml
  run ibapi bash scripts/install/ibapi.sh "$python" "$output/ibapi"
  run dependencies "$python" -c 'import importlib.metadata as m; import vnpy, vnpy_ib, vnpy_portfoliostrategy, vnpy_sqlite, lightgbm, sklearn, ibapi; assert m.version("ibapi") == "10.50.2"; print({n:m.version(n) for n in ("vnpy","vnpy-ib","lightgbm","ibapi")})'
  run collect "$python" -m pytest backend/tests --collect-only -q -o addopts=--import-mode=importlib
  run pytest "$python" -m pytest backend/tests -ra --durations=20 --junitxml="$output/pytest.xml" --basetemp="$output/pytest"
  run native-channel "$python" examples/classic_channel/run.py "$output/native-channel"
  run wheel "${launcher[@]}" uv build --project backend --wheel --out-dir "$output/dist"
}
minimal_wheel() {
  run boundaries python3 backend/hatch_build.py
  run minimal bash scripts/verify-minimal-install.sh "$output/install"
  # README 的源码安装独立解析依赖，不能沿用核心测试的锁文件或最小安装环境。
  local python="$output/.venv/bin/python"
  run readme-venv "${launcher[@]}" uv venv --python 3.13 "$output/.venv"
  run readme-install "${launcher[@]}" uv pip install --python "$python" './backend[vnpy]'
  run readme-example "$python" examples/classic_channel/run.py "$output/readme-workspace"
}
frontend() {
  command -v pnpm >/dev/null
  pushd frontend >/dev/null
  run pnpm-version node -e 'if ("pnpm@" + require("node:child_process").execFileSync("pnpm", ["--version"], { encoding: "utf8" }).trim() !== require("./package.json").packageManager) process.exit(1)'
  run node-version node -e 'const major=+process.versions.node.split(".")[0]; const minor=+process.versions.node.split(".")[1]; if (!(major>=24 || major===22 && minor>=19)) process.exit(1)'
  run install "${launcher[@]}" pnpm install --frozen-lockfile
  run typecheck pnpm exec tsc -b
  run lint pnpm lint
  run build pnpm build
  run pages pnpm build:pages
  popd >/dev/null
  command -v docker >/dev/null || { echo '[frontend] 缺少 Docker，无法核验前端镜像。' >&2; return 1; }
  run docker-info docker info
  # Docker 下载由其守护进程执行；本机须预备基础镜像及离线依赖，禁止隐式经代理下载。
  if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
    run docker docker build --target frontend -t qrs-frontend:ci .
  else
    local network="${QRS_CI_DOCKER_NETWORK:-none}"
    case "$network" in none|host|default) ;; *) echo "Docker 构建网络无效：$network" >&2; return 2 ;; esac
    run docker-base docker image inspect node:24-slim
    run docker docker build --network="$network" --pull=false --target frontend -t qrs-frontend:ci .
  fi
}
if [[ "$job" == all ]]; then
  status=0
  for selected in python-style core-tests minimal-wheel frontend; do
    if QRS_CI_OUTPUT="$output/$selected" bash "$root/scripts/check-ci.sh" "$selected"; then
      echo "$selected passed" >> "$output/jobs.txt"
    else
      echo "$selected failed" >> "$output/jobs.txt"
      status=1
    fi
  done
  echo "检查证据：$output"
  exit "$status"
fi
trap 'status=$?; echo "$status" > "$output/exit-code.txt"; echo "[$job] 退出码 $status，证据：$output"' EXIT
df -Pk "$output" > "$output/disk-before.txt"
case "$job" in
  python-style) python_style ;;
  core-tests) core_tests ;;
  minimal-wheel) minimal_wheel ;;
  frontend) frontend ;;
esac
