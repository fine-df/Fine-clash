# -*- coding: utf-8 -*-
"""Fine-Clash: 聚合公共免费源，生成唯一四端兼容订阅 live_clash.yaml。

系统契约（改动不得破坏）:
- 输出为自包含平面 Clash YAML：无 proxy-providers、无 GEOSITE、节点名纯
  ASCII。Shadowrocket / mihomo / ShellCrash / PC 四端都必须能直接解析。
- 组结构：Fine(select, AUTO+DIRECT+全量节点, 默认 AUTO) + AUTO(隐藏
  url-test, 上限 MAX_AUTOTEST_NODES —— Shadowrocket 蜂窝更新会因超大
  url-test 组挂起)。
- 健康快照 source_health.json 仅由中国侧 china_health.py 写入，CI 只读；
  缺失/过期/畸形一律视为未知，不作为正面证据。
- fail-closed：任何源失败、门控全灭、探测崩溃都拒绝覆盖现有订阅。
- 免费源为唯一上游，禁止任何付费机场。

流程: collect_flat(源聚合+健康排序+补源) -> probe_service_healthy_nodes
(Google 准入门控) -> build_config -> atomic_write_text(live_clash.yaml)。
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

OUT = Path("live_clash.yaml")
UA = "Fine-clash-builder/1.0 (+https://github.com/fine-df/Fine-clash)"

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

SOURCES = [
    {"id": "au-main", "url": "https://raw.githubusercontent.com/Au1rxx/free-vpn-subscriptions/main/output/clash.yaml", "prefix": "AU-", "take": 800},
    {"id": "share-daily", "url": "https://raw.githubusercontent.com/share-daily/node/main/clash.yaml", "prefix": "SD-", "take": 600},
    {"id": "dsh-vpn", "url": "https://raw.githubusercontent.com/guhaoxin123/dsh-vpn/main/clash.yaml", "prefix": "DS-", "take": 600},
    {"id": "haiwanai", "url": "https://raw.githubusercontent.com/haiwanai/free-nodes/main/sub.yaml", "prefix": "HW-", "take": 200},
    {"id": "free-vpn-lz", "url": "https://raw.githubusercontent.com/lorenzazy7kenyon/free-vpn-subscriptions/main/output/clash.yaml", "prefix": "LZ-", "take": 400},
    {"id": "vpn-crawler", "url": "https://raw.githubusercontent.com/Berlinye555/vpn-node-crawler/main/output/clash.yaml", "prefix": "BN-", "take": 300},
]
_LAST_DISCOVERED = []


def load_discovered_sources():
    """读取持久源池；坏条目/重复 URL 直接丢弃。"""
    try:
        data = json.loads(DISCOVERED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    result, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        url, prefix = item.get("url"), item.get("prefix")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")) or url in seen:
            continue
        if not isinstance(prefix, str) or not prefix:
            continue
        take = item.get("take")
        if not isinstance(take, int) or take <= 0:
            take = 300
        seen.add(url)
        result.append({"id": str(item.get("id") or hashlib.md5(url.encode()).hexdigest()[:12]),
                       "url": url, "prefix": prefix, "take": take})
    return result[:MAX_DISCOVERED_SOURCES]


def save_discovered_sources(found):
    """新发现源并入持久池，按 URL 去重；一次写入。"""
    if not found:
        return
    by_url = {s["url"]: s for s in load_discovered_sources()}
    for src in found:
        by_url.setdefault(src["url"], src)
    items = list(by_url.values())[:MAX_DISCOVERED_SOURCES]
    atomic_write_text(DISCOVERED_FILE, json.dumps(items, ensure_ascii=False, indent=2) + "\n")


def all_sources():
    return list(SOURCES) + load_discovered_sources()


MIN_GOOD_SOURCES = 3        # 补源搜索的目标源数
MIN_SOURCE_NODES = 5       # 源至少要产出这么多可解析节点
MIN_LIVE_NODES = 3          # 实测活节点不足此数即视为"没节点"→换源
SOURCE_HEALTH_FILE = Path(__file__).with_name("source_health.json")
DISCOVERED_FILE = Path(__file__).with_name("discovered_sources.json")
# V2Ray 独立候选池（v2_pool.py 产出）。只读并入，不参与源发现/健康判定。
# 前缀 V2- 与现有 Fine 源隔离；读不到时 fail-soft 跳过，主订阅照常生成。
V2_POOL_FILE = Path(__file__).with_name("v2_pool.yaml")
V2_AUTO_QUOTA = 24          # 交错进入 AUTO 前 96 的 V2Ray 名额，不挤掉实测活节点
MAX_DISCOVERED_SOURCES = 12
# relay 每 2 分钟推一次快照；过期即视为无节点→换源，不让陈旧的"有节点"假象
# 阻止补源。这是"当前没节点就换源"规则的时间基准。
SOURCE_HEALTH_MAX_AGE_MINUTES = 10
SAMPLE_NODES_PER_TIER = 20  # 每源每层进入 AUTO 头部的均匀抽样数
MAX_AUTOTEST_NODES = 96     # AUTO 组上限（Shadowrocket 兼容）
HEALTH_URL = "https://www.google.com/generate_204"

# 发布准入门控：候选节点必须能经代理打开列出的每个服务。加严/放宽只改这里。
SERVICE_CHECKS = {
    "Google": "https://www.google.com/generate_204",
}

ALLOWED_TYPES = {"vmess", "vless", "trojan", "ss"}
ALLOWED_NETWORKS = {"ws", "grpc", "tcp", "h2"}
# mihomo/shadowsocks 支持的 method。一个非法 cipher 会让 mihomo 拒绝整份 probe
# 配置（fail-closed 全批阵亡），故在校验期剔除。vmess 的 cipher 语义不同，不在此列。
SS_CIPHERS = {
    "aes-128-gcm", "aes-192-gcm", "aes-256-gcm",
    "aes-128-cfb", "aes-192-cfb", "aes-256-cfb",
    "aes-128-ctr", "aes-192-ctr", "aes-256-ctr",
    "chacha20-ietf", "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305",
    "rc4-md5", "salsa20", "chacha20",
    "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305",
}
_COMMON_FIELDS = {"name", "server", "port", "type", "udp"}
ALLOWED_FIELDS = {
    "ss":     _COMMON_FIELDS | {"cipher", "password", "plugin", "plugin-opts"},
    "vmess":  _COMMON_FIELDS | {"uuid", "alterId", "cipher", "tls", "servername", "skip-cert-verify", "network", "ws-opts", "grpc-opts", "sni", "alpn"},
    "vless":  _COMMON_FIELDS | {"uuid", "flow", "tls", "servername", "skip-cert-verify", "network", "ws-opts", "grpc-opts", "reality-opts", "sni", "alpn"},
    "trojan": _COMMON_FIELDS | {"password", "sni", "alpn", "tls", "skip-cert-verify", "network", "ws-opts", "grpc-opts"},
}
ALLOWED_WS_FIELDS = {"path", "headers"}
ALLOWED_GRPC_FIELDS = {"grpc-service-name", "grpc-mode"}
# Reality 只保留 public-key：无 short-id 是 mihomo/四端唯一零风险形态，
# 上游 short-id 频繁畸形并曾导致 mihomo 解析崩溃。
ALLOWED_REALITY_FIELDS = {"public-key"}

# 免费聚合源的垃圾/占位节点名与国内出口节点，一律拒绝。
JUNK_RE = re.compile(
    r"(防范|渗透|测试|占位|无效|过期|dead|expired|机场|订阅|示例|demo|fake|"
    r"test|unknown|null|占位符|临时|失效|不可用|广告|引流)",
    re.IGNORECASE,
)
CN_RE = re.compile(r"(🇨🇳|中国|cn[-_])", re.IGNORECASE)

# 分流域名
VIDEO_DOMAINS = ["youtube.com", "youtu.be", "ytimg.com", "googlevideo.com", "netflix.com", "nflxvideo.net", "nflximg.net", "twitch.tv", "ttvnw.net", "vimeo.com"]
STORE_DOMAINS = ["play.google.com", "googleplay.com", "dl.google.com", "gvt1.com", "gvt2.com", "gvt3.com", "ggpht.com", "microsoft.com", "microsoftstore.com", "apps.microsoft.com", "steampowered.com", "steamcommunity.com"]
GEMINI_DOMAINS = ["gemini.google.com", "accounts.google.com", "google.com", "googleusercontent.com", "generativelanguage.googleapis.com", "googleapis.com", "gstatic.com"]
X_DOMAINS = ["x.com", "twitter.com", "t.co", "twimg.com"]
GITHUB_DOMAINS = ["github.com", "githubusercontent.com", "githubassets.com", "github.io", "github.dev"]
WECHAT_DIRECT = ["DOMAIN-SUFFIX,weixin.qq.com,DIRECT", "DOMAIN-SUFFIX,wx.qq.com,DIRECT", "DOMAIN-SUFFIX,wechat.com,DIRECT", "DOMAIN-SUFFIX,qpic.cn,DIRECT", "DOMAIN-SUFFIX,qlogo.cn,DIRECT", "DOMAIN-SUFFIX,gtimg.cn,DIRECT", "DOMAIN-SUFFIX,gtimg.com,DIRECT", "DOMAIN-SUFFIX,qq.com,DIRECT", "DOMAIN-SUFFIX,tenpay.com,DIRECT", "DOMAIN-SUFFIX,wechatpay.cn,DIRECT", "DOMAIN-SUFFIX,tencent.com,DIRECT", "DOMAIN-SUFFIX,tencent-cloud.com,DIRECT", "DOMAIN-SUFFIX,myqcloud.com,DIRECT", "DOMAIN-SUFFIX,tencentcos.cn,DIRECT"]
WPS_DIRECT = ["DOMAIN-SUFFIX,wps.cn,DIRECT", "DOMAIN-SUFFIX,wps.com,DIRECT", "DOMAIN-SUFFIX,kdocs.cn,DIRECT", "DOMAIN-SUFFIX,kdocs.com,DIRECT", "DOMAIN-SUFFIX,kingsoft.com,DIRECT"]
XIAOMI_DIRECT = ["DOMAIN-SUFFIX,mi.com,DIRECT", "DOMAIN-SUFFIX,xiaomi.com,DIRECT", "DOMAIN-SUFFIX,miwifi.com,DIRECT", "DOMAIN-SUFFIX,miui.com,DIRECT", "DOMAIN-SUFFIX,mijia.com,DIRECT", "DOMAIN-SUFFIX,xiaomi.cn,DIRECT"]
LOCAL_IOT_DIRECT = ["IP-CIDR,224.0.0.0/4,DIRECT,no-resolve", "IP-CIDR,169.254.0.0/16,DIRECT,no-resolve"]
PRIVATE_DIRECT = ["DOMAIN-SUFFIX,lan,DIRECT", "DOMAIN-SUFFIX,local,DIRECT", "DOMAIN-SUFFIX,localhost,DIRECT", "DOMAIN-SUFFIX,cn,DIRECT", "DOMAIN-SUFFIX,com.cn,DIRECT", "DOMAIN-SUFFIX,net.cn,DIRECT", "DOMAIN-SUFFIX,gov.cn,DIRECT", "DOMAIN-SUFFIX,edu.cn,DIRECT", "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve", "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve", "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve", "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve"]
# 订阅 CDN 走国内直连，保证节点全挂时终端仍能拉到订阅自愈。
SUBSCRIPTION_CDN_DIRECT = ["DOMAIN-SUFFIX,jsdelivr.net,DIRECT"]

# 源发现：多代码托管平台搜索近期更新的公共免费节点仓库。
DISCOVERY_QUERIES = (
    "clash subscription free",
    "v2ray nodes clash",
    "proxy pool clash.yaml",
    "免费节点 clash",
)
DISCOVERY_PATHS = (
    "clash.yaml", "clash.yml", "sub.yaml", "all.yaml",
    "output/clash.yaml", "clients/clash.yaml", "subscribe/clash.yaml",
    "output/all.yaml", "nodes/clash.yaml",
)
DISCOVERY_PREFIX = "DS"
# 每个平台一条配置（搜索 URL 构建、列表字段、raw 地址、是否带 token），
# 新增平台零代码改动；任一平台失败只产出空候选，不影响其他平台。
DISCOVERY_PROVIDERS = (
    {
        "id": "github",
        "search": lambda q, since: (
            "https://api.github.com/search/repositories?"
            + urllib.parse.urlencode({
                "q": f"{q} pushed:>={since}", "sort": "updated",
                "order": "desc", "per_page": 30,
            })
        ),
        "list_key": "items", "full_key": "full_name", "branch_key": "default_branch",
        "raw": lambda full, branch, path: f"https://raw.githubusercontent.com/{full}/{branch}/{path}",
        "token": True,
    },
    {
        "id": "gitlab",
        "search": lambda q, since: (
            "https://gitlab.com/api/v4/projects?"
            + urllib.parse.urlencode({
                "search": q, "order_by": "last_activity_at", "sort": "desc",
                "per_page": 30,
            })
        ),
        "list_key": "", "full_key": "path_with_namespace", "branch_key": "default_branch",
        "raw": lambda full, branch, path: f"https://gitlab.com/{full}/-/raw/{branch}/{path}",
        "token": False,
    },
    {
        "id": "gitee",
        "search": lambda q, since: (
            "https://gitee.com/api/v5/search/repositories?"
            + urllib.parse.urlencode({"q": q, "sort": "updated", "per_page": 30})
        ),
        "list_key": "", "full_key": "full_name", "branch_key": "default_branch",
        "raw": lambda full, branch, path: f"https://gitee.com/{full}/raw/{branch}/{path}",
        "token": False,
    },
    {
        "id": "codeberg",
        "search": lambda q, since: (
            "https://codeberg.org/api/v1/repos/search?"
            + urllib.parse.urlencode({"q": q, "sort": "updated", "limit": 30})
        ),
        "list_key": "data", "full_key": "full_name", "branch_key": "default_branch",
        "raw": lambda full, branch, path: f"https://codeberg.org/{full}/raw/branch/{branch}/{path}",
        "token": False,
    },
)

# 节点名 -> 源 URL，由 parse_source 填写，供健康快照按源归因。
NODE_SOURCE: dict[str, str] = {}

# ---------------------------------------------------------------------------
# IO 工具
# ---------------------------------------------------------------------------


def fetch_yaml(url, timeout=30, retries=2, quiet=False):
    """拉取一个 YAML 源；失败返回 None（fail-soft，不中断其他源）。"""
    ctx = ssl.create_default_context()
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                document = yaml.safe_load(r.read().decode("utf-8", "replace"))
            if not isinstance(document, dict):
                raise ValueError("YAML top-level value must be a mapping")
            return document
        except Exception as e:
            if attempt == retries:
                if not quiet:
                    print(f"fetch_yaml WARN: failed {url}: {e}")
                return None
    return None


def atomic_write_text(path, content):
    """原子替换文本文件：失败时保留旧文件，绝不写半截。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            mode = 0o644
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


