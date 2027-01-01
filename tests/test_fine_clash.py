"""Fine-Clash 订阅管线测试。

覆盖生成器（build_final.py）、中国侧写入器（路由器 health_push.sh /
china_health.py）、V2Ray 候选池（v2_pool.py）与订阅结构校验库
（_fine_sync.sh）的契约。
"""
import hashlib
import inspect
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import build_final as bf

FINE_SYNC = Path(__file__).resolve().parent.parent / "_fine_sync.sh"


def _node(name, server):
    return {"name": name, "type": "ss", "server": server, "port": 443,
            "cipher": "aes-256-gcm", "password": "p"}


def _bash(expr):
    return subprocess.run(
        ["bash", "-c", 'source "%s"; %s' % (str(FINE_SYNC).replace("\\", "/"), expr)],
        capture_output=True, text=True,
    )


def _sync_rc(expr):
    proc = _bash(expr + "; echo RC=$?")
    for line in proc.stdout.splitlines():
        if line.startswith("RC="):
            return int(line[3:].strip())
    return -1


def _write_published_config(path, nodes):
    cfg = bf.build_config(nodes)
    header = "# fine-clash-unified-v4 | fine-clash-version:20261020120000 | Fine=free-live-pool | CN->DIRECT | MATCH->Fine\n"
    path.write_text(header + yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _no_health(monkeypatch):
    """隔离真实健康快照与持久源池，保证聚合测试确定性。"""
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", Path("/nonexistent/source_health.json"))
    monkeypatch.setattr(bf, "DISCOVERED_FILE", Path("/nonexistent/discovered_sources.json"))


# ---- 代理组 ----

def test_proxy_groups_fine_full_pool_and_hidden_capped_auto():
    names = ["Fine-1", "Fine-2"]
    groups = {g["name"]: g for g in bf.build_proxy_groups(names)}
    assert set(groups) == {"Fine", "AUTO"}
    assert groups["Fine"]["type"] == "select"
    assert groups["Fine"]["default-selected"] == "AUTO"
    assert groups["Fine"]["proxies"] == ["AUTO", "DIRECT"] + names
    assert groups["AUTO"]["type"] == "url-test"
    assert groups["AUTO"]["hidden"] is True
    assert groups["AUTO"]["proxies"] == names


def test_auto_group_is_capped_for_shadowrocket_cellular():
    # Shadowrocket 忽略 lazy：超大 url-test 组在蜂窝更新时挂起转圈。
    names = [f"n{i}" for i in range(bf.MAX_AUTOTEST_NODES * 3)]
    groups = {g["name"]: g for g in bf.build_proxy_groups(names)}
    assert groups["AUTO"]["proxies"] == names[:bf.MAX_AUTOTEST_NODES]
    assert groups["Fine"]["proxies"] == ["AUTO", "DIRECT"] + names


def test_single_subscription_caps_total_nodes_and_keeps_health_order():
    # 严格单链接四端共用：唯一订阅按健康优先序最多保留 MAX_TOTAL_NODES 个节点，
    # 防止 Shadowrocket（iOS 最短板）在数千节点时更新卡在“更新中”。
    nodes = [_node(f"n{i}", f"10.0.0.{i}") for i in range(bf.MAX_TOTAL_NODES + 120)]
    kept = bf.limit_total_nodes(nodes)
    assert kept == nodes[:bf.MAX_TOTAL_NODES]
    cfg = bf.build_config(kept)
    names = [n["name"] for n in kept]
    groups = {g["name"]: g for g in cfg["proxy-groups"]}
    assert len(cfg["proxies"]) == bf.MAX_TOTAL_NODES
    assert groups["Fine"]["proxies"] == ["AUTO", "DIRECT"] + names
    assert groups["AUTO"]["proxies"] == names[:bf.MAX_AUTOTEST_NODES]
    # 小池不补空位、不报错；入参不被原地修改；不存在第二个订阅产物。
    small = nodes[:10]
    assert bf.limit_total_nodes(small) == small
    assert len(nodes) == bf.MAX_TOTAL_NODES + 120
    assert not hasattr(bf, "OUT_IOS")


def test_fine_defaults_to_auto():
    groups = {g["name"]: g for g in bf.build_proxy_groups(["A", "B"])}
    assert groups["Fine"]["default-selected"] == "AUTO"
    assert "AUTO" in groups["Fine"]["proxies"]


# ---- 健康快照 ----

def test_priority_hashes_come_from_fresh_snapshot_only(tmp_path, monkeypatch):
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    health.write_text(json.dumps({
        "as_of": "2020-01-01T00:00:00Z",
        "sources": {"https://example.invalid/a.yaml": 2},
        "live_node_hashes": ["a" * 32],
    }), encoding="utf-8")
    assert bf.priority_node_hashes() == set()

    health.write_text(json.dumps({
        "as_of": datetime.now(timezone.utc).isoformat(),
        "sources": {"https://example.invalid/a.yaml": 2},
        "live_node_hashes": ["b" * 32, "bad"],  # 畸形项忽略
    }), encoding="utf-8")
    assert bf.priority_node_hashes() == {"b" * 8}


def test_health_has_one_writer_and_one_stamp(tmp_path, monkeypatch):
    # 一次测量同时写计数与指纹，共用一个时间戳；无第二写入者、无分字段时间戳。
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    url_a = "https://example.invalid/a.yaml"
    url_b = "https://example.invalid/b.yaml"
    a1, b1 = _node("A-ss-a1-a0000001", "a1.example"), _node("B-ss-b1-b0000001", "b1.example")
    for n, u in ((a1, url_a), (b1, url_b)):
        bf.NODE_SOURCE[n["name"]] = u
    snap = bf.write_health_snapshot([a1, b1], {url_a, url_b}, "china-side test")
    assert snap["sources"] == {url_a: 1, url_b: 1}
    assert len(snap["live_node_hashes"]) == 2
    assert "as_of" in snap
    assert "sources_as_of" not in snap and "hashes_as_of" not in snap
    assert bf.source_alive_counts() == snap["sources"]
    assert bf.priority_node_hashes() == set(snap["live_node_hashes"])


def test_health_expires_as_one_snapshot(tmp_path, monkeypatch):
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    old = (datetime.now(timezone.utc) - timedelta(hours=40)).isoformat()
    health.write_text(json.dumps({
        "as_of": old,
        "sources": {"https://example.invalid/a.yaml": 1},
        "live_node_hashes": ["a" * 32],
    }), encoding="utf-8")
    assert bf.source_alive_counts() == {}
    assert bf.priority_node_hashes() == set()


def test_health_rejects_stale_and_future_data(tmp_path, monkeypatch):
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    now = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)
    health.write_text(json.dumps({
        "as_of": "2026-12-05T16:00:00Z",
        "sources": {"https://example.invalid/a.yaml": 2},
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {}
    health.write_text(json.dumps({
        "as_of": "2026-12-07T06:00:00Z",  # 未来
        "sources": {"https://example.invalid/a.yaml": 2},
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {}
    health.write_text(json.dumps({
        "as_of": "2026-12-07T04:58:00Z",  # TTL 窗口内（分钟级）
        "sources": {"https://example.invalid/a.yaml": 2},
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {"https://example.invalid/a.yaml": 2}
    health.write_text(json.dumps({
        "as_of": "2026-12-07T04:58:00Z",
        "sources": {"https://example.invalid/a.yaml": True},  # bool 非法
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {}


def test_priority_accepts_8bit_prefix_and_truncates_32bit(tmp_path, monkeypatch):
    """8 位前缀为主；历史 32 位快照截断兼容。路由器从节点名后缀即可产出。"""
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    health.write_text(json.dumps({
        "as_of": datetime.now(timezone.utc).isoformat(),
        "sources": {"https://example.invalid/a.yaml": 2},
        "live_node_hashes": ["abcd1234", "e" * 32, "short", "XYZ12345"],
    }), encoding="utf-8")
    assert bf.priority_node_hashes() == {"abcd1234", "e" * 8}


def test_node_hash8_matches_clean_name_suffix():
    """clean_name 未位必须是 node_hash8 —— 路由器靠节点名后缀提活节点指纹。"""
    n = _node("whatever", "1.2.3.4")
    clean = bf.sanitize_node(dict(n))
    named = dict(clean)
    named["name"] = bf.clean_name("SD-", clean)
    assert named["name"].endswith("-" + bf.node_hash8(named))


def test_ci_never_writes_health_snapshot():
    # 美区 runner 测不到中国侧可达性，禁止 CI 主流程引入任何健康写入。
    import inspect
    assert "write_health_snapshot" not in inspect.getsource(bf.main)
    assert not any(name.startswith("refresh_") and "health" in name
                   for name in vars(bf))


def test_router_writer_is_health_snapshot_only():
    """health_push.sh 只推 source_health.json（PUT contents API、[skip ci]），
    绝不碰订阅本身或 PC 常驻。"""
    root = Path(__file__).resolve().parents[1]
    script = root / "health_push.sh"
    assert script.is_file(), "路由器健康写入脚本必须存在"
    src = script.read_text(encoding="utf-8")
    assert "source_health.json" in src
    assert "-X PUT" in src and "[skip ci]" in src
    assert "/group/AUTO/delay" in src
    # 不得写订阅、不得触发 CI 重建（无 workflow_dispatch、无 live_clash.yaml 推送）
    assert "live_clash.yaml" not in src
    assert "workflow_dispatch" not in src


def test_china_health_script_is_the_single_writer():
    script = Path(bf.__file__).with_name("china_health.py")
    assert script.is_file()
    assert script.read_text(encoding="utf-8").count("write_health_snapshot(") == 1


# ---- 聚合与排序 ----

def test_collect_flat_puts_live_snapshot_nodes_first(monkeypatch):
    _no_health(monkeypatch)
    raw = [_node(l, f"{l}.example") for l in "abc"]
    clean = bf.sanitize_node(dict(raw[2]))
    digest = bf.node_hash8(clean)
    monkeypatch.setattr(bf, "SOURCES", [
        {"id": "x", "url": "https://example.invalid/x.yaml", "prefix": "X-", "take": 10}])
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: {"proxies": raw})
    monkeypatch.setattr(bf, "priority_node_hashes", lambda: {digest})
    monkeypatch.setattr(bf, "discover_sources", lambda *a, **k: [])
    flat = bf.collect_flat()
    assert flat[0]["server"] == "c.example"
    assert len(flat) == len(raw)


def test_collect_flat_priority_interleaved_across_sources(monkeypatch):
    # 全部实测活：高产源不得垄断 AUTO 头部，跨源轮转交织。
    _no_health(monkeypatch)
    au = [_node(f"au{i}", f"au{i}.example") for i in range(20)]
    sd = [_node(f"sd{i}", f"sd{i}.example") for i in range(6)]
    live = {bf.node_hash8(bf.sanitize_node(dict(n))) for n in au + sd}
    monkeypatch.setattr(bf, "SOURCES", [
        {"id": "au", "url": "https://example.invalid/au.yaml", "prefix": "AU-", "take": 50},
        {"id": "sd", "url": "https://example.invalid/sd.yaml", "prefix": "SD-", "take": 50},
    ])
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: {"proxies": (au if "au.yaml" in url else sd)})
    monkeypatch.setattr(bf, "priority_node_hashes", lambda: live)
    monkeypatch.setattr(bf, "discover_sources", lambda *a, **k: [])
    flat = bf.collect_flat()
    head = [n["name"] for n in flat[:12]]
    assert any(n.startswith("AU-") for n in head)
    assert any(n.startswith("SD-") for n in head)
    assert len(flat) == len(au) + len(sd)


def test_collect_flat_keeps_full_pool_with_tail_live_nodes(monkeypatch):
    # 源尾部的活节点也必须进入 AUTO 头部；Fine 保留完整池不丢节点。
    _no_health(monkeypatch)
    sizes = {"a": 40, "b": 12, "c": 5}
    live_index = {"a": [37, 39], "b": [0, 7, 11], "c": [4]}
    nodes_by_url, live = {}, set()
    srcs = []
    for sid, size in sizes.items():
        url = f"https://example.invalid/{sid}.yaml"
        srcs.append({"id": sid, "url": url, "prefix": sid.upper() + "-", "take": size})
        nodes = [_node(f"{sid}-{i}", f"{sid}-{i}.example") for i in range(size)]
        for idx in live_index[sid]:
            live.add(bf.node_hash8(bf.sanitize_node(dict(nodes[idx]))))
        nodes_by_url[url] = {"proxies": nodes}
    monkeypatch.setattr(bf, "SOURCES", srcs)
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: nodes_by_url.get(url))
    monkeypatch.setattr(bf, "priority_node_hashes", lambda: live)
    monkeypatch.setattr(bf, "discover_sources", lambda *a, **k: [])
    flat = bf.collect_flat()
    names = [n["name"] for n in flat]
    servers = {n["server"] for n in flat}
    assert len(names) == sum(sizes.values())
    assert len(set(names)) == len(names)
    assert all(f"{sid}-{size - 1}.example" in servers for sid, size in sizes.items())
    live_servers = {f"{sid}-{i}.example" for sid, idxs in live_index.items() for i in idxs}
    head_servers = {n["server"] for n in flat[:len(live_servers)]}
    assert live_servers <= head_servers
    assert {s.split("-")[0] for s in head_servers} == set(sizes)


def test_collect_flat_discovers_when_too_few_good_sources(monkeypatch):
    _no_health(monkeypatch)
    monkeypatch.setattr(bf, "SOURCES", [
        {"id": "weak", "url": "https://example.invalid/weak.yaml",
         "prefix": "W-", "take": 10}])
    discovered = [
        {"id": "d1", "url": "https://example.invalid/d1.yaml", "prefix": "D1-", "take": 10},
        {"id": "d2", "url": "https://example.invalid/d2.yaml", "prefix": "D2-", "take": 10},
    ]
    calls = []

    def fake_discover(need, existing_urls):
        calls.append(need)
        return discovered[:need]

    monkeypatch.setattr(bf, "discover_sources", fake_discover)
    nodes_by_url = {"https://example.invalid/weak.yaml": {"proxies": [_node("w", "w.example")]}}
    for idx, d in enumerate(discovered):
        nodes_by_url[d["url"]] = {"proxies": [_node(f"d{idx}-{i}", f"d{idx}-{i}.example")
                                              for i in range(bf.MIN_SOURCE_NODES)]}
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: nodes_by_url.get(url, {"proxies": []}))
    flat = bf.collect_flat()
    assert calls == [bf.MIN_GOOD_SOURCES]
    assert len(flat) == 1 + bf.MIN_SOURCE_NODES * 2
    assert any(n["server"] == "d0-0.example" for n in flat)


def test_collect_flat_skips_discovery_when_pool_healthy(monkeypatch, tmp_path):
    # 三个源都有新鲜正测量：不触发补源。
    monkeypatch.setattr(bf, "DISCOVERED_FILE", tmp_path / "discovered_sources.json")
    srcs = [{"id": f"s{i}", "url": f"https://example.invalid/s{i}.yaml",
             "prefix": f"S{i}-", "take": 10} for i in range(3)]
    monkeypatch.setattr(bf, "SOURCES", srcs)
    health = tmp_path / "source_health.json"
    live_hashes = ["%08d" % i for i in range(bf.MIN_LIVE_NODES)]
    health.write_text(json.dumps({
        "as_of": datetime.now(timezone.utc).isoformat(),
        "measurement": "test fixture",
        "sources": {s["url"]: bf.MIN_SOURCE_NODES for s in srcs},
        "live_node_hashes": live_hashes,
    }), encoding="utf-8")
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    nodes_by_url = {
        s["url"]: {"proxies": [_node(f"{s['id']}-{i}", f"{s['id']}-{i}.example")
                               for i in range(bf.MIN_SOURCE_NODES)]}
        for s in srcs
    }
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: nodes_by_url.get(url, {"proxies": []}))
    monkeypatch.setattr(bf, "discover_sources",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("discovery must not run")))
    flat = bf.collect_flat()
    assert len(flat) == bf.MIN_SOURCE_NODES * 3


def test_collect_flat_replaces_sources_measured_zero(monkeypatch, tmp_path):
    # 仍能解析但实测 0 活的源不算健康，整源排除并触发补源。
    health = tmp_path / "source_health.json"
    srcs = [{"id": f"s{i}", "url": f"https://example.invalid/s{i}.yaml",
             "prefix": f"S{i}-", "take": 10} for i in range(3)]
    health.write_text(json.dumps({
        "as_of": datetime.now(timezone.utc).isoformat(),
        "measurement": "test fixture",
        "sources": {s["url"]: 0 for s in srcs},
    }), encoding="utf-8")
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    monkeypatch.setattr(bf, "DISCOVERED_FILE", tmp_path / "discovered_sources.json")
    monkeypatch.setattr(bf, "SOURCES", srcs)
    nodes_by_url = {
        s["url"]: {"proxies": [_node(f"{s['id']}-{i}", f"{s['id']}-{i}.example")
                               for i in range(bf.MIN_SOURCE_NODES)]}
        for s in srcs
    }
    discovered = [{"id": f"d{i}", "url": f"https://example.invalid/d{i}.yaml",
                   "prefix": f"D{i}-", "take": 10} for i in range(3)]
    for d in discovered:
        nodes_by_url[d["url"]] = {"proxies": [_node(f"{d['id']}-{i}", f"{d['id']}-{i}.example")
                                             for i in range(bf.MIN_SOURCE_NODES)]}
    calls = []

    def fake_discover(need, existing_urls):
        calls.append(need)
        return discovered[:need]

    monkeypatch.setattr(bf, "discover_sources", fake_discover)
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: nodes_by_url.get(url, {"proxies": []}))
    flat = bf.collect_flat()
    assert calls == [bf.MIN_GOOD_SOURCES]
    assert any(n["server"] == "d0-0.example" for n in flat)
    assert all(not n["name"].startswith(("S0-", "S1-", "S2-")) for n in flat)


def test_unknown_health_does_not_count_parseable_source_as_healthy(monkeypatch):
    srcs = [{"id": f"s{i}", "url": f"https://example.invalid/s{i}.yaml",
             "prefix": f"S{i}-", "take": 10} for i in range(3)]
    monkeypatch.setattr(bf, "SOURCES", srcs)
    _no_health(monkeypatch)
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: {
        "proxies": [_node(f"{url}-{i}", f"{url.rsplit('/', 1)[-1]}-{i}.example")
                    for i in range(bf.MIN_SOURCE_NODES)]
    })
    discovery_calls = []
    monkeypatch.setattr(bf, "discover_sources",
                        lambda need, urls: discovery_calls.append(need) or [])
    flat = bf.collect_flat()
    assert len(flat) == 3 * bf.MIN_SOURCE_NODES
    assert discovery_calls == [bf.MIN_GOOD_SOURCES]


# ---- 源发现 ----

def test_discover_adopts_new_repo_without_code_change(monkeypatch):
    monkeypatch.setattr(bf, "DISCOVERED_FILE", Path("/nonexistent/discovered_sources.json"))
    import json
    repo = "some-new-owner/brand-new-clash-repo"
    repo_url = f"https://raw.githubusercontent.com/{repo}/main/clash.yaml"
    monkeypatch.setattr(bf, "MIN_SOURCE_NODES", 2)
    monkeypatch.setattr(bf, "DISCOVERY_PATHS", ("clash.yaml",))

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"items": [{"full_name": repo,
                                           "default_branch": "main"}]}).encode()

    monkeypatch.setattr(bf.urllib.request, "urlopen", lambda req, timeout=None: FakeResp())
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: {"proxies": [_node("x", "x.example"),
                                                        _node("y", "y.example")]}
                        if url == repo_url else None)
    found = bf.discover_sources(1, set())
    assert len(found) == 1
    assert found[0]["url"] == repo_url
    assert found[0]["prefix"] == f"{bf.DISCOVERY_PREFIX}0-"


def test_discover_adds_new_host_without_code_change(monkeypatch):
    monkeypatch.setattr(bf, "DISCOVERED_FILE", Path("/nonexistent/discovered_sources.json"))
    import json
    monkeypatch.setattr(bf, "MIN_SOURCE_NODES", 2)
    monkeypatch.setattr(bf, "DISCOVERY_PATHS", ("clash.yaml",))
    monkeypatch.setattr(bf, "DISCOVERY_QUERIES", ("free proxy",))
    new_provider = {
        "id": "newhost",
        "search": lambda q, since: "https://newhost.invalid/api?q=" + q,
        "list_key": "repos", "full_key": "slug", "branch_key": "branch",
        "raw": lambda full, branch, path: f"https://newhost.invalid/{full}/{branch}/{path}",
        "token": False,
    }
    monkeypatch.setattr(bf, "DISCOVERY_PROVIDERS", (new_provider,))

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"repos": [{"slug": "u/fresh", "branch": "dev"}]}).encode()

    monkeypatch.setattr(bf.urllib.request, "urlopen", lambda *a, **k: FakeResp())
    expected_url = "https://newhost.invalid/u/fresh/dev/clash.yaml"
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: ({"proxies": [_node("x", "x.example"),
                                                         _node("y", "y.example")]}
                                           if url == expected_url else None))
    found = bf.discover_sources(1, set())
    assert len(found) == 1
    assert found[0]["url"] == expected_url
    assert found[0]["id"].startswith("discovered-newhost-")


