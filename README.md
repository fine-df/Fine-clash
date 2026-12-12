# Fine-Clash

唯一对外订阅地址：

https://cdn.jsdelivr.net/gh/fine-df/Fine-clash@1/live_clash.yaml

备用原始地址：

https://raw.githubusercontent.com/fine-df/Fine-clash/refs/heads/main/live_clash.yaml

## 默认分流与手动控制

默认运行模式是 Mihomo `rule`：

| 流量 | 出口 |
|---|---|
| 中国大陆 IP / 局域网 | DIRECT |
| WPS / 金山文档 | DIRECT |
| 小米系、微信系服务 | DIRECT |
| 其他所有流量 | Fine |

- `Fine`：唯一主操作组。
- `AUTO`：Fine 内部隐藏的自动测速子组，选择 `Fine -> AUTO` 时自动测速选优。
- `DIRECT`：直接加入 Fine，选择 `Fine -> DIRECT` 时强制直连。
- Fine 内的具体节点：需要时可人工固定某个节点。
- 节点按来源跨源交织抽样，覆盖整个节点池；不再使用长期不刷新的静态优先节点名单。节点可用性由客户端本地 url-test 决定。

核心原则：

- Fine 是唯一代理节点池；除表中明确列出的直连流量外，其余流量默认走 Fine。
- `GEOIP,CN,DIRECT` 用于中国大陆 IP 直连；`MATCH,Fine` 是最终兜底规则。
- WPS / 金山文档、小米系、微信系域名直连。
- Fine 节点来自 GitHub 公开源发现与验证链。
- 不再维护第二个最终订阅文件；旧 `fine_final.yaml` 已退出生产链路。
- 订阅按 Mihomo / Clash.Meta 兼容语法设计，避免平台专用网卡名、固定 routing-mark 等设置。

## 自动更新

订阅通过递增的 SemVer 发布标签维护，终端固定使用 `@1` 主版本范围。每次新版本发布后，CI 会清理该范围的 CDN 缓存，并核验固定订阅 URL 与精确版本标签均返回本次构建版本；不会再把可变 `@main` 分支地址作为终端生产订阅源。

GitHub Actions 每 3 小时重新发现、验证 Fine 节点并生成 `live_clash.yaml`。只有最终配置通过结构校验和 Mihomo 配置测试后才发布；失败时保留上一份可用订阅。

路由器同步也只认同一个 `live_clash.yaml` 地址。


## 源健康快照的有效期与边界

`source_health.json` 是由中国侧外部诊断生成的测量快照，并非 GitHub Actions 在构建时自动测得。生成器只接受带时区的 `as_of` 时间戳，且快照年龄不超过 36 小时；缺失、格式错误或过期的快照一律视为“未知”，不得把未测量来源计入健康来源数量。测量值为 0 的来源会在聚合前整体排除；未测量来源仍会进入后续五项服务筛选，但不会计入健康来源数量，并会触发来源补充搜索。

这项机制能防止旧快照冒充当前健康状态，**不能自行生成新的中国侧测量结果**。要实现中国侧健康数据完全自动刷新，仍需有一个定期运行并更新此文件的中国侧诊断任务。

## 服务质量门槛

发布前，GitHub Actions 使用仓库内下载的 Mihomo 核心，经候选节点的代理出口执行服务探测。门槛由 `SERVICE_CHECKS` 单一配置驱动：当前仅要求 Google（`https://www.google.com/generate_204`）一项通过即可进入正式订阅；无节点通过则本轮构建失败并保留上一份订阅。加严门槛只需在 `SERVICE_CHECKS` 增加服务项，无需改代码。

中国侧真实可达性由 `china_health.py` 用同一个 Google 目标实测并写入 `source_health.json`，CI 只读不写。

服务域名规则在中国大陆 GEOIP 直连规则之前，明确走 Fine：Gemini / Google API、Google Play、YouTube、X 和 GitHub。订阅文件仍是唯一的平面 Clash YAML，原订阅 URL 不变。路由器同步脚本会拒绝缺少这些服务路由规则的旧结构。

终端 AUTO 仍由客户端本地 url-test 选择，间隔维持 300 秒；测速目标为 Google 的 generate_204，与发布门槛及中国侧实测保持一致。

**边界说明：** 五项发布门槛是在 GitHub Actions runner 的出口网络环境中测试。节点在该环境通过，不构成对所有终端地区、运营商、账号状态或平台风控的绝对保证；终端本地 AUTO 负责按当前网络复测和选优。公开免费节点也无法保证长期可用。
