# Fine-Clash

聚合公共免费源 + 5 条 V2Ray 订阅，自动生成唯一四端兼容订阅。

唯一订阅地址（终端固定用 `@1` 主版本范围）：

https://cdn.jsdelivr.net/gh/fine-df/Fine-clash@1/live_clash.yaml

备用原始地址：

https://raw.githubusercontent.com/fine-df/Fine-clash/refs/heads/main/live_clash.yaml

**iOS（Shadowrocket）专用轻量地址**：与主订阅同源同规则，仅代理总数封顶
680（实测 681 节点时 iOS 可正常更新；数千节点会卡在“更新中”）。PC / 路由器
继续用上面的全量地址，不受影响。

https://cdn.jsdelivr.net/gh/fine-df/Fine-clash@1/live_clash_ios.yaml

## 系统结构

- `build_final.py` — 订阅生成器：拉源 → 校验清洗 → 中国侧健康排序 → 补源
  → 并入 V2 候选 → mihomo -t 隔离坏节点 → 写 `live_clash.yaml`（全量）与
  `live_clash_ios.yaml`（iOS 轻量，节点数 ≤ 680）。任何环节失败保留上一份
  订阅（fail-closed）。
- `v2_pool.py` + `.github/workflows/v2-pool.yml` — 5 条 V2Ray 订阅的格式
  转换 / 严格去重 / 同 IP 限额，产出 `v2_pool.yaml`；由 `build_final.py`
  只读并入 AUTO 前部与 Fine 全量池，仍是同一条唯一链接。
- `health_push.sh` — 中国侧健康快照 `source_health.json` 的写入者，
  部署在路由器本地（PC 零常驻程序）：经 mihomo API 实测 AUTO 组节点，
  从节点名后缀取 8 位指纹，经 GitHub API 推送（commit 带 `[skip ci]`）。
- `china_health.py` — 等价的 Python 写入器（需能访问路由器 controller 的
  机器手动运行）；CI 只读不写。
- `_fine_sync.sh` — 订阅结构契约校验库（`check_groups` / `vercmp`），供 CI
  与测试使用。路由器侧同步由 ShellCrash 官方 `task.sh 104` 与
  `zip_update.sh` 负责。
- `.github/workflows/update.yml` — CI：每小时构建，测试全绿 + 结构校验 +
  `mihomo -t` 通过才发布；发布后清 CDN 缓存并核验稳定 URL。

## 订阅契约（四端兼容红线）

- 平面 `proxies:` 列表，无 `proxy-providers`、无 `GEOSITE`，节点名纯 ASCII。
- 组：`Fine`（AUTO + DIRECT + 全量节点，默认 AUTO）+ `AUTO`（隐藏
  url-test，上限 96 —— Shadowrocket 蜂窝更新兼容）。
- 总量：全量订阅不封顶（PC / 路由器）；iOS 轻量订阅代理总数上限 680
  （`IOS_MAX_NODES`，防 Shadowrocket 更新转圈），规则 / DNS / 组结构完全一致。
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

发布侧只做**解析门禁**：`mihomo -t` 二分隔离无法解析的节点，坏节点不连坐。
不做瞬时可达性准入 —— runner 在美区测不出中国侧可用性，按瞬时结果砍节点
会把订阅塌缩成个位数。

中国侧真实可达性由路由器 `health_push.sh` 用同一目标实测写入快照：
- 快照 TTL 10 分钟；缺失 / 过期 / 畸形一律视为未知，不作正面证据。
- 实测 0 活的源整源排除；实测活节点不足 3 个即触发补源
  （GitHub / GitLab / Gitee / Codeberg）。
- 实测活节点排到 AUTO 前部（跨源交织）。

终端 AUTO 由客户端本地 url-test 最终选优（300 秒间隔，Google generate_204）。

## 更新途径（双轨并存）

1. 主构建：`update.yml` 每小时第 17 分经 gcore 缓存分发 `live_clash.yaml`。
2. 实时通道：路由器 `zip_update.sh` 第 20/50 分从 codeload 拉源码 zip，
   本地重建并按 `fine-clash-version` 版本仲裁原子替换（防降级、失败回滚）。

两轨并行，对外唯一链接不变，PC 侧无计划任务 / 常驻进程。途径 2 依赖当前
有活节点，全死时只能等途径 1。

**边界说明**：公开免费节点不保证长期可用；发布门槛不构成对所有地区/运营商
的保证，终端本地 AUTO 负责按当前网络复测选优。
