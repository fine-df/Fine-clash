#!/usr/bin/env python3
"""V2Ray 订阅候选池生成器（独立文件，不进 live_clash.yaml）。

职责：拉 5 条 V2Ray 订阅 -> 解码 vmess/vless/trojan/ss -> 复用 build_final 的
四端安全校验与清洗 -> 严格键去重 -> 按 server IP 限额 -> 均匀抽样到上限
-> 产出 v2_pool.yaml（独立 proxies + V2-POOL url-test 组）与统计报告。

中国侧可用性不在 CI 判断（CI 在美区测不出）；本脚本只做"格式转换+去重+限额"，
产出的是候选池，供路由器侧实测后取用。绝不修改主订阅构建链路。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import re
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import yaml

import build_final as bf

# 5 条可用订阅（Git-Fine 已失效 404，剔除）
V2_SOURCES = [
    {"id": "Q1", "url": "https://raw.githubusercontent.com/barry-far/V2ray-config/main/Sub1.txt"},
    {"id": "Q2", "url": "https://raw.githubusercontent.com/free18/v2ray/refs/heads/main/v.txt"},
    {"id": "Q3", "url": "https://tt.vg/freev2"},
    {"id": "Q4", "url": "https://raw.githubusercontent.com/Pawdroid/Free-servers/main/sub"},
    {"id": "Q5", "url": "https://raw.githubusercontent.com/SoliSpirit/v2ray-configs/main/all_configs.txt"},
]

POOL_FILE = Path(__file__).with_name("v2_pool.yaml")
STATS_FILE = Path(__file__).with_name("v2_pool_stats.json")
PER_IP_CAP = 2          # 同一 server IP 最多保留节点数（防物理单点塌方）
POOL_CAP = 400          # 候选池总量上限（路由器可承受的实测规模）
FETCH_TIMEOUT = 45


def _b64decode(s: str) -> str:
    s = s.strip()
    for alt in (s, s.replace("-", "+").replace("_", "/")):
        alt = alt.rstrip("=") + "=" * (-len(alt.rstrip("=")) % 4)
        try:
            return base64.b64decode(alt, validate=True).decode("utf-8", "replace")
        except Exception:
            continue
    return ""


def _q(url: urllib.parse.ParseResult) -> dict:
    return dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))


def _common_name(fragment: str, fallback: str) -> str:
    name = urllib.parse.unquote(fragment or "").strip()
    return re.sub(r"[^\x20-\x7e]", "", name)[:48] or fallback


def _tls_fields(node: dict, params: dict) -> None:
    if params.get("security") in ("tls", "reality") or params.get("tls") in ("true", "1"):
        node["tls"] = True
    if params.get("sni"):
        node["sni"] = params["sni"]
        node["servername"] = params["sni"]
    if params.get("fp"):
        node["client-fingerprint"] = params["fp"]
    if params.get("alpn"):
        node["alpn"] = params["alpn"].split(",")
    if params.get("allowInsecure") in ("1", "true") or params.get("insecure") in ("1", "true"):
        node["skip-cert-verify"] = True


def _net_fields(node: dict, params: dict) -> None:
    net = params.get("type", params.get("net", "tcp")).lower()
    if net in ("ws", "websocket"):
        node["network"] = "ws"
        opts = {}
        if params.get("path"):
            opts["path"] = params["path"]
        host = params.get("host") or params.get("Host")
        if host:
            opts["headers"] = {"Host": host}
        if opts:
            node["ws-opts"] = opts
    elif net == "grpc":
        node["network"] = "grpc"
        if params.get("serviceName") or params.get("path"):
            node["grpc-opts"] = {"grpc-service-name": params.get("serviceName") or params.get("path", "")}
    elif net == "h2":
        node["network"] = "h2"
        if params.get("path"):
            node["http2-opts"] = {"path": params["path"]}
        if params.get("host"):
            node["http2-opts"]["host"] = params["host"].split(",")
    else:
        node["network"] = "tcp"


def decode_line(line: str) -> dict | None:
    """单行分享链接 -> clash 节点 dict（未清洗）。"""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "[Group]" in line or " remarks:" in line:
        return None

    if line.startswith("vmess://"):
        data = _b64decode(line[len("vmess://"):])
        if not data.lstrip().startswith("{"):
            return None
        try:
            d = json.loads(data)
        except Exception:
            return None
        node = {
            "type": "vmess",
            "name": _common_name(d.get("ps", ""), "V2-vmess"),
            "server": str(d.get("add", "")).strip(),
            "port": d.get("port"),
            "uuid": str(d.get("id", "")).strip(),
            "alterId": d.get("aid", 0),
            "cipher": "auto",
        }
        net = str(d.get("net", "tcp")).lower()
        if net in ("ws", "websocket"):
            node["network"] = "ws"
            opts = {}
            if d.get("path"):
                opts["path"] = d["path"]
            if d.get("host"):
                opts["headers"] = {"Host": d["host"]}
            if opts:
                node["ws-opts"] = opts
        elif net == "grpc":
            node["network"] = "grpc"
            if d.get("path"):
                node["grpc-opts"] = {"grpc-service-name": d["path"]}
        elif net == "h2":
            node["network"] = "h2"
            if d.get("path"):
                node["http2-opts"] = {"path": d["path"]}
        if d.get("tls") in ("tls", "true", "1", True):
            node["tls"] = True
            if d.get("sni"):
                node["sni"] = d["sni"]
                node["servername"] = d["sni"]
            if d.get("allowInsecure") in ("true", "1", True):
                node["skip-cert-verify"] = True
        return node

    for scheme in ("vless://", "trojan://", "ss://"):
        if not line.startswith(scheme):
            continue
        try:
            u = urllib.parse.urlparse(line)
        except Exception:
            return None
        params = _q(u)
        name = _common_name(u.fragment, "V2-" + scheme[:-3])
        server = (u.hostname or "").strip()
        try:
            port = u.port
        except ValueError:
            return None
        # SS 旧式的 server/port 从 base64 段解析，不能在此提前拦截

        if scheme == "vless://":
            node = {"type": "vless", "name": name, "server": server, "port": port,
                    "uuid": urllib.parse.unquote(u.username), "encryption": params.get("encryption", "none")}
            _net_fields(node, params)
            _tls_fields(node, params)
        elif scheme == "trojan://":
            node = {"type": "trojan", "name": name, "server": server, "port": port,
                    "password": urllib.parse.unquote(u.username)}
            _net_fields(node, params)
            _tls_fields(node, params)
        else:  # ss://
            method = password = None
            body = line[len("ss://"):].split("#", 1)[0]
            # 旧式：ss://base64(method:password@server:port)  —— 整段编码
            whole = _b64decode(body)
            if "@" in whole and ":" in whole:
                method, rest = whole.split(":", 1)
                password, dest = rest.rsplit("@", 1)
                if ":" in dest:
                    srv, prt = dest.rsplit(":", 1)
                    if prt.isdigit():
                        server, port = srv, int(prt)
            # 新式 SIP002：ss://base64(method:password)@server:port
            if not method and u.username and u.hostname:
                decoded = _b64decode(u.username)
                if ":" in decoded:
                    method, password = decoded.split(":", 1)
            if not method and u.username and u.password:
                method = urllib.parse.unquote(u.username)
                password = urllib.parse.unquote(u.password)
            if not method or not password:
                return None
            node = {"type": "ss", "name": name, "server": server, "port": port,
                    "cipher": method.lower(), "password": password}
        return node
    return None


def fetch_text(url: str, timeout: int = FETCH_TIMEOUT) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    # 整块 base64 订阅：单行且无分享链接 -> 解码成多行
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) == 1 and "://" not in lines[0] and len(lines[0]) > 200:
        decoded = _b64decode(lines[0])
        if "://" in decoded:
            return decoded
    return text


def server_key(server: str) -> str:
    """按物理 IP 分组；域名无法反解时用域名本身。"""
    s = server.strip("[]")
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return s.lower()


def build_pool(per_ip_cap=PER_IP_CAP, pool_cap=POOL_CAP):
    """返回 (nodes, stats)。nodes 已去重+限额+抽样，可直接写 YAML。"""
    stats = {"as_of": datetime.now(timezone.utc).isoformat(), "sources": {},
             "raw_lines": 0, "decoded": 0, "valid": 0, "deduped": 0,
             "ip_limited": 0, "pool": 0, "overlap": {}}
    seen_fp = set()
    by_ip = defaultdict(list)
    source_of = {}

    for src in V2_SOURCES:
        sid = src["id"]
        try:
            text = fetch_text(src["url"])
        except Exception as e:
            stats["sources"][sid] = {"url": src["url"], "error": str(e)[:120], "lines": 0,
                                     "decoded": 0, "valid": 0, "unique": 0, "kept": 0}
            continue
        lines = [ln for ln in text.splitlines() if ln.strip()]
        stats["raw_lines"] += len(lines)
        s_decoded = s_valid = s_unique = 0
        for ln in lines:
            node = decode_line(ln)
            if not node:
                continue
            s_decoded += 1
            node["name"] = bf.clean_name("V2-", node)
            clean = bf.sanitize_node(node)
            if not clean:
                continue
            s_valid += 1
            fp = bf.fingerprint(clean)
            if fp in seen_fp:
                continue
            seen_fp.add(fp)
            s_unique += 1
            source_of[fp] = sid
            clean["_fp"] = fp
            by_ip[server_key(clean["server"])].append(clean)
        stats["sources"][sid] = {"url": src["url"], "lines": len(lines),
                                 "decoded": s_decoded, "valid": s_valid,
                                 "unique": s_unique, "kept": 0}
        stats["decoded"] += s_decoded
        stats["valid"] += s_valid

    stats["deduped"] = len(seen_fp)

    # 按 IP 限额：每个 IP 保留延迟无关的稳定前 N 个（md5 排序保证可复现）
    limited = []
    for ip, group in by_ip.items():
        group.sort(key=lambda n: hashlib.md5(n["_fp"].encode()).hexdigest())
        kept = group[:per_ip_cap]
        stats["ip_limited"] += len(group) - len(kept)
        limited.extend(kept)
    for n in limited:
        stats["sources"][source_of[n["_fp"]]]["kept"] += 1

    # 按来源交错抽样到上限，避免单一巨源（Q5）淹没候选池
    groups = defaultdict(list)
    for n in limited:
        groups[source_of[n["_fp"]]].append(n)
    ordered = bf._interleave(list(groups.values()))
    pool = ordered[:pool_cap]
    for n in pool:
        n.pop("_fp", None)
    stats["pool"] = len(pool)

    # 重叠矩阵：unique 之和 vs 全局去重数
    sum_unique = sum(v.get("unique", 0) for v in stats["sources"].values())
    stats["overlap"] = {
        "sum_source_unique": sum_unique,
        "global_unique": stats["deduped"],
        "duplicate_count": max(0, sum_unique - stats["deduped"]),
        "duplicate_pct": round(100.0 * (sum_unique - stats["deduped"]) / sum_unique, 1) if sum_unique else 0,
    }
    return pool, stats


def write_pool(pool, stats, pool_file=POOL_FILE, stats_file=STATS_FILE):
    doc = {
        "proxies": pool,
        "proxy-groups": [{
            "name": "V2-POOL",
            "type": "url-test",
            "proxies": [n["name"] for n in pool],
            "url": "https://www.google.com/generate_204",
            "interval": 300,
            "tolerance": 100,
        }],
        "v2-pool-meta": {
            "as_of": stats["as_of"],
            "note": "candidate pool only; not merged into live_clash.yaml; china-side probe required",
        },
    }
    pool_file.write_text(yaml.safe_dump(doc, allow_unicode=False, sort_keys=False), encoding="utf-8")
    stats_file.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-ip-cap", type=int, default=PER_IP_CAP)
    ap.add_argument("--pool-cap", type=int, default=POOL_CAP)
    args = ap.parse_args()
    pool, stats = build_pool(args.per_ip_cap, args.pool_cap)
    write_pool(pool, stats)
    print(json.dumps({"pool": stats["pool"], "deduped": stats["deduped"],
                      "overlap_pct": stats["overlap"]["duplicate_pct"],
                      "sources": {k: v.get("unique", 0) for k, v in stats["sources"].items()}},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
