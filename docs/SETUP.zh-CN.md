# 安装、验收与运行

[English](SETUP.md)

只想先安装并连接 Agent，可按[快速入门](QUICKSTART.zh-CN.md)操作，无需源码、浏览器或密钥。

| 能力 | Windows 10/11 | macOS | Linux |
|---|---|---|---|
| Python 包、SQLite、stdio MCP | 已实现并配置 Windows CI | 本机验证 | 已配置 Linux CI |
| 采集进程与锁 | Win32 共享 / 独占锁、Job Object 管理进程树 | POSIX 文件锁和进程组 | POSIX 文件锁和进程组 |
| IANA 时区 | 安装包引入 `tzdata` | 系统时区库 | 系统时区库；缺少时补 `tzdata` |
| 打开登录窗口 | 需要交互桌面 | 需要用户图形会话 | 需要 X11 / Wayland 用户会话 |
| 登录后自启 | 当前用户计划任务 | LaunchAgent | 用户级 systemd |

Windows 的安装、真实扫码与入库以及「裸 Windows 11 的 30 分钟目标」需要
单独验收，不能用 CI 或 macOS 测试代替。换机器或操作系统后重新登录；
浏览器登录目录不可跨机器或系统复用。

## 用发布包安装

托管采集器建议使用 Python 3.11 或 3.12。仅本地索引与 MCP 可使用
Python 3.10。Windows 上使用 MediaCrawler 需要安装 Node.js。请以运行
Media Watch 的 Windows 用户确认 `node --version` 能执行。更新 PATH 后重启进程。
在已激活的虚拟环境中，从发布源码目录运行
`python -m pip install .`，或者通过 `python -m pip install <wheel>`
安装打包好的 wheel。

```text
media_watch init
media_watch doctor
media_watch login xhs
media_watch healthcheck xhs
media_watch mcp-config
media_watch service install
media_watch service status
```

