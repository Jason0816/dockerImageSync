#!/usr/bin/env bash
# 带「无进展检测」的命令包装器。
#
# 为什么不用日志静默判断：skopeo 在传输单个大层时不会输出任何行，
# 日志静默并不代表卡死（实测 4.6 GB 的层可以静默十几分钟）。
# 这里改为监控 /proc/net/dev 的累计收发字节：
#   连续 N 分钟网络增量低于阈值 → 判定为「没有实际传输」并终止。
#
# 用法：
#   STALL_MINUTES=30 bash scripts/run_with_watchdog.sh python3 scripts/sync_with_skopeo.py
#
# 环境变量：
#   STALL_MINUTES     连续多少分钟无进展就终止，默认 30
#   THRESHOLD_BYTES   每分钟网络增量低于此值视为无进展，默认 1 MiB
#   WATCHDOG_INTERVAL 采样间隔秒数，默认 60

set -uo pipefail

STALL_MINUTES="${STALL_MINUTES:-30}"
THRESHOLD_BYTES="${THRESHOLD_BYTES:-1048576}"
INTERVAL="${WATCHDOG_INTERVAL:-60}"

if ! [[ "$STALL_MINUTES" =~ ^[0-9]+$ ]] || [ "$STALL_MINUTES" -lt 1 ]; then
  STALL_MINUTES=30
fi

# 累计所有非 lo 接口的收发字节
net_bytes() {
  awk 'NR>2 && $1 !~ /^lo:/ { gsub(/:/, "", $1); s += $2 + $10 } END { printf "%d", s+0 }' /proc/net/dev 2>/dev/null || echo 0
}

if [ "$#" -eq 0 ]; then
  echo "用法: $0 <命令> [参数...]" >&2
  exit 2
fi

echo "[看门狗] 启动：连续 ${STALL_MINUTES} 分钟网络增量低于 ${THRESHOLD_BYTES} 字节即终止"
echo "[看门狗] 监控命令：$*"

"$@" &
CHILD=$!

prev=$(net_bytes)
idle=0
tick=0
killed=0

while kill -0 "$CHILD" 2>/dev/null; do
  sleep "$INTERVAL"
  # 子进程可能在这段时间内结束
  kill -0 "$CHILD" 2>/dev/null || break

  tick=$((tick + 1))
  cur=$(net_bytes)
  delta=$((cur - prev))
  prev=$cur

  if [ "$delta" -lt "$THRESHOLD_BYTES" ]; then
    idle=$((idle + 1))
    echo "[看门狗] 第 ${tick} 次采样：增量 ${delta} 字节，连续无进展 ${idle}/${STALL_MINUTES} 分钟"
    if [ "$idle" -ge "$STALL_MINUTES" ]; then
      echo "::error title=同步疑似卡住::连续 ${STALL_MINUTES} 分钟网络增量低于 ${THRESHOLD_BYTES} 字节，已终止"
      kill -TERM "$CHILD" 2>/dev/null || true
      sleep 5
      kill -9 "$CHILD" 2>/dev/null || true
      killed=1
      break
    fi
  else
    if [ "$idle" -gt 0 ]; then
      echo "[看门狗] 第 ${tick} 次采样：恢复传输（增量 ${delta} 字节）"
    fi
    idle=0
  fi
done

wait "$CHILD"
RC=$?

if [ "$killed" -eq 1 ]; then
  echo "[看门狗] 已因无进展终止子进程"
  exit 124
fi

echo "[看门狗] 子进程正常结束，退出码 ${RC}"
exit "$RC"
