# -*- coding: utf-8 -*-
"""Build the single public Clash/Mihomo profile from LIVE free node sources.

Architecture (2026-10-24, fail-safe flat aggregation):
- One subscription link (jsDelivr -> live_clash.yaml) is consumed by FOUR clients
  behind the GFW (iOS/Shadowrocket, Android/mihomo, router/ShellCrash, PC/Clash
  Verge). Every one of them must be able to PARSE the file and find live nodes.
- Why a flat `proxies:` list (not proxy-providers):
    * The router's `check_groups` validator (_fine_sync.sh) HARD-rejects any
      profile containing `proxy-providers:` (legacy guard), so a provider-based
      file would make the router refuse the update.
    * Shadowrocket's Clash parser is partial and does not reliably consume
      `proxy-providers:` / `use:` — risking the one currently-working end.
  A flat list is universally parseable, so all four ends stay alive.
- "Always live" is achieved by aggregating MANY nodes from MULTIPLE free
  sources (diversity => some always survive), and by CI rebuilding this file
  on a schedule (every few hours) so the embedded snapshot never freezes.
  Clients still url-test locally (AUTO group) to pick the fastest.
- Free-only: sources MUST be public free aggregators. No paid airports, no Bitz,
  no收费上游 (permanent red line).
"""
from __future__ import annotations
import hashlib
import ipaddress
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
import yaml

OUT = Path("live_clash.yaml")

# ---- Free source catalog -----
# 2026-12-03 SOURCE SWAP: China-side full-pool testing found 10 live nodes in
# six public repos out of 4382 candidates. Keep only those sources; sources that
# produced zero live nodes were dropped. Candidates are now passed through a
# Mihomo five-service admission gate in main() before publication. Only four
# standard types + standard networks are kept for Shadowrocket.
# Each entry: id, url, prefix (avoid name collisions), take (max per source).
SOURCES = [
    {"id": "au-main", "url": "https://raw.githubusercontent.com/Au1rxx/free-vpn-subscriptions/main/output/clash.yaml", "prefix": "AU-", "take": 800},
    {"id": "share-daily", "url": "https://raw.githubusercontent.com/share-daily/node/main/clash.yaml", "prefix": "SD-", "take": 600},
    {"id": "dsh-vpn", "url": "https://raw.githubusercontent.com/guhaoxin123/dsh-vpn/main/clash.yaml", "prefix": "DS-", "take": 600},
    {"id": "haiwanai", "url": "https://raw.githubusercontent.com/haiwanai/free-nodes/main/sub.yaml", "prefix": "HW-", "take": 200},
    {"id": "free-vpn-lz", "url": "https://raw.githubusercontent.com/lorenzazy7kenyon/free-vpn-subscriptions/main/output/clash.yaml", "prefix": "LZ-", "take": 400},
    {"id": "vpn-crawler", "url": "https://raw.githubusercontent.com/Berlinye555/vpn-node-crawler/main/output/clash.yaml", "prefix": "BN-", "take": 300},
]

# Node priority is NOT hard-coded. Each CI build measures every candidate with
# the mihomo five-service gate, then writes the freshly measured live-node
# hashes back into source_health.json. collect_flat() reads them from there, so
# the head of AUTO always reflects the latest real measurement and can never
# freeze into a stale embedded list. A brand-new node needs zero code changes.
#
# name -> source URL, filled by parse_source(); lets main() attribute measured
# live nodes back to their source when refreshing the health snapshot.
NODE_SOURCE = {}
CURRENT_ACTIVE_URLS = set()

ALLOWED_TYPES = {"vmess", "vless", "trojan", "ss"}