# ---------------------------------------------------------------------------
# 节点校验与清洗
# ---------------------------------------------------------------------------


def fingerprint(n):
    """节点指纹：只取连接语义字段，改名/无关字段不影响去重与优先级。"""
    keys = ("type", "server", "port", "uuid", "password", "cipher", "sni", "servername")
    return "|".join(str(n.get(k, "")) for k in keys)


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_server(value):
    if not _nonempty_text(value):
        return False
    server = value.strip()
    if server.lower() in {"localhost", "0.0.0.0"}:
        return False
    try:
        address = ipaddress.ip_address(server.strip("[]"))
        return not address.is_loopback and not address.is_unspecified
    except ValueError:
        pass
    if len(server) > 253:
        return False
    labels = server.rstrip(".").split(".")
    return bool(labels) and all(
        1 <= len(label) <= 63
        and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
        for label in labels
    )


def valid_node(n):
    """四端安全的最小字段校验；不通过则节点绝不进入输出。"""
    if not isinstance(n, dict):
        return False
    if not _nonempty_text(n.get("name")) or not _valid_server(n.get("server")):
        return False
    if str(n.get("type")) not in ALLOWED_TYPES:
        return False

    port = n.get("port")
    if isinstance(port, bool):
        return False
    if isinstance(port, int):
        port_number = port
    elif isinstance(port, str) and re.fullmatch(r"[0-9]{1,5}", port.strip()):
        port_number = int(port.strip())
    else:
        return False
    if not 1 <= port_number <= 65535:
        return False

    name = n["name"].strip()
    if JUNK_RE.search(name) or CN_RE.search(name):
        return False

    node_type = str(n["type"])
    if node_type == "ss":
        if not _nonempty_text(n.get("cipher")) or not _nonempty_text(n.get("password")):
            return False
        if str(n["cipher"]).strip().lower() not in SS_CIPHERS:
            return False
    elif node_type in {"vmess", "vless"}:
        if not _nonempty_text(n.get("uuid")):
            return False
    elif node_type == "trojan":
        if not _nonempty_text(n.get("password")):
            return False

    network = n.get("network", "tcp")
    if not isinstance(network, str) or network not in ALLOWED_NETWORKS:
        return False
    for key in ("udp", "tls", "skip-cert-verify"):
        if key in n and not isinstance(n[key], bool):
            return False
    if "alterId" in n:
        value = n["alterId"]
        if isinstance(value, bool):
            return False
        if not (isinstance(value, int)
                or (isinstance(value, str) and value.strip().isdigit())):
            return False
        if int(value) < 0:
            return False

    for key in ("servername", "sni", "flow", "cipher", "plugin"):
        if key in n and not _nonempty_text(n[key]):
            return False
    if "alpn" in n:
        if not isinstance(n["alpn"], list) or not all(_nonempty_text(v) for v in n["alpn"]):
            return False

    for key in ("ws-opts", "grpc-opts", "reality-opts", "plugin-opts"):
        if key in n and not isinstance(n[key], dict):
            return False
    ws_opts = n.get("ws-opts")
    if isinstance(ws_opts, dict):
        if "path" in ws_opts and not isinstance(ws_opts["path"], str):
            return False
        headers = ws_opts.get("headers")
        if headers is not None and (
            not isinstance(headers, dict)
            or not all(isinstance(k, str) and isinstance(v, str)
                       for k, v in headers.items())
        ):
            return False
    grpc_opts = n.get("grpc-opts")
    if isinstance(grpc_opts, dict) and not all(
        isinstance(v, str) for v in grpc_opts.values()
    ):
        return False
    reality_opts = n.get("reality-opts")
    if reality_opts is not None:
        if node_type != "vless" or not _nonempty_text(reality_opts.get("public-key")):
            return False
    if "plugin-opts" in n and "plugin" not in n:
        return False
    return True


