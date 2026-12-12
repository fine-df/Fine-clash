"""Fine-Clash subscription pipeline tests.

Covers the generator (build_final.py) and the router sync script
(_fine_sync.sh). The retired legacy generator fine_clash.py and its
config.yaml / data/*.json artifacts were removed from the repo; the tests
that exercised them went with it.
"""
import hashlib
import json
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

import yaml

import build_final as bf

FINE_SYNC = Path(__file__).resolve().parent.parent / "_fine_sync.sh"


def _bash(expr):
    return subprocess.run(
        ["bash", "-c", 'source "%s"; %s' % (str(FINE_SYNC).replace("\\", "/"), expr)],
        capture_output=True, text=True,
    )


def _sync_check_groups(cfg_path):
    proc = _bash('check_groups "%s"; echo RC=$?' % str(cfg_path).replace("\\", "/"))
    for line in proc.stdout.splitlines():
        if line.startswith("RC="):
            return int(line[3:].strip())
    return -1


def _write_published_config(path, nodes):
    cfg = bf.build_config(nodes)
    header = "# fine-clash-unified-v3 | fine-clash-version:20261020120000 | Fine=validated-pool | CN->DIRECT | MATCH->Fine\n"
    path.write_text(header + yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _vercmp(remote, local):
    proc = _bash('vercmp "%s" "%s"; echo RC=$?' % (remote, local))
    for line in proc.stdout.splitlines():
        if line.startswith("RC="):
            return int(line[3:].strip())
    return -1


# ---- generator: proxy groups ----

def test_final_proxy_groups_single_fine_with_direct():
    fine_names = ["Fine-1", "Fine-2"]
    groups = bf.build_proxy_groups(fine_names)
    by_name = {g["name"]: g for g in groups}
    # Only the Fine group is user-visible; AUTO is a hidden url-test subgroup
    # embedded in Fine for one-tap latency auto-selection.
    assert set(by_name) == {"Fine", "AUTO"}
    # Default to AUTO so a client-side url-test picks a working node locally.
    assert by_name["Fine"]["default-selected"] == "AUTO"
    # AUTO (auto-select) and DIRECT are selectable alongside every node.
    assert by_name["Fine"]["proxies"] == ["AUTO", "DIRECT"] + fine_names
    # AUTO itself is a hidden url-test group so it stays out of the UI list.
    assert by_name["AUTO"]["type"] == "url-test"
    assert by_name["AUTO"]["hidden"] is True
    assert by_name["AUTO"]["proxies"] == fine_names


def test_auto_group_is_capped_for_shadowrocket_cellular():
    # Shadowrocket ignores mihomo's `lazy` flag: a 681-node url-test group
    # triggers a full test on import and stalls the iOS "updating" spinner.
    names = [f"n{i}" for i in range(bf.MAX_AUTOTEST_NODES * 3)]
    groups = {g["name"]: g for g in bf.build_proxy_groups(names)}
    assert groups["AUTO"]["proxies"] == names[:bf.MAX_AUTOTEST_NODES]
    # Fine still exposes every node for manual selection.
    assert groups["Fine"]["proxies"] == ["AUTO", "DIRECT"] + names


def test_auto_uses_first_quality_gated_nodes_and_is_capped():
    # The generator now removes nodes that fail any required service check
    # before building the profile; AUTO therefore uses the ordered quality-
    # gated pool, capped for Shadowrocket import performance.
    names = [f"X-ss-{i}-0000000{i}" for i in range(bf.MAX_AUTOTEST_NODES * 2)]
    groups = {g["name"]: g for g in bf.build_proxy_groups(names)}
    assert groups["AUTO"]["proxies"] == names[:bf.MAX_AUTOTEST_NODES]
    assert groups["Fine"]["proxies"] == ["AUTO", "DIRECT"] + names


def test_priority_hashes_come_from_fresh_snapshot_only(tmp_path, monkeypatch):
    # No hard-coded list: priority is read from the freshest measurement, and a
    # stale snapshot must yield no priority (so AUTO falls back safely).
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
        "live_node_hashes": ["b" * 32, "bad"],  # malformed one ignored
    }), encoding="utf-8")
    assert bf.priority_node_hashes() == {"b" * 32}


