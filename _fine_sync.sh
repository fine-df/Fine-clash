#!/bin/ash
# 订阅结构契约校验库：check_groups() / vercmp()，供 CI 与测试 source 调用。
# 路由器侧同步由 ShellCrash 官方 task.sh 104 与 zip_update.sh 负责；
# 本文件不下载、不写配置、不重启核心。
PATH=$PATH:/tmp/ShellCrash:/tmp/ctest:/data/clash/bin
export PATH

# vercmp REMOTE LOCAL -> 0 表示 REMOTE 严格更新。
# 版本号是 14 位零填充时间戳，用 awk 按数值比较，避免 BusyBox 32 位溢出。
vercmp() {
    r="$1"; l="$2"
    [ -z "$r" ] && return 1
    [ -z "$l" ] && return 0
    [ "$r" = "$l" ] && return 1
    if command -v awk >/dev/null 2>&1; then
        awk -v a="$r" -v b="$l" 'BEGIN{ if (a ~ /^[0-9]+$/ && b ~ /^[0-9]+$/) { exit (a+0 > b+0) ? 0 : 1 }; exit (a > b) ? 0 : 1 }'
        return $?
    fi
    [ "$r" '<' "$l" ] && return 1
    return 0
}

# check_groups FILE -> 0 表示配置满足生成器契约（Fine+AUTO 组、必需路由
# 规则、无风险标记）。失败打印 sync_fail_* 原因并返回 1。
check_groups() {
    f="$1"
    grep -q '^mode: rule$' "$f" || { echo "sync_fail_not_rule_mode"; return 1; }
    grep -Eq '^[[:space:]]*- name: Fine$' "$f" || { echo "sync_fail_no_fine_group"; return 1; }
    grep -Eq '^[[:space:]]*- name: AUTO$' "$f" || { echo "sync_fail_no_auto_group"; return 1; }
    grep -q '  - AUTO' "$f" || { echo "sync_fail_fine_no_auto"; return 1; }
    grep -q '  - DIRECT' "$f" || { echo "sync_fail_fine_no_direct"; return 1; }
    grep -q 'DOMAIN-SUFFIX,youtube.com,Fine' "$f" || { echo "sync_fail_no_video_rule"; return 1; }
    grep -q 'DOMAIN-SUFFIX,play.google.com,Fine' "$f" || { echo "sync_fail_no_store_rule"; return 1; }
    grep -q 'DOMAIN-SUFFIX,gemini.google.com,Fine' "$f" || { echo "sync_fail_no_gemini_rule"; return 1; }
    grep -q 'DOMAIN-SUFFIX,x.com,Fine' "$f" || { echo "sync_fail_no_x_rule"; return 1; }
    grep -q 'DOMAIN-SUFFIX,github.com,Fine' "$f" || { echo "sync_fail_no_github_rule"; return 1; }
    grep -q 'DOMAIN-SUFFIX,cn,DIRECT' "$f" || { echo "sync_fail_no_cn_rule"; return 1; }
    grep -q 'DOMAIN-SUFFIX,qq.com,DIRECT' "$f" || { echo "sync_fail_no_qq_rule"; return 1; }
    grep -q 'DOMAIN-SUFFIX,mi.com,DIRECT' "$f" || { echo "sync_fail_no_xiaomi_rule"; return 1; }
    grep -q 'IP-CIDR,192.168.0.0/16,DIRECT,no-resolve' "$f" || { echo "sync_fail_no_private_lan_rule"; return 1; }
    grep -q 'GEOIP,CN,DIRECT' "$f" || { echo "sync_fail_no_cn_direct"; return 1; }
    grep -q 'MATCH,Fine' "$f" || { echo "sync_fail_no_match_fine"; return 1; }
    grep -Eq 'GEOSITE,' "$f" && { echo "sync_fail_geosite_dependency"; return 1; }
    grep -Eq 'proxy-providers:' "$f" && { echo "sync_fail_obsolete_provider_architecture"; return 1; }
    grep -Eq 'cont\.bbkcdpub\.com|token=' "$f" && { echo "sync_fail_public_profile_contains_token"; return 1; }
    grep -Eq 'fine_final.yaml|fine-override:' "$f" && { echo "sync_fail_obsolete_profile"; return 1; }
    return 0
}
