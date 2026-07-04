#!/usr/bin/env zsh
set -euo pipefail

# 日志轮转(copy-truncate)。launchd 会一直持有 StandardOutPath / StandardErrorPath 的
# 打开句柄,所以绝不能对正在写入的日志文件做 rename —— 那样会把句柄留在旧 inode 上、
# 新日志写进一个已被改名的文件。这里改用 copy-truncate:先把当前内容压缩成带时间戳的
# .gz 归档,再原地清空(: > file),launchd 的句柄继续写同一个(现已清空的)文件。
#
# 触发条件:单个 *.log 超过 OWQ_LOG_MAX_BYTES(默认 ~10MB)。每个日志保留最近
# OWQ_LOG_KEEP 份归档(默认 7)。可用 OWQ_LOG_DIR 指定单一目录;不指定时轮转仓库内
# data/logs,并在存在时一并轮转标准 launchd 日志目录 ~/Library/Logs/OurWorldsQuant。

ROOT_DIR="${OWQ_ROOT_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
cd "$ROOT_DIR"

MAX_BYTES="${OWQ_LOG_MAX_BYTES:-10485760}"
KEEP="${OWQ_LOG_KEEP:-7}"

typeset -a LOG_DIRS
if [[ -n "${OWQ_LOG_DIR:-}" ]]; then
  LOG_DIRS=("$OWQ_LOG_DIR")
else
  LOG_DIRS=("data/logs")
  if [[ -d "$HOME/Library/Logs/OurWorldsQuant" ]]; then
    LOG_DIRS+=("$HOME/Library/Logs/OurWorldsQuant")
  fi
fi

file_size() {
  # 字节大小,兼容 BSD(macOS)与 GNU(Linux)stat。
  stat -f%z "$1" 2>/dev/null || stat -c%s "$1" 2>/dev/null || echo 0
}

rotated=0
for dir in "${LOG_DIRS[@]}"; do
  [[ -d "$dir" ]] || continue
  # (.N):仅普通文件 + nullglob(无匹配不报错)。
  for log in "$dir"/*.log(.N); do
    size="$(file_size "$log")"
    if (( size <= MAX_BYTES )); then
      continue
    fi
    ts="$(date -u +%Y%m%d-%H%M%S)"
    gzip -c -- "$log" > "${log}.${ts}.gz"
    : > "$log"
    rotated=$((rotated + 1))
    # 按修改时间新→旧排序(Nom),保留最新 KEEP 份,其余删除。用 ${(@)...} 保证切片
    # 展开为多个独立词(带引号的普通数组切片在 zsh 里会被拼成单个词,导致 rm 无效)。
    typeset -a archives
    archives=(${log}.*.gz(.Nom))
    if (( ${#archives} > KEEP )); then
      rm -f -- "${(@)archives[$((KEEP + 1)),-1]}"
    fi
  done
done

echo "rotate-logs: rotated ${rotated} file(s) (max ${MAX_BYTES} bytes, keep ${KEEP}, dirs: ${LOG_DIRS[*]})"
