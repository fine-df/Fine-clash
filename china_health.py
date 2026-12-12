# -*- coding: utf-8 -*-
"""Write source_health.json from a China-side router mihomo full-pool test.

This is the ONLY production writer of the health snapshot. Run it on a
China-side machine that can reach the router's mihomo external controller.
It reads which published proxies are actually reachable from China and hands
them to build_final.write_health_snapshot; there is no second writer and no
per-field stitching. CI only reads the result.

Usage:
    python china_health.py [--controller http://192.168.0.1:9999] [--out PATH]

Inputs are read-only: the published profile (default: live_clash.yaml in this
repo, or --profile PATH) provides node definitions; the router API provides
reachability. Nodes not present in the profile or not reachable are ignored.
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
    """Return the subset of `nodes` the China-side router can actually reach."""
    url = urllib.parse.quote(PROBE_URL, safe="")
    names = [str(n["name"]) for n in nodes]

    def probe(name: str):
        enc = urllib.parse.quote(name, safe="")
        try:
            result = _get(controller, f"/proxies/{enc}/delay?url={url}&timeout=3500", timeout=8)
            return result.get("delay", 0) or 0
        except Exception:
            return 0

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
        name = node["name"]
        for src in bf.SOURCES:
            if name.startswith(src["prefix"]):
                bf.NODE_SOURCE[name] = src["url"]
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
