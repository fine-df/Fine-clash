# -*- coding: utf-8 -*-
"""中国侧健康快照写入器：经路由器 mihomo API 实测全池节点。

这是 source_health.json 唯一的生产写入者，必须在中国侧能访问路由器
external controller 的机器上运行。CI（美区 runner）只读结果、禁止调用。

节点归因按源前缀匹配 SOURCES；无法归因的节点（如临时补源）不计入
sources 计数，只会让下轮构建倾向多补源，不会产生错误数据。

用法:
    python china_health.py [--controller http://192.168.0.1:9999]
                           [--profile live_clash.yaml] [--out source_health.json]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

import build_final as bf

DEFAULT_CONTROLLER = "http://192.168.0.1:9999"
PROBE_URL = "https://www.google.com/generate_204"


def _get(controller: str, path: str, timeout: int = 20):
    with urllib.request.urlopen(controller + path, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def measure(controller: str, nodes: list[dict]) -> list[dict]:
    """返回路由器（中国侧）实测能打开 Google 的节点子集。"""
    url = urllib.parse.quote(PROBE_URL, safe="")

    def probe(name: str):
        enc = urllib.parse.quote(name, safe="")
        try:
            result = _get(controller, f"/proxies/{enc}/delay?url={url}&timeout=3500", timeout=8)
            return result.get("delay", 0) or 0
        except Exception:
            return 0

    names = [str(n["name"]) for n in nodes]
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        delays = list(pool.map(probe, names))
    return [n for n, delay in zip(nodes, delays) if delay > 0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--controller", default=DEFAULT_CONTROLLER)
    parser.add_argument("--profile", default=str(bf.OUT))
    parser.add_argument("--out", default=str(bf.SOURCE_HEALTH_FILE))
    args = parser.parse_args()

    profile = yaml.safe_load(Path(args.profile).read_text(encoding="utf-8"))
    nodes = [n for n in profile.get("proxies", [])
             if n.get("name") not in ("AUTO", "DIRECT", "REJECT")]

    active_urls = set()
    for node in nodes:
        for src in bf.all_sources():
            if node["name"].startswith(src["prefix"]):
                bf.NODE_SOURCE[node["name"]] = src["url"]
                active_urls.add(src["url"])
                break

    live = measure(args.controller, nodes)
    bf.SOURCE_HEALTH_FILE = Path(args.out)
    snapshot = bf.write_health_snapshot(
        live, active_urls,
        "China-side router mihomo full-pool test (google generate_204)",
    )
    print(f"live {len(live)}/{len(nodes)}; wrote {args.out}; "
          f"sources={snapshot['sources']}; hashes={len(snapshot['live_node_hashes'])}")


if __name__ == "__main__":
    main()
