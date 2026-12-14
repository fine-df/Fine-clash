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
  经路由器 mihomo API 实测全池节点是否逐项通过 Gemini、Google Play、YouTube、X、GitHub 五项检测。CI 只读不写。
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

正式订阅的节点必须逐个通过以下五项检测，少一项都不得进入发布文件：

| 服务 | 探测地址 | 准入标准 |
|---|---|---|
| Gemini | `https://gemini.google.com/` | HTTP 200–399 |
| Google Play | `https://play.google.com/` | HTTP 200–399 |
| YouTube | `https://www.youtube.com/generate_204` | HTTP 200–399 |
| X | `https://x.com/` | HTTP 200–399 |
| GitHub 仓库 | `https://github.com/git/git` | HTTP 200–399 |

发布前 CI 使用 Mihomo 对每个候选节点逐项探测；节点必须五项全通过。结果缺失、探测器异常或只通过部分服务，一律不准入。无节点通过时本轮构建失败，保留上一份订阅，不以低质量节点凑数。

中国侧 `china_health.py` 使用路由器 Mihomo API 对同一节点执行相同五项检测；只有五项全部通过才写入健康快照。快照缺失、过期（36 小时）或畸形，一律视为未知，不作为正面证据。实测 0 活的源整源排除；健康源不足 3 个则自动搜索 GitHub / GitLab / Gitee / Codeberg 补源；实测活节点排到 AUTO 前部（跨源交织）。

终端 AUTO 仍由客户端本地 url-test 进行延迟选择，间隔 300 秒，测试 `https://www.youtube.com/generate_204`。这是速度排序，不替代五项服务准入。`relay_watch.py` 还会逐项检测终端当前出口及候选节点；只选五项全通过的节点。

### 恢复监视器运行边界

`relay_watch.py` 当前运行在一台管理机上，不是 ShellCrash 路由器内置任务；它需要该管理机定时调用（建议 2 分钟一次）、能够访问路由器管理接口及 GitHub API，并在同目录本地 `.env` 中配置 `ROUTER_SSH_PASSWORD`。安装依赖使用 `pip install -r requirements-relay.txt`。管理机关闭或无法访问 GitHub 时，路由器不会因此获得即时远端补源能力；因此这仍不是纯路由器端的无人值守实现。
