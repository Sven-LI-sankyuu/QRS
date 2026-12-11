#!/usr/bin/env bash
# CI 与本地使用同一份官方 IB API 原件和摘要，安装到明确指定的 Python 环境。
set -Eeuo pipefail
python="${1:?请指定 Python 路径}"
output="${2:?请指定证据目录}"
mkdir -p "$output"
output="$(cd "$output" && pwd)"
launcher=()
selected="${QRS_DOWNLOAD_LAUNCHER:-$(git config --get qrs.downloadLauncher || test "$?" = 1)}"
if [[ -n "$selected" && "$selected" != none ]]; then
  [[ -x "$selected" ]] || { echo "下载启动器不可执行：$selected" >&2; exit 2; }
  launcher=("$selected")
fi
url=https://interactivebrokers.github.io/downloads/twsapi_macunix.1050.02.zip
"${launcher[@]}" curl --fail --location --head --max-time 120 "$url" > "$output/headers.txt"
df -Pk "$output" > "$output/disk-before.txt"
"${launcher[@]}" curl --fail --location --retry 3 --max-time 300 --continue-at - --output "$output/twsapi.zip" "$url"
echo "673129e5cba58c4d77bc40647265f84ea42f605eccf88fa4c1221d62d12454f3  $output/twsapi.zip" | sha256sum --check
unzip -tq "$output/twsapi.zip"
unzip -qo "$output/twsapi.zip" -d "$output/source"
"${launcher[@]}" uv pip install --python "$python" "$output/source/IBJts/source/pythonclient"
"$python" -c 'from importlib.metadata import version; assert version("ibapi") == "10.50.2"; print(version("ibapi"))'