def clean_name(prefix, node):
    """纯 ASCII、稳定唯一的节点名（Shadowrocket 无法解析 emoji/CJK 名）。"""
    srv = re.sub(r"[^A-Za-z0-9]", "", str(node.get("server", "")))[:24]
    tag = str(node.get("type", "p"))[:6]
    h = hashlib.md5(fingerprint(node).encode("utf-8", "replace")).hexdigest()[:8]
    return f"{prefix}{tag}-{srv}-{h}"


def sanitize_node(node):
    """字段白名单清洗；清洗后不合法返回 None。"""
    if not valid_node(node):
        return None
    t = str(node.get("type"))
    allowed = ALLOWED_FIELDS.get(t)
    if not allowed:
        return None
    net = str(node.get("network", "tcp"))
    clean = {k: v for k, v in node.items() if k in allowed}
    clean["port"] = int(str(node["port"]).strip())
    if t == "vmess" and "alterId" in clean:
        clean["alterId"] = int(clean["alterId"])
    if net != "tcp":
        clean["network"] = net
    else:
        clean.pop("network", None)

    for parent, subfields in (("ws-opts", ALLOWED_WS_FIELDS),
                              ("reality-opts", ALLOWED_REALITY_FIELDS),
                              ("grpc-opts", ALLOWED_GRPC_FIELDS)):
        if parent in clean:
            sub = clean[parent]
            if not isinstance(sub, dict):
                return None
            clean[parent] = {k: v for k, v in sub.items() if k in subfields}
    return clean