def test_health_has_one_writer_and_one_stamp(tmp_path, monkeypatch):
    # A China-side measurement writes counts and hashes together, in one shot,
    # with one timestamp. No CI writer, no per-field stamps, no merge branches.
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    url_a = "https://example.invalid/a.yaml"
    url_b = "https://example.invalid/b.yaml"
    a1 = _node("A-ss-a1-a0000001", "a1.example")
    b1 = _node("B-ss-b1-b0000001", "b1.example")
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
    # Counts and hashes share one timestamp: a stale snapshot is unknown for
    # both decisions, never half-fresh.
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


def test_ci_never_writes_health_snapshot():
    # A US runner cannot measure China-side reachability. Guard the CI entry
    # point against reintroducing any health writer.
    import inspect
    assert "write_health_snapshot" not in inspect.getsource(bf.main)
    assert not any(name.startswith("refresh_") and "health" in name
                   for name in vars(bf))


def test_china_health_script_has_one_writer_call():
    # The China-side writer must have a real, versioned production caller, not
    # an orphan function driven by a script that lives outside the repo.
    from pathlib import Path
    script = Path(bf.__file__).with_name("china_health.py")
    assert script.is_file()
    body = script.read_text(encoding="utf-8")
    assert body.count("write_health_snapshot(") == 1


def test_clean_name_is_unique_for_same_name_and_server():
    a = {"name": "same", "type": "vless", "server": "1.2.3.4", "port": 443, "uuid": "u1"}
    b = {"name": "same", "type": "vless", "server": "1.2.3.4", "port": 8443, "uuid": "u2"}
    assert bf.clean_name("X-", a) != bf.clean_name("X-", b)


def test_collect_flat_puts_live_snapshot_nodes_first(monkeypatch):
    raw = [
        {"name": "a", "type": "ss", "server": "a.example", "port": 443,
         "cipher": "aes-256-gcm", "password": "p"},
        {"name": "b", "type": "ss", "server": "b.example", "port": 443,
         "cipher": "aes-256-gcm", "password": "p"},
        {"name": "c", "type": "ss", "server": "c.example", "port": 443,
         "cipher": "aes-256-gcm", "password": "p"},
    ]
    clean = bf.sanitize_node(dict(raw[2]))
    digest = hashlib.md5(bf.fingerprint(clean).encode("utf-8", "replace")).hexdigest()
    monkeypatch.setattr(bf, "SOURCES", [
        {"id": "x", "url": "https://example.invalid/x.yaml", "prefix": "X-", "take": 10}])
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: {"proxies": raw})
    monkeypatch.setattr(bf, "priority_node_hashes", lambda: {digest})
    monkeypatch.setattr(bf, "discover_sources", lambda *a, **k: [])
    flat = bf.collect_flat()
    assert flat[0]["server"] == "c.example"
    assert len(flat) == len(raw)


def test_collect_flat_priority_interleaved_across_sources(monkeypatch):
    # Every node is measured-live. A prolific source (AU) must not crowd the
    # head of AUTO and hide the other source's live nodes: priority nodes are
    # round-robin interleaved across sources.
    au = [{"name": f"au{i}", "type": "ss", "server": f"au{i}.example",
           "port": 443, "cipher": "aes-256-gcm", "password": "p"} for i in range(20)]
    sd = [{"name": f"sd{i}", "type": "ss", "server": f"sd{i}.example",
           "port": 443, "cipher": "aes-256-gcm", "password": "p"} for i in range(6)]
    allnodes = au + sd
    live = {hashlib.md5(bf.fingerprint(bf.sanitize_node(dict(n))).encode("utf-8", "replace")).hexdigest()
            for n in allnodes}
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
    # Both sources appear in the head; AU (prolific) does not monopolize it.
    assert any(n.startswith("AU-") for n in head)
    assert any(n.startswith("SD-") for n in head)
    assert len(flat) == len(allnodes)


