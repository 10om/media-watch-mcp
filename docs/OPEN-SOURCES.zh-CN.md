# 跨平台信息源：按任务接入

[English](OPEN-SOURCES.md)

Media Watch 将主动搜索、持续跟踪和热点候选放进同一个证据索引。首批来源围绕产品、市场和社区。政府网站、政府公告、公共采购和政府统计不在本次支持范围内。

| 场景 | 优先来源 | 当前接法 |
|---|---|---|
| 给一个问题，找可引用的事实 | 企业官网、价格与更新页、独立报道、公开文章或 PDF | 复用 Agent 已有网页搜索、Ego 或公开正文阅读服务；实际摘录可用 `import_web_observations` 入库。无需引入新的搜索供应商。 |
| 跟库、品牌、竞品或行业作者更新 | GitHub Releases、Hacker News、产品博客、独立博客、Newsletter、播客 | GitHub 用公开 Releases API；其他有原生 Feed 就用 RSS/Atom。HN 官方 RSS 是首页窗口。微信公众号在此批只支持 Agent 已读的公开直链摘录。 |
| 跟报价、体验和需求 | 公开价格页、产品 Issues、社区与商家样本 | 当前可导入可访问页面，按需筛选交易信号。闲鱼、贝壳、点评、G2、应用商店评论暂无原生自动适配器。 |
| 发现正在变多的新问题 | 已入库的跨来源样本 | Agent 按版本写 `story_cluster`，`discover_activity` 比较首次观察窗口。系统显示最近未聚类样本供追查，不能从未配置的来源自行找热点。 |

经过对照： [NewReleases](https://newreleases.io/) 已擅长跨代码托管站及包注册表的版本提醒；只需提醒可直接使用。需要和证据索引关联时用内置 GitHub 或原生 Feed。[RSSHub](https://docs.rsshub.app/) 适合对有维护的单条路由供给 RSS。[changedetection.io](https://github.com/dgtlmoon/changedetection.io) 可复用固定公开页面的文本或字段差异；把结果整理成 `examples/web-observations.json` 的结构后本地导入，暂无自动 webhook 接收。[Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html) 和 [eBay Browse](https://developer.ebay.com/develop/api/buy/browse_api) 是后续候选，前者按企业职位板，后者需要应用 token、返回挂牌而非成交。未集成或购买这些服务。

```text
media_watch init --index-only
media_watch poll examples/open-sources.json --once
media_watch import-web-observations examples/web-observations.json
media_watch mcp-config
```

命令保持同一个 `--home` 或 `--db`。样例网页摘录是虚构数据。去掉 `--once` 后，独立 poller 按本地配置持续运行；stdio 或远端 HTTP 服务本身不会启动这个公开源 poller。第一次成功轮询建立基线后，再用 `put_watch` 从该来源订阅整个样本流或按关键词与作者筛选。GitHub 每个目标至少间隔一小时，单次最多十个发布；401、403、429 会暂停当前库的 GitHub 发布采集，复核后显式 `resume-github-releases`。收到限流时不切换采集路径继续请求。

Agent 的 Skill 是任务入口，各场景参考页按需读取；`get_source_routes` 是 MCP 内的精简路由表。它不会下载代码、动态安装扩展或修改工具列表。HTTP 默认只读。启用鉴权后可发起限定范围的采集任务，导入网页证据请使用本机 stdio。可写 MCP 的 `import_web_observations` 只保存传入的公开摘录，不访问用户提交的任意 URL、不执行页面代码、不下载附件，也不把摘录标为全文。

### 来源范围

索引检索和来源清单默认面向社媒帖子。查询其他来源时，可显式传入 `sources`，
也可在搜索和来源清单中设置 `include_non_social=true`。清单会显示来源类型
`source_kind` 及是否实际入库 `has_items`。RSS 或 Atom 轮询项需声明
`source_kind`。非社媒轮询再加 `allow_non_social: true` 才会发请求并入库。
迁移会标记可识别的旧订阅及发布记录并保留数据。旧版本的查询游标需要重新生成。
