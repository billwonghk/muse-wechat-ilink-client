#!/usr/bin/env bash
# iLink 微信（自研客户端版）：流程与旧桥流水线原样一致，只换底层客户端。
# 每一轮脚本运行 = 调一次自研客户端的一次性 poll（getupdates 长轮询，
# 服务端 hold 最多约 35s）：poll 把新消息按旧格式写进 ilink-pending.json
# 并落盘游标后退出；有消息 -> wake，由 worker agent 生成回复；
# 无消息/出错 -> silent。
# 告警闭环（alert-state.json 状态机，与旧桥一致）：
#   - token stale（-14 在 1 小时回退窗口内，poll 退出码 4）：不是失效，
#     安静继续轮询，不告警、不置任何 alert 状态
#   - token 过期：首次立即 wake 报一次，之后每小时复报一次
#   - 轮询连续失败：满 10 分钟才报（防抖动误报），之后每小时复报一次
#   - 恢复：曾告警过的异常恢复正常后 wake 一次 recovered
#   - worker 卡住：processing 超 10 分钟被回收时记 stuck 起点，积压超
#     10 分钟随 pending 的 wake 带 stuck_alert（每小时至多一次）
# 可靠性（与旧桥一致）：
#   - 单实例锁（flock）：重叠触发时后到的实例安静退出
#   - pending 损坏隔离：队列文件不可解析时改名 .corrupt-<epoch> 保留现场
#   - 存活心跳：每轮 touch ilink-heartbeat
# dry-run：不调 poll（poll 自带落盘游标，dry 拉取会真消费消息），
# 只按当前队列状态报决策。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"
CLIENT=$HOME/workspace/wechat-ilink-client/cli.py
CLIENT_DIR=$HOME/workspace/wechat-ilink-client
STATE_DIR=$HOME/hooks/state
mkdir -p "$STATE_DIR"
# 单实例锁：用 fd 持有 flock 到脚本结束。拿不到锁 = 已有实例在跑，安静退出。
exec 9>"$STATE_DIR/ilink2-watch.lock"
if ! flock -n 9; then
  exit 0
fi
# 存活心跳：每轮都 touch。
touch "$STATE_DIR/ilink-heartbeat"
PENDING=$STATE_DIR/ilink-pending.json
PROC=$STATE_DIR/ilink-processing.json
ALERT=$CLIENT_DIR/alert-state.json
POLLLOG=$CLIENT_DIR/poll.log
DRY=${HATCH_HOOK_DRY_RUN:-0}
NOW=$(date +%s)

now() { date '+%Y-%m-%d %H:%M:%S'; }

log_line() {
  [ "$DRY" = "1" ] && return 0
  echo "[$(now)] $1" >> "$POLLLOG"
  trim_poll_log
}

trim_poll_log() {
  [ "$DRY" = "1" ] && return 0
  [ -f "$POLLLOG" ] || return 0
  local n
  n=$(wc -l < "$POLLLOG" 2>/dev/null || echo 0)
  if [ "$n" -gt 500 ] 2>/dev/null; then
    tail -n 500 "$POLLLOG" > "$POLLLOG.trim.$$" && mv "$POLLLOG.trim.$$" "$POLLLOG"
  fi
}

# 队列文件三态计数：空/不存在 -> 0；合法队列 -> 条数；损坏 -> 隔离改名
# 保留现场、打 PENDING_CORRUPT 标记、本轮按 0 处理（与旧桥一致）。
queue_count() {
  local path=$1 n iso
  [ -s "$path" ] || { echo 0; return; }
  if ! jq -e 'type == "object" and (.msgs | type == "array")' "$path" >/dev/null 2>&1; then
    iso="$path.corrupt-$(date +%s)-$$"
    if mv "$path" "$iso" 2>/dev/null; then
      log_line "PENDING_CORRUPT: $path unparseable, quarantined as $iso"
      log "PENDING_CORRUPT: quarantined $path as $iso"
    fi
    echo 0
    return
  fi
  n=$(jq '[.msgs[]?] | length' "$path" 2>/dev/null || echo 0)
  echo "${n:-0}"
}

# 告警状态读写（jq，原子写；dry-run 不写状态）
astate() { jq -r ".$1 // 0" "$ALERT" 2>/dev/null || echo 0; }
aset() {
  [ "$DRY" = "1" ] && return 0
  local tmp="$ALERT.tmp.$$"
  if [ -f "$ALERT" ]; then
    jq --argjson v "$2" ".$1 = \$v" "$ALERT" > "$tmp" 2>/dev/null || echo '{}' > "$tmp"
  else
    jq -n --argjson v "$2" "{\"$1\": \$v}" > "$tmp" 2>/dev/null || echo '{}' > "$tmp"
  fi
  mv "$tmp" "$ALERT" 2>/dev/null || true
}

