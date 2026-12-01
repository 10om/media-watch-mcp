# 快速入门

[English](QUICKSTART.md) · [文档目录](README.md#中文)

## 安装并验证本地索引

准备 Python 3.10 或更高版本。计划安装可选的 MediaCrawler 采集端时建议用 Python 3.11 或 3.12。

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
```

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

安装 GitHub 发布包，然后运行虚构示例：

```bash
python -m pip install https://github.com/10om/media-watch-mcp/releases/download/v0.9.3/media_watch_mcp-0.9.3-py3-none-any.whl
media_watch init --index-only
media_watch demo
media_watch query 咖啡 --source media-watch-demo
```

不需要克隆源码。安装完成后，三条 `media_watch` 命令均可离线运行。示例明确标记为虚构，重复导入不会产生重复快照。若希望为演示使用独立数据目录，每条命令（含配置生成）都在子命令前加 `--home PATH`。

## 连接客户端

运行 `media_watch mcp-config`，把生成的 `mcpServers` 条目合并进现有配置。Hermes 运行 `media_watch mcp-config --client hermes`，把输出中的 `media_watch` 条目合并到 `mcp_servers` 下。输出采用 YAML 也能读取的 JSON 写法；合并条目即可，不要覆盖整个客户端配置。重启客户端后，可让 Agent：**「在 Media Watch 搜咖啡，给我虚构样例的正文引用。」**

如果客户端通过表单配置 stdio，把输出的 `command` 和 `args` 各项填进去。复用原数据库时在 `mcp-config` 前指定 `--db /path/to/index.sqlite3`，有旧采集配置时可在子命令后传 `--collector-config PATH`。

## 启用真实来源

- GitHub 发布和公开 Feed：从[源码发布包](https://github.com/10om/media-watch-mcp/releases/tag/v0.9.3)获取示例，按[公开信息源指南](OPEN-SOURCES.zh-CN.md)轮询。
- 官方 API：通过 `media_watch config set youtube`、`reddit` 或 `amap` 写入相应凭据。用 `media_watch doctor --index-only` 检查本地状态，可加 `--validate-key PROVIDER` 做一次受控探测。
- 支持的国内平台：运行 `media_watch init`、`media_watch doctor`，再用 `media_watch login PLATFORM` 登录、`media_watch healthcheck PLATFORM` 验证。[运维指南](SETUP.zh-CN.md)列出了浏览器条件和采集端许可。

只配置你需要的来源。核心 MCP 不依赖可选采集端或 Skill。想给 Agent 加工作指引，可从源码包把 [Skill 文件夹](../skills/media-watch)复制到客户端支持的目录，保留 `references/`。
