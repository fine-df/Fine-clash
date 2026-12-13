# Fine-Clash

聚合公共免费源，自动生成唯一四端兼容订阅。

唯一订阅地址（终端固定用 `@1` 主版本范围）：

https://cdn.jsdelivr.net/gh/fine-df/Fine-clash@1/live_clash.yaml

备用原始地址：

https://raw.githubusercontent.com/fine-df/Fine-clash/refs/heads/main/live_clash.yaml

## 系统结构

- `build_final.py` — 订阅生成器：拉源 → 校验清洗 → 中国侧健康排序 → 补源
  → mihomo Google 准入门控 → 写 `live_clash.yaml`。任何环节失败整轮失败，
  保留上一份订阅（fail-closed）。
- `china_health.py` — 中国侧健康快照 `source_health.json` 的唯一写入者：
  经路由器 mihomo API 实测全池节点能否打开 Google。CI 只读不写。
- `_fine_sync.sh` — 路由器同步脚本：下载 → 结构校验 → 版本比较 →
  mihomo 自检 → 原子替换 → 重启。
- `.github/workflows/update.yml` — CI：每小时构建，测试全绿 + 结构校验 +
  `mihomo -t` 通过才发布；发布后清 CDN 缓存并核验稳定 URL。

## 订阅契约（四端兼容红线）

- 平面 `proxies:` 列表，无 `proxy-providers`、无 `GEOSITE`，节点名纯 ASCII。
- 组：`Fine`（AUTO + DIRECT + 全量节点，默认 AUTO）+ `AUTO`（隐藏
  url-test，上限 96 —— Shadowrocket 蜂窝更新兼容）。
- 类型白名单 vmess/vless/trojan/ss，字段白名单清洗；Reality 只保留
  public-key。
- 分流：WPS / 小米 / 微信 / 局域网 / 国内域名直连；YouTube / Play /
  Gemini / X / GitHub 走 Fine；`GEOIP,CN,DIRECT`；`MATCH,Fine` 兜底；
  jsdelivr 直连保证节点全挂时终端仍能拉订阅自愈。

## 分流默认值

| 流量 | 出口 |
|---|---|
| 中国大陆 IP / 局域网 | DIRECT |
| WPS / 金山文档、小米系、微信系 | DIRECT |
| YouTube / Play / Gemini / X / GitHub | Fine |
| 其他所有流量 | Fine（默认 AUTO 自动测速） |

`Fine` 内可手动固定节点；`store-selected` 保证更新时保留手工选择。

## 服务质量门槛

发布前 CI 用 mihomo 核心经每个候选节点探测 `SERVICE_CHECKS` 列出的服务
（当前仅 Google generate_204）。无节点通过则本轮失败。加严/放宽只改
`SERVICE_CHECKS`，不改代码。

中国侧真实可达性由 `china_health.py` 用同一目标实测写入快照：
- 快照缺失 / 过期（36 小时）/ 畸形 → 一律视为未知，不作正面证据。
- 实测 0 活的源整源排除；健康源不足 3 个则自动搜索 GitHub / GitLab /
  Gitee / Codeberg 补源。
- 实测活节点排到 AUTO 前部（跨源交织）。

终端 AUTO 由客户端本地 url-test 最终选优（300 秒间隔，Google generate_204）。

**边界说明**：发布门槛在 runner 出口网络测试，不构成对所有地区/运营商
的保证；终端本地 AUTO 负责按当前网络复测选优。公开免费节点不保证长期
可用。
