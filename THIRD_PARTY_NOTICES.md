# Third-party notices / 第三方声明

Media Watch is an independent project. It does not bundle [MediaCrawler](https://github.com/NanmiCoder/MediaCrawler) or copy
Agent-Reach source code. The importer accepts selected Agent-Reach JSON output
formats only. Each component retains its own license; verify current upstream
notices before redistribution.

| Component | Use in this project | License |
|---|---|---|
| MCP Python SDK (`mcp`) | MCP server and protocol | MIT |
| AnyIO | Async task and thread coordination | MIT |
| Pydantic | Input and data validation | MIT |
| Uvicorn | Optional Streamable HTTP transport | BSD-3-Clause |
| tzdata | IANA time zone data on Windows | Apache-2.0 |
| MediaCrawler | Optional separately installed adapter; not bundled | Non-Commercial Learning License 1.1 (upstream terms apply) |
| Agent-Reach | External JSON schema compatibility only; not bundled or executed | No code dependency; upstream license applies to that project |
| browser-use / Ego / Playwright | Optional tools controlled by the calling agent; not bundled or invoked by this server | Their respective licenses and platform terms apply |
| GitHub REST API / Hacker News RSS | Public integration and sample feed; no upstream implementation bundled | API, feed and respective content terms apply |
| RSSHub / changedetection.io / NewReleases | Optional independent services discussed in the source guide; not bundled | AGPL-3.0 / Apache-2.0 / vendor terms |

The direct dependency licenses are listed for attribution and orientation. Their
full license texts are distributed by the corresponding packages. Transitive
dependencies may have additional notices; package managers preserve those
notices when installing them.

## 中文

Media Watch 是独立项目，不打包 MediaCrawler，也不复制 Agent-Reach 源码。
导入器仅兼容部分 Agent-Reach JSON 输出格式。各组件仍受各自许可证约束；
再分发前请核对上游的最新声明。

| 组件 | 在本项目中的用途 | 许可证 |
|---|---|---|
| MCP Python SDK（`mcp`） | MCP 服务与协议 | MIT |
| AnyIO | 异步任务和线程协调 | MIT |
| Pydantic | 输入与数据校验 | MIT |
| Uvicorn | 可选 Streamable HTTP 传输 | BSD-3-Clause |
| tzdata | Windows 的 IANA 时区数据 | Apache-2.0 |
| MediaCrawler | 需单独安装的可选适配器；不随本项目分发 | 上游非商业学习许可证 1.1 |
| Agent-Reach | 仅兼容部分 JSON 结构；不打包或执行 | 无代码依赖；其项目适用自己的许可证 |
| browser-use / Ego / Playwright | 调用 Agent 可选使用的工具；本服务不打包或调用 | 分别遵循其许可证及平台条款 |
| GitHub REST API / Hacker News RSS | 对接公开 API 与示例 Feed；不打包上游实现 | 遵循各自 API、Feed 与内容条款 |
| RSSHub / changedetection.io / NewReleases | 文档推荐的可选独立服务；不打包 | AGPL-3.0 / Apache-2.0 / 服务条款 |

直接依赖的许可证信息用于说明和归属；完整文本由相应软件包提供。传递
依赖可能还有其他声明，安装器会保留相关包的声明。
