# Fine-Clash

聚合公共免费源，自动生成唯一四端兼容订阅。

当前仓库发布地址（终端保持使用既有的固定地址，不因本次改动更换）：

https://cdn.jsdelivr.net/gh/fine-df/Fine-clash@1/live_clash.yaml

备用原始地址：

https://raw.githubusercontent.com/fine-df/Fine-clash/refs/heads/main/live_clash.yaml

## 自动运行结构

- `build_final.py`：聚合公共免费源和持久源池；来源数量不足时自动发现补充来源；随后逐个候选节点执行五项服务准入检测。只有全部通过的节点才进入发布文件。缺失或过期的本地健康快照按“未知”处理，不会被误当作健康证据。
- `.github/workflows/update.yml`：GitHub Actions 云端每小时运行一次。完成测试、节点质量门控、配置校验后才发布；发布后清理 CDN 缓存并核验固定订阅地址。
- `china_health.py`：可选的一次性路由器侧五项服务诊断脚本，不是后台守护进程，不要求常驻 PC；不在 GitHub Actions 核心构建链路中运行。
- `_fine_sync.sh`：路由器端订阅下载与配置校验脚本。路由器继续使用当前已经配置的 ShellCrash 订阅更新周期；本次不改动路由器现有更新设置。

**运行不依赖任何常开 PC、管理机或家中服务器。** 源搜索、节点五项检查、订阅构建和发布都在 GitHub Actions 云端完成。`china_health.py` 只是可选的手动诊断工具，不属于必须运行的链路。

## 路由器 Token 的运行差异

当前默认采用无 Token 模式：GitHub Actions 按小时在云端自动构建和发布；路由器按现有周期拉取固定订阅地址。路由器不会向 GitHub 发起重建命令，也不需要保存 GitHub Token。

若以后选择在路由器保存细粒度 GitHub Token，可另行启用路由器本地故障监测，由路由器在当前出口不满足五项服务要求时主动 dispatch 云端重建任务。这样可以缩短等待下一轮云端定时构建的时间，但需要增加路由器端监测任务，并安全保存带有目标仓库 Actions 写权限的 Token。Token 不会提高节点质量，也不参与本地测速。

无论是否使用 Token，都不需要 PC 常开。无 Token 模式的恢复速度受 GitHub 定时任务执行时间和路由器现有订阅拉取周期共同影响；GitHub 定时任务并非实时触发。

## 订阅契约（四端兼容红线）

- 平面 `proxies:` 列表，无 `proxy-providers`、无 `GEOSITE`，节点名纯 ASCII。
- 组：`Fine`（AUTO + DIRECT + 全量节点，默认 AUTO）+ `AUTO`（隐藏 url-test，上限 96 —— Shadowrocket 蜂窝更新兼容）。
- 类型白名单 vmess/vless/trojan/ss，字段白名单清洗；Reality 只保留 public-key。
- 分流：WPS / 小米 / 微信 / 局域网 / 国内域名直连；YouTube / Play / Gemini / X / GitHub 走 Fine；`GEOIP,CN,DIRECT`；`MATCH,Fine` 兜底；jsdelivr 直连保证节点全挂时终端仍能拉订阅自愈。

## 分流默认值

| 流量 | 出口 |
|---|---|
| 中国大陆 IP / 局域网 | DIRECT |
| WPS / 金山文档、小米系、微信系 | DIRECT |
| YouTube / Play / Gemini / X / GitHub | Fine |
| 其他所有流量 | Fine（默认 AUTO 自动测速） |

`Fine` 内可手动固定节点；`store-selected` 保证更新时保留手工选择。

## 五项服务质量硬门槛

正式订阅的节点必须逐个通过以下五项检测，少一项都不得进入发布文件：

| 服务 | 探测地址 | 准入标准 |
|---|---|---|
| Gemini | `https://gemini.google.com/` | HTTP 200–399 |
| Google Play | `https://play.google.com/` | HTTP 200–399 |
| YouTube | `https://www.youtube.com/generate_204` | HTTP 200–399 |
| X | `https://x.com/` | HTTP 200–399 |
| GitHub 仓库 | `https://github.com/git/git` | HTTP 200–399 |

GitHub Actions 云端使用 Mihomo 对每个候选节点逐项探测；节点必须五项全通过。结果缺失、探测器异常或只通过部分服务，一律不准入。无节点通过时本轮构建失败，保留上一份订阅，不以低质量节点凑数。

需要明确：云端准入检测是在 GitHub Actions runner 的出口网络完成，不能保证同一节点在中国境内、特定运营商下也能访问全部服务。路由器端 AUTO 仍按当前配置每 300 秒用 YouTube generate_204 做本地延迟选优；这是速度排序，不等同于在路由器本地重新执行五项完整服务验证。公开免费节点不保证长期可用。

## 故障恢复边界

无 Token 模式下，云端定时任务负责持续更新候选节点池和发布质量合格的订阅；路由器继续按现有周期拉取。若当前所有节点同时失效，路由器不会即时通知 GitHub，需等待下一轮云端构建及下一次路由器拉取。不得把 CI 成功等同于路由器实际恢复成功；真实恢复还需在路由器端验证。