# 崩溃恢复：上一个 worker 超过 10 分钟没处理完，把消息退回 pending。
# 必须用 -cmin（mv 认领刷新的是 ctime）而非 -mmin，与旧桥一致。
# 待处理队列里还有批次时不回收，避免覆盖未处理的新批次。
pending_msgs=$(queue_count "$PENDING")
if [ -f "$PROC" ] && [ "${pending_msgs:-0}" -eq 0 ] && [ -n "$(find "$PROC" -cmin +10 2>/dev/null || true)" ]; then
  mv "$PROC" "$PENDING"
  log "recovered stale processing file to pending"
  if [ "$(astate stuck_since)" -eq 0 ]; then
    aset stuck_since $((NOW - 600))
  fi
fi

# 有未处理的消息（上一轮拉到、agent 还没吃完）：直接 wake，不再拉新的
if [ -s "$PENDING" ]; then
  cnt=$(queue_count "$PENDING")
  if [ "$cnt" -gt 0 ] 2>/dev/null; then
    log "pending $cnt messages waiting"
    extra=""
    stuck_since=$(astate stuck_since)
    stuck_last=$(astate stuck_last)
    if [ "$stuck_since" -gt 0 ] && [ $((NOW - stuck_since)) -ge 600 ] \
       && [ $((NOW - stuck_last)) -ge 3600 ]; then
      aset stuck_last "$NOW"
      extra=",\"stuck_alert\":true,\"stuck_minutes\":$(( (NOW - stuck_since) / 60 ))"
    fi
    wake "pending_wechat_messages" "{\"count\":$cnt,\"pending_file\":\"$PENDING\"$extra}"
  else
    silent "pending file empty"
  fi
elif [ "$DRY" = "1" ]; then
  # dry-run 不调 poll：poll 会落盘游标，dry 拉取等于真消费
  silent "dry-run: queue empty, poll skipped"
else
  # 一次性 poll（长轮询，timeout 120 封顶，与旧桥一致）
  rc=0
  out=$(timeout 120 python3 "$CLIENT" poll 2>/dev/null) || rc=$?
  if [ "$rc" -eq 4 ]; then
    # 登录态 stale（-14 窗口内）：继续守着等它恢复，安静退出，不告警
    silent "token stale, keep polling"
  elif [ "$rc" -eq 3 ]; then
    # 登录态失效（-14）：首次立即报一次，之后每小时复报一次
    exp_since=$(astate exp_since)
    exp_last=$(astate exp_last)
    if [ "$exp_since" -eq 0 ]; then
      aset exp_since "$NOW"
      aset exp_last "$NOW"
      wake "token_expired" "{}"
    elif [ $((NOW - exp_last)) -ge 3600 ]; then
      aset exp_last "$NOW"
      wake "token_expired" "{\"repeat\":true,\"hours\":$(( (NOW - exp_since) / 3600 ))}"
    else
      silent "token expired, repeat alert throttled"
    fi
  elif [ "$rc" -ne 0 ]; then
    # 轮询失败：连续满 10 分钟才报，之后每小时复报一次
    log_line "POLL_ERROR rc=$rc out=$(printf '%s' "${out:-}" | head -c 200)"
    err_since=$(astate err_since)
    if [ "$err_since" -eq 0 ]; then
      aset err_since "$NOW"
      err_since=$NOW
    fi
    err_last=$(astate err_last)
    err_dur=$((NOW - err_since))
    if [ "$err_dur" -ge 600 ] && { [ "$err_last" -eq 0 ] || [ $((NOW - err_last)) -ge 3600 ]; }; then
      aset err_last "$NOW"
      wake "poll_failing" "{\"minutes\":$((err_dur / 60))}"
    else
      silent "poll error"
    fi
  else
    # 轮询成功：先做恢复记账（曾告警过的异常恢复了要报平安）
    recovered=""
    exp_since=$(astate exp_since)
    err_since=$(astate err_since)
    if [ ! -f "$PROC" ] && [ "$(astate stuck_since)" -gt 0 ]; then
      aset stuck_since 0
      aset stuck_last 0
    fi
    if [ "$exp_since" -gt 0 ]; then
      recovered="{\"kind\":\"token\",\"minutes\":$(( (NOW - exp_since) / 60 ))}"
      aset exp_since 0
      aset exp_last 0
    elif [ "$err_since" -gt 0 ]; then
      if [ "$(astate err_last)" -gt 0 ]; then
        recovered="{\"kind\":\"poll_error\",\"minutes\":$(( (NOW - err_since) / 60 ))}"
      fi
      aset err_since 0
      aset err_last 0
    fi
    cnt=$(queue_count "$PENDING")
    rec_extra=""
    if [ -n "$recovered" ]; then rec_extra=",\"recovered\":$recovered"; fi
    if [ "${cnt:-0}" -gt 0 ] 2>/dev/null; then
      log "received $cnt messages"
      wake "new_wechat_messages" "{\"count\":$cnt,\"pending_file\":\"$PENDING\"$rec_extra}"
    elif [ -n "$recovered" ]; then
      wake "recovered" "$recovered"
    else
      silent "no new messages"
    fi
  fi
fi