def test_discover_is_fail_soft_when_a_host_is_blocked(monkeypatch):
    monkeypatch.setattr(bf, "DISCOVERED_FILE", Path("/nonexistent/discovered_sources.json"))
    bad = {
        "id": "blocked", "search": lambda q, since: "https://blocked.invalid/s",
        "list_key": "", "full_key": "full_name", "branch_key": "default_branch",
        "raw": lambda full, branch, path: "https://blocked.invalid/x",
        "token": False,
    }
    monkeypatch.setattr(bf, "DISCOVERY_PROVIDERS", (bad,))

    def raise_err(*a, **k):
        raise OSError("network blocked")

    monkeypatch.setattr(bf.urllib.request, "urlopen", raise_err)
    assert bf.discover_sources(1, set()) == []


# ---- 节点校验与清洗 ----

def test_reality_short_id_is_stripped_not_validated():
    # Reality 只保留 public-key；任何格式 short-id 在清洗层统一剥离，
    # 节点保留、mihomo 解析零风险（单一处理路径，无逐值格式校验）。
    def vless(sid):
        return {"name": "R", "type": "vless", "server": "r.example", "port": 443,
                "uuid": "u", "network": "tcp",
                "tls": True, "servername": "r.example",
                "reality-opts": {"public-key": "pk", "short-id": sid}}

    for sid in ("01", "", "abc", "zz11", "01" * 9, 1234):
        cleaned = bf.sanitize_node(vless(sid))
        assert cleaned is not None, sid
        assert cleaned["reality-opts"] == {"public-key": "pk"}
    # reality-opts 仅限 vless 且必须有 public-key
    assert bf.valid_node(vless("01")) is True
    as_trojan = vless("01")
    as_trojan["type"] = "trojan"
    as_trojan["password"] = "p"
    assert not bf.valid_node(as_trojan)
    bad_pk = vless("01")
    bad_pk["reality-opts"] = {"short-id": "01"}
    assert not bf.valid_node(bad_pk)


