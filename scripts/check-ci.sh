#!/usr/bin/env bash
# 本地与 Actions 共用作业；每次保留独立日志，依赖和业务输出错误直接失败。
set -Eeuo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
job="${1:-all}"
case "$job" in quick|python-style|core-tests|minimal-wheel|frontend|all) ;; *) echo "未知作业：$job" >&2; exit 2 ;; esac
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
if [[ "$job" != quick && -n "$selected" && "$selected" != none ]]; then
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
      echo "复现 bash scripts/check-ci.sh core-tests"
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
    if [[ "$job" == quick ]]; then sleep 0.1; else sleep 0.5; fi
  done
  wait "$pid" || status=$?
  if (( status )); then
    detail=$(python3 "$root/scripts/ci/report.py" error "$output/$name.log")
    if [[ "$name" == suite ]]; then
      for file in "$output"/*/{pytest,native}.log; do
        if [[ -s "$file" ]]; then
          detail+=" $(basename "$file") $(python3 "$root/scripts/ci/report.py" error "$file")"
        fi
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
    if [[ "$job" == quick ]]; then
      echo "[$job] $name $detail，检查日志 $output/$name.log" >&2
    else
      echo "[$job] $name $detail，复现 bash scripts/check-ci.sh $job" >&2
    fi
    if [[ "${GITHUB_ACTIONS:-}" != true && "$job" != quick ]]; then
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
quick() {
  local python="${3:-$root/backend/.venv/bin/python}"
  if [[ ! -x "$python" ]]; then python=python3; fi
  cd "$2"
  export PYTHONPATH="$PWD/backend/src" UV_OFFLINE=1 COREPACK_ENABLE_NETWORK=0
  export npm_config_offline=true RUFF_CACHE_DIR="$output/ruff"
  if [[ "$1" == style || "$1" == entry || "$1" == unit ]]; then
    local module=pytest
    if [[ "$1" == style ]]; then module=ruff; fi
    "$python" -c 'import importlib.util,sys; sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 127)' "$module" ||
      { echo "[quick] 缺少可用的 $module 工具" >&2; return 127; }
  fi
  local testfile=backend/tests/integration/platform/test_minimal_install.py
  local -a tests=("$testfile::test_distribution_and_extras_are_declared_once")
  case "$1" in
    inputs)
      run boundaries "$python" backend/hatch_build.py
      run inputs "$python" "$root/scripts/ci/inputs.py" inputs ;;
    assets) run "$1" "$python" "$root/scripts/ci/inputs.py" "$1" ;;
    style) style ;;
    ci-contracts) run ci-contracts "$python" -m unittest discover -s "$root/scripts/ci" ;;
    syntax)
      local status=0
      run shell-syntax shell_syntax || status=1
      run python-syntax "$python" -m compileall -q scripts || status=1
      return "$status" ;;
    actionlint) run workflows actionlint .github/workflows/*.yml ;;
    entry|unit)
      if [[ "$1" == entry ]]; then
        tests=("$testfile::test_core_commands_and_query_do_not_import_optional_engines")
      else
        while IFS= read -r file; do tests+=("$file"); done < "$output/../units.txt"
      fi
      run "$1" "$python" -m pytest "${tests[@]}" --tb=short --basetemp="$output/tests" ;;
    lock) run lock uv lock --check --offline --project backend ;;
    node)
      cd frontend
      node_versions
      run dependencies "$python" "$root/scripts/ci/inputs.py" node
      run build-inputs node --input-type=module -e 'import { checkBuildInputs } from "./server/check-build-inputs.mjs"; checkBuildInputs()' ;;
    types) cd frontend; run typecheck ./node_modules/.bin/tsc -b ;;
    lint)
      cd frontend
      local -a files
      mapfile -d '' -t files < "$output/../lint.paths"
      run lint ./node_modules/.bin/eslint --cache --cache-strategy content -- "${files[@]}" ;;
    *) exit 2 ;;
  esac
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
  node_versions
  run install "${launcher[@]}" pnpm install --frozen-lockfile
  run typecheck pnpm exec tsc -b
  run lint pnpm lint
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
finish() {
  local status=$?
  echo "$status" > "$output/exit-code.txt"
  echo "[$job] 退出码 $status，证据 $output"
  if [[ "$job" != quick ]]; then
    python3 "$root/scripts/ci/report.py" publish "$output" "$job" "$status"
    if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
      sed 's/^/    /' "$output/report/summary.txt" >> "$GITHUB_STEP_SUMMARY"
    fi
  fi
}
trap finish EXIT
df -Pk "$output" > "$output/disk-before.txt"
case "$job" in
  quick) quick "$2" "$3" "${4:-}" ;;
  python-style) python_style ;;
  core-tests) core_tests ;;
  minimal-wheel) minimal_wheel ;;
  frontend) frontend ;;
esac
