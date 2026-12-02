# Media Watch MCP

[English](README.md) · **简体中文** · [文档](docs/README.md#中文) · [发布版本](https://github.com/10om/media-watch-mcp/releases)

Media Watch 是一个本地优先的跨平台信息获取与发现系统。它给 Agent 提供可搜索的证据库：围绕问题找信息、持续跟踪关键词或账号，并能引用帖子、评论、口播或文档的原文。

## 快速开始

准备 Python 3.10 或更高版本，按[快速入门](docs/QUICKSTART.zh-CN.md)创建并激活虚拟环境，再运行：

```bash
python -m pip install https://github.com/10om/media-watch-mcp/releases/download/v0.9.6/media_watch_mcp-0.9.6-py3-none-any.whl
media_watch init --index-only
media_watch demo
media_watch mcp-config
```

把生成的 `mcpServers` 条目合并进客户端配置并重启。Hermes 使用 `media_watch mcp-config --client hermes`。让 Agent 搜「咖啡」并引用虚构示例中的一句原文，即可验证连接。这个流程不需要账号、浏览器或 API 密钥。

## 可以做什么

| 场景 | 用法 |
|---|---|
| 临时研究一个问题 | 查现有索引，或用已配置的来源跑后台研究任务。也可导入 Agent 通过已有搜索工具查到的公开原文摘录。 |
| 持续跟踪变化 | 按来源能力跟踪关键词、博主、评论线程、GitHub 发布和公开 RSS/Atom，用游标读取增量。 |
| 核实原帖到底讲了什么 | 查可引用的快照、评论、带时间戳的转写、图片文字和选取的媒体或文档片段。各证据区分别报告覆盖情况。 |
| 发现新话题和需求 | 比较相同长度的观察窗口，归并相关样本。排序和标签帮助发现不靠热度进入榜单的有用证据。 |

**按需启用来源。** GitHub Releases 和公开 RSS/Atom 不需要密钥。YouTube、Reddit 搜索和高德使用官方 API 与用户凭据。B 站、小红书、抖音、快手、微博、贴吧、知乎走独立安装的 MediaCrawler，平台功能与登录条件不同。Ego、browser-use 和 Agent-Reach 可供 Agent 补充证据，MCP 不直接运行这些工具或共享登录态。见[平台矩阵](docs/PLATFORMS.zh-CN.md)和[公开信息源](docs/OPEN-SOURCES.zh-CN.md)。

检索提供有限样本。服务会说明覆盖缺口，也遵守来源限制。已提供 Windows 兼容代码和 CI，裸 Windows 的真实登录和采集尚未通过端到端验收。

| 运行能力 | Windows 10/11 | macOS | Linux |
|---|---|---|---|
| 本机采集与 MCP 服务 | 原生 Python，MediaCrawler 依赖 Node.js，用户计划任务自启 | 原生 Python，用户 launchd 自启 | 原生 Python，systemd 用户服务自启 |
| 可见窗口扫码 | 已登录的桌面会话 | 已登录的桌面会话 | 图形桌面会话 |
| 文件锁、进程清理、时区 | LockFileEx、Job Object、tzdata 依赖 | flock、进程组、系统时区 | flock、进程组、系统时区 |

HTTP 默认只读。配置 Bearer 后，Agent 可以排队采集，并从已留存或本机授权导入的音视频获取带时间戳的口播。媒体文件和浏览器登录态保留在采集机器。见[部署与使用](docs/SETUP.zh-CN.md)。

## 文档入口

- [快速入门](docs/QUICKSTART.zh-CN.md)：安装、离线样例、连接 MCP 客户端。
- [安装运维](docs/SETUP.zh-CN.md)：凭据、登录、诊断、自启和远端采集。
- [Agent Skill](skills/media-watch/SKILL.zh-CN.md)：按搜索、跟踪、发现的任务选工具和参考文档。
- [贡献指南](CONTRIBUTING.md) · [版本记录](CHANGELOG.md) · [第三方声明](THIRD_PARTY_NOTICES.md)

[许可证](LICENSE)：源码公开，可用于非商业学习、教学和研究，不属于 OSI 批准的开源许可证。
