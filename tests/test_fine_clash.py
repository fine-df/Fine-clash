"""Fine-Clash subscription pipeline tests.

Covers the generator (build_final.py) and the router sync script
(_fine_sync.sh). The retired legacy generator fine_clash.py and its
config.yaml / data/*.json artifacts were removed from the repo; the tests
that exercised them went with it.
"""
import inspect
import subprocess
from pathlib import Path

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
    # Sticky-first: the first (quality-ranked) node is pinned as default-selected.
    assert by_name["Fine"]["default-selected"] == fine_names[0]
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


def test_auto_group_contains_only_alive_nodes():
    # AUTO must contain only server-probed-alive nodes, never unprobed/dead
    # padding. When alive_count < cap, AUTO shrinks to exactly that count.
    names = [f"n{i}" for i in range(200)]
    groups = {g["name"]: g for g in bf.build_proxy_groups(names, alive_count=30)}
    assert groups["AUTO"]["proxies"] == names[:30]
    # Fine still exposes every node for manual selection.
    assert groups["Fine"]["proxies"] == ["AUTO", "DIRECT"] + names
    # alive_count above the cap is still bounded.
    groups2 = {g["name"]: g for g in bf.build_proxy_groups(names, alive_count=500)}
    assert len(groups2["AUTO"]["proxies"]) == bf.MAX_AUTOTEST_NODES


def test_sticky_primary_is_pinned_as_default_selected():
    # The pool is quality-first ordered (previous connected node if still
    # alive, else the best fresh node). build_proxy_groups must pin the first
    # node as the default so the user's active connection survives refresh.
    fine_names = ["Fine-KEPT", "Fine-B", "Fine-C"]
    groups = bf.build_proxy_groups(fine_names)
    by_name = {g["name"]: g for g in groups}
    assert by_name["Fine"]["default-selected"] == "Fine-KEPT"
    assert "AUTO" in by_name
    assert by_name["Fine"]["default-selected"] != "AUTO"


# ---- generator: ranking & publishing ----

def test_rank_publishes_full_pool_alive_first(monkeypatch):
    # US-side probe proves US reachability, NOT China usability. Publishing only
    # probed-alive nodes stripped the router down to 1 usable node in China.
    # Full pool must be published, alive nodes ranked first so client url-test
    # can pick what works locally.
    nodes = [
        {"name": f"T-{i}", "type": "ss", "server": f"s{i}.x", "port": 443,
         "cipher": "aes-256-gcm", "password": "p"}
        for i in range(3)
    ]
    fps = [bf.fingerprint(n) for n in nodes]
    monkeypatch.setattr(bf, "load_previous_nodes", lambda *a, **k: [])
    monkeypatch.setattr(bf.shutil, "which", lambda name: "/fake/mihomo")
    monkeypatch.setattr(bf, "SHENZHEN_ENABLED", False)
    monkeypatch.setattr(bf, "probe_nodes",
                        lambda *a, **k: {fps[2]: {"google": True}, fps[0]: {}, fps[1]: {}})
    ranked, by_src = bf.rank_nodes(nodes)
    # Alive node first, all three published (no dead-node filtering).
    assert [n["name"] for n in ranked] == ["T-2", "T-0", "T-1"]
    assert sum(by_src.values()) == 1
    # Zero alive -> still full pool.
    monkeypatch.setattr(bf, "probe_nodes", lambda *a, **k: {})
    ranked2, by_src2 = bf.rank_nodes(nodes)
    assert len(ranked2) == 3
    assert by_src2 == {}


def test_fallback_trigger_covers_shrinking_alive_pool():
    # Regression: 3 barely-alive sources (49+33+1) kept good_sources==3, so the
    # old `< 3` gate never fired while the pool shrank from 836 to 549 nodes.
    # Either a low source count OR a low alive-node count must trigger discovery.
    src = inspect.getsource(bf.main)
    assert "FALLBACK_MIN_ALIVE_NODES" in src
    assert "alive_nodes <" in src
    assert "good_sources <" in src
    assert bf.FALLBACK_MIN_ALIVE_NODES > 0


def test_pinned_share_sources_always_in_main_pool():
    # Two share-link sources are pinned: always in the aggregation pool and
    # never gated by fallback discovery.
    src = inspect.getsource(bf.main)
    assert "PINNED_SOURCES" in src
    # fallback re-collect must also include them (no branch that drops them).
    assert src.count("SOURCES + PINNED_SOURCES + load_fallback_sources()") == 2


def test_parse_share_text_all_types():
    import base64
    vmess = base64.b64encode(b'{"v":"2","ps":"vm","add":"v.example","port":"443",'
                             b'"id":"uuid-1","aid":"0","net":"ws","type":"none",'
                             b'"host":"h.example","path":"/p","tls":"tls"}').decode()
    links = "\n".join([
        "ss://YWVzLTI1Ni1nY206cGFzc0BzLmV4YW1wbGU6NDQz#ss",
        f"vmess://{vmess}",
        "vless://u-1@v.example:443?security=tls&type=ws&path=%2Fv&sni=s.example#vl",
        "trojan://pw@t.example:443?sni=t.example#tj",
        "hysteria2://ignored@example.com:443#skip",  # unsupported type -> dropped
    ])
    txt = base64.b64encode(links.encode()).decode()  # whole-file base64 wrapper
    nodes = bf.parse_share_text(txt)
    types = {n["type"] for n in nodes}
    assert types == {"ss", "vmess", "vless", "trojan"}
    assert all(bf.valid_node(n) for n in nodes)
    ss = next(n for n in nodes if n["type"] == "ss")
    assert ss["server"] == "s.example" and ss["port"] == 443
    assert ss["cipher"] == "aes-256-gcm" and ss["password"] == "pass"
    vl = next(n for n in nodes if n["type"] == "vless")
    assert vl["tls"] is True and vl["network"] == "ws"
    assert vl["ws-opts"]["path"] == "/v"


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