def test_valid_node_rejects_invalid_ports_and_missing_credentials():
    good = _node("valid", "valid.example")
    assert bf.valid_node(good)
    for bad_port in (0, -1, 65536, "443x", True, None):
        assert not bf.valid_node(dict(good, port=bad_port)), bad_port
    assert not bf.valid_node({k: v for k, v in good.items() if k != "password"})
    assert not bf.valid_node({k: v for k, v in good.items() if k != "cipher"})
    assert not bf.valid_node(dict(good, server="127.0.0.1"))
    assert not bf.valid_node(dict(good, server="0.0.0.0"))
    vmess = {"name": "vmess", "server": "vmess.example", "port": 443,
             "type": "vmess", "uuid": "not-empty"}
    assert bf.valid_node(vmess)
    assert not bf.valid_node({k: v for k, v in vmess.items() if k != "uuid"})
    trojan = {"name": "trojan", "server": "trojan.example", "port": 443,
              "type": "trojan", "password": "secret"}
    assert bf.valid_node(trojan)
    assert not bf.valid_node({k: v for k, v in trojan.items() if k != "password"})


def test_prune_unparseable_isolates_by_predicate(monkeypatch, tmp_path):
    """mihomo 全有全无解析：坏节点被二分隔离，好节点顺序不变。"""
    def fake_run(cmd, **kwargs):
        cfg_path = Path(cmd[cmd.index("-f") + 1])
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        broken = any(n["name"].startswith("BAD") for n in data["proxies"])
        return subprocess.CompletedProcess(cmd, 1 if broken else 0)

    monkeypatch.setattr(bf.subprocess, "run", fake_run)
    names = ["A", "BAD-1", "C", "D", "BAD-2", "F", "G", "H"]
    nodes = [dict(_node(n, "a.example")) for n in names]
    kept = bf.prune_unparseable_nodes(nodes, "mihomo", str(tmp_path))
    assert [n["name"] for n in kept] == ["A", "C", "D", "F", "G", "H"]