def test_collect_flat_keeps_full_pool_with_tail_live_nodes(monkeypatch):
    # Generic acceptance: measured-live nodes at source tails must reach the
    # AUTO head, sources stay interleaved, and no node is dropped from Fine.
    sizes = {"a": 40, "b": 12, "c": 5}
    live_index = {"a": [37, 39], "b": [0, 7, 11], "c": [4]}
    nodes_by_url, live = {}, set()
    srcs = []
    for sid, size in sizes.items():
        url = f"https://example.invalid/{sid}.yaml"
        srcs.append({"id": sid, "url": url, "prefix": sid.upper() + "-", "take": size})
        nodes = [_node(f"{sid}-{i}", f"{sid}-{i}.example") for i in range(size)]
        for idx in live_index[sid]:
            h = hashlib.md5(bf.fingerprint(bf.sanitize_node(dict(nodes[idx]))).encode("utf-8", "replace")).hexdigest()
            live.add(h)
        nodes_by_url[url] = {"proxies": nodes}
    monkeypatch.setattr(bf, "SOURCES", srcs)
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: nodes_by_url.get(url))
    monkeypatch.setattr(bf, "priority_node_hashes", lambda: live)
    monkeypatch.setattr(bf, "discover_sources", lambda *a, **k: [])
    flat = bf.collect_flat()
    names = [n["name"] for n in flat]
    servers = {n["server"] for n in flat}
    assert len(names) == sum(sizes.values())          # Fine keeps the full pool
    assert len(set(names)) == len(names)              # no duplicates
    assert all(f"{sid}-{size-1}.example" in servers for sid, size in sizes.items())
    live_servers = {f"{sid}-{i}.example" for sid, idxs in live_index.items() for i in idxs}
    head_servers = {n["server"] for n in flat[:len(live_servers)]}
    assert live_servers <= head_servers                # live tier first
    assert {s.split("-")[0] for s in head_servers} == set(sizes)  # interleaved


def _node(name, server):
    return {"name": name, "type": "ss", "server": server, "port": 443,
            "cipher": "aes-256-gcm", "password": "p"}


def test_collect_flat_discovers_when_too_few_good_sources(monkeypatch):
    # Only one fixed source, and it yields fewer than MIN_SOURCE_NODES nodes.
    # The top-up rule must search for replacements and add their nodes.
    monkeypatch.setattr(bf, "SOURCES", [
        {"id": "weak", "url": "https://example.invalid/weak.yaml",
         "prefix": "W-", "take": 10}])
    discovered = [
        {"id": "d1", "url": "https://example.invalid/d1.yaml",
         "prefix": "D1-", "take": 10},
        {"id": "d2", "url": "https://example.invalid/d2.yaml",
         "prefix": "D2-", "take": 10},
    ]
    seen_calls = []

    def fake_discover(need, existing_urls):
        seen_calls.append(need)
        return discovered[:need]

    monkeypatch.setattr(bf, "discover_sources", fake_discover)
    nodes_by_url = {
        "https://example.invalid/weak.yaml": {
            "proxies": [_node("w", "w.example")]},  # below MIN_SOURCE_NODES
    }
    for idx, d in enumerate(discovered):
        nodes_by_url[d["url"]] = {
            "proxies": [_node(f"d{idx}-{i}", f"d{idx}-{i}.example")
                        for i in range(bf.MIN_SOURCE_NODES)]}
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: nodes_by_url.get(url, {"proxies": []}))
    flat = bf.collect_flat()
    assert seen_calls == [bf.MIN_GOOD_SOURCES]   # exactly the shortfall
    assert len(flat) == 1 + bf.MIN_SOURCE_NODES * 2  # weak source + two replacements
    assert any(n["server"] == "d0-0.example" for n in flat)


