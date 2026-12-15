# -*- coding: utf-8 -*-
"""中国侧自愈闭环：探测出口 -> 当前池优选 -> 无节点则本机实测全池、
写健康快照、触发重建并重载。由本机定时任务每 2 分钟调用。

红线：订阅落地只走 ShellCrash 官方 task.sh 104（含 clash_modify 注入
redir-port/DNS）；绝不写运行配置、绝不 PUT /configs。GitHub token 从本机
git 凭据读取，不落盘、不上路由器。
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import json
import os
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

# paramiko 只在本机 ssh() 用；延迟导入让 CI/测试环境（无此依赖）也能安全
# import 本模块做纯逻辑校验，不再因缺依赖让整个测试步骤失败。
_paramiko = None


def _get_paramiko():
    global _paramiko
    if _paramiko is None:
        import paramiko
        paramiko.Transport._disabled_algorithms = {}
        _paramiko = paramiko
    return _paramiko

CONTROLLER = "http://192.168.0.1:9999"
ROUTER = ("192.168.0.1", 22)
USER, PASSWORD = "root", "9eeb78d4"
RAW_URL = "https://raw.githubusercontent.com/fine-df/Fine-clash/main/live_clash.yaml"
REPO = "fine-df/Fine-clash"
WORKFLOW = "update.yml"
STATE = Path(__file__).with_name(".relay_state.json")
HEALTH_FILE = Path(__file__).with_name("source_health.json")
MIHOMO_BIN = r"D:\Program Files\mihomo\mihomo.exe"
PROBE_URL = "https://www.google.com/generate_204"
# 断网恢复的节流：2 分钟一轮，冷却 3 分钟即可（只挡同一故障的重复重建，
# 不能像旧值 15 分钟那样让终端断网后干等一刻钟才换源）。
COOLDOWN_SECONDS = 3 * 60


def http(url, data=None, token=None, timeout=15, method=None):
    headers = {"User-Agent": "fine-clash-relay/2.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(data).encode() if data is not None else None
    if body:
        headers["Content-Type"] = "application/json"
    verb = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(url, data=body, headers=headers, method=verb)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def api(path, data=None, method=None):
    text = http(CONTROLLER + path, data=data, method=method)
    return json.loads(text) if text.strip() else {}


def proxy_delay(name, timeout_ms=3500):
    enc = urllib.parse.quote(name, safe="")
    url = urllib.parse.quote(PROBE_URL, safe="")
    try:
        return api(f"/proxies/{enc}/delay?url={url}&timeout={timeout_ms}").get("delay", 0) or 0
    except Exception:
        return 0


def exit_code():
    """经路由器混合口实测 Google；返回 HTTP 码字符串。"""
    out = ssh("curl -s -o /dev/null -w '%{http_code}' --max-time 18 "
              "-x http://127.0.0.1:7890 " + PROBE_URL, 30)
    return out.strip()[-3:] if out else "000"


def ssh(command, timeout=60, stdin=None):
    paramiko = _get_paramiko()
    s = socket.create_connection(ROUTER, timeout=30)
    t = paramiko.Transport(sock=s); t._disabled_algorithms = {}
    t.start_client(); t.auth_password(USER, PASSWORD)
    ch = t.open_session(); ch.exec_command(command); ch.settimeout(timeout)
    if stdin:
        for i in range(0, len(stdin), 4096):
            ch.sendall(stdin[i:i + 4096])
        ch.shutdown_write()
    buf = b""
    try:
        while True:
            d = ch.recv(65536)
            if not d: break
            buf += d
    except socket.timeout:
        pass
    ch.close(); t.close()
    return buf.decode("utf-8", "replace").strip()


def live_node(limit=96):
    px = api("/proxies")["proxies"]
    auto = px.get("AUTO", {})
    names = [auto.get("now")] + [n for n in auto.get("all", []) if n != auto.get("now")]
    names = [n for n in names if n and n not in ("DIRECT", "REJECT")][:limit]
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        delays = list(pool.map(proxy_delay, names))
    pairs = sorted((d, n) for d, n in zip(delays, names) if d > 0)
    return pairs[0][1] if pairs else None, len(pairs)


def git_token():
    p = subprocess.run(["git", "credential", "fill"],
                       input="protocol=https\nhost=github.com\n\n",
                       capture_output=True, text=True)
    for line in p.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return ""


def remote_version(url):
    text = http(url, timeout=25)
    marker = "fine-clash-version:"
    pos = text.find(marker)
    return text[pos + len(marker): pos + len(marker) + 14] if pos >= 0 else ""


def read_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_state(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def push_files(files):
    """用 git data API 更新 main 上的文件（本机 git TLS 不可用）。files: path -> bytes。"""
    token = git_token()
    api_root = f"https://api.github.com/repos/{REPO}"

    def call(path, method="GET", body=None):
        return json.loads(http(api_root + path, data=body, token=token,
                               method=method, timeout=40))

    old = call("/git/ref/heads/main")["object"]["sha"]
    base_tree = call(f"/git/commits/{old}")["tree"]["sha"]
    tree = []
    for path, content in files.items():
        blob = call("/git/blobs", "POST",
                    {"content": base64.b64encode(content).decode(), "encoding": "base64"})
        tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    new_tree = call("/git/trees", "POST", {"base_tree": base_tree, "tree": tree})
    commit = call("/git/commits", "POST", {
        "message": "data: refresh China-side live-node health snapshot",
        "tree": new_tree["sha"], "parents": [old],
    })
    call("/git/refs/heads/main", "POST", {"sha": commit["sha"]})
    return commit["sha"]


def probe_live_nodes():
    """本机（中国侧）用 mihomo 实测 raw 全池，返回能开 Google 的节点。

    探测崩溃/拉取失败一律 fail-soft 返回空，让上层走换源；绝不因一次探测
    异常卡死整条恢复链（旧版 fail-loud 是"有节点却不换源"的元凶之一）。
    """
    import build_final as bf
    try:
        os.environ["MIHOMO_BIN"] = MIHOMO_BIN
        profile = yaml.safe_load(http(RAW_URL, timeout=30))
        nodes = [n for n in profile.get("proxies", [])
                 if n.get("name") not in ("AUTO", "DIRECT", "REJECT")]
        return bf.probe_service_healthy_nodes(nodes)
    except Exception as exc:
        print(f"full-pool probe failed ({exc}); treat as no live node")
        return []


def publish_health(live_nodes):
    """归因到源、写中国侧快照、推 GitHub（on push 触发 CI 重建）。"""
    import build_final as bf
    active = set()
    for node in live_nodes:
        for src in bf.all_sources():
            if node["name"].startswith(src["prefix"]):
                bf.NODE_SOURCE[node["name"]] = src["url"]
                active.add(src["url"])
                break
    snapshot = bf.write_health_snapshot(
        live_nodes, active, "China-side local mihomo full-pool test (google generate_204)")
    push_files({"source_health.json": HEALTH_FILE.read_bytes()})
    return len(snapshot["live_node_hashes"])


def trigger_rebuild():
    """全池也无活节点：触发 CI 换源（force_discover）。"""
    token = git_token()
    if not token:
        return False
    http(f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches",
         data={"ref": "main", "inputs": {"force_discover": "true",
                                         "reason": "china-pool-no-live-node"}},
         token=token, timeout=25)
    return True


def wait_for_ci(deadline=600, since=None):
    """等本次 push/dispatch 触发的 run 结束（成功/失败都返回）。"""
    token = git_token()
    start = since if since is not None else read_state().get("last_dispatch", time.time())
    end = time.time() + deadline
    url = f"https://api.github.com/repos/{REPO}/actions/runs?per_page=8"
    while time.time() < end:
        try:
            runs = json.loads(http(url, token=token, timeout=20))["workflow_runs"]
            for r in runs:
                from datetime import datetime
                created = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).timestamp()
                if created >= start - 30 and r["status"] == "completed":
                    return True
                if created >= start - 30:
                    break
        except Exception:
            pass
        time.sleep(15)
    return False


def reload_config():
    """降级本地版本号诱饵 + 官方 task.sh 104 重建完整运行配置。

    task.sh 104 -> get_core_config 从 CDN 下载新版(已高于诱饵) -> clash_config_check
    -> clash_modify 注入 redir-port/tproxy-port/fake-ip DNS -> start。这是唯一
    被两次验证可靠的路径。绝不写运行配置、绝不 PUT /configs；也不预写源配置为
    高版本——那会触发 core_config.sh 防降级拦截后 start 竞态，导致隧道断。
    """
    ssh("sed -i 's/fine-clash-version:[0-9]*/fine-clash-version:20260101000000/' "
        "/data/ShellCrash/yamls/config.yaml")
    out = ssh("/bin/ash /data/ShellCrash/task/task.sh 104", 180)
    # 104 会 stop 核心，守护进程约 12 秒后拉起；固定 sleep 太早会误判断网。
    for _ in range(12):
        if verify_tunnel():
            break
        time.sleep(8)
    return remote_version(RAW_URL), out


def verify_tunnel():
    """透明代理必须同时监听 7890/7892，否则视为断网。"""
    out = ssh("netstat -lnt 2>/dev/null | grep -E ':7890 |:7892 ' | wc -l")
    return out.strip() == "2"


def resolve_no_node():
    """当前 AUTO 池无活节点：本机实测全池，写快照重排；活节点不足则换源。"""
    import build_final as build_final  # 局部导入：避免与 CLI 参数同名污染
    state = read_state()
    now = time.time()
    if now - state.get("last_resolve", 0) < COOLDOWN_SECONDS:
        print("resolve skipped: cooldown")
        return False
    state["last_resolve"] = now
    state["last_dispatch"] = now
    write_state(state)

    print("no live node in AUTO; china-side full-pool probe")
    live = probe_live_nodes()
    live_enough = len(live) >= build_final.MIN_LIVE_NODES
    if live_enough:
        try:
            n = publish_health(live)
            print(f"china-side live={len(live)}; published health hashes={n}; waiting CI")
        except Exception as exc:
            print(f"health publish failed ({exc}); falling back to source discovery")
            live_enough = False
    if not live_enough:
        print(f"full pool live={len(live)} < {build_final.MIN_LIVE_NODES}; "
              "triggering source discovery")
        if not trigger_rebuild():
            print("source discovery skipped: no credential")
            return False

    if not wait_for_ci(since=now):
        print("CI did not finish in time")
        return False
    reload_config()
    if not verify_tunnel():
        print("FATAL: tunnel not back after reload; ShellCrash daemon did not restart core")
        return False
    return True


def run(force=False):
    # 透明代理完整性优先：缺 redir-port 说明运行配置被裸订阅污染，立即官方重建。
    if not verify_tunnel():
        print("tunnel broken (redir-port missing); rebuilding via ShellCrash")
        reload_config()
        if not verify_tunnel():
            print("FATAL: tunnel still broken after rebuild")
            return 1
    code = exit_code()
    if code == "204" and not force:
        print("healthy: google=204")
        return 0
    print(f"dead: google={code}; probing current AUTO pool")
    node, alive = live_node()
    if node:
        api("/proxies/AUTO", {"name": node}, method="PUT")
        time.sleep(3)
        code = exit_code()
        print(f"selected {node} (live={alive}); google={code}")
        if code == "204":
            return 0
    if not resolve_no_node():
        return 1
    node, alive = live_node()
    if node:
        api("/proxies/AUTO", {"name": node}, method="PUT")
        time.sleep(3)
    code = exit_code()
    print(f"recovered: node={node}; google={code}")
    return 0 if code == "204" else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="ignore a healthy exit and rebuild")
    raise SystemExit(run(ap.parse_args().force))