# Strict field whitelist per type: only fields present in the config that
# worked on all four ends for a month. Drops mihomo-private junk fields that
# Shadowrocket's parser rejects (x-toolall-mihomo, sub_tag, xudp,
# packet-encoding, delay, xhttp-opts, httpupgrade-opts, client-fingerprint...).
_COMMON_FIELDS = {"name", "server", "port", "type", "udp"}
ALLOWED_FIELDS = {
    "ss":     _COMMON_FIELDS | {"cipher", "password", "plugin", "plugin-opts"},
    "vmess":  _COMMON_FIELDS | {"uuid", "alterId", "cipher", "tls", "servername", "skip-cert-verify", "network", "ws-opts", "grpc-opts", "sni", "alpn"},
    "vless":  _COMMON_FIELDS | {"uuid", "flow", "tls", "servername", "skip-cert-verify", "network", "ws-opts", "grpc-opts", "reality-opts", "sni", "alpn"},
    "trojan": _COMMON_FIELDS | {"password", "sni", "alpn", "tls", "skip-cert-verify", "network", "ws-opts", "grpc-opts"},
}
# Shadowrocket cannot handle these Clash.Meta network modes.
ALLOWED_NETWORKS = {"ws", "grpc", "tcp", "h2"}
ALLOWED_WS_FIELDS = {"path", "headers"}
ALLOWED_REALITY_FIELDS = {"public-key", "short-id"}
ALLOWED_GRPC_FIELDS = {"grpc-service-name", "grpc-mode"}
HEALTH_URL = "https://www.youtube.com/generate_204"  # terminal-side AUTO check uses a required service

# Client-side url-test budget. Shadowrocket (Surge core) does not honour mihomo's
# `lazy` flag and, on cellular, testing hundreds of nodes at once hangs the
# "updating" spinner. Cap the url-test group so every 4 clients stay responsive.
MAX_AUTOTEST_NODES = 96
# Usable nodes are scattered through each upstream list, not clustered at the
# top. Emit an even sample of every source first, interleaved across sources,
# so the AUTO budget covers the full pool deterministically without probing.
SAMPLE_HEAD_NODES = 20

# ---- Automatic source top-up ----
# A source is healthy only if China-side measurement says it has live nodes.
# source_health.json is written by the China-side diagnostic (router mihomo
# url-test), never by the US CI runner. CI itself never probes nodes: it only
# reads the measured per-source alive counts. A source counts as good when it
# yields >= MIN_SOURCE_NODES parseable proxies AND has at least one measured
# live node. When fewer than MIN_GOOD_SOURCES survive, GitHub search finds
# recently-updated public free Clash repos that pass the parse gate and they
# are adopted as replacements. The catalog is generic: a brand-new repo needs
# zero code changes.
MIN_GOOD_SOURCES = 3
MIN_SOURCE_NODES = 5
SOURCE_HEALTH_FILE = Path(__file__).with_name("source_health.json")
SOURCE_HEALTH_MAX_AGE_HOURS = 36


