# -*- coding: utf-8 -*-
"""路由器质量恢复：五项服务检测 -> 本地优选 -> 触发远端补源 -> 更新订阅。

本脚本运行在一台能访问路由器管理接口和 GitHub API 的管理机上，
建议每 2 分钟调用一次。它不是路由器内置任务；管理机关闭时不会触发。
路由器 SSH 密码从同目录被 .gitignore 排除的 .env 文件或环境变量读取。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shlex
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import build_final as bf


def load_local_env() -> None:
    """读取本地 .env；文件已被 .gitignore 排除，绝不把密钥写回仓库。"""
    env_path = Path(__file__).with_name(".env")
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


load_local_env()

CONTROLLER = os.getenv("ROUTER_CONTROLLER", "http://192.168.0.1:9999")
ROUTER = (
    os.getenv("ROUTER_HOST", "192.168.0.1"),
    int(os.getenv("ROUTER_SSH_PORT", "22")),
)
USER = os.getenv("ROUTER_SSH_USER", "root")
REPO = "fine-df/Fine-clash"
WORKFLOW = "update.yml"
STATE = Path(__file__).with_name(".relay_state.json")
RAW_URL = "https://raw.githubusercontent.com/fine-df/Fine-clash/refs/heads/main/live_clash.yaml"
SERVICE_CHECKS = bf.SERVICE_CHECKS
COOLDOWN_SECONDS = 15 * 60
ROUTER_SOURCE_CONFIG = "/data/ShellCrash/yamls/config.yaml"


def http(url, data=None, token=None, timeout=15, method=None):
    headers = {"User-Agent": "fine-clash-relay/2.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(data).encode() if data is not None else None
    if body:
        headers["Content-Type"] = "application/json"
    verb = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(url, data=body, headers=headers, method=verb)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def api(path, data=None, method=None):
    body = http(CONTROLLER + path, data=data, method=method)
    return json.loads(body) if body.strip() else {}


def ssh(command, timeout=60, stdin=None):
    password = os.getenv("ROUTER_SSH_PASSWORD", "")
    if not password:
        raise RuntimeError("ROUTER_SSH_PASSWORD is missing; set it in the local ignored .env file")
    try:
        import paramiko
    except ImportError as exc:
        raise RuntimeError("Paramiko is required; install requirements-relay.txt") from exc

    paramiko.Transport._disabled_algorithms = {}
    sock = socket.create_connection(ROUTER, timeout=30)
    transport = paramiko.Transport(sock=sock)
    transport._disabled_algorithms = {}
    try:
        transport.start_client()
        transport.auth_password(USER, password)
        channel = transport.open_session()
        channel.exec_command(command)
        channel.settimeout(timeout)
        if stdin:
            for offset in range(0, len(stdin), 4096):
                channel.sendall(stdin[offset:offset + 4096])
            channel.shutdown_write()
        output = bytearray()
        while True:
            try:
                chunk = channel.recv(65536)
            except socket.timeout:
                raise TimeoutError(f"router command timed out after {timeout}s")
            if not chunk:
                break
            output.extend(chunk)
        return output.decode("utf-8", "replace").strip()
    finally:
        try:
            transport.close()
        finally:
            sock.close()


def proxy_delay(name, target_url, timeout_ms=8000):
    encoded_name = urllib.parse.quote(name, safe="")
    encoded_url = urllib.parse.quote(target_url, safe="")
    try:
        result = api(
            f"/proxies/{encoded_name}/delay?url={encoded_url}"
            f"&timeout={timeout_ms}&expected=200-399"
        )
        return result.get("delay", 0) or 0
    except Exception:
        return 0


def probe_node(name):
    """节点必须逐项通过全部服务；平均延迟只用于通过后的排序。"""
    delays = {}
    for service, target_url in SERVICE_CHECKS.items():
        delay = proxy_delay(name, target_url)
        if not isinstance(delay, (int, float)) or delay <= 0:
            return None
        delays[service] = delay
    score = sum(delays.values()) / len(delays)
    return {"name": name, "score": score, "delays": delays}


def live_node(limit=96):
    proxies = api("/proxies").get("proxies", {})
    auto = proxies.get("AUTO", {})
    names = [auto.get("now")] + [
        name for name in auto.get("all", []) if name != auto.get("now")
    ]
    names = [name for name in names if name and name not in ("DIRECT", "REJECT")][:limit]
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(probe_node, names))
    qualified = [item for item in results if item is not None]
    qualified.sort(key=lambda item: item["score"])
    return (qualified[0]["name"] if qualified else None, len(qualified))


def select_node(name):
    """Fine 是 select 组；AUTO 是 url-test 组，不向 AUTO 发送手动选择请求。"""
    api("/proxies/Fine", {"name": name}, method="PUT")


def prefer_auto_if_qualified():
    """只在 AUTO 当前节点通过五项实测时恢复 AUTO，且回切后再次验证。

    失败时回滚到调用前 Fine.now 的选择；调用方仅在原路线已通过五项
    服务检查时执行本函数，所以失败回滚不会把已知可用路线换成未验证路线。
    """
    proxies = api("/proxies").get("proxies", {})
    fine_now = proxies.get("Fine", {}).get("now")
    auto_now = proxies.get("AUTO", {}).get("now")
    if not fine_now or not auto_now or auto_now in ("DIRECT", "REJECT"):
        return False
    if probe_node(auto_now) is None:
        return False
    if fine_now == "AUTO":
        return True

    api("/proxies/Fine", {"name": "AUTO"}, method="PUT")
    time.sleep(3)
    if required_services_pass(service_statuses()):
        return True

    if fine_now != "AUTO":
        api("/proxies/Fine", {"name": fine_now}, method="PUT")
        time.sleep(2)
    return False


def service_statuses():
    """经路由器当前实际出口逐项验证五项服务的 HTTP 状态。"""
    commands = []
    for service, target_url in SERVICE_CHECKS.items():
        label = service.replace("'", "")
        commands.append(
            f"printf '{label}='; "
            "curl -sS -L -o /dev/null -w '%{http_code}\\n' --max-time 20 "
            "-x http://127.0.0.1:7890 "
            + shlex.quote(target_url)
            + " || true"
        )
    output = ssh(" ; ".join(commands), timeout=150)
    statuses = {}
    for line in output.splitlines():
        if "=" not in line:
            continue
        service, status = line.split("=", 1)
        if service in SERVICE_CHECKS:
            statuses[service] = status.strip()[-3:]
    return statuses


def required_services_pass(statuses):
    if set(statuses) != set(SERVICE_CHECKS):
        return False
    for status in statuses.values():
        if not re.fullmatch(r"[0-9]{3}", str(status)):
            return False
        code = int(status)
        if not 200 <= code < 400:
            return False
    return True


def read_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_state(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE)


def git_token():
    result = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return ""
    for line in result.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return ""


def remote_version(url):
    body = http(url, timeout=25)
    marker = "fine-clash-version:"
    pos = body.find(marker)
    version = body[pos + len(marker):pos + len(marker) + 14] if pos >= 0 else ""
    return version if re.fullmatch(r"[0-9]{14}", version) else ""


def local_router_version():
    command = (
        "sed -n '1s/.*fine-clash-version:\\([0-9][0-9]*\\).*/\\1/p' "
        + shlex.quote(ROUTER_SOURCE_CONFIG)
    )
    return ssh(command, timeout=20).strip()


def reload_config(expected_version=None):
    """通过 ShellCrash task.sh 104 更新订阅，再比对路由器落地版本。"""
    expected = expected_version or remote_version(RAW_URL)
    if not expected:
        raise RuntimeError("published subscription has no valid 14-digit version")
    target = shlex.quote(ROUTER_SOURCE_CONFIG)
    ssh(
        "sed -i 's/fine-clash-version:[0-9]*/fine-clash-version:20260101000000/' "
        + target
    )
    output = ssh("/bin/ash /data/ShellCrash/task.sh 104", timeout=180)
    installed = local_router_version()
    if installed != expected:
        raise RuntimeError(
            f"router subscription version mismatch: installed={installed or 'missing'} "
            f"expected={expected}"
        )
    return expected, output


def trigger_rebuild():
    state = read_state()
    now = time.time()
    if now - float(state.get("last_dispatch", 0) or 0) < COOLDOWN_SECONDS:
        return False, "cooldown"
    token = git_token()
    if not token:
        return False, "no-credential"
    baseline = remote_version(RAW_URL)
    url = f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches"
    try:
        http(
            url,
            data={"ref": "main", "inputs": {
                "force_discover": "true",
                "reason": "router-no-qualified-node",
            }},
            token=token,
            timeout=25,
        )
    except Exception as exc:
        return False, f"dispatch-failed:{type(exc).__name__}"
    state["last_dispatch"] = now
    state["baseline"] = baseline
    write_state(state)
    return True, baseline


def wait_for_ci(deadline=480):
    """只接受本次 dispatch 的成功运行；失败或取消不得继续刷新订阅。"""
    token = git_token()
    if not token:
        return False
    from datetime import datetime, timezone
    start = datetime.fromtimestamp(
        float(read_state().get("last_dispatch", 0) or 0), timezone.utc
    )
    end = time.time() + deadline
    url = f"https://api.github.com/repos/{REPO}/actions/runs?event=workflow_dispatch&per_page=10"
    while time.time() < end:
        try:
            runs = json.loads(http(url, token=token, timeout=20))["workflow_runs"]
            candidates = sorted(
                (
                    run for run in runs
                    if run.get("head_branch") == "main"
                    and datetime.fromisoformat(
                        run["created_at"].replace("Z", "+00:00")
                    ) >= start
                ),
                key=lambda run: run["created_at"],
                reverse=True,
            )
            if candidates:
                run = candidates[0]
                if run.get("status") == "completed":
                    return run.get("conclusion") == "success"
        except Exception:
            pass
        time.sleep(15)
    return False


def verify_tunnel():
    """透明代理必须同时监听 7890/7892。"""
    output = ssh("netstat -lnt 2>/dev/null | grep -E ':7890 |:7892 ' | wc -l")
    return output.strip() == "2"


def run(force=False):
    if not verify_tunnel():
        print("tunnel broken; rebuilding through ShellCrash task.sh 104")
        reload_config()
        time.sleep(5)
        if not verify_tunnel():
            print("FATAL: tunnel still broken after rebuild")
            return 1

    statuses = service_statuses()
    if required_services_pass(statuses) and not force:
        # 若之前因 AUTO 不合格而固定到某个节点，只有 AUTO 当前节点通过同样
        # 五项服务验证，才回切到 AUTO，继续保留原有 300 秒本地测速。
        if prefer_auto_if_qualified():
            print(f"healthy: AUTO restored after five-service verification: {statuses}")
        else:
            print(f"healthy: keep current five-service-qualified route: {statuses}")
        return 0

    print(f"current route failed one or more required services: {statuses}; probing pool")
    node, qualified = live_node()
    if node:
        select_node(node)
        time.sleep(3)
        statuses = service_statuses()
        print(f"selected qualified node={node}; qualified_pool={qualified}; services={statuses}")
        if required_services_pass(statuses):
            return 0

    triggered, baseline = trigger_rebuild()
    if not triggered:
        print(f"remote rebuild skipped: {baseline}")
        return 1
    print("remote source-pool rebuild triggered; waiting for successful CI")
    if not wait_for_ci():
        print("remote CI failed, was cancelled, or timed out; router config left unchanged")
        return 1

    published = remote_version(RAW_URL)
    if not published or (baseline and published <= baseline):
        print(f"CI completed but no newer subscription was published; baseline={baseline}")
        return 1

    reload_config(published)
    time.sleep(5)
    if not verify_tunnel():
        print("FATAL: tunnel still broken after subscription reload")
        return 1

    node, qualified = live_node()
    if node:
        select_node(node)
        time.sleep(3)
    statuses = service_statuses()
    print(
        f"reloaded version={published}; qualified_pool={qualified}; "
        f"selected={node}; services={statuses}"
    )
    return 0 if required_services_pass(statuses) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="run quality checks even when current route passes")
    args = parser.parse_args()
    raise SystemExit(run(args.force))
