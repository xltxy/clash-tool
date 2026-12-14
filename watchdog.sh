#!/bin/bash
# Clash 出网看门狗
#
# 机场会频繁轮换节点入口 IP（实测 10~30 分钟一次）。mihomo 会复用已建立的
# 拨号目标，指向已废弃的旧入口时节点会静默失效(alive=false, delay=0)，
# 且不会自动重新解析。此时重启 clash 即可清掉缓存并恢复。
#
# 判定逻辑：
#   - clash 进程没在跑   -> 立即拉起（无歧义，不存在抖动风险）
#   - 探活失败            -> 连续 2 次才重启，避免瞬时抖动导致反复重启
#   - 30 分钟内最多重启 2 次
#
# 只负责"把 clash 拉起来/重启刷新解析"，**不碰节点选择**。
# 早期版本在重启后仍探活失败时会扫描节点并强制改写 FSCloud/自动选择/故障转移，
# 但它取的是 API 顺序里第一个可用节点而非延迟最低的（实测 582ms vs 286ms），
# 会把用户手动选好的节点覆盖成更差的。节点选择交给 clash-tool node 手动处理。
set -u
PROXY=http://127.0.0.1:7890
STATE_DIR=/tmp/clash-watchdog
mkdir -p "$STATE_DIR"
FAIL_FILE="$STATE_DIR/fail"
RATE_FILE="$STATE_DIR/restart_times"
URL=http://www.gstatic.com/generate_204

alive() {
  timeout 12 curl -s -x "$PROXY" -o /dev/null -w "%{http_code}" --max-time 10 "$URL" 2>/dev/null | grep -q "^204$"
}

now=$(date +%s)
recent=$(awk -v cutoff=$((now-1800)) '$1 > cutoff' "$RATE_FILE" 2>/dev/null | wc -l)
if [ "$recent" -ge 2 ]; then
  echo "$(date +%F\ %T) 30 分钟内已重启 $recent 次，本轮跳过"
  exit 0
fi

# 进程没在跑 -> 立即拉起
if ! systemctl --user is-active clash >/dev/null 2>&1; then
  echo "$(date +%F\ %T) clash 未运行，立即拉起"
  systemctl --user start clash
  echo "$now" >> "$RATE_FILE"
  rm -f "$FAIL_FILE"
  sleep 8
  if alive; then
    echo "$(date +%F\ %T) 已恢复"
  else
    echo "$(date +%F\ %T) 拉起后仍不可用"
  fi
  exit 0
fi

# 进程在，但出网不通
if alive; then
  rm -f "$FAIL_FILE"
  exit 0
fi

f=$(cat "$FAIL_FILE" 2>/dev/null || echo 0)
f=$((f + 1))
echo "$f" > "$FAIL_FILE"
echo "$(date +%F\ %T) 探活失败 (第 $f 次)"
if [ "$f" -lt 2 ]; then
  exit 0
fi

echo "$(date +%F\ %T) 连续失败 2 次，重启 clash 以刷新节点解析"
systemctl --user restart clash
echo "$now" >> "$RATE_FILE"
rm -f "$FAIL_FILE"
sleep 8

if alive; then
  echo "$(date +%F\ %T) 重启后已恢复"
  exit 0
fi

echo "$(date +%F\ %T) 重启后仍未恢复，请手动切换节点: clash-tool node"
exit 0