def test_prune_unparseable_all_bad_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(
        bf.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1))
    nodes = [dict(_node(n, "a.example")) for n in ("A", "B")]
    assert bf.prune_unparseable_nodes(nodes, "mihomo", str(tmp_path)) == []


def test_valid_node_rejects_illegal_ss_cipher():
    # 非法 ss method 会让 mihomo 拒绝整份 probe 配置，必须在校验期剔除。
    ss = lambda c: dict(_node("ss", "a.example"), cipher=c)
    assert bf.valid_node(ss("aes-256-gcm"))
    assert bf.valid_node(ss("chacha20-ietf-poly1305"))
    assert not bf.valid_node(ss("chacha20-poly1305"))
    assert not bf.valid_node(ss(""))
    # vmess 的 cipher 语义不同，不受 ss 白名单约束。
    vmess = {"name": "vm", "server": "v.example", "port": 443,
             "type": "vmess", "uuid": "u", "cipher": "auto"}
    assert bf.valid_node(vmess)


def test_sanitize_node_rejects_malformed_nested_options():
    node = _node("bad-ws", "bad-ws.example")
    node["network"] = "ws"
    node["ws-opts"] = ["not", "a", "mapping"]
    assert bf.sanitize_node(node) is None


def test_clean_name_is_unique_for_same_name_and_server():
    a = {"name": "same", "type": "vless", "server": "1.2.3.4", "port": 443, "uuid": "u1"}
    b = {"name": "same", "type": "vless", "server": "1.2.3.4", "port": 8443, "uuid": "u2"}
    assert bf.clean_name("X-", a) != bf.clean_name("X-", b)


