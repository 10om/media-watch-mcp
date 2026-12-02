# Media Watch MCP

**English** · [简体中文](README.zh-CN.md) · [Documentation](docs/README.md) · [Releases](https://github.com/10om/media-watch-mcp/releases)

Media Watch is a local-first MCP server for cross-platform research and monitoring. It gives an agent a searchable evidence library: find sources for a question, follow topics or creators over time, and cite what a post, comment, transcript, or document actually says.

## Get started

Install Python 3.10 or newer. Create and activate a virtual environment with [the quickstart](docs/QUICKSTART.md), then run:

```bash
python -m pip install https://github.com/10om/media-watch-mcp/releases/download/v0.9.6/media_watch_mcp-0.9.6-py3-none-any.whl
media_watch init --index-only
media_watch demo
media_watch mcp-config
```

Merge the generated `mcpServers` entry into your MCP client and restart it. For Hermes use `media_watch mcp-config --client hermes`. Ask your agent to search for “coffee” and return a quote from the fictional demo. This path needs no account, browser, API key, or live collection.

## What you can do

| Task | How it works |
|---|---|
| Research a question | Search the local index or run a persistent research job with configured sources. Import public excerpts read by your existing search or browser tools. |
| Follow changes | Monitor supported topics, creators, comment threads, GitHub releases, and public RSS/Atom feeds. Read new observations with a cursor. |
| Check what a source said | Read snapshot-backed text, comments, time-coded transcripts, image text, and selected media or document excerpts. Coverage is reported for each section. |
| Find emerging topics | Compare equal observation windows and group related indexed samples. Ranking and tags help surface useful evidence beyond popularity. |

**Optional sources.** GitHub releases and public RSS/Atom can run without keys. YouTube, Reddit search and AMap use official APIs with your credentials. Bilibili, Xiaohongshu, Douyin, Kuaishou, Weibo, Tieba and Zhihu use a separately installed MediaCrawler runtime; supported functions and sign-in requirements vary. Ego, browser-use and Agent-Reach can supply evidence to import; the MCP does not run those tools or share browser sessions. See [the source matrix](docs/PLATFORMS.md) and [public sources](docs/OPEN-SOURCES.md).

Search results are samples. The server reports missing coverage and respects source limits. Windows compatibility and CI are included; the clean Windows live login and collection flow has not passed end-to-end acceptance.

| Runtime | Windows 10/11 | macOS | Linux |
|---|---|---|---|
| Local collector and MCP service | Native Python, Node.js for MediaCrawler, per-user Task Scheduler | Native Python, per-user launchd | Native Python, systemd user service |
| Visible QR login | Signed-in desktop session | Signed-in desktop session | Graphical session |
| Locks, process cleanup and time zones | LockFileEx, Job Objects, bundled tzdata dependency | flock, process groups, system time zones | flock, process groups, system time zones |

HTTP defaults to read-only. With a Bearer token an agent can queue collection and request timed speech from a retained or locally supplied audio/video file. Files and browser sessions stay on the collector host. See [HTTP and media setup](docs/SETUP.md#authenticated-collection).

## Documentation

- [Quickstart](docs/QUICKSTART.md): wheel installation, demo, and MCP client settings.
- [Setup and operations](docs/SETUP.md): credentials, login, diagnostics, services, and authenticated remote collection.
- [Agent Skill](skills/media-watch/SKILL.md): task guidance for search, tracking, and discovery, with references loaded only as needed.
- [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)

[License](LICENSE): publicly available source for non-commercial learning, teaching, and research. This is not an OSI-approved open-source license.