`init` 从 MediaCrawler 官方仓库下载固定版本并校验压缩包，为采集端单独安装
Python 环境及 Playwright Chromium。使用采集端前请接受 MediaCrawler 自己的许可；
本项目不打包该源码，不修改上游配置，不覆盖已有自定义采集配置。只用本地索引时，
运行 `init --index-only`，不下载任何采集组件。Linux 如果缺浏览器系统库，
按 [Playwright 文档](https://playwright.dev/python/docs/browsers#install-system-dependencies)
在采集环境安装对应依赖。

数据默认位于 Windows 的 `%LOCALAPPDATA%\media-watch`、macOS 的
`~/Library/Application Support/media-watch` 或 Linux 的
`${XDG_DATA_HOME:-~/.local/share}/media-watch`。可设置 `MEDIA_WATCH_HOME`，
或在子命令前用 `--home PATH` 放到其他磁盘。旧部署继续使用原有
`--db` 和 `--collector-config` 即可；工作目录已有旧版
`.state/media.sqlite3` 时，裸 `serve` 仍优先使用它。勿提交数据目录或浏览器资料。

- **诊断：**`doctor` 默认不访问社媒平台。它启动 Chromium 检查空白页。
  `checks.sources` 与 MCP 的 `list_collectors.source_readiness` 区分未配置、
  缺少会话、当前暂停以及可尝试但未验证，并分别列出功能。端口显示占用时先查看
  `service status` 或指定另一个端口。
  Windows 上，`checks.collector_runtime` 会验证采集器能否通过 PyExecJS 运行 Node.js。
  通过计划任务打开登录窗口时，请选择「只在用户登录时运行」。
- **登录：**在窗口完成该平台的正常扫码和验证；登录有效时，后续采集复用
  同一个目录。失败按 `reason`、`next_action` 处理，CLI 会报告平台暂停或冷却。
- **入库探测：**`healthcheck xhs` 默认搜一次「图书馆」确认有结果入库。
  `healthcheck youtube` 和 `healthcheck reddit` 检查搜索入库；
  `healthcheck amap` 仅检查地点查询。用 `--query` 指定测试词，或用
  `--offline` 只检查本地配置。有响应但无样本时报告 `unverified_empty`。
  探测受同一套请求预算和间隔约束，首次登录后可能需要等返回的
  `retry_after_seconds`。HTTPX 默认预算为 18，预算耗尽保留可用结果，不自动提上限。
- **本机扫码页：**运行 `media_watch login-web`，打开
  `http://127.0.0.1:18893/`。「网页扫码」会在采集机的桌面会话打开登录窗口。
  账号服务无桌面时，改用无窗口 Chromium。运行服务的账号需要能运行 Chromium
  并读写登录资料。二维码由平台提供，只存内存。
  平台要求在登录页完成手动验证时，在采集机的桌面会话里使用「打开窗口」或
  `media_watch login PLATFORM`，沿用同一采集配置。页面会显示失败原因和剩余等待时间。
  请保持账号管理端口仅本机可用。
- **密钥：**`media_watch config set youtube`（也可用 `amap` 或 `reddit`）
  在终端隐藏输入，Windows 用当前用户 DPAPI，Unix 用仅用户可读写的本地文件。
  环境变量优先。`doctor --validate-key youtube` 主动验证单个 API，会消耗正常额度。
  修改后重启 MCP；用 `config remove PROVIDER` 移除。
- **接入 Agent：**`media_watch mcp-config` 输出常见客户端的 stdio JSON 配置，
  固定 Python、数据目录和数据库路径。自定义采集配置可传 `--collector-config`。
  输出不含密钥。仅使用 API 时可从 `init --index-only` 开始。
- **现场检索：**`start_research` 默认只查索引。Agent 可指定平台与
  `api_search_sources`，或设置 `use_configured_sources=true` 搜索已配置的
  MediaCrawler、Reddit 社区 Feed 及 YouTube/Reddit 官方搜索来源。
  调用者可传 `api_search_sources=[]` 从本次作业排除 API 搜索。
- **查询和导出：**`media_watch query "望京" --limit 10` 从本地索引输出 JSON。
- **自启：**`service install` 注册当前用户的只读 MCP，自带服务日志轮转；
  默认地址为 `http://127.0.0.1:8000/mcp`。注册成功后还要检查端口是否真正起来。
  写操作由 stdio MCP 提供；已注册的研究监控可由运行中的本机 HTTP 服务、stdio
  或 `research-worker [CONFIG]` 执行。公开源 poller、扫码页和 SSH 隧道是独立进程。

## 复用已经登录的 Ego

在 Agent 里同时配置 Ego 和本地可写 MCP。Agent 用 Ego 读取已登录会话里正常
可见的页面，然后用 `import_browser_observations` 提交 `browser="ego"`、
平台代号（比如 `xhs`）、原帖直链和实际读到的摘录。之后按
`sources=["ego-xhs"]` 检索。这条路径不需要再登录 MediaCrawler。
MCP 不启动 Ego、不交换 Cookie，也不替 Agent 定时浏览。平台暂停或拒绝访问时，
应记录缺口；不能切换浏览器继续请求。

## 远端只读接入

在 Media Watch 主机开 SSH 反向隧道，让转发口只绑定在远端回环地址：

```bash
ssh -N -o ExitOnForwardFailure=yes -R 127.0.0.1:18892:127.0.0.1:8000 operator@relay.example
```

在中转机访问 `http://127.0.0.1:18892/mcp`。若必须用 HTTPS 反代，
给访问配置鉴权和 TLS，再按 [英文 nginx 示例](SETUP.md#remote-mcp-loopback-tunnel)
传递本地监听地址对应的 Host：`127.0.0.1:8000`。收到 421，先检查代理设置的
Host 和端口；保留服务端的 Host/Origin 校验。扫码页仅限本机使用。

### 开启远端采集

HTTP 默认只读。给 MCP 服务进程配置 `MEDIA_WATCH_QUEUE_TOKEN` 后，客户端需
在每次请求中发送 `Authorization: Bearer TOKEN`。可用
`python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成密钥。
服务仍绑定回环地址。若使用 HTTPS 反代，请转发 Bearer 请求头，并给此路径使用
独立配置。HTTP Basic 与 Bearer 共用同一个请求头。

远端 Agent 可用 `queue_collect(platform="bili", query="…")` 提交一个样本，
再用 `get_research(job_id=…)` 读结果、等待原因和缺口。后台采集复用本机配置和
限速。YouTube 和 Reddit 使用已配置的官方凭据。配好高德 Key 后，鉴权模式也提供
`search_amap_places`。删除、导入与写标签仍由本机 stdio 或 CLI 处理。

### 查看索引与回填标签

用 `media_watch --db PATH data-web` 启动只读数据控制台，然后访问
`http://127.0.0.1:18894/`。数据库路径与 MCP 保持一致。升级后先正常启动 MCP
或查询一次，让应用迁移数据库。

```bash
media_watch --db PATH tag-backfill export usefulness-v1 your-model
media_watch --db PATH tag-backfill apply usefulness-v1 your-model --file assessments.json
```

导出结果里的 `next_before` 可传给下一页的 `--before`。让外部模型输出 JSON
数组，每批最多 20 条，包含 `item_ref`、`content_hash`、`relevance` 和
`value`。两个评分都用 `low`、`medium` 或 `high`。从 `results` 查看每条的
写入结果。遇到 `stale_content` 重新导出、重新判定即可。新增的 Agent 评分计入
`MEDIA_WATCH_TAG_DAILY_LIMIT`。

账号页会显示旧资料状态和简短的本机启动诊断。已标明来自其他操作系统的资料会被
移开并保留。无标记的旧资料会显示来源未知。贴吧没有可读取的二维码时，请用其
正常桌面窗口登录。