def test_fetch_yaml_rejects_non_mapping_top_level(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"- this\n- is-not-a-mapping\n"

    monkeypatch.setattr(bf.urllib.request, "urlopen",
                        lambda request, timeout=None, context=None: FakeResponse())
    assert bf.fetch_yaml("https://example.invalid/bad.yaml", retries=0, quiet=True) is None


def test_parse_source_handles_non_mapping_document(monkeypatch):
    monkeypatch.setattr(bf, "fetch_yaml", lambda *a, **k: ["not", "a", "mapping"])
    src = {"id": "bad", "url": "https://example.invalid/bad.yaml",
           "prefix": "B-", "take": 10}
    assert bf.parse_source(src, set()) == []


def test_atomic_write_preserves_old_file_on_error(tmp_path, monkeypatch):
    target = tmp_path / "live_clash.yaml"
    target.write_text("old-complete-profile\n", encoding="utf-8")
    bf.atomic_write_text(target, "new-complete-profile\n")
    assert target.read_text(encoding="utf-8") == "new-complete-profile\n"
    assert list(tmp_path.glob(".live_clash.yaml.*.tmp")) == []

    def fail_replace(source, destination):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(bf.os, "replace", fail_replace)
    with pytest.raises(OSError):
        bf.atomic_write_text(target, "must-not-partially-replace\n")
    assert target.read_text(encoding="utf-8") == "new-complete-profile\n"
    assert list(tmp_path.glob(".live_clash.yaml.*.tmp")) == []


# ---- 配置与路由规则 ----

def test_required_service_domains_route_through_fine_before_cn_geoip():
    cfg = bf.build_config([_node("A", "a.example")])
    rules = cfg["rules"]
    cn_index = rules.index("GEOIP,CN,DIRECT")
    for rule in ["DOMAIN-SUFFIX,gemini.google.com,Fine",
                 "DOMAIN-SUFFIX,play.google.com,Fine",
                 "DOMAIN-SUFFIX,youtube.com,Fine",
                 "DOMAIN-SUFFIX,x.com,Fine",
                 "DOMAIN-SUFFIX,github.com,Fine"]:
        assert rule in rules
        assert rules.index(rule) < cn_index
    assert "DOMAIN-SUFFIX,github.com,DIRECT" not in rules
    assert "DOMAIN-SUFFIX,raw.githubusercontent.com,DIRECT" not in rules


def test_final_config_is_fine_only():
    cfg = bf.build_config([{"name": "Fine-1", "type": "trojan", "server": "example.com",
                            "port": 443, "password": "secret", "tls": True}])
    assert cfg["mode"] == "rule"
    assert [n["name"] for n in cfg["proxies"]] == ["Fine-1"]
    rules = cfg["rules"]
    groups = {g["name"]: g for g in cfg["proxy-groups"]}
    assert set(groups) == {"Fine", "AUTO"}
    geoip_cn = rules.index("GEOIP,CN,DIRECT")
    assert "DOMAIN-SUFFIX,ozon.ru,DIRECT" not in rules  # Ozon 走 MATCH->Fine
    for direct in bf.WPS_DIRECT + bf.WECHAT_DIRECT + bf.XIAOMI_DIRECT:
        assert direct in rules
        assert rules.index(direct) < geoip_cn
    assert "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve" in rules
    assert rules[-1] == "MATCH,Fine"


# ---- 路由器同步脚本 ----

def test_sync_check_groups_passes_published_config(tmp_path):
    cfg_file = tmp_path / "live_clash.yaml"
    _write_published_config(cfg_file, [{"name": "Fine-1", "type": "trojan",
                                        "server": "example.com", "port": 443,
                                        "password": "secret", "tls": True}])
    assert _sync_rc('check_groups "%s"' % str(cfg_file).replace("\\", "/")) == 0


def test_sync_check_groups_rejects_missing_fine_group(tmp_path):
    cfg_file = tmp_path / "bad.yaml"
    cfg_file.write_text(
        "mode: rule\n"
        "proxy-groups:\n"
        "  - name: PROXY\n    type: select\n    proxies: [DIRECT]\n"
        "rules:\n  - MATCH,PROXY\n",
        encoding="utf-8",
    )
    assert _sync_rc('check_groups "%s"' % str(cfg_file).replace("\\", "/")) == 1


def test_sync_check_groups_rejects_geosite_dependency(tmp_path):
    cfg_file = tmp_path / "geo.yaml"
    _write_published_config(cfg_file, [{"name": "Fine-1", "type": "trojan",
                                        "server": "example.com", "port": 443,
                                        "password": "secret", "tls": True}])
    text = cfg_file.read_text(encoding="utf-8") + "  - GEOSITE,google@ads,Fine\n"
    cfg_file.write_text(text, encoding="utf-8")
    assert _sync_rc('check_groups "%s"' % str(cfg_file).replace("\\", "/")) == 1


def test_sync_vercmp_handles_14_digit_without_overflow():
    v = lambda a, b: _sync_rc('vercmp "%s" "%s"' % (a, b))
    assert v("20261020120000", "20261020110000") == 0  # 远端更新
    assert v("20261020110000", "20261020120000") == 1  # 远端更旧
    assert v("20261020120000", "20261020120000") == 1  # 相同不更新
    assert v("", "20261020120000") == 1                # 无远端保留本地
    assert v("20261020120000", "") == 0                # 无本地采用远端
    assert v("20991231235959", "19990101000000") == 0  # 超 32 位仍正确


# ---- 持久源池与主动补源 ----

def test_discovered_sources_persist_deduped(monkeypatch, tmp_path):
    monkeypatch.setattr(bf, "DISCOVERED_FILE", tmp_path / "discovered_sources.json")
    first = {"id": "d1", "url": "https://example.invalid/d1.yaml", "prefix": "DS0-", "take": 10}
    second = {"id": "d2", "url": "https://example.invalid/d2.yaml", "prefix": "DS1-", "take": 10}
    bf.save_discovered_sources([first])
    bf.save_discovered_sources([first, {"id": "bad", "url": "not-a-url", "prefix": "X-"}, second])
    loaded = bf.load_discovered_sources()
    assert [s["url"] for s in loaded] == [first["url"], second["url"]]
    assert all(isinstance(s["take"], int) and s["take"] > 0 for s in loaded)


def test_force_discover_runs_on_healthy_pool(monkeypatch, tmp_path):
    monkeypatch.setattr(bf, "DISCOVERED_FILE", tmp_path / "discovered_sources.json")
    srcs = [{"id": f"s{i}", "url": f"https://example.invalid/s{i}.yaml",
             "prefix": f"S{i}-", "take": 10} for i in range(3)]
    monkeypatch.setattr(bf, "SOURCES", srcs)
    health = tmp_path / "source_health.json"
    health.write_text(json.dumps({
        "as_of": datetime.now(timezone.utc).isoformat(),
        "measurement": "test fixture",
        "sources": {s["url"]: bf.MIN_SOURCE_NODES for s in srcs},
    }), encoding="utf-8")
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    extra = {"id": "d1", "url": "https://example.invalid/d1.yaml",
             "prefix": "DS0-", "take": 10}
    monkeypatch.setattr(bf, "discover_sources", lambda need, urls: [extra])
    nodes_by_url = {
        s["url"]: {"proxies": [_node(f"{s['id']}-{i}", f"{s['id']}-{i}.example")
                               for i in range(bf.MIN_SOURCE_NODES)]}
        for s in srcs
    }
    nodes_by_url[extra["url"]] = {"proxies": [_node("d1-0", "d1-0.example")]}
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: nodes_by_url.get(url, {"proxies": []}))
    flat = bf.collect_flat(force_discover=True)
    assert any(n["server"] == "d1-0.example" for n in flat)
    assert bf._LAST_DISCOVERED == [extra]


