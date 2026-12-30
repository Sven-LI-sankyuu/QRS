#!/usr/bin/env bash
# 本地与 Actions 共用作业；每次保留独立日志，依赖和业务输出错误直接失败。
set -Eeuo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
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
  case "$key" in QRS_DOWNLOAD_LAUNCHER|QRS_CI_OUTPUT|QRS_CI_ENV_ROOT|QRS_CI_DOCKER_NETWORK|QRS_CI_TEST_MODE) ;; *) unset "$key" ;; esac
done
export QRS_WORKSPACE="$output/uninitialized-workspace" QRS_STORAGE_ROOT="$output/storage"
export XDG_STATE_HOME="$output/host-state" QRS_RUNTIME_ROOT="$output/runtime"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
export UV_PYTHON_DOWNLOADS=never
run() {
  local name="$1" start=$SECONDS status=0 detail="" pid next=20 failure=""
  shift
  echo "[$job] $name"
  "$@" > "$output/$name.log" 2>&1 &
  pid=$!
  while kill -0 "$pid" 2>/dev/null; do
    if [[ "$name" == suite && -z "$failure" ]] && compgen -G "$output/*/first-failure.log" >/dev/null; then
      failure=1
      python3 "$root/scripts/ci/report.py" progress "$output"
      echo "复现 bash scripts/ci/check-ci.sh core-tests"
    fi
    if (( SECONDS - start >= next )); then
      next=$((next+20))
      echo "[$job] $name $((SECONDS-start))s"
      if [[ "$name" == suite ]]; then
        python3 "$root/scripts/ci/report.py" progress "$output"
      elif [[ "$name" == minimal ]]; then
        grep -E '^\[minimal\] [a-z-]+$' "$output/minimal.log" | tail -1 || true
      fi
    fi
    sleep 0.5
  done
  wait "$pid" || status=$?
  if (( status )); then
    detail=$(python3 "$root/scripts/ci/report.py" error "$output/$name.log")
    if [[ "$name" == suite ]] && compgen -G "$output/*/*.failed.log" >/dev/null; then
      detail=""
      for file in "$output"/*/*.failed.log; do
        detail+=" ${file#"$output"/} $(python3 "$root/scripts/ci/report.py" error "$file")"
      done
    elif [[ "$name" == minimal ]]; then
      local stage
      stage=$(grep -E '^\[minimal\] [a-z-]+$' "$output/minimal.log" | tail -1 || true)
      detail="${stage:-安装准备} $detail"
      for file in "$output/install"/*.stderr; do
        if [[ -s "$file" ]]; then
          detail+=" $(basename "$file") $(python3 "$root/scripts/ci/report.py" error "$file")"
        fi
      done
    fi
    echo "[$job] $name $detail，复现 bash scripts/ci/check-ci.sh $job" >&2
    if [[ "${GITHUB_ACTIONS:-}" != true ]]; then
      tail -30 "$output/$name.log" >&2
    fi
  fi
  echo "$name $((SECONDS-start))s exit=$status $detail" | tee -a "$output/stages.log"
  return "$status"
}
shell_syntax() {
  local file status=0
  while IFS= read -r -d "" file; do
    [[ -f "$file" ]] || continue
    if head -1 "$file" | grep -Eq '^#!(.*[ /])sh$'; then
      sh -n "$file" || status=1
    else
      bash -n "$file" || status=1
    fi
  done < <(find scripts .githooks -type f \( -name "*.sh" -o -path ".githooks/*" \) -print0)
  return "$status"
}
style() {
  local status=0
  run ruff-check "$python" -m ruff check backend/src backend/tests scripts/ci || status=1
  run ruff-format "$python" -m ruff format --check backend/src backend/tests scripts/ci || status=1
  return "$status"
}
node_versions() {
  run node-version node -e 'const [major,minor]=process.versions.node.split(".").map(Number); if (!(major>=24 || major===22 && minor>=19)) process.exit(1)'
  run pnpm-version node -e 'if ("pnpm@" + require("node:child_process").execFileSync("pnpm", ["--version"], { encoding: "utf8" }).trim() !== require("./package.json").packageManager) process.exit(1)'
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
  style
  run shell-syntax shell_syntax
  run python-syntax "$python" -m compileall -q scripts
  run inputs "$python" scripts/ci/inputs.py inputs
  run assets "$python" scripts/ci/inputs.py assets
  run ci-contracts "$python" -m unittest discover -s scripts/ci
}
core_tests() {
  prepare_python core --extra ibkr --extra ml --extra research
  run ibapi bash scripts/install/ibapi.sh "$python" "$output/ibapi"
  run dependencies "$python" -c 'import importlib.metadata as m; import vnpy, vnpy_ib, vnpy_portfoliostrategy, vnpy_sqlite, lightgbm, sklearn, ibapi, alphalens; assert m.version("ibapi") == "10.50.2"; print({n:m.version(n) for n in ("vnpy","vnpy-ib","lightgbm","ibapi","alphalens-reloaded")})'
  run suite bash scripts/ci/core-tests.sh "$python" "$output" "${QRS_CI_TEST_MODE:-parallel}"
  run wheel "${launcher[@]}" uv build --project backend --wheel --out-dir "$output/dist"
}
minimal_wheel() {
  run boundaries python3 backend/hatch_build.py
  run minimal bash scripts/ci/verify-minimal-install.sh "$output/install"
  # README 的源码安装独立解析依赖，不能沿用核心测试的锁文件或最小安装环境。
  local python="$output/.venv/bin/python"
  run readme-venv "${launcher[@]}" uv venv --python 3.13 "$output/.venv"
  run readme-install "${launcher[@]}" uv pip install --python "$python" './backend[vnpy]'
  run readme-example "$python" workspaces/examples/classic_channel/run.py "$output/readme-workspace"
}
frontend() {
  command -v pnpm >/dev/null
  pushd frontend >/dev/null
  node_versions
  run install "${launcher[@]}" pnpm install --frozen-lockfile
  run typecheck pnpm exec tsc -b
  run lint pnpm lint
  run frontend-tests node --test scripts/*.test.mjs ../integrations/deepseek-harness/catalog.test.mjs
  run build pnpm build
  run pages pnpm build:pages
  popd >/dev/null
  command -v docker >/dev/null || {
    echo '[frontend] 缺少 Docker，无法核验前端镜像。' | tee -a "$output/stages.log" >&2
    return 1
  }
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
    if QRS_CI_OUTPUT="$output/$selected" bash "$root/scripts/ci/check-ci.sh" "$selected"; then
      echo "$selected passed" >> "$output/jobs.txt"
    else
      echo "$selected failed" >> "$output/jobs.txt"
      status=1
    fi
  done
  echo "检查证据：$output"
  exit "$status"
fi
finish() {
  local status=$?
  echo "$status" > "$output/exit-code.txt"
  echo "[$job] 退出码 $status，证据 $output"
  python3 "$root/scripts/ci/report.py" publish "$output" "$job" "$status"
  if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    sed 's/^/    /' "$output/report/summary.txt" >> "$GITHUB_STEP_SUMMARY"
  fi
}
trap finish EXIT
df -Pk "$output" > "$output/disk-before.txt"
case "$job" in
  python-style) python_style ;;
  core-tests) core_tests ;;
  minimal-wheel) minimal_wheel ;;
  frontend) frontend ;;
esac
