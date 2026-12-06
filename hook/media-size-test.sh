#!/usr/bin/env bash
# 视频大小测试：把一段视频压成几个不同大小，逐个发给主人，找出从多大开始发不出去。
# 纯脚本，不经过 Muse、不耗 token。会真的往主人微信发消息，跑之前须经主人同意。
#
# 用法：bash hook/media-size-test.sh <视频路径> [目标大小MB ...]
#   默认目标大小：0.5 1 2 5
# 每个版本先发一条文字标签（"大小测试 1/4：约 0.5 MB"），再发视频，方便在手机上对照。
# 结果打印成表，同时追加到客户端目录的 media-size-test.log；
# 失败的完整错误（卡在哪一段、传了多少字节、用了多久）在 send-errors.log。
# 注意：脚本只知道接口有没有返回成功；手机上到底收没收到，要主人对照标签确认。
set -uo pipefail

CLIENT_DIR=${ILINK_CLIENT_DIR:-$HOME/workspace/wechat-ilink-client}
CLIENT=$CLIENT_DIR/cli.py
SRC=${1:-}
shift || true
SIZES=("$@")
[ ${#SIZES[@]} -gt 0 ] || SIZES=(0.5 1 2 5)

if [ -z "$SRC" ] || [ ! -f "$SRC" ]; then
  echo "用法：bash hook/media-size-test.sh <视频路径> [目标大小MB ...]"; exit 2
fi
for bin in ffmpeg ffprobe jq; do
  command -v "$bin" >/dev/null || { echo "缺少 $bin，无法测试"; exit 2; }
done
OWNER=$(jq -r '.owner_ids[0] // empty' "$CLIENT_DIR/owner.json" 2>/dev/null || true)
[ -n "$OWNER" ] || { echo "owner.json 里没有主人账号"; exit 2; }

DUR=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$SRC")
[ -n "$DUR" ] || { echo "读不出视频时长"; exit 2; }
WORK=$CLIENT_DIR/media/size-test-$(date +%s)
mkdir -p "$WORK"
LOG=$CLIENT_DIR/media-size-test.log
TOTAL=${#SIZES[@]}
printf '%-6s %-10s %-10s %-8s %s\n' "序号" "目标MB" "实际字节" "耗时秒" "结果" | tee -a "$LOG"

i=0
for mb in "${SIZES[@]}"; do
  i=$((i + 1))
  out="$WORK/test-${mb}MB.mp4"
  # 视频码率 = 目标字节 × 8 ÷ 时长 − 音频 64 kbps；最低给到 100 kbps
  vbr=$(awk -v mb="$mb" -v d="$DUR" 'BEGIN{b=mb*1024*1024*8/d - 64000; if(b<100000)b=100000; printf "%d", b}')
  ffmpeg -v error -y -i "$SRC" -c:v libx264 -preset veryfast -b:v "$vbr" -maxrate "$vbr" \
         -bufsize "$((vbr * 2))" -c:a aac -b:a 64k -movflags +faststart "$out"
  bytes=$(stat -c %s "$out" 2>/dev/null || echo 0)
  key="sizetest-$(basename "$WORK")-$i"
  t0=$(date +%s.%N)
  res=$(python3 "$CLIENT" send "$OWNER" auto "大小测试 $i/$TOTAL：约 $mb MB" \
        --file "$out" --kind video --key "$key" 2>&1 | tail -1)
  t1=$(date +%s.%N)
  secs=$(awk -v a="$t0" -v b="$t1" 'BEGIN{printf "%.1f", b-a}')
  printf '%-6s %-10s %-10s %-8s %s\n' "$i" "$mb" "$bytes" "$secs" "$res" | tee -a "$LOG"
done
echo "测试文件在 $WORK；失败详情见 $CLIENT_DIR/send-errors.log"