# ---- 根治回归锁：断网即换源，绝不再假闭环 ----

def test_health_ttl_is_minutes_not_hours():
    """快照 TTL 必须是分钟级：陈旧快照被当成有节点会拖住换源数小时。"""
    assert bf.SOURCE_HEALTH_MAX_AGE_MINUTES <= 15
    assert not hasattr(bf, "SOURCE_HEALTH_MAX_AGE_HOURS")


def test_collect_flat_discovers_when_live_below_threshold(monkeypatch, tmp_path):
    """实测活节点不足阈值即换源，不能只看源计数。"""
    monkeypatch.setattr(bf, "DISCOVERED_FILE", tmp_path / "discovered_sources.json")
    srcs = [{"id": f"s{i}", "url": f"https://example.invalid/s{i}.yaml",
             "prefix": f"S{i}-", "take": 10} for i in range(3)]
    monkeypatch.setattr(bf, "SOURCES", srcs)
    health = tmp_path / "source_health.json"
    health.write_text(json.dumps({
        "as_of": datetime.now(timezone.utc).isoformat(),
        "measurement": "test fixture",
        "sources": {s["url"]: bf.MIN_SOURCE_NODES for s in srcs},
        "live_node_hashes": ["%08d" % i for i in range(bf.MIN_LIVE_NODES - 1)],
    }), encoding="utf-8")
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: {
        "proxies": [_node(f"{url}-{i}", f"{url.rsplit('/', 1)[-1]}-{i}.example")
                    for i in range(bf.MIN_SOURCE_NODES)]})
    discovered = [{"id": "d", "url": "https://example.invalid/d.yaml",
                   "prefix": "D-", "take": 10}]
    calls = []
    monkeypatch.setattr(bf, "discover_sources",
                        lambda need, urls: calls.append(need) or discovered)
    bf.collect_flat()
    assert calls, "live hashes below threshold must trigger source discovery"


