#!/bin/ash
# 活节点优先（路由器侧，PC 零程序）：
#   1) 经 mihomo controller 实测 AUTO 全成员延迟；
#   2) 把实测活的节点按延迟升序提到 stored 配置 AUTO 列表前部；
#   3) 原子写 + 官方 start.sh 注入 + 三目标验证；失败整份回滚。
# 不改云端唯一链接（四端订阅内容不变），只改本机 stored 配置。
# 由 zip_update.sh 在新订阅应用成功后调用；也可单独 cron 兜底。
LOG=/data/ShellCrash/run/live_priority.log
SRC=/data/ShellCrash/yamls/config.yaml
BAK=/data/ShellCrash/yamls/config.yaml.bak_priority
CTL=http://127.0.0.1:9999
PROXY=http://127.0.0.1:7890
G=https://www.google.com/generate_204
Y=https://www.youtube.com/generate_204
S=https://play.google.com/
WORK=/data/ShellCrash/run/_prio
MAXAUTO=96

log(){ echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOG"; }
verof(){ grep -oE 'fine-clash-version:[0-9]+' "$1" 2>/dev/null | head -1 | cut -d: -f2; }

netok(){
  local g y s
  g=$(curl -s -o /dev/null -w '%{http_code}' --max-time 12 -x "$PROXY" "$G")
  y=$(curl -s -o /dev/null -w '%{http_code}' --max-time 12 -x "$PROXY" "$Y")
  s=$(curl -s -o /dev/null -w '%{http_code}' --max-time 12 -x "$PROXY" "$S")
  LAST_PROBE="$g/$y/$s"
  [ "$g" = 204 ] && [ "$y" = 204 ] && case "$s" in 2*|3*) return 0;; *) return 1;; esac
  return 1
}

# 1) 实测 AUTO 成员延迟 -> "延迟 节点名" 列表
rm -rf "$WORK"; mkdir -p "$WORK" || exit 1
curl -s --max-time 25 "$CTL/group/AUTO/delay?url=$(echo "$G" | sed 's|://|%3A%2F%2F|;s|/|%2F|g')&timeout=1800" > "$WORK/delay.json" || { log "fail delay fetch"; rm -rf "$WORK"; exit 1; }
# delay.json: {"NAME":180,"NAME2":196,...} -> 每行 "delay NAME"，仅保留 delay>0
tr -d '{}"' < "$WORK/delay.json" | tr ',' '\n' \
  | awk -F: '$2 ~ /^[0-9]+$/ && $2+0>0 { print ($2+0) " " $1 }' \
  | sort -n > "$WORK/live.txt"
live_n=$(wc -l < "$WORK/live.txt")
if [ "$live_n" -lt 1 ]; then log "skip no-live-member"; rm -rf "$WORK"; exit 0; fi

# 2) awk 重写 AUTO proxies：活节点按延迟升序在前，其余保持原序，去重且不超上限
awk -v livef="$WORK/live.txt" -v cap="$MAXAUTO" '
BEGIN {
  while ((getline ln < livef) > 0) {
    split(ln, a, " ")
    if (!(a[2] in rank)) { rank[a[2]]=a[1]; order[++m]=a[2] }
  }
}
/^- name: AUTO$/ { ina=1; print; next }
ina==1 && /^  proxies:$/ { ina=2; next }
ina==2 && /^  - / { name=$0; sub(/^  - /,"",name); all[++n]=name; inauto[name]=1; next }
ina==2 && !/^  - / {
  print "  proxies:"
  for (i=1; i<=m; i++) if (order[i] in inauto) { print "  - " order[i]; out[order[i]]=1; cnt++ }
  for (i=1; i<=n && cnt<cap; i++) if (!(all[i] in out)) { print "  - " all[i]; out[all[i]]=1; cnt++ }
  ina=0; print; next
}
{ print }
' "$SRC" > "$SRC.tmp" || { log "fail awk rewrite"; cp -f "$BAK" "$SRC" 2>/dev/null; rm -rf "$WORK"; exit 1; }

# 变更校验：活节点必须真的提到 AUTO 前部
head_live=$(awk '/^- name: AUTO$/{f=1;next} f&&/^  - /{c++; if(c<=3)print $2} f&&!/^  - /&&c>0{exit}' "$SRC.tmp" | tr '\n' ' ')
if [ -z "$head_live" ]; then log "fail no-live-in-head"; rm -f "$SRC.tmp"; rm -rf "$WORK"; exit 1; fi

# 3) 原子替换 + 官方注入重启 + 三目标验证 + 回滚
cp -f "$SRC" "$BAK"
mv -f "$SRC.tmp" "$SRC"
/bin/ash /data/ShellCrash/start.sh start >/dev/null 2>&1
ok=0
for i in 1 2 3 4 5 6 7 8 9; do
  sleep 6
  p=$(netstat -lnt 2>/dev/null | grep -cE ':7890 |:7892 ')
  if netok && [ "$p" -ge 2 ]; then ok=1; break; fi
done
if [ "$ok" = 1 ]; then
  log "OK live=$live_n head=[$head_live] probe=$LAST_PROBE ver=$(verof "$SRC")"
else
  cp -f "$BAK" "$SRC"
  /bin/ash /data/ShellCrash/start.sh start >/dev/null 2>&1
  log "ROLLBACK live=$live_n probe=$LAST_PROBE ver=$(verof "$SRC")"
fi
rm -rf "$WORK"