def source_alive_counts(now=None):
    """Return only fresh, structurally valid China-side health measurements.

    Missing, malformed, future-dated, or stale snapshots are unknown, never
    positive health evidence. Unknown sources remain eligible for the later
    five-service admission gate, but they do not count toward MIN_GOOD_SOURCES.
    """
    try:
        data = json.loads(SOURCE_HEALTH_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("top-level JSON value must be an object")

        as_of = data.get("as_of")
        if not isinstance(as_of, str) or not as_of.strip():
            raise ValueError("missing as_of timestamp")
        measured_at = datetime.fromisoformat(as_of.strip().replace("Z", "+00:00"))
        if measured_at.tzinfo is None:
            raise ValueError("as_of timestamp must include a timezone")

        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("comparison time must include a timezone")
        age = current.astimezone(timezone.utc) - measured_at.astimezone(timezone.utc)
        if age < timedelta(minutes=-5):
            raise ValueError("snapshot timestamp is in the future")
        if age > timedelta(hours=SOURCE_HEALTH_MAX_AGE_HOURS):
            raise ValueError(
                f"snapshot is stale ({age.total_seconds() / 3600:.1f}h; "
                f"limit {SOURCE_HEALTH_MAX_AGE_HOURS}h)"
            )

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
        print(f"source health snapshot ignored: {exc}")
        return {}


def priority_node_hashes():
    """Live-node fingerprints from the freshest China-side measurement.

    Uses the same freshness/structure gate as source_alive_counts so a stale or
    malformed snapshot never seeds AUTO. Returns a set of 8-char md5 digests
    matching clean_name(). Empty set means 'no measured evidence', which is a
    safe no-op (AUTO falls back to the interleaved parse order).
    """
    if not source_alive_counts():
        return set()
    try:
        data = json.loads(SOURCE_HEALTH_FILE.read_text(encoding="utf-8"))
        hashes = data.get("live_node_hashes")
        if not isinstance(hashes, list):
            return set()
        result = set()
        for value in hashes:
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
                result.add(value)
        return result
    except Exception as exc:
        print(f"priority node hashes ignored: {exc}")
        return set()


def write_source_health(live_nodes, active_urls, measurement, preserve_hashes=None):
    """Atomically refresh the health snapshot from a fresh real measurement.

    Called by main() after the five-service gate. Per-source live counts drive
    source top-up; live_node_hashes drive AUTO priority next build. as_of=now
    keeps the snapshot fresh, closing the 'static snapshot goes stale' loop.

    A US runner cannot measure China-side reachability, so its gate must never
    overwrite live_node_hashes supplied by a real China-side measurement.
    Callers pass those hashes via preserve_hashes; per-source counts still
    refresh from this build.
    """
    by_source = {url: 0 for url in active_urls}
    if preserve_hashes is not None:
        hashes = sorted(set(preserve_hashes))
    else:
        hashes = []
        for node in live_nodes:
            digest = hashlib.md5(fingerprint(node).encode("utf-8", "replace")).hexdigest()
            hashes.append(digest)
    for node in live_nodes:
        url = NODE_SOURCE.get(node["name"])
        if url in by_source:
            by_source[url] += 1
    snapshot = {
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "measurement": measurement,
        "sources": by_source,
        "live_node_hashes": sorted(set(hashes)),
    }
    atomic_write_text(SOURCE_HEALTH_FILE, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    return snapshot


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
# Public code-hosting search providers. Free node lists are not GitHub-only;
# GitLab / Gitee / Codeberg also host public clash YAML. Adding a new host is a
# single config entry (zero code change): define how to build its search URL,
# where the repo list sits in the response, the field names for repo id/branch,
# how to build a raw file URL, and whether it needs the GitHub token.
# Every provider is fail-soft: a dead/blocked host simply yields no candidates.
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

# Junk / decoy / placeholder node names from free aggregators (not real proxies).
JUNK_RE = re.compile(
    r"(防范|渗透|测试|占位|无效|过期|dead|expired|机场|订阅|示例|demo|fake|"
    r"test|unknown|null|占位符|临时|失效|不可用|广告|引流)",
    re.IGNORECASE,
)
# Domestic "exit" nodes are useless as a GFW bypass in the flat list.
CN_RE = re.compile(r"(🇨🇳|中国|cn[-_])", re.IGNORECASE)

VIDEO_DOMAINS = ["youtube.com","youtu.be","ytimg.com","googlevideo.com","netflix.com","nflxvideo.net","nflximg.net","twitch.tv","ttvnw.net","vimeo.com"]
STORE_DOMAINS = ["play.google.com","googleplay.com","dl.google.com","gvt1.com","gvt2.com","gvt3.com","ggpht.com","microsoft.com","microsoftstore.com","apps.microsoft.com","steampowered.com","steamcommunity.com"]
GEMINI_DOMAINS = ["gemini.google.com", "accounts.google.com", "google.com", "googleusercontent.com", "generativelanguage.googleapis.com", "googleapis.com", "gstatic.com"]
X_DOMAINS = ["x.com", "twitter.com", "t.co", "twimg.com"]
GITHUB_DOMAINS = ["github.com", "githubusercontent.com", "githubassets.com", "github.io", "github.dev"]
SERVICE_CHECKS = {
    "Gemini": "https://gemini.google.com/",
    "Google Play": "https://play.google.com/store",
    "YouTube": "https://www.youtube.com/generate_204",
    "X": "https://x.com/",
    "GitHub": "https://github.com/",
}
WECHAT_DIRECT = ["DOMAIN-SUFFIX,weixin.qq.com,DIRECT","DOMAIN-SUFFIX,wx.qq.com,DIRECT","DOMAIN-SUFFIX,wechat.com,DIRECT","DOMAIN-SUFFIX,qpic.cn,DIRECT","DOMAIN-SUFFIX,qlogo.cn,DIRECT","DOMAIN-SUFFIX,gtimg.cn,DIRECT","DOMAIN-SUFFIX,gtimg.com,DIRECT","DOMAIN-SUFFIX,qq.com,DIRECT","DOMAIN-SUFFIX,tenpay.com,DIRECT","DOMAIN-SUFFIX,wechatpay.cn,DIRECT","DOMAIN-SUFFIX,tencent.com,DIRECT","DOMAIN-SUFFIX,tencent-cloud.com,DIRECT","DOMAIN-SUFFIX,myqcloud.com,DIRECT","DOMAIN-SUFFIX,tencentcos.cn,DIRECT"]
WPS_DIRECT = ["DOMAIN-SUFFIX,wps.cn,DIRECT","DOMAIN-SUFFIX,wps.com,DIRECT","DOMAIN-SUFFIX,kdocs.cn,DIRECT","DOMAIN-SUFFIX,kdocs.com,DIRECT","DOMAIN-SUFFIX,kingsoft.com,DIRECT"]
XIAOMI_DIRECT = ["DOMAIN-SUFFIX,mi.com,DIRECT","DOMAIN-SUFFIX,xiaomi.com,DIRECT","DOMAIN-SUFFIX,miwifi.com,DIRECT","DOMAIN-SUFFIX,miui.com,DIRECT","DOMAIN-SUFFIX,mijia.com,DIRECT","DOMAIN-SUFFIX,xiaomi.cn,DIRECT"]
LOCAL_IOT_DIRECT = ["IP-CIDR,224.0.0.0/4,DIRECT,no-resolve","IP-CIDR,169.254.0.0/16,DIRECT,no-resolve"]
PRIVATE_DIRECT = ["DOMAIN-SUFFIX,lan,DIRECT","DOMAIN-SUFFIX,local,DIRECT","DOMAIN-SUFFIX,localhost,DIRECT","DOMAIN-SUFFIX,cn,DIRECT","DOMAIN-SUFFIX,com.cn,DIRECT","DOMAIN-SUFFIX,net.cn,DIRECT","DOMAIN-SUFFIX,gov.cn,DIRECT","DOMAIN-SUFFIX,edu.cn,DIRECT","IP-CIDR,10.0.0.0/8,DIRECT,no-resolve","IP-CIDR,172.16.0.0/12,DIRECT,no-resolve","IP-CIDR,192.168.0.0/16,DIRECT,no-resolve","IP-CIDR,127.0.0.0/8,DIRECT,no-resolve"]
# Keep subscription-refresh traffic on domestic-reachable links so the client can
# re-pull this very file even when its current nodes are slow/dead.
SUBSCRIPTION_CDN_DIRECT = ["DOMAIN-SUFFIX,jsdelivr.net,DIRECT"]

UA = "Fine-clash-builder/1.0 (+https://github.com/fine-df/Fine-clash)"


def fetch_yaml(url, timeout=30, retries=2, quiet=False):
    ctx = ssl.create_default_context()
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                text = r.read().decode("utf-8", "replace")
            document = yaml.safe_load(text)
            if not isinstance(document, dict):
                raise ValueError("YAML top-level value must be a mapping")
            return document
        except Exception as e:
            if attempt == retries:
                if not quiet:
                    print(f"fetch_yaml WARN: failed {url}: {e}")
                return None
    return None


def fingerprint(n):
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
    """Validate the minimum Clash fields before a node can reach the output."""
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
        if not (isinstance(value, int) or
                (isinstance(value, str) and value.strip().isdigit())):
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
        if "short-id" in reality_opts and not isinstance(reality_opts["short-id"], str):
            return False
    if "plugin-opts" in n and "plugin" not in n:
        return False
    return True


def clean_name(prefix, node):
    """Build a short ASCII-only proxy name. Au1rxx names (36332, pure ASCII)
    worked on Shadowrocket for a month; yypool names carry emoji/CJK/#/[] and
    Shadowrocket fails to update. Name = prefix + type + server + md5(fingerprint)
    so it is unique, stable and contains no non-ASCII characters."""
    srv = re.sub(r"[^A-Za-z0-9]", "", str(node.get("server", "")))[:24]
    tag = str(node.get("type", "p"))[:6]
    h = hashlib.md5(fingerprint(node).encode("utf-8", "replace")).hexdigest()[:8]
    return f"{prefix}{tag}-{srv}-{h}"


def sanitize_node(node):
    """Strip unsupported fields and reject malformed required/nested values."""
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
    """Fetch one source -> four-end-safe, de-duplicated nodes (parse only)."""
    doc = fetch_yaml(src["url"], quiet=quiet)
    nodes = []
    if not isinstance(doc, dict):
        return nodes
    raw_nodes = doc.get("proxies")
    if raw_nodes is None:
        raw_nodes = []
    if not isinstance(raw_nodes, list):
        return nodes
    for n in raw_nodes:
        if len(nodes) >= src["take"]:
            break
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


def _search_provider(provider, q, since, token):
    """Return a provider's repo list for one query; [] on any failure (fail-soft)."""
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
    """Find up to `need` new public free sources that pass the parse gate.

    Searches several public code hosts (GitHub, GitLab, Gitee, Codeberg) for
    recently-updated repos, checks candidate YAML paths, and adopts sources
    yielding >= MIN_SOURCE_NODES safe nodes. Providers are config-driven
    (DISCOVERY_PROVIDERS): adding a host needs zero code changes. Every host is
    fail-soft, so a blocked/dead host never breaks discovery from the others.
    No node is connected to here.
    """
    found = []
    token = os.environ.get("GITHUB_TOKEN", "")
    since = (datetime.now(timezone.utc) - timedelta(days=21)).date().isoformat()
    seen_repos = set()
    for provider in DISCOVERY_PROVIDERS:
        if len(found) >= need:
            break
        for q in DISCOVERY_QUERIES:
            if len(found) >= need:
                break
            items = _search_provider(provider, q, since, token)
            for item in items:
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
                        "prefix": f"{DISCOVERY_PREFIX}{len(found)}-",
                        "take": 300,
                    }
                    if len(parse_source(candidate, set(), quiet=True)) >= MIN_SOURCE_NODES:
                        found.append(candidate)
                        print(f"discover: adopted {provider['id']} {full}/{path}")
                        break
    return found


def collect_flat():
    """Aggregate a fresh, prefixed, de-duplicated flat node list for all clients.

    Source top-up: a source is healthy only if BOTH it yields
    MIN_SOURCE_NODES parseable proxies AND the China-side health snapshot
    reports live nodes. If fewer than MIN_GOOD_SOURCES survive, search GitHub
    and adopt replacements. This collector does not probe individual nodes;
    main() subsequently applies the Mihomo five-service admission gate. The
    China-side snapshot still controls source-level top-up and ordering. Each
    remaining source is emitted even-sample first and sources are interleaved
    so the capped AUTO group covers the pool.
    """
    seen = set()
    per_source = []
    priority_by_source = []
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
        source_priority = []
        rest = []
        for node in nodes:
            digest = hashlib.md5(fingerprint(node).encode("utf-8", "replace")).hexdigest()
            if digest in priority_hashes:
                source_priority.append(node)
            else:
                rest.append(node)

        def _sample(elems):
            """Evenly pick up to SAMPLE_HEAD_NODES indices (may duplicate on fp)."""
            count = min(SAMPLE_HEAD_NODES, len(elems))
            if not count:
                return []
            step = len(elems) / count
            return [elems[int(i * step)] for i in range(count)]

        # Measured-live nodes are spread across the whole source, often at the
        # tail. A head-only slice hides them from the capped AUTO group. Evenly
        # sample the priority tier across its full index range so AUTO's head
        # covers the source uniformly; the client's local url-test then picks
        # whichever is actually reachable. Priority head and the rest are
        # disjoint (one goes to priority_by_source, the other to per_source).
        pri_head = _sample(source_priority)
        pri_head_fps = {fingerprint(n) for n in pri_head}
        pri_rest = [n for n in source_priority if fingerprint(n) not in pri_head_fps]
        tail = _sample(rest + pri_rest)
        tail_fps = {fingerprint(n) for n in tail}
        ordered = tail + [n for n in (rest + pri_rest) if fingerprint(n) not in tail_fps]
        per_source.append(ordered)
        priority_by_source.append(pri_head)
        print(f"collect_flat: {src['id']} -> added {len(nodes)} "
              f"(live {len(source_priority)}, prefix {src['prefix']})")

    for src in SOURCES:
        ingest(src)

    if good_sources < MIN_GOOD_SOURCES:
        need = MIN_GOOD_SOURCES - good_sources
        print(f"collect_flat: only {good_sources} good sources; discovering {need}")
        for src in discover_sources(need, active_urls):
            ingest(src)

    flat = []
    for i in range(max((len(nodes) for nodes in priority_by_source), default=0)):
        for nodes in priority_by_source:
            if i < len(nodes):
                flat.append(nodes[i])
    for i in range(max((len(nodes) for nodes in per_source), default=0)):
        for nodes in per_source:
            if i < len(nodes):
                flat.append(nodes[i])
    global CURRENT_ACTIVE_URLS
    CURRENT_ACTIVE_URLS = active_urls
    return flat


def build_proxy_groups(flat_names):
    fine_proxies = ["AUTO", "DIRECT"] + flat_names
    # Every published node has passed the five-service remote admission gate.
    # Keep AUTO capped for Shadowrocket import performance. collect_flat puts
    # measured-live fingerprints first but interleaves them across sources, so
    # one prolific source cannot crowd the cap and hide other sources' live
    # nodes. Local url-test then picks the actually reachable one.
    auto_proxies = flat_names[:MAX_AUTOTEST_NODES]
    return [
        {
            "name": "Fine",
            "type": "select",
            "proxies": fine_proxies,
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
        # Keep the operator-selected live node across updates. Router adds a
        # single-node fallback to AUTO if that selection is actually dead.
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


def filter_nodes_by_service_results(nodes, delay_maps):
    """Keep only nodes that passed every required service probe."""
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


def probe_service_healthy_nodes(nodes):
    """Probe each candidate through Mihomo against all required services.

    These probes run from the GitHub Actions runner's egress region. They are
    a strict remote admission gate, not a substitute for the terminal's local
    url-test or a guarantee that every terminal ISP/region sees identical
    reachability.
    """
    if not nodes:
        return []
    mihomo_bin = os.environ.get("MIHOMO_BIN") or shutil.which("mihomo")
    if not mihomo_bin:
        raise RuntimeError("Mihomo binary is required for the five-service quality gate")
    names = [str(n["name"]) for n in nodes]
    controller = "http://127.0.0.1:19091"
    with tempfile.TemporaryDirectory(prefix="fine-clash-probe-") as workdir:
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
        proc = subprocess.Popen(
            [mihomo_bin, "-d", workdir, "-f", str(cfg_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ready = False
            for _ in range(60):
                if proc.poll() is not None:
                    raise RuntimeError("Mihomo exited before the local probe API became ready")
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
            print(f"service gate [ALL FIVE]: {len(healthy)}/{len(nodes)} passed "
                  "(GitHub Actions runner egress)")
            return healthy
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def atomic_write_text(path, content):
    """Atomically replace a text file while preserving the previous file on failure."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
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


def main():
    if len(sys.argv) > 1:
        print(f"build_final.py: ignoring legacy arg {sys.argv[1]!r} (no longer used)")
    flat = collect_flat()
    if not flat:
        print("FATAL: no usable free nodes aggregated from any source; "
              "refusing to overwrite live_clash.yaml.")
        raise SystemExit(1)
    flat = probe_service_healthy_nodes(flat)
    if not flat:
        print("FATAL: no node passed Gemini, Google Play, YouTube, X and GitHub "
              "service checks; refusing to overwrite live_clash.yaml.")
        raise SystemExit(1)
    # Refresh source counts from this build's gate, but keep China-side
    # live-node evidence for AUTO priority: a US runner cannot replace it.
    china_hashes = priority_node_hashes()
    try:
        write_source_health(
            flat, CURRENT_ACTIVE_URLS,
            "CI mihomo five-service gate (Gemini/Play/YouTube/X/GitHub), "
            "auto-refreshed each build; priority hashes kept from China-side measurement",
            preserve_hashes=china_hashes or None,
        )
    except Exception as exc:
        print(f"WARN: could not refresh source health snapshot: {exc}")
    config = build_config(flat)
    dumped = yaml.safe_dump(config, allow_unicode=True, sort_keys=False,
                            default_flow_style=False)
    now_version = int(datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
    previous_version = 0
    if OUT.is_file():
        try:
            m = re.match(r"^#.*?fine-clash-version:(\d+).*?\n",
                         OUT.read_text(encoding="utf-8"))
            if m:
                previous_version = int(m.group(1))
        except OSError:
            pass
    version = str(max(now_version, previous_version + 1))
    header = (f"# fine-clash-unified-v4 | fine-clash-version:{version} | "
              f"Fine=free-live-pool | CN->DIRECT | MATCH->Fine | "
              f"schedule-refresh:true | client-urltest:true\n")
    atomic_write_text(OUT, header + dumped)
    print(f"written {OUT}: flat={len(config['proxies'])} nodes; "
          f"rules={len(config['rules'])}")


if __name__ == "__main__":
    main()