# ---- V2Ray 候选池：解码 + 去重 + 限额 ----
def test_v2_pool_merged_only_in_main_not_collect_flat():
    """V2Ray 只在 main 层并入；主源聚合逻辑 collect_flat 不受污染。"""
    src = (Path(__file__).resolve().parents[1] / "build_final.py").read_text(encoding="utf-8")
    # 合并调用只在 main()，不在 collect_flat 体内
    collect_body = src[src.index("def collect_flat("):src.index("def load_v2_pool(")]
    assert "merge_v2_pool" not in collect_body, "collect_flat 不得掺入 V2Ray 源"
    assert "V2_POOL_FILE" in src and "merge_v2_pool" in src
    # 独立 workflow 仍由 v2-pool.yml 产出候选池，不塞进主构建步骤
    wf = (Path(__file__).resolve().parents[1] / ".github/workflows/update.yml").read_text(encoding="utf-8")
    assert "v2_pool.py" not in wf


def test_v2_pool_decodes_all_formats_and_base64_block(monkeypatch):
    """vmess/vless/trojan/ss + 整块base64 订阅都能解码。"""
    import v2_pool as vp

    import base64
    vmess = base64.b64encode(json.dumps({"ps": "n", "add": "1.2.3.4", "port": "443",
        "id": "uuid-1", "net": "ws", "host": "h.example", "path": "/p"}).encode()).decode()
    lines = [
        "vmess://" + vmess,
        "vless://uuid-2@5.6.7.8:443?security=tls&sni=s.example&type=ws&path=%2Fv#V",
        "trojan://pw@9.10.11.12:443?sni=t.example#T",
        "ss://" + base64.b64encode(b"aes-256-gcm:pass@13.14.15.16:8388").decode() + "#S",
    ]
    block = base64.b64encode("\n".join(lines).encode()).decode()
    monkeypatch.setattr(vp, "fetch_text", lambda url, **kw: block)
    text = vp.fetch_text("https://example.invalid/x")
    # fetch_text 的 base64 展开在真实实现里；这里直接验证逐行解码
    decoded = [vp.decode_line(ln) for ln in lines]
    assert all(decoded)
    assert {n["type"] for n in decoded} == {"vmess", "vless", "trojan", "ss"}


def test_v2_pool_fetch_expands_base64_block(monkeypatch):
    """单行 base64 订阅须展开为多行链接。"""
    import v2_pool as vp

    import base64
    raw = "\n".join("vless://u@%d.%d.%d.%d:443#n%d" % (i, i+1, i+2, i+3, i)
                    for i in range(1, 12))
    b64 = base64.b64encode(raw.encode()).decode()
    class R:
        def read(self): return b64.encode()
        def __enter__(self): return self
        def __exit__(self, *a): pass
    monkeypatch.setattr(vp.urllib.request, "urlopen", lambda req, timeout=None: R())
    assert vp.fetch_text("https://example.invalid/x").count("vless://") == 11


def test_v2_pool_dedup_and_ip_cap(monkeypatch, tmp_path):
    """严格键去重 + 同 IP 限额 + 总量上限。"""
    import v2_pool as vp

    import base64
    def mkline(tag, ip, port):
        v = {"ps": tag, "add": ip, "port": str(port), "id": "uuid-" + tag, "net": "tcp"}
        return "vmess://" + base64.b64encode(json.dumps(v).encode()).decode()
    # 同 server 不同 port/uuid 应保留到 per-ip cap；重复行应去掉
    lines = [mkline("a", "1.2.3.4", 443), mkline("a", "1.2.3.4", 443),
             mkline("b", "1.2.3.4", 444), mkline("c", "1.2.3.4", 445)]
    monkeypatch.setattr(vp, "fetch_text", lambda url, **kw: "\n".join(lines))
    monkeypatch.setattr(vp, "V2_SOURCES", [{"id": "Q1", "url": "x"}])
    pool, stats = vp.build_pool(per_ip_cap=2, pool_cap=10)
    assert stats["deduped"] == 3, "重复行须去掉"
    assert stats["ip_limited"] >= 1, "同 IP 超限额须裁剪"
    assert len(pool) <= 2


