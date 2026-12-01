# Quickstart

[简体中文](QUICKSTART.zh-CN.md) · [Documentation](README.md)

## Install and check the local index

Create and activate an environment with Python 3.10 or newer. Use Python 3.11 or 3.12 if you plan to install the optional MediaCrawler runtime.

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

Then install the GitHub release and try a fictional sample:

```bash
python -m pip install https://github.com/10om/media-watch-mcp/releases/download/v0.9.3/media_watch_mcp-0.9.3-py3-none-any.whl
media_watch init --index-only
media_watch demo
media_watch query coffee --source media-watch-demo
```

This requires no Git checkout. After installation, these three commands work offline. The sample is labeled fictional and can be ingested repeatedly without creating duplicate revisions. To keep it separate, pass `--home PATH` before the subcommand on every command, including config generation.

## Connect a client

Run `media_watch mcp-config`. Merge the generated `mcpServers` entry into your client's config. For Hermes, run `media_watch mcp-config --client hermes` and merge the generated `media_watch` entry under `mcp_servers`. The Hermes output uses JSON syntax, which YAML also accepts; merge the entry rather than replacing the whole file. The generated entry pins the interpreter and database paths. Restart the client afterward. Ask it: **“Search Media Watch for coffee. Show the fictional result and cite its body evidence.”**

For clients with a stdio command form instead of a config file, copy the generated `command` and each element of `args` into the form. To reuse an older index, specify `--db /path/to/index.sqlite3` before `mcp-config`; optionally add `--collector-config PATH` after it.

## Add real sources

- Public releases and feeds: get the sample config from [the source archive](https://github.com/10om/media-watch-mcp/releases/tag/v0.9.3), then follow [the public source guide](OPEN-SOURCES.md).
- Official APIs: use `media_watch config set youtube`, `reddit` or `amap` with your credentials. Run `media_watch doctor --index-only` for local readiness, or add `--validate-key PROVIDER` to make one guarded probe.
- Supported domestic platforms: run `media_watch init`, `media_watch doctor`, then `media_watch login PLATFORM` and `media_watch healthcheck PLATFORM`. Follow [setup and operations](SETUP.md) for browser prerequisites and the managed collector license.

Configure only sources you need. The core MCP works without the optional collector or Skill. For agent guidance, copy the [Skill folder](../skills/media-watch) from the source archive into a directory supported by your client; keep the `references/` folder.
