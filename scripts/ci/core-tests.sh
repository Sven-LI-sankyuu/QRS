#!/usr/bin/env bash
# 由 check-ci.sh 在锁定环境中调用。并行模式按目录拆分，所有新测试默认进入其余组。
set -Eeuo pipefail
python="$1"
output="$2"
# 以实际退出码标记失败日志，成功组里的可选依赖跳过仍只计入测试报告。
run_stage() {
  local log="$1" status=0
  shift
  "$@" > "$log.log" 2>&1 || status=$?
  if (( status )); then
    mv "$log.log" "$log.failed.log"
    return "$status"
  fi
}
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
    run_stage "$directory/pytest" "$python" -m pytest "$@" -ra --durations=20 --tb=short --maxfail=0 \
      -o "cache_dir=$directory/cache/pytest" --basetemp="$directory/tests" \
      --junitxml="$directory/pytest.xml"
  fi
  if [[ "$name" == serial || "$name" == native ]]; then
    local start=$SECONDS
    run_stage "$directory/native" "$python" workspaces/examples/classic_channel/run.py "$directory/native-channel"
    printf 'native\t%s\n' "$((SECONDS-start))" >> "$directory/durations.tsv"
    start=$SECONDS
    run_stage "$directory/showcase" "$python" workspaces/examples/quickstart_showcase/run.py "$directory/showcase"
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