# ---- V2Ray 并入唯一订阅 ----
def test_merge_v2_pool_keeps_fine_order_and_interleaves_v2():
    """现有节点顺序完全不变；V2Ray 均匀进 AUTO 前部，不扎堆。"""
    fine = [_node(f"Fine-{i}", f"f{i}.example") for i in range(50)]
    v2 = [_node(f"V2-{i}", f"v{i}.example") for i in range(40)]
    merged = bf.merge_v2_pool(fine, v2, quota=10)
    names = [n["name"] for n in merged]
    # 现有 Fine 节点相对顺序不变
    fine_in_merged = [n for n in names if n.startswith("Fine-")]
    assert fine_in_merged == [n["name"] for n in fine]
    # 前部交错：首个 V2Ray 出现在 Fine-1 之后，不与 V2Ray 扎堆
    assert names[0].startswith("Fine-") and names[1].startswith("V2-")
    assert names[2].startswith("Fine-")
    # 全部 V2Ray 都进配置（Fine 池不足 96 时尾部 V2 补充进 AUTO，属预期）
    assert sum(1 for n in names if n.startswith("V2-")) == 40


def test_merge_v2_pool_fail_soft_on_empty():
    """候选池为空/读不到时原样返回，不影响主订阅。"""
    fine = [_node(f"Fine-{i}", f"f{i}.example") for i in range(5)]
    assert bf.merge_v2_pool(fine, []) == fine


def test_load_v2_pool_reads_and_sanitizes(monkeypatch, tmp_path):
    """v2_pool.yaml 只读并入：节点须 V2- 前缀且通过清洗。"""
    import yaml as _y
    good = _node("V2-good", "v.example")
    bad = _node("V2-bad", "localhost")
    foreign = _node("Fine-x", "f.example")
    f = tmp_path / "v2_pool.yaml"
    f.write_text(_y.safe_dump({"proxies": [good, bad, foreign]}), encoding="utf-8")
    monkeypatch.setattr(bf, "V2_POOL_FILE", f)
    loaded = bf.load_v2_pool()
    assert all(n["name"].startswith("V2-") for n in loaded)
    assert "V2-bad" not in [n["name"] for n in loaded]
    assert "Fine-x" not in [n["name"] for n in loaded]


def test_load_v2_pool_missing_file_is_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(bf, "V2_POOL_FILE", tmp_path / "none.yaml")
    assert bf.load_v2_pool() == []


# ---- 口径一致性回归锁 ----
def test_no_stale_isolation_claims_in_v2_pipeline():
    """V2 已并入唯一订阅：任何"完全隔离/不进唯一链接"注释都是旧口径。"""
    root = Path(__file__).resolve().parents[1]
    stale = ("不进 live_clash.yaml", "完全隔离", "不读取本文件",
             "not merged into live_clash.yaml", "不受影响")
    for rel in ("v2_pool.py", ".github/workflows/v2-pool.yml"):
        text = (root / rel).read_text(encoding="utf-8")
        for phrase in stale:
            assert phrase not in text, (rel, phrase)


def test_no_publish_side_service_gate():
    """发布侧瞬时可达性门控已移除：CI 在美区测不出中国侧可用性。"""
    src = Path(bf.__file__).read_text(encoding="utf-8")
    assert "probe_service_healthy_nodes" not in src
    assert "SERVICE_CHECKS" not in src


def test_cdn_verification_is_raw_hard_gate_cdn_soft_observation():
    """发布验证闸：raw 是硬闸（真源证据），CDN @1/@tag 异步传播只告警。

    曾因把 jsdelivr 缓存滞后（purge 限流 + 新 tag 索引延迟）当成发布失败，
    导致 CI 全红、订阅停更。CDN 传播不可由 CI 控制，不得作为发布判据。
    """
    root = Path(__file__).resolve().parents[1]
    wf = (root / ".github/workflows/update.yml").read_text(encoding="utf-8")
    assert "if [ \"$raw_version\" != \"$EXPECTED_VERSION\" ]" in wf  # raw 硬闸
    assert "publication failed" in wf
    assert "WARN: CDN still stale" in wf                            # CDN 软观测
    assert "CDN verification failed; refusing" not in wf            # 旧硬失败已移除


def test_no_pc_relay_entrypoint():
    """PC 常驻自愈脚本违反红线，仓库不得重新引入。"""
    root = Path(__file__).resolve().parents[1]
    assert not (root / "relay_watch.py").exists()


def test_shell_scripts_are_lf_only():
    """CRLF 的 .sh 在 Linux runner source 后函数名带 \\r，CI 报 127。

    Windows core.autocrlf=true 会把 LF  checkout 成 CRLF，故须 .gitattributes
    锁 eol=lf；本测试在跨平台两端守住字节级 LF。
    """
    root = Path(__file__).resolve().parents[1]
    assert (root / ".gitattributes").read_text(encoding="utf-8").find("*.sh text eol=lf") >= 0
    scripts = [root / "_fine_sync.sh", root / "live_priority.sh", root / "health_push.sh"]
    for script in scripts:
        if script.exists():
            assert b"\r" not in script.read_bytes(), f"CRLF in {script.name}"


def test_health_writer_is_router_only_and_non_recursive():
    """唯一健康写入者在路由器：从 mihomo delay 提 hash、[skip ci] 推送，
    PC 侧无常驻写入者；云端 build_final 只读、不写、不调 GitHub API。"""
    root = Path(__file__).resolve().parents[1]
    hp = (root / "health_push.sh").read_text(encoding="utf-8")
    assert "group/AUTO/delay" in hp           # 数据源是路由器 mihomo 实测
    assert "live_node_hashes" in hp           # 写的是指纹快照
    assert "[skip ci]" in hp                  # 避免 push 触发 CI 循环
    assert "api.github.com" in hp             # 直推 GitHub
    assert ".gh_token" in hp                  # token 在路由器本地，非 PC
    assert not (root / "relay_watch.py").exists()
    # 云端只读：主构建不写快照；源发现用的 GitHub search API 与写入无关。
    main_src = inspect.getsource(bf.main)
    assert "write_health_snapshot" not in main_src