def test_collect_flat_skips_discovery_when_pool_healthy(monkeypatch, tmp_path):
    # Three good sources with fresh positive China-side measurements: no discovery.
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


def test_collect_flat_replaces_sources_whose_nodes_are_all_dead(monkeypatch, tmp_path):
    # A source that still parses fine but has zero China-side live nodes is NOT
    # healthy. Three such sources must trigger full replacement by discovery.
    health = tmp_path / "source_health.json"
    srcs = [{"id": f"s{i}", "url": f"https://example.invalid/s{i}.yaml",
             "prefix": f"S{i}-", "take": 10} for i in range(3)]
    health.write_text(json.dumps({
        "as_of": datetime.now(timezone.utc).isoformat(),
        "measurement": "test fixture",
        "sources": {s["url"]: 0 for s in srcs},
    }), encoding="utf-8")
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    monkeypatch.setattr(bf, "SOURCES", srcs)
    nodes_by_url = {
        s["url"]: {"proxies": [_node(f"{s['id']}-{i}", f"{s['id']}-{i}.example")
                               for i in range(bf.MIN_SOURCE_NODES)]}
        for s in srcs
    }
    discovered = [{"id": f"d{i}", "url": f"https://example.invalid/d{i}.yaml",
                   "prefix": f"D{i}-", "take": 10} for i in range(3)]
    for d in discovered:
        nodes_by_url[d["url"]] = {
            "proxies": [_node(f"{d['id']}-{i}", f"{d['id']}-{i}.example")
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


def test_discover_sources_adopts_brand_new_repo_without_code_change(monkeypatch):
    # Generic behaviour: a repository that never existed in SOURCES is found
    # by search and adopted purely because it passes the parse gate.
    import json

    repo = "some-new-owner/brand-new-clash-repo"
    branch = "main"
    repo_url = f"https://raw.githubusercontent.com/{repo}/{branch}/clash.yaml"
    monkeypatch.setattr(bf, "MIN_SOURCE_NODES", 2)
    monkeypatch.setattr(bf, "DISCOVERY_PATHS", ("clash.yaml",))

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"items": [{"full_name": repo,
                                           "default_branch": branch}]}).encode()

    def fake_urlopen(req, timeout=None):
        return FakeResp()

    monkeypatch.setattr(bf.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(bf, "fetch_yaml",
                        lambda url, **kw: {"proxies": [_node("x", "x.example"),
                                                 _node("y", "y.example")]}
                        if url == repo_url else None)
    found = bf.discover_sources(1, set())
    assert len(found) == 1
    assert found[0]["url"] == repo_url
    assert found[0]["prefix"] == f"{bf.DISCOVERY_PREFIX}0-"


def test_discover_adds_new_host_without_code_change(monkeypatch):
    # Generic behaviour: a brand-new code host is adopted purely by adding one
    # provider config entry -- no function rewrite, no host-specific branch.
    import json

    monkeypatch.setattr(bf, "MIN_SOURCE_NODES", 2)
    monkeypatch.setattr(bf, "DISCOVERY_PATHS", ("clash.yaml",))
    monkeypatch.setattr(bf, "DISCOVERY_QUERIES", ("free proxy",))
    new_provider = {
        "id": "newhost",
        "search": lambda q, since: "https://newhost.invalid/api?q=" + q,
        "list_key": "repos",
        "full_key": "slug",
        "branch_key": "branch",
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
    monkeypatch.setattr(
        bf, "fetch_yaml",
        lambda url, **kw: ({"proxies": [_node("x", "x.example"), _node("y", "y.example")]}
                           if url == expected_url else None),
    )
    found = bf.discover_sources(1, set())
    assert len(found) == 1
    assert found[0]["url"] == expected_url
    assert found[0]["id"].startswith("discovered-newhost-")


def test_discover_is_fail_soft_when_a_host_is_blocked(monkeypatch):
    # A dead host must not abort discovery from the other hosts.
    import json

    bad = {
        "id": "blocked", "search": lambda q, since: "https://blocked.invalid/s",
        "list_key": "", "full_key": "full_name", "branch_key": "default_branch",
        "raw": lambda full, branch, path: "https://blocked.invalid/x",
        "token": False,
    }

    def raise_err(*a, **k):
        raise OSError("network blocked")

    monkeypatch.setattr(bf, "DISCOVERY_PROVIDERS", (bad,))
    monkeypatch.setattr(bf.urllib.request, "urlopen", raise_err)
    assert bf.discover_sources(1, set()) == []


def test_reality_short_id_must_be_even_hex():
    # mihomo aborts config parsing on a non-hex / odd-length REALITY short-id.
    # Such nodes must be rejected at validation, never reach the probe config.
    def vless(sid):
        return {"name": "R", "type": "vless", "server": "r.example", "port": 443,
                "uuid": "u", "network": "tcp",
                "tls": True, "servername": "r.example",
                "reality-opts": {"public-key": "pk", "short-id": sid}}

    assert bf.valid_node(vless("01")) is True
    assert bf.valid_node(vless("0123456789abcdef")) is True   # 8 bytes
    assert bf.valid_node(vless("")) is False         # empty short-id crashes mihomo
    assert bf.valid_node(vless("abc")) is False      # odd length
    assert bf.valid_node(vless("zz11")) is False     # non-hex
    assert bf.valid_node(vless("01" * 9)) is False   # over 8 bytes
    assert bf.valid_node(vless(1234)) is False       # not a string
    # Even a valid short-id is stripped at sanitize time: no short-id is the
    # only form mihomo accepts without per-value format risk.
    cleaned = bf.sanitize_node(vless("0123ab"))
    assert cleaned is not None and "short-id" not in cleaned["reality-opts"]


def test_service_filter_requires_every_service():
    # One result map per configured service; only nodes present in ALL survive.
    # Driven by SERVICE_CHECKS so tightening/loosening the gate needs no test edit.
    nodes = [_node("A", "a.example"), _node("B", "b.example"), _node("C", "c.example")]
    results = [{"A": 100 + i} for i in range(len(bf.SERVICE_CHECKS))]
    assert [n["name"] for n in bf.filter_nodes_by_service_results(nodes, results)] == ["A"]


def test_service_filter_fails_closed_when_probe_result_is_missing():
    nodes = [_node("A", "a.example")]
    # Fewer result maps than configured services must never publish a node.
    assert bf.filter_nodes_by_service_results(nodes, []) == []


def test_required_service_domains_route_through_fine_before_cn_geoip():
    cfg = bf.build_config([_node("A", "a.example")])
    rules = cfg["rules"]
    cn_index = rules.index("GEOIP,CN,DIRECT")
    required = [
        "DOMAIN-SUFFIX,gemini.google.com,Fine",
        "DOMAIN-SUFFIX,play.google.com,Fine",
        "DOMAIN-SUFFIX,youtube.com,Fine",
        "DOMAIN-SUFFIX,x.com,Fine",
        "DOMAIN-SUFFIX,github.com,Fine",
    ]
    for rule in required:
        assert rule in rules
        assert rules.index(rule) < cn_index
    assert "DOMAIN-SUFFIX,github.com,DIRECT" not in rules
    assert "DOMAIN-SUFFIX,raw.githubusercontent.com,DIRECT" not in rules


def test_default_selection_uses_auto_url_test():
    # No server-side ranking: local url-test is the only reliable selector from
    # China, so the Fine group must default to AUTO.
    fine_names = ["Fine-A", "Fine-B", "Fine-C"]
    groups = {g["name"]: g for g in bf.build_proxy_groups(fine_names)}
    assert groups["Fine"]["default-selected"] == "AUTO"
    assert "AUTO" in groups["Fine"]["proxies"]


# ---- generator: full config ----

def test_final_config_is_fine_only():
    cfg = bf.build_config([{"name": "Fine-1", "type": "trojan", "server": "example.com", "port": 443, "password": "secret", "tls": True}])
    assert cfg["mode"] == "rule"
    assert [n["name"] for n in cfg["proxies"]] == ["Fine-1"]
    rules = cfg["rules"]
    groups = {group["name"]: group for group in cfg["proxy-groups"]}
    assert set(groups) == {"Fine", "AUTO"}
    geoip_cn = rules.index("GEOIP,CN,DIRECT")
    assert "DOMAIN-SUFFIX,ozon.ru,DIRECT" not in rules  # Ozon routes via Fine (MATCH), not DIRECT
    for rule in bf.WPS_DIRECT:
        assert rule in rules
        assert rules.index(rule) < geoip_cn
    for rule in bf.WECHAT_DIRECT + bf.XIAOMI_DIRECT:
        assert rule in rules
        assert rules.index(rule) < geoip_cn
    assert "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve" in rules
    assert "MATCH,Fine" in rules
    assert rules[-1] == "MATCH,Fine"




def test_source_health_snapshot_rejects_stale_and_future_data(tmp_path, monkeypatch):
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    now = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)

    health.write_text(json.dumps({
        "as_of": "2026-12-05T16:00:00Z",
        "sources": {"https://example.invalid/a.yaml": 2},
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {}

    health.write_text(json.dumps({
        "as_of": "2026-12-07T06:00:00Z",
        "sources": {"https://example.invalid/a.yaml": 2},
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {}


def test_source_health_snapshot_requires_valid_object_and_counts(tmp_path, monkeypatch):
    health = tmp_path / "source_health.json"
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE", health)
    now = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)

    health.write_text(json.dumps({
        "as_of": "2026-12-07T04:30:00Z",
        "sources": {"https://example.invalid/a.yaml": 2},
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {
        "https://example.invalid/a.yaml": 2
    }

    health.write_text(json.dumps({
        "as_of": "2026-12-07T04:30:00Z",
        "sources": {"https://example.invalid/a.yaml": True},
    }), encoding="utf-8")
    assert bf.source_alive_counts(now=now) == {}


def test_unknown_health_does_not_count_parseable_source_as_healthy(monkeypatch):
    srcs = [{
        "id": f"s{i}", "url": f"https://example.invalid/s{i}.yaml",
        "prefix": f"S{i}-", "take": 10
    } for i in range(3)]
    monkeypatch.setattr(bf, "SOURCES", srcs)
    monkeypatch.setattr(bf, "SOURCE_HEALTH_FILE",
                        Path("/nonexistent/source_health.json"))
    monkeypatch.setattr(bf, "fetch_yaml", lambda url, **kw: {
        "proxies": [
            _node(f"{url}-{i}", f"{url.rsplit('/', 1)[-1]}-{i}.example")
            for i in range(bf.MIN_SOURCE_NODES)
        ]
    })
    discovery_calls = []
    monkeypatch.setattr(
        bf, "discover_sources",
        lambda need, urls: discovery_calls.append(need) or []
    )

    flat = bf.collect_flat()
    assert len(flat) == 3 * bf.MIN_SOURCE_NODES
    assert discovery_calls == [bf.MIN_GOOD_SOURCES]


def test_fetch_yaml_rejects_non_mapping_top_level(monkeypatch):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b"- this\n- is-not-a-mapping\n"

    monkeypatch.setattr(
        bf.urllib.request, "urlopen",
        lambda request, timeout=None, context=None: FakeResponse()
    )
    assert bf.fetch_yaml("https://example.invalid/bad.yaml", retries=0, quiet=True) is None


def test_parse_source_handles_non_mapping_document_without_crashing(monkeypatch):
    monkeypatch.setattr(bf, "fetch_yaml", lambda *a, **k: ["not", "a", "mapping"])
    src = {"id": "bad", "url": "https://example.invalid/bad.yaml",
           "prefix": "B-", "take": 10}
    assert bf.parse_source(src, set()) == []


def test_valid_node_rejects_invalid_ports_and_missing_credentials():
    good = _node("valid", "valid.example")
    assert bf.valid_node(good)

    for bad_port in (0, -1, 65536, "443x", True, None):
        candidate = dict(good, port=bad_port)
        assert not bf.valid_node(candidate), bad_port

    assert not bf.valid_node({k: v for k, v in good.items() if k != "password"})
    assert not bf.valid_node({k: v for k, v in good.items() if k != "cipher"})
    assert not bf.valid_node(dict(good, server="127.0.0.1"))
    assert not bf.valid_node(dict(good, server="0.0.0.0"))

    vmess = {
        "name": "vmess", "server": "vmess.example", "port": 443,
        "type": "vmess", "uuid": "not-empty",
    }
    assert bf.valid_node(vmess)
    assert not bf.valid_node({k: v for k, v in vmess.items() if k != "uuid"})

    trojan = {
        "name": "trojan", "server": "trojan.example", "port": 443,
        "type": "trojan", "password": "secret",
    }
    assert bf.valid_node(trojan)
    assert not bf.valid_node({k: v for k, v in trojan.items() if k != "password"})


def test_sanitize_node_rejects_malformed_nested_options():
    node = _node("bad-ws", "bad-ws.example")
    node["network"] = "ws"
    node["ws-opts"] = ["not", "a", "mapping"]
    assert bf.sanitize_node(node) is None


def test_atomic_write_replaces_complete_file_and_preserves_old_file_on_error(
    tmp_path, monkeypatch
):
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

# ---- router sync script (_fine_sync.sh) ----

def test_sync_check_groups_passes_published_config(tmp_path):
    cfg_file = tmp_path / "live_clash.yaml"
    _write_published_config(cfg_file, [{"name": "Fine-1", "type": "trojan",
                                        "server": "example.com", "port": 443,
                                        "password": "secret", "tls": True}])
    assert _sync_check_groups(cfg_file) == 0


def test_sync_check_groups_rejects_missing_fine_group(tmp_path):
    cfg_file = tmp_path / "bad.yaml"
    cfg_file.write_text(
        "mode: rule\n"
        "proxy-groups:\n"
        "  - name: PROXY\n    type: select\n    proxies: [DIRECT]\n"
        "rules:\n  - MATCH,PROXY\n",
        encoding="utf-8",
    )
    assert _sync_check_groups(cfg_file) == 1


def test_sync_check_groups_rejects_geosite_dependency(tmp_path):
    cfg_file = tmp_path / "geo.yaml"
    _write_published_config(cfg_file, [{"name": "Fine-1", "type": "trojan",
                                        "server": "example.com", "port": 443,
                                        "password": "secret", "tls": True}])
    # Inject a GEOSITE rule the generator would never emit -> guard must catch it.
    text = cfg_file.read_text(encoding="utf-8") + "  - GEOSITE,google@ads,Fine\n"
    cfg_file.write_text(text, encoding="utf-8")
    assert _sync_check_groups(cfg_file) == 1


def test_sync_vercmp_handles_14_digit_without_overflow():
    # 14-digit timestamps exceed the 32-bit signed int range (> 2**31-1); vercmp
    # must compare them as numbers via awk, not as 32-bit ints.
    assert _vercmp("20261020120000", "20261020110000") == 0  # remote newer
    assert _vercmp("20261020110000", "20261020120000") == 1  # remote older
    assert _vercmp("20261020120000", "20261020120000") == 1  # equal -> not newer
    assert _vercmp("", "20261020120000") == 1                # no remote -> keep local
    assert _vercmp("20261020120000", "") == 0                # no local -> remote newer
    # Far-future timestamps (overflow 32-bit) still compare correctly.
    assert _vercmp("20991231235959", "19990101000000") == 0
    assert _vercmp("19990101000000", "20991231235959") == 1
