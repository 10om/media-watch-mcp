# 公开信息源的用法

## 搜索

用 `start_research` 将问题拆成两到四个不同角度，提供多个短检索词。计划默认只查索引；实时搜索只选有用的已配置来源。查看 `get_research` 的作业状态、角度证据、质量计数和来源缺口。如果样本多为广告或搬运，改查别名、地区、产品文档、实测和反例，不照抄热度排序。

需要补网页时，复用 Host 已有的网页搜索与浏览器。实际看到原文后，才用 `import_web_observations` 提交 HTTPS 原文、标题、实际摘录和可选的发布时间、PDF 页码。检索摘要只当线索。用 `search(sources=["open-web"], ...)` 和 `get_evidence` 回查。这个工具不自己访问网页，只读客户端也不能导入。

## 跟踪

已知平台侧账号或讨论用 `create_creator_monitor` / `create_thread_monitor`，跨来源关键词用有支持的 `create_topic_monitor`；保存 `get_monitor_events` 游标。本人动态与他人提及各自建条件；同名不自动关联。

已配置的 GitHub Releases 和 RSS 由本地 `media_watch poll CONFIG` 刷新。先看 `list_sources` 确认有过成功样本，再通过 `put_watch(source=…,all_items=true)` 或关键词订阅读 `get_updates`。GitHub 一轮最多 10 个发布，HN 官方 RSS 是首页条目。已有 changedetection.io 监控可把可引用的文本差异整理成网页摘录输入；当前没有内置 webhook 接收器或动态一键监控任意网页。

## 热点发现

先调用 `discover_activity(rubric=…)` 查同一主题标注版本下的两个等长采样窗。未聚类条目可用 `list_untagged` 取证，`put_tags` 填同一版本的 `story_cluster`、相关性和价值；确有依据时标记转载或广告。工具排除已标记推广、转载与能识别的完全重复。相似改写仍需核验，域名数不等于独立作者数。

返回的是索引内首次观察的增长候选；旧内容补录、站点恢复及采样量变化会影响结果，先核对 `published_at` 和来源状态。没有聚类或采样太少时，可以从最近样本提出待查主题，不能报告不存在热点。发现反复抱怨时，再找明确问价、独立报价或实际交易记录，区分需求信号与付费证据。
