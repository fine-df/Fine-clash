# -*- coding: utf-8 -*-
"""中国侧健康快照写入器：经路由器 mihomo API 对全池节点执行五项服务检测。

source_health.json 的唯一生产写入者。一个节点必须对 SERVICE_CHECKS 中
的每一项都返回有效延迟，才计为活节点；单项成功不足以标记来源健康。
这是可选的一次性诊断工具，不属于无人值守核心链路，也不需要常驻运行。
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
SERVICE_CHECKS = bf.SERVICE_CHECKS


def _get(controller: str, path: str, timeout: int = 20):
    with urllib.request.urlopen(controller + path, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def measure(controller: str, nodes: list[dict]) -> list[dict]:
    """返回路由器实测通过全部五项服务的节点子集。"""
    tasks = [
        (str(node["name"]), service, target)
        for node in nodes
        for service, target in SERVICE_CHECKS.items()
    ]

    def probe(task):
        name, service, target = task
        encoded_name = urllib.parse.quote(name, safe="")
        query = urllib.parse.urlencode({
            "url": target, "timeout": 8000, "expected": "200-399",
        })
        try:
            result = _get(
                controller,
                f"/proxies/{encoded_name}/delay?{query}",
                timeout=12,
            )
            return name, service, result.get("delay", 0) or 0
        except Exception:
            return name, service, 0

    observed: dict[str, dict[str, int]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        for name, service, delay in pool.map(probe, tasks):
            observed.setdefault(name, {})[service] = delay

    required = set(SERVICE_CHECKS)
    live_names = {
        name for name, results in observed.items()
        if set(results) == required
        and all(isinstance(results[s], (int, float)) and results[s] > 0
                for s in required)
    }
    return [node for node in nodes if str(node["name"]) in live_names]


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
    service_names = ", ".join(SERVICE_CHECKS)
    snapshot = bf.write_health_snapshot(
        live, active_urls,
        f"Router mihomo one-shot test (all required services: {service_names})",
    )
    print(f"live {len(live)}/{len(nodes)} passed all {len(SERVICE_CHECKS)} services; "
          f"sources={snapshot['sources']}; hashes={len(snapshot['live_node_hashes'])}")


if __name__ == "__main__":
    main()
