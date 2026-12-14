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
  "$python" -m pytest "$@" -ra --durations=20 --tb=short --maxfail=0 \
    -o "cache_dir=$directory/cache/pytest" --basetemp="$directory/tests" \
    --junitxml="$directory/pytest.xml" > "$directory/pytest.log" 2>&1
  if [[ "$name" != e2e ]]; then
    "$python" examples/classic_channel/run.py "$directory/native-channel" > "$directory/native.log" 2>&1
  fi
)
case "$3" in
  serial) group serial backend/tests ;;
  parallel)
    group e2e backend/tests/e2e & first=$!
    group rest backend/tests --ignore=backend/tests/e2e & second=$!
    status=0
    wait "$first" || status=1
    wait "$second" || status=1
    exit "$status" ;;
  *) exit 2 ;;
esac
