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
# 提速（参照旧桥 gfydfhcf/wechat-ilink-muse-bridge，MIT）：
#   - 入队即点亮"正在输入"：poll 落盘后自己点亮；队列积压时本脚本每轮续亮
#   - 按批次唤醒：同一批消息只唤醒一次；超过 180 秒没人认领、且没有 worker
#     在干活，才补唤醒一次（不再每 5 秒唤醒、堆出空转回合）
#   - 热态守候：worker 回复后运行 hook/ilink-warm-wait.sh 守候，维护
#     ilink-warm.json 心跳；心跳新鲜时本脚本只落盘、不重复 wake，
#     守候中的 worker 几秒内自己认领，跳过冷启动。心跳过期自动恢复 wake。
# 路径：客户端目录用环境变量 ILINK_CLIENT_DIR 指定，默认 ~/workspace/wechat-ilink-client。
# dry-run：不调 poll（poll 自带落盘游标，dry 拉取会真消费消息），
# 只按当前队列状态报决策。
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"
CLIENT_DIR=${ILINK_CLIENT_DIR:-$HOME/workspace/wechat-ilink-client}
CLIENT=$CLIENT_DIR/cli.py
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
WARM=$STATE_DIR/ilink-warm.json
# 唤醒记账：同一批消息只唤醒一次（批次 = 队列第一条的 message_id）。
# 已唤醒过的批次，只有在超过 REWAKE_S 秒仍没人认领、且没有 worker 在干活时
# 才补唤醒一次。180 秒按冷启动 1~3 分钟的上限定，拿到实测数据后再调。
WAKEMARK=$STATE_DIR/ilink-wake.json
REWAKE_S=${ILINK_REWAKE_S:-180}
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

# 热态守候是否在岗：ilink-warm.json 心跳 45 秒内、且未过总时长上限
# （45 秒与旧桥一致：守候脚本每 5 秒刷新一次心跳，留足余量）。
warm_alive() {
  [ -f "$WARM" ] || return 1
  local hb until_n
  hb=$(jq -r '.heartbeat // 0' "$WARM" 2>/dev/null || echo 0)
  until_n=$(jq -r '.until // 0' "$WARM" 2>/dev/null || echo 0)
  case "$hb" in ''|*[!0-9]*) return 1 ;; esac
  case "$until_n" in ''|*[!0-9]*) return 1 ;; esac
  [ $((NOW - hb)) -le 45 ] && [ "$until_n" -gt "$NOW" ]
}

# 按批次去重的唤醒：避免积压期间每 5 秒唤醒一次、在旁聊里堆出几十个空转回合。
wake_batch() {
  local reason=$1 payload=$2 batch last_b last_at
  batch=$(jq -r '.msgs[0].message_id // empty' "$PENDING" 2>/dev/null || true)
  [ -n "$batch" ] || batch="nomid-$(cksum < "$PENDING" 2>/dev/null | cut -d' ' -f1)"
  last_b=$(jq -r '.batch // empty' "$WAKEMARK" 2>/dev/null || true)
  last_at=$(jq -r '.at // 0' "$WAKEMARK" 2>/dev/null || echo 0)
  case "$last_at" in ''|*[!0-9]*) last_at=0 ;; esac
  if [ "$batch" = "$last_b" ]; then
    if [ -f "$PROC" ]; then
      silent "batch $batch already woken, worker busy"
      return 0
    fi
    if [ $((NOW - last_at)) -lt "$REWAKE_S" ]; then
      silent "batch $batch already woken $((NOW - last_at))s ago, waiting for claim"
      return 0
    fi
    log_line "REWAKE batch $batch unclaimed for $((NOW - last_at))s"
  fi
  if [ "$DRY" != "1" ]; then
    local tmp="$WAKEMARK.tmp.$$"
    jq -n --arg b "$batch" --argjson a "$NOW" '{batch: $b, at: $a}' > "$tmp" 2>/dev/null \
      && mv "$tmp" "$WAKEMARK" 2>/dev/null || true
  fi
  wake "$reason" "$payload"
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
    # 积压期间续亮"正在输入"（队列里只有主人的消息，poll 已过滤）
    if [ "$DRY" != "1" ]; then
      sender=$(jq -r '.msgs[0].from_user_id // empty' "$PENDING" 2>/dev/null || true)
      if [ -n "$sender" ]; then
        python3 "$CLIENT" typing "$sender" start >/dev/null 2>&1 || true
      fi
    fi
    if warm_alive; then
      silent "warm worker on duty, $cnt pending left to it"
    else
      wake_batch "pending_wechat_messages" "{\"count\":$cnt,\"pending_file\":\"$PENDING\"$extra}"
    fi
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
    filtered=$(printf '%s' "${out:-}" | jq -r '.filtered // 0' 2>/dev/null || echo 0)
    if [ "${filtered:-0}" -gt 0 ] 2>/dev/null; then
      log_line "FILTERED $filtered message(s) from non-owner senders (see unknown_senders.json)"
    fi
    cnt=$(queue_count "$PENDING")
    rec_extra=""
    if [ -n "$recovered" ]; then rec_extra=",\"recovered\":$recovered"; fi
    if [ "${cnt:-0}" -gt 0 ] 2>/dev/null; then
      log "received $cnt messages"
      if [ -z "$recovered" ] && warm_alive; then
        # 守候中的 worker 会在数秒内自己认领；带 recovered 时照常 wake，
        # 免得恢复通知被吞掉（两个 worker 靠 mv 原子认领仲裁，不会重复处理）
        silent "warm worker on duty, batch left to it"
      elif [ -n "$recovered" ]; then
        # 带恢复通知的唤醒照常发，不参与批次去重（免得恢复通知被吞掉）
        wake "new_wechat_messages" "{\"count\":$cnt,\"pending_file\":\"$PENDING\"$rec_extra}"
      else
        wake_batch "new_wechat_messages" "{\"count\":$cnt,\"pending_file\":\"$PENDING\"}"
      fi
    elif [ -n "$recovered" ]; then
      wake "recovered" "$recovered"
    else
      silent "no new messages"
    fi
  fi
fi