def parse_source(src, seen, quiet=False):
    """拉取一个源 -> 校验、改名、清洗、按指纹去重的节点列表。"""
    doc = fetch_yaml(src["url"], quiet=quiet)
    nodes = []
    if not isinstance(doc, dict):
        return nodes
    raw_nodes = doc.get("proxies")
    if not isinstance(raw_nodes, list):
        return nodes
    for n in raw_nodes:
        if len(nodes) >= src["take"]:
            break
        # 第一道 valid_node 用原始名做垃圾/国内名过滤（改名会掩盖原名）。
        if not valid_node(n):
            continue
        node = dict(n)
        node["name"] = clean_name(src["prefix"], node)
        node = sanitize_node(node)
        if not node:
            continue
        fp = fingerprint(node)
        if fp in seen:
            continue
        seen.add(fp)
        NODE_SOURCE[node["name"]] = src["url"]
        nodes.append(node)
    return nodes


# ---------------------------------------------------------------------------
# 源发现（补源）
# ---------------------------------------------------------------------------


def _search_provider(provider, q, since, token):
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    if provider["token"] and token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(provider["search"](q, since), headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            doc = json.load(r)
    except Exception as e:
        print(f"discover: search failed ({provider['id']}/{q}): {e}")
        return []
    items = doc.get(provider["list_key"]) if provider["list_key"] else doc
    return items if isinstance(items, list) else []


def discover_sources(need, existing_urls):
    """搜索最多 need 个通过解析门槛的公共免费源；此处不连接任何节点。"""
    found = []
    prefix_start = len(load_discovered_sources())
    token = os.environ.get("GITHUB_TOKEN", "")
    since = (datetime.now(timezone.utc) - timedelta(days=21)).date().isoformat()
    seen_repos = set()
    for provider in DISCOVERY_PROVIDERS:
        if len(found) >= need:
            break
        for q in DISCOVERY_QUERIES:
            if len(found) >= need:
                break
            for item in _search_provider(provider, q, since, token):
                if len(found) >= need:
                    break
                if not isinstance(item, dict):
                    continue
                full = item.get(provider["full_key"])
                branch = item.get(provider["branch_key"]) or "main"
                if not isinstance(full, str) or not full:
                    continue
                repo_key = f"{provider['id']}:{full}"
                if repo_key in seen_repos:
                    continue
                seen_repos.add(repo_key)
                for path in DISCOVERY_PATHS:
                    raw_url = provider["raw"](full, branch, path)
                    if raw_url in existing_urls:
                        continue
                    candidate = {
                        "id": f"discovered-{provider['id']}-{full}",
                        "url": raw_url,
                        "prefix": f"{DISCOVERY_PREFIX}{prefix_start + len(found)}-",
                        "take": 300,
                    }
                    if len(parse_source(candidate, set(), quiet=True)) >= MIN_SOURCE_NODES:
                        found.append(candidate)
                        print(f"discover: adopted {provider['id']} {full}/{path}")
                        break
    return found


# ---------------------------------------------------------------------------
# 中国侧健康快照（单一真相源）
# ---------------------------------------------------------------------------


def _read_health():
    try:
        data = json.loads(SOURCE_HEALTH_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fresh(data, now):
    """校验唯一时间戳与年龄；过期/未来/缺失即抛错（fail-closed）。"""
    as_of = data.get("as_of")
    if not isinstance(as_of, str) or not as_of.strip():
        raise ValueError("missing as_of timestamp")
    measured_at = datetime.fromisoformat(as_of.strip().replace("Z", "+00:00"))
    if measured_at.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("comparison time must include a timezone")
    age = current.astimezone(timezone.utc) - measured_at.astimezone(timezone.utc)
    if age < timedelta(minutes=-5):
        raise ValueError("timestamp is in the future")
    if age > timedelta(minutes=SOURCE_HEALTH_MAX_AGE_MINUTES):
        raise ValueError(f"stale ({age.total_seconds() / 60:.1f}min; "
                         f"limit {SOURCE_HEALTH_MAX_AGE_MINUTES}min)")


def source_alive_counts(now=None):
    """新鲜快照的每源活节点数；任何异常返回 {}（未知不算正面证据）。"""
    try:
        data = _read_health()
        if not data:
            raise ValueError("missing health snapshot")
        _fresh(data, now)
        raw = data.get("sources")
        if not isinstance(raw, dict) or not raw:
            raise ValueError("sources must be a non-empty object")
        counts = {}
        for url, value in raw.items():
            if not isinstance(url, str) or not url.startswith("https://"):
                raise ValueError("source keys must be HTTPS URLs")
            if isinstance(value, bool):
                raise ValueError(f"invalid alive count for {url}")
            if isinstance(value, int):
                count = value
            elif isinstance(value, str) and value.strip().isdigit():
                count = int(value.strip())
            else:
                raise ValueError(f"invalid alive count for {url}")
            if count < 0:
                raise ValueError(f"negative alive count for {url}")
            counts[url] = count
        return counts
    except Exception as exc:
        print(f"source counts ignored: {exc}")
        return {}


def priority_node_hashes():
    """中国侧实测活节点指纹；空集表示无测量证据，AUTO 退化为交织顺序。"""
    try:
        data = _read_health()
        if not data:
            raise ValueError("missing health snapshot")
        _fresh(data, None)
        hashes = data.get("live_node_hashes")
        if not isinstance(hashes, list):
            raise ValueError("live_node_hashes must be a list")
        return {v for v in hashes
                if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{32}", v)}
    except Exception as exc:
        print(f"priority node hashes ignored: {exc}")
        return set()


def _source_counts(live_nodes, active_urls):
    by_source = {url: 0 for url in active_urls}
    for node in live_nodes:
        url = NODE_SOURCE.get(node["name"])
        if url in by_source:
            by_source[url] += 1
    return by_source


def _live_hashes(live_nodes):
    return sorted({hashlib.md5(fingerprint(n).encode("utf-8", "replace")).hexdigest()
                   for n in live_nodes})


def write_health_snapshot(live_nodes, active_urls, measurement):
    """source_health.json 的唯一生产写入者：一次测量同时写下计数与指纹，
    共用一个时间戳。CI（美区 runner）测不到中国侧可达性，禁止调用。"""
    data = {
        "measurement": measurement,
        "sources": _source_counts(live_nodes, active_urls),
        "live_node_hashes": _live_hashes(live_nodes),
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    atomic_write_text(SOURCE_HEALTH_FILE, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return data


# ---------------------------------------------------------------------------
# 聚合与排序
# ---------------------------------------------------------------------------


def _even_first(nodes, limit):
    """对层内节点按索引区间均匀抽样排前，其余保持原序跟在后面。"""
    count = min(limit, len(nodes))
    if not count:
        return list(nodes)
    step = len(nodes) / count
    picked = [nodes[int(i * step)] for i in range(count)]
    picked_fps = {fingerprint(n) for n in picked}
    return picked + [n for n in nodes if fingerprint(n) not in picked_fps]


def _interleave(groups):
    """跨源轮转交织，防止大源垄断 AUTO 头部。"""
    result = []
    for i in range(max((len(g) for g in groups), default=0)):
        for group in groups:
            if i < len(group):
                result.append(group[i])
    return result


def collect_flat(force_discover=False):
    """聚合全部源的平面节点列表：实测活节点层在前（跨源交织），
    其余层均匀抽样在后；健康源不足或收到补源请求时自动补源。"""
    global _LAST_DISCOVERED
    _LAST_DISCOVERED = []
    seen = set()
    per_source, priority_by_source = [], []
    good_sources = 0
    active_urls = set()
    alive_counts = source_alive_counts()
    priority_hashes = priority_node_hashes()

    def ingest(src):
        nonlocal good_sources
        active_urls.add(src["url"])
        measured = alive_counts.get(src["url"])
        if measured == 0:
            print(f"collect_flat: source {src['id']} measured 0 live nodes, skipped")
            return
        nodes = parse_source(src, seen)
        if not nodes:
            print(f"collect_flat: source {src['id']} unavailable, skipped")
            return
        if len(nodes) >= MIN_SOURCE_NODES:
            if measured is None:
                print(f"collect_flat: source {src['id']} has no fresh China-side "
                      "measurement, not counted as healthy")
            else:
                good_sources += 1
        source_priority, rest = [], []
        for node in nodes:
            digest = hashlib.md5(fingerprint(node).encode("utf-8", "replace")).hexdigest()
            (source_priority if digest in priority_hashes else rest).append(node)
        priority_by_source.append(_even_first(source_priority, SAMPLE_NODES_PER_TIER))
        per_source.append(_even_first(rest, SAMPLE_NODES_PER_TIER))
        print(f"collect_flat: {src['id']} -> added {len(nodes)} "
              f"(live {len(source_priority)}, prefix {src['prefix']})")

    for src in all_sources():
        ingest(src)

    # 规则：当前没节点就换源。判据是中国侧实测活节点数——不足 MIN_LIVE_NODES
    # 即视为没节点，不再用"快照里随便有一个指纹就算有节点"的假象拖延补源。
    # 快照过期（relay 停更/推送失败）时 priority_hashes 为空，同样落入换源。
    live_count = len(priority_hashes)
    if force_discover or live_count < MIN_LIVE_NODES:
        need = max(MIN_GOOD_SOURCES - good_sources, 2 if force_discover else 0)
        print(f"collect_flat: live nodes {live_count} < {MIN_LIVE_NODES}; discovering {need}")
        _LAST_DISCOVERED = discover_sources(need, active_urls)
        for src in _LAST_DISCOVERED:
            ingest(src)

    if not (priority_by_source or per_source):
        # 所有源都实测为 0 或拉取失败：真正没节点，换源重试一次。
        _LAST_DISCOVERED = discover_sources(MIN_GOOD_SOURCES, set())
        for src in _LAST_DISCOVERED:
            ingest(src)
    if not (priority_by_source or per_source):
        raise RuntimeError("no usable source even after discovery")

    return _interleave(priority_by_source) + _interleave(per_source)


def load_v2_pool(path=None):
    """读 v2_pool.yaml 候选节点，fail-soft：任何异常返回空列表。

    V2Ray 节点只用 bf 的既有校验/清洗，不新增信任路径；文件不存在、格式错、
    节点非法一律跳过，绝不阻断主订阅生成。
    """
    p = path or V2_POOL_FILE
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"load_v2_pool: skipped ({type(exc).__name__})")
        return []
    raw = doc.get("proxies") if isinstance(doc, dict) else None
    if not isinstance(raw, list):
        print("load_v2_pool: skipped (no proxies list)")
        return []
    out, seen = [], set()
    for n in raw:
        if not isinstance(n, dict):
            continue
        name = str(n.get("name", ""))
        if not name.startswith("V2-"):
            continue
        node = dict(n)
        node["name"] = clean_name("V2-", node)
        clean = sanitize_node(node)
        if not clean:
            continue
        fp = fingerprint(clean)
        if fp in seen:
            continue
        seen.add(fp)
        out.append(clean)
    print(f"load_v2_pool: {len(out)} candidate nodes")
    return out


def merge_v2_pool(flat, v2_nodes, quota=V2_AUTO_QUOTA):
    """把 V2Ray 候选并入 flat：交错进 AUTO 前 quota 个名额，其余保留在全量池。

    - 现有 Fine 节点顺序完全不变（priority 实测活节点仍排最前）。
    - V2Ray 用 _interleave 均匀插入前部，不集中扎堆、不挤掉现有 96 名额。
    - 终端 url-test 在中国侧实测这些节点，能开的才会被选中。
    """
    if not v2_nodes:
        return flat
    head = flat[:MAX_AUTOTEST_NODES]          # 现有 AUTO 候选
    tail = flat[MAX_AUTOTEST_NODES:]
    v2_head = v2_nodes[:quota]
    v2_tail = v2_nodes[quota:]
    merged_auto = _interleave([head, v2_head])  # 现有与 V2Ray 轮转
    return merged_auto + tail + v2_tail


# ---------------------------------------------------------------------------
# 配置生成
# ---------------------------------------------------------------------------


def build_proxy_groups(flat_names):
    """Fine(全量+AUTO+DIRECT, 默认 AUTO) + AUTO(隐藏 url-test, 截断到上限)。"""
    auto_proxies = flat_names[:MAX_AUTOTEST_NODES]
    return [
        {
            "name": "Fine",
            "type": "select",
            "proxies": ["AUTO", "DIRECT"] + flat_names,
            "default-selected": "AUTO" if flat_names else "DIRECT",
        },
        {
            "name": "AUTO",
            "type": "url-test",
            "proxies": auto_proxies,
            "url": HEALTH_URL,
            "interval": 300,
            "timeout": 8000,
            "tolerance": 250,
            "lazy": True,
            "hidden": True,
        },
    ]


def build_config(flat_nodes):
    flat_names = [n["name"] for n in flat_nodes]
    rules = (LOCAL_IOT_DIRECT + WPS_DIRECT + PRIVATE_DIRECT
             + WECHAT_DIRECT + XIAOMI_DIRECT
             + [f"DOMAIN-SUFFIX,{d},Fine" for d in VIDEO_DOMAINS]
             + [f"DOMAIN-SUFFIX,{d},Fine" for d in STORE_DOMAINS]
             + [f"DOMAIN-SUFFIX,{d},Fine" for d in GEMINI_DOMAINS]
             + [f"DOMAIN-SUFFIX,{d},Fine" for d in X_DOMAINS]
             + [f"DOMAIN-SUFFIX,{d},Fine" for d in GITHUB_DOMAINS]
             + ["GEOIP,CN,DIRECT"]
             + SUBSCRIPTION_CDN_DIRECT
             + ["MATCH,Fine"])
    return {
        "mixed-port": 7890,
        "allow-lan": True,
        "bind-address": "*",
        "mode": "rule",
        "log-level": "warning",
        "ipv6": False,
        "unified-delay": False,
        "tcp-concurrent": True,
        # store-selected: 更新时保留终端手工选中的节点；路由器侧另有
        # selected_fallback.sh 在该节点实际失效时切回 AUTO。
        "profile": {"store-selected": True},
        "proxies": flat_nodes,
        "proxy-groups": build_proxy_groups(flat_names),
        "tun": {"enable": False, "stack": "system", "auto-route": False, "auto-detect-interface": False},
        "dns": {
            "enable": True,
            "ipv6": False,
            "use-hosts": True,
            "enhanced-mode": "redir-host",
            "nameserver": ["223.5.5.5", "119.29.29.29", "1.1.1.1"],
            "nameserver-policy": {
                "+.mi.com": ["223.5.5.5", "119.29.29.29"],
                "+.xiaomi.com": ["223.5.5.5", "119.29.29.29"],
                "+.xiaomi.cn": ["223.5.5.5", "119.29.29.29"],
                "+.mijia.com": ["223.5.5.5", "119.29.29.29"],
                "+.miwifi.com": ["223.5.5.5", "119.29.29.29"],
                "+.miui.com": ["223.5.5.5", "119.29.29.29"],
                "+.weixin.qq.com": ["223.5.5.5", "119.29.29.29"],
                "+.qq.com": ["223.5.5.5", "119.29.29.29"],
                "+.myqcloud.com": ["223.5.5.5", "119.29.29.29"],
                "+.tencentcos.cn": ["223.5.5.5", "119.29.29.29"],
            },
            "fallback": ["https://1.1.1.1/dns-query", "tls://8.8.8.8"],
            "fallback-filter": {"geoip": True, "geoip-code": "CN"},
        },
        "rules": rules,
    }


# ---------------------------------------------------------------------------
# 发布准入门控（CI runner 出口）
# ---------------------------------------------------------------------------


def filter_nodes_by_service_results(nodes, delay_maps):
    """只保留通过全部服务探测的节点；结果数量与配置不符即 fail-closed。"""
    if len(delay_maps) != len(SERVICE_CHECKS):
        return []
    passed = {str(n.get("name")) for n in nodes}
    for delays in delay_maps:
        if not isinstance(delays, dict):
            return []
        passed.intersection_update(
            str(name) for name, delay in delays.items()
            if isinstance(delay, (int, float)) and delay > 0
        )
    return [n for n in nodes if str(n.get("name")) in passed]


def prune_unparseable_nodes(nodes, mihomo_bin, workdir):
    """用 mihomo -t 二分隔离无法解析的节点，返回可解析子集。

    通用防线：mihomo 解析配置是全有全无——任一节点的任意畸形字段
    （short-id、cipher 或未来未知字段）都会让整批配置启动失败。逐个
    隔离后，坏节点不再连坐好节点，也无需为每种畸形字段各打一个补丁。
    """
    def accepts(batch):
        cfg = {"proxies": batch, "rules": ["MATCH,DIRECT"]}
        path = Path(workdir) / "parsecheck.yaml"
        path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        return subprocess.run(
            [mihomo_bin, "-t", "-d", workdir, "-f", str(path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0

    def divide(batch):
        if accepts(batch):
            return batch
        if len(batch) == 1:
            return []
        mid = len(batch) // 2
        return divide(batch[:mid]) + divide(batch[mid:])

    kept = divide(nodes)
    dropped = len(nodes) - len(kept)
    if dropped:
        print(f"parse gate: isolated {dropped} unparseable node(s)")
    return kept


def probe_service_healthy_nodes(nodes):
    """用本地 mihomo 实测每个候选节点能否打开全部必需服务。

    这是 runner 出口的准入门控，不是中国侧可达性保证；终端本地 AUTO 才是
    最终裁判。mihomo 启动/探测失败即抛错（fail-loud，stderr 直接可见）。
    """
    if not nodes:
        return []
    mihomo_bin = os.environ.get("MIHOMO_BIN") or shutil.which("mihomo")
    if not mihomo_bin:
        raise RuntimeError("Mihomo binary is required for the service quality gate")
    controller = "http://127.0.0.1:19091"
    with tempfile.TemporaryDirectory(prefix="fine-clash-probe-") as workdir:
        nodes = prune_unparseable_nodes(nodes, mihomo_bin, workdir)
        if not nodes:
            return []
        names = [str(n["name"]) for n in nodes]
        cfg = {
            "mixed-port": 17891,
            "allow-lan": False,
            "mode": "rule",
            "log-level": "error",
            "external-controller": "127.0.0.1:19091",
            "proxies": nodes,
            "proxy-groups": [{
                "name": "PROBE",
                "type": "url-test",
                "proxies": names,
                "url": "https://www.gstatic.com/generate_204",
                "interval": 3600,
                "timeout": 8000,
                "lazy": True,
            }],
            "rules": ["MATCH,PROBE"],
        }
        cfg_path = Path(workdir) / "probe.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
        err_path = Path(workdir) / "probe.err"
        err_file = err_path.open("wb")
        try:
            proc = subprocess.Popen(
                [mihomo_bin, "-d", workdir, "-f", str(cfg_path)],
                stdout=err_file,
                stderr=err_file,
            )
        finally:
            err_file.close()
        try:
            ready = False
            for _ in range(60):
                if proc.poll() is not None:
                    detail = err_path.read_text(encoding="utf-8", errors="replace").strip()[-800:]
                    raise RuntimeError(
                        "Mihomo exited before the local probe API became ready"
                        + (f": {detail}" if detail else "")
                    )
                try:
                    with urllib.request.urlopen(controller + "/version", timeout=1) as response:
                        if response.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(0.5)
            if not ready:
                raise RuntimeError("Mihomo local probe API did not become ready within 30 seconds")

            delay_maps = []
            for service, target_url in SERVICE_CHECKS.items():
                query = urllib.parse.urlencode({
                    "url": target_url,
                    "timeout": 8000,
                    "expected": "200-399",
                })
                endpoint = controller + "/group/PROBE/delay?" + query
                request = urllib.request.Request(endpoint, headers={"User-Agent": UA})
                try:
                    with urllib.request.urlopen(request, timeout=120) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                except Exception as exc:
                    raise RuntimeError(f"Service probe API failed for {service}: {exc}") from exc
                if not isinstance(payload, dict):
                    raise RuntimeError(f"Service probe returned an invalid result for {service}")
                delay_maps.append(payload)
                passed = sum(
                    1 for value in payload.values()
                    if isinstance(value, (int, float)) and value > 0
                )
                print(f"service gate [{service}]: {passed}/{len(nodes)} passed")
            healthy = filter_nodes_by_service_results(nodes, delay_maps)
            print(f"service gate: {len(healthy)}/{len(nodes)} admitted")
            return healthy
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force-discover", action="store_true",
                        help="trigger source discovery even when the pool looks healthy")
    args = parser.parse_args()
    flat = collect_flat(force_discover=args.force_discover)
    if not flat:
        print("FATAL: no usable free nodes aggregated from any source; "
              "refusing to overwrite live_clash.yaml.")
        raise SystemExit(1)
    # V2Ray 候选池并入唯一订阅：只读、fail-soft、不参与换源判定。
    # 节点进 Fine 全量组 + 交错进 AUTO 前部，由终端在中国侧 url-test 实测选活。
    flat = merge_v2_pool(flat, load_v2_pool())
    # 只用 mihomo -t 隔离不可解析的坏节点，防止整批解析崩溃。
    # 不再按瞬时探测 fail-closed 砍节点——那会把订阅塌缩成 1~2 个节点，
    # 且 CI 在美区测不出中国侧可用性。活节点排序由中国侧 source_health 决定。
    mihomo_bin = os.environ.get("MIHOMO_BIN") or shutil.which("mihomo")
    if mihomo_bin:
        with tempfile.TemporaryDirectory(prefix="fine-clash-prune-") as wd:
            flat = prune_unparseable_nodes(flat, mihomo_bin, wd)
    if not flat:
        print("FATAL: no parseable nodes; refusing to overwrite live_clash.yaml.")
        raise SystemExit(1)
    config = build_config(flat)
    dumped = yaml.safe_dump(config, allow_unicode=True, sort_keys=False,
                            default_flow_style=False)
    now_version = int(datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
    previous_version = 0
    if OUT.is_file():
        m = re.match(r"^#.*?fine-clash-version:(\d+).*?\n",
                     OUT.read_text(encoding="utf-8"))
        if m:
            previous_version = int(m.group(1))
    version = str(max(now_version, previous_version + 1))
    header = (f"# fine-clash-unified-v4 | fine-clash-version:{version} | "
              f"Fine=free-live-pool | CN->DIRECT | MATCH->Fine | "
              f"schedule-refresh:true | client-urltest:true\n")
    atomic_write_text(OUT, header + dumped)
    save_discovered_sources(_LAST_DISCOVERED)
    print(f"written {OUT}: flat={len(config['proxies'])} nodes; "
          f"rules={len(config['rules'])}")


if __name__ == "__main__":
    main()
