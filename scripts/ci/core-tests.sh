#!/usr/bin/env bash
# 由 check-ci.sh 在锁定环境中调用。并行模式按目录拆分，所有新测试默认进入其余组。
set -Eeuo pipefail
python="$1"
output="$2"
group() (
  set -e
  local name="$1" directory="$output/$1"
  shift
  mkdir -p "$directory/tmp"
  export QRS_CI_REPORT="$directory" TMPDIR="$directory/tmp"
  export QRS_WORKSPACE="$directory/uninitialized" QRS_STORAGE_ROOT="$directory/storage"
  export QRS_RUNTIME_ROOT="$directory/runtime" XDG_STATE_HOME="$directory/state"
  export XDG_CACHE_HOME="$directory/cache" MPLCONFIGDIR="$directory/mpl"
  export PYTHONDONTWRITEBYTECODE=1
  if [[ "$name" != native ]]; then
    "$python" -m pytest "$@" -ra --durations=20 --tb=short --maxfail=0 \
      -o "cache_dir=$directory/cache/pytest" --basetemp="$directory/tests" \
      --junitxml="$directory/pytest.xml" > "$directory/pytest.log" 2>&1
  fi
  if [[ "$name" == serial || "$name" == native ]]; then
    local start=$SECONDS
    "$python" workspaces/examples/classic_channel/run.py "$directory/native-channel" > "$directory/native.log" 2>&1
    printf 'native\t%s\n' "$((SECONDS-start))" >> "$directory/durations.tsv"
    start=$SECONDS
    "$python" workspaces/examples/quickstart_showcase/run.py "$directory/showcase" > "$directory/showcase.log" 2>&1
    printf 'showcase\t%s\n' "$((SECONDS-start))" >> "$directory/durations.tsv"
  fi
)
case "$3" in
  serial) group serial backend/tests ;;
  parallel)
    # 单独运行原生示例和不依赖共享夹具的因子案例，其他端到端用例共享同一份研究样本。
    group native & pids=("$!")
    group rest backend/tests --ignore=backend/tests/e2e & pids+=("$!")
    factor=backend/tests/e2e/test_factor_case1_e2e.py
    modules=(backend/tests/e2e/test_*.py)
    exclude=()
    if [[ -f "$factor" && ${#modules[@]} -gt 1 ]]; then
      group factor "$factor" & pids+=("$!")
      exclude=("--ignore=$factor")
    fi
    group e2e backend/tests/e2e "${exclude[@]}" & pids+=("$!")
    status=0
    for pid in "${pids[@]}"; do
      wait "$pid" || status=1
    done
    exit "$status" ;;
  *) exit 2 ;;
esac
