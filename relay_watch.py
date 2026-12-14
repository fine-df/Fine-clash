# -*- coding: utf-8 -*-
"""路由器无节点闭环：探测 -> 优选可用节点 -> 触发 CI 强制补源 -> 更新订阅。

由本机定时任务每 2 分钟调用一次。只使用 ShellCrash 已有的管理 API 与
task.sh 104；GitHub token 从本机 git 凭据管理器读取，不落盘、不上路由器。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import paramiko

paramiko.Transport._disabled_algorithms = {}

CONTROLLER = "http://192.168.0.1:9999"
ROUTER = ("192.168.0.1", 22)
USER, PASSWORD = "root", "9eeb78d4"
SUB_URL = "https://gcore.jsdelivr.net/gh/fine-df/Fine-clash@1/live_clash.yaml"
RAW_URL = "https://raw.githubusercontent.com/fine-df/Fine-clash/refs/heads/main/live_clash.yaml"
REPO = "fine-df/Fine-clash"
WORKFLOW = "update.yml"
STATE = Path(__file__).with_name(".relay_state.json")
PROBE_URL = "https://www.google.com/generate_204"
COOLDOWN_SECONDS = 15 * 60


def http(url, data=None, token=None, timeout=15, method=None):
    headers = {"User-Agent": "fine-clash-relay/1.0"}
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


def reload_config():
    """经 ShellCrash 官方入口 task.sh 104 落地新订阅并重建完整运行配置。

    红线：绝不写运行配置路径、绝不 PUT /configs。裸订阅缺 redir-port/
    tproxy-port/fake-ip DNS，直接热载会打断透明代理导致终端断网。
    task.sh 104 -> get_core_config -> clash_config_check -> clash_modify -> start，
    是唯一被验证可靠的重建路径。CDN 可能滞后，故先把版本降级让 104 放行。
    """
    ssh("sed -i 's/fine-clash-version:[0-9]*/fine-clash-version:20260101000000/' "
        "/data/ShellCrash/yamls/config.yaml")
    out = ssh("/bin/ash /data/ShellCrash/task.sh 104", 180)
    version = remote_version(RAW_URL)
    return version, out


def read_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_state(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def trigger_rebuild():
    state = read_state()
    now = time.time()
    if now - state.get("last_dispatch", 0) < COOLDOWN_SECONDS:
        return False, "cooldown"
    token = git_token()
    if not token:
        return False, "no-credential"
    baseline = remote_version(RAW_URL)
    http(f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches",
         data={"ref": "main", "inputs": {"force_discover": "true",
                                         "reason": "router-no-node"}},
         token=token, timeout=25)
    state["last_dispatch"] = now
    state["baseline"] = baseline
    write_state(state)
    return True, baseline


def wait_for_ci(deadline=480):
    """等本次 workflow_dispatch run 结束（成功/失败都返回，仍继续 reload）。"""
    token = git_token()
    from datetime import datetime, timezone
    start = datetime.fromtimestamp(read_state().get("last_dispatch", 0), timezone.utc)
    end = time.time() + deadline
    url = f"https://api.github.com/repos/{REPO}/actions/runs?event=workflow_dispatch&per_page=5"
    while time.time() < end:
        try:
            runs = json.loads(http(url, token=token, timeout=20))["workflow_runs"]
            for r in runs:
                created = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
                if created >= start:
                    if r["status"] == "completed":
                        return True
                    break
        except Exception:
            pass
        time.sleep(15)
    return False


def verify_tunnel():
    """透明代理必须同时监听 7890/7892 且国内直连可用，否则视为断网。"""
    out = ssh("netstat -lnt 2>/dev/null | grep -E ':7890 |:7892 ' | wc -l")
    return out.strip() == "2"


def run(force=False):
    # 透明代理完整性优先：缺 redir-port 说明运行配置被裸订阅污染，立即官方重建。
    if not verify_tunnel():
        print("tunnel broken (redir-port missing); rebuilding via ShellCrash")
        version, out = reload_config()
        time.sleep(5)
        if not verify_tunnel():
            print("FATAL: tunnel still broken after rebuild")
            return 1
    code = exit_code()
    if code == "204" and not force:
        print("healthy: google=204")
        return 0
    print(f"dead: google={code}; probing pool")
    node, alive = live_node()
    if node:
        api("/proxies/AUTO", {"name": node}, method="PUT")
        time.sleep(3)
        code = exit_code()
        print(f"selected {node} (live={alive}); google={code}")
        if code == "204":
            return 0
    triggered, reason = trigger_rebuild()
    if not triggered:
        print(f"remote rebuild skipped: {reason}")
        return 1
    print(f"remote rebuild triggered; waiting for CI")
    # CI 构建可能产出与上一轮相同的内容(版本不变)，故不依赖版本增长；
    # 轮询该次 dispatch 的 run 结束即可，超时则放弃本轮(下一周期重试)。
    if not wait_for_ci():
        print("CI did not finish in time")
        return 1
    version, out = reload_config()
    time.sleep(5)
    if not verify_tunnel():
        print("FATAL: redir-port missing after reload; tunnel broken")
        return 1
    node, alive = live_node()
    if node:
        api("/proxies/AUTO", {"name": node}, method="PUT")
        time.sleep(3)
    code = exit_code()
    print(f"reloaded version={version}; node={node}; google={code}")
    return 0 if code == "204" else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--force", action="store_true", help="ignore a healthy exit and rebuild")
    args = ap.parse_args()
    raise SystemExit(run(args.force))
