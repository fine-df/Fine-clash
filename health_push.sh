#!/bin/sh
# 中国侧健康快照写入器（路由器本地执行；PC 零程序）。
# 经 mihomo external controller 实测 AUTO 组节点 -> 取活节点名后缀 8 位指纹
# -> 生成 source_health.json -> GitHub Data API 推送（commit 带 [skip ci]，
# 避免 push 再次触发 CI 造成循环）。CI 每小时 17 分读本快照构建订阅，
# 快照 TTL 10 分钟：本脚本每小时 15 分推一次，构建时快照约 2 分钟新鲜。
#
# fail-closed：API 失败 / 无活节点 / 无 sha / PUT 非 200 一律不覆盖旧快照。
set -u
BASE=/data/ShellCrash
CTRL=http://127.0.0.1:9999
TOKEN_FILE=$BASE/configs/.gh_token
API=https://api.github.com/repos/fine-df/Fine-clash/contents/source_health.json
LOG=$BASE/run/health_push.log
URL_ENC=https%3A%2F%2Fwww.google.com%2Fgenerate_204
W=/tmp/health_push.$$

log() { echo "[$(date -u +%H:%M:%S)] $*" >> "$LOG"; }
cleanup() { rm -f "$W".delay "$W".hash "$W".json "$W".put "$W".resp; }
trap cleanup EXIT HUP INT TERM

mkdir -p "$BASE/run" 2>/dev/null
[ -s "$TOKEN_FILE" ] || { log "FAIL no token file"; exit 1; }
TOKEN=$(cat "$TOKEN_FILE")

# 1) 实测 AUTO 组延迟（一次 API 拿全部成员，路由器无并发能力）
curl -s --max-time 45 "$CTRL/group/AUTO/delay?url=$URL_ENC&timeout=2500" > "$W.delay" \
  || { log "FAIL delay api"; exit 1; }
grep -q '"' "$W.delay" || { log "FAIL delay empty"; exit 1; }
grep -q '"message"' "$W.delay" && { log "FAIL delay error: $(head -c 120 "$W.delay")"; exit 1; }

# 2) 活节点名 -> 后缀 8 位 hash（节点名形如 SD-ss-181711666-61c45862）
# delay.json 紧凑格式 {"NAME":delay,...}；先拆行再取 delay>0 的键。
tr -d '{}"' < "$W.delay" | tr ',' '\n' \
  | awk -F: '$2+0>0 { n=$1; sub(/.*-/, "", n);
      if (length(n)==8 && n ~ /^[0-9a-f]+$/) print n }' \
  | sort -u > "$W.hash"
LIVE=$(wc -l < "$W.hash" | tr -d ' ')
[ "$LIVE" -gt 0 ] || { log "FAIL no live node"; exit 1; }

# 3) 生成快照 JSON（单一时间戳；sources 留空——路由器无源归属信息，
#    build_final 换源判据用的是 live_node_hashes 数量，不依赖 sources）
ASOF=$(date -u +%Y-%m-%dT%H:%M:%SZ)
{
  printf '{\n  "measurement": "China-side router AUTO-group mihomo delay (google generate_204)",\n'
  printf '  "sources": {},\n  "live_node_hashes": [\n'
  awk -v n="$LIVE" '{ printf "    \"%s\"%s\n", $0, (NR==n ? "" : ",") }' "$W.hash"
  printf '  ],\n  "as_of": "%s"\n}\n' "$ASOF"
} > "$W.json"

# 4) 取当前文件 sha（更新 GitHub 文件必带）
SHA=$(curl -s --max-time 25 -H "Authorization: Bearer $TOKEN" \
      -H "Accept: application/vnd.github+json" "$API" \
      | grep -o '"sha" *: *"[0-9a-f]*"' | head -1 | cut -d'"' -f4)
[ -n "$SHA" ] || { log "FAIL no sha"; exit 1; }

# 5) base64 内容 + PUT 提交
B64=$(base64 -w0 < "$W.json" 2>/dev/null || base64 < "$W.json" | tr -d '\n')
printf '{"message":"[skip ci] china health %s","content":"%s","sha":"%s","branch":"main"}\n' \
  "$ASOF" "$B64" "$SHA" > "$W.put"
RC=$(curl -s --max-time 30 -o "$W.resp" -w '%{http_code}' -X PUT \
      -H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github+json" \
      -H "Content-Type: application/json" --data-binary @"$W.put" "$API")
[ "$RC" = "200" ] || { log "FAIL put rc=$RC $(head -c 160 "$W.resp")"; exit 1; }

log "OK live=$LIVE as_of=$ASOF"
