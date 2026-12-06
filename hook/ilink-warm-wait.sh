#!/usr/bin/env bash
# 回复后守候（warm wait）：worker 回完一条后不立刻退出，运行本脚本守候一段时间。
# 守候期间用户再发消息，由这个已经加载好上下文的 worker 直接认领处理，
# 不用再冷启动一个新的 worker（冷启动要重新唤醒、重读上下文，是回复慢的主因）。
#
# 移植自 gfydfhcf/wechat-ilink-muse-bridge 的 examples/muse-hook/ilink-warm-wait.sh
# （MIT License, Copyright (c) 2026 gfydfhcf），按本仓库的状态目录改写。
#
# 协议：本脚本独占维护标记文件 $STATE_DIR/ilink-warm.json
# （{since, activity, heartbeat, until}）。标记心跳新鲜时，ilink-watch.sh 不会再
# wake 第二个 worker——本脚本几秒内就会看到队列，由当前 worker 认领。
# worker 死掉后心跳过期，ilink-watch.sh 自动恢复正常 wake（自愈）。
#
# 守候只是一个 shell 循环在看本地文件，不调模型，不耗 token。
#
# 每次回复后运行一次。它会阻塞、刷新心跳，最后只打印一行：
#   NEW_MESSAGES  队列里有新批次——去认领并处理，不要重读上下文文件
#   IDLE_TIMEOUT  ILINK_WARM_IDLE 秒内没人说话——安静结束
#   TOTAL_CAP     这次守候会话累计到 ILINK_WARM_TOTAL 秒——结束（下一条消息走冷启动）
#
# 环境变量：ILINK_WARM_IDLE（默认 180）、ILINK_WARM_TOTAL（默认 1800）、
#           ILINK_WARM_POLL（默认 5）。默认值与旧桥生产配置一致。
set -uo pipefail

STATE_DIR=$HOME/hooks/state
WARM=$STATE_DIR/ilink-warm.json
PENDING=$STATE_DIR/ilink-pending.json
IDLE=${ILINK_WARM_IDLE:-180}
TOTAL=${ILINK_WARM_TOTAL:-1800}
POLL=${ILINK_WARM_POLL:-5}
mkdir -p "$STATE_DIR"

now_s=$(date +%s)
# 沿用已有标记的 since，让总时长上限覆盖整个守候会话（多次守候连续累计）；
# 死掉的会话留下的标记，其上限已过，本次调用会立即结束。
since=$now_s
if [ -f "$WARM" ]; then
  prev=$(jq -r '.since // empty' "$WARM" 2>/dev/null || true)
  case "$prev" in ''|*[!0-9]*) prev="" ;; esac
  [ -n "$prev" ] && since=$prev
fi
activity=$now_s
cap=$((since + TOTAL))
deadline=$((activity + IDLE))
[ "$deadline" -gt "$cap" ] && deadline=$cap

write_marker() {
  local tmp="$WARM.tmp.$$"
  jq -n --argjson s "$since" --argjson a "$activity" \
        --argjson h "$(date +%s)" --argjson u "$cap" \
        '{since: $s, activity: $a, heartbeat: $h, until: $u}' \
        > "$tmp" 2>/dev/null && mv "$tmp" "$WARM" 2>/dev/null || true
}
write_marker

while :; do
  n=$(date +%s)
  if [ -s "$PENDING" ]; then
    cnt=$(jq '[.msgs[]?] | length' "$PENDING" 2>/dev/null || echo 0)
    if [ "${cnt:-0}" -gt 0 ] 2>/dev/null; then
      # 保留标记：worker 若在认领前死掉，心跳过期会让 ilink-watch.sh 恢复 wake。
      echo NEW_MESSAGES
      exit 0
    fi
  fi
  if [ "$n" -ge "$deadline" ]; then
    rm -f "$WARM"
    if [ "$n" -ge "$cap" ]; then echo TOTAL_CAP; else echo IDLE_TIMEOUT; fi
    exit 0
  fi
  write_marker
  sleep "$POLL"
done
