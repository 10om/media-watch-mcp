# Install, verify, and run Media Watch

[简体中文](SETUP.zh-CN.md)

For a first install without a Git checkout, browser, or key, use the [quickstart](QUICKSTART.md).

| Component | Windows 10/11 | macOS | Linux |
|---|---|---|---|
| Python package, SQLite, and stdio MCP | Supported code path; Windows CI configured | Tested locally | Linux CI configured |
| Collector lifecycle and locks | Win32 shared/exclusive locks and a Job Object | POSIX locks and process groups | POSIX locks and process groups |
| IANA time zones | Installed with the wheel via `tzdata` | System time zone database | System time zone database; install `tzdata` if missing |
| Login window | Interactive user desktop required | Graphical user session required | X11/Wayland user session required |
| Autostart | Per-user logon task | LaunchAgent | User systemd unit |

Native Windows installation, real social login/ingestion, and the 30-minute
Windows 11 target require a platform acceptance run. A CI result alone does
not validate a real login. Always sign in again when you move to another machine or OS;
browser profiles are not portable.

## Install from this release

Install Python 3.11 or 3.12 for the managed collector. Python 3.10 remains
supported for local indexing and the MCP server. On Windows, install Node.js
for the MediaCrawler adapter and ensure `node --version` works from the
account and environment that run Media Watch. Restart the process after
changing PATH. In an activated virtual
environment, run `python -m pip install .` from the release checkout, or install
its wheel with `python -m pip install <wheel>`.

```text
media_watch init
media_watch doctor
media_watch login xhs
media_watch healthcheck xhs
media_watch mcp-config
media_watch service install
media_watch service status
```

`init` downloads an integrity-checked, pinned MediaCrawler archive directly from
its own upstream and installs its dependencies and Playwright Chromium into a
separate environment. Run it if you accept MediaCrawler's own license. It does
not bundle that code and does not edit upstream configuration or replace an
existing custom collector configuration. Use `init --index-only` for an offline
setup without a collector. On Linux, browsers may require OS libraries:
follow [Playwright's platform dependency instructions](https://playwright.dev/python/docs/browsers#install-system-dependencies)
for the collector environment reported by `doctor`.

Managed data is stored in `%LOCALAPPDATA%\media-watch` on Windows,
`~/Library/Application Support/media-watch` on macOS, or
`${XDG_DATA_HOME:-~/.local/share}/media-watch` on Linux. Set
`MEDIA_WATCH_HOME` or pass `--home PATH` before the subcommand to put it on
another drive. Existing deployments can keep their `--db` and
`--collector-config`; they do not need to migrate their database. A bare
`serve` still uses an existing legacy `.state/media.sqlite3` in the working
directory when present. Do not commit your data directory or browser profiles.

- **Doctor:** Checks setup without touching any social platform by default.
  A Chromium smoke test opens a blank page. `checks.sources` and the MCP
  `list_collectors.source_readiness` distinguish missing setup, missing
  profiles, local pauses, and eligibility that still needs verification.
  An occupied port may be your
  existing listener; use `service status` or choose a different port.
  On Windows, `checks.collector_runtime` verifies that the collector can
  run Node.js via PyExecJS and reports its version and the expected environment
  variable names. The collector gets a limited environment with Windows
  defaults restored when possible. To open a visible login window from a
  scheduled task, run the task only when the Windows user is signed in.
- **Login:** Finish normal sign-in in the Playwright window. The session is
  reused on later collections while the platform accepts it. Keep each
  `browser_data/` profile on its original operating system. If the login or
  browser fails, follow `reason` and `next_action`. When there is an active
  refusal, cooldown, or request limit the CLI returns it.
- **Health check:** `healthcheck xhs` runs one guarded search for “图书馆”
  and checks for an indexed sample. `healthcheck youtube` and
  `healthcheck reddit` check API ingestion; `healthcheck amap` verifies a
  place lookup only. Pass `--query` for another phrase or `--offline` for
  local checks only. A successful response with no sample is `unverified_empty`.
  The live probe has the same budget and
  minimum interval as normal searches: honor any `retry_after_seconds` from
  a preceding login. A probe cannot establish full-site coverage. The default
  HTTPX budget is 18; a budget-limited run remains a partial result and the
  product does not automatically raise the cap.
- **Local accounts page:** Run `media_watch login-web` and open
  `http://127.0.0.1:18893/` on the collector host. **Web QR** can use a
  visible window in an interactive session and starts Chromium without a window
  when the account service has no desktop. The service account needs access to
  Chromium and the browser profiles. The platform must provide a usable QR.
  If it asks for interaction on the login page, use
  **Open window** or `media_watch login PLATFORM` in the collector's graphical
  session, with the same collector configuration. The page shows failures
  and retry delays. QR images are memory only. Keep the local account port
  out of SSH forwards and reverse proxies.
- **Keys:** `media_watch config set youtube` (or `amap`, `reddit`) asks
  for keys without putting them in shell history. It stores them locally
  (Windows DPAPI under the current user; on Unix an owner-only local file).
  Environment variables take precedence. `doctor --validate-key youtube`
  actively tests one provider, using the normal API budget. Restart the
  MCP when you change keys. Use `config remove PROVIDER` to remove them.
- **Agent setup:** `media_watch mcp-config` prints common stdio client JSON
  with absolute executable, data and database paths. Use `--collector-config`
  to pin a custom collector file. The output contains no secrets. For API-only
  installations, start with `init --index-only`.
- **Live research:** `start_research` uses only the index by default. Choose
  relevant platforms and `api_search_sources`, or use
  `use_configured_sources=true` for configured MediaCrawler, Reddit feeds, and
  YouTube/Reddit search APIs. Set `api_search_sources=[]` to exclude API search.
- **Query/export:** `media_watch query "望京" --limit 10` emits JSON from
  the local index without making requests.
- **Service:** Installs a per-user read-only Streamable HTTP MCP endpoint at
  `http://127.0.0.1:8000/mcp`. Set `--port` consistently and verify the
  listener separately from registration. The service rotates its local log.
  Saved research monitors run under the local HTTP or stdio server or
  `research-worker [CONFIG]`; HTTP clients cannot trigger new collection.
  The public-source poller, account page and SSH tunnel are separate processes.

## Checking which tools Hermes can use

Run `media_watch login-web` and visit
`http://127.0.0.1:18893/#source-capabilities`. The account panel handles
MediaCrawler sign-ins. Sources and capabilities shows official API
configuration, feed polling and evidence imports.

Generate a local stdio entry on the Media Watch host. Use absolute paths
for the existing index and collector configuration. The collector option
is optional for API, feed and import workflows.

```text
media_watch --db PATH mcp-config --client hermes --collector-config CONFIG
```

Merge the generated entry into Hermes and restart the session. Ask Hermes
to call `get_capabilities()`. Its `tool_names` matches the server's MCP
`tools/list` for this connection. `available_source_tools` gives the source
tools exposed in that mode. Check the tools Hermes loaded as well if the
client filters tools. Use `media_watch healthcheck PROVIDER` to validate a
configured API and `media_watch poll CONFIG` to run the separate feed poller.

## Using a browser you are already signed into

Give the agent access to the Ego tool and a local writable stdio MCP.
The agent opens the original page in Ego's desktop session, reads the
visible content, and passes the observed excerpt to MCP. A Hermes host in
WSL or on another machine needs an execution path to the desktop Ego
session in addition to the Media Watch connection.

For an X post, call `import_browser_observations` with
`{"browser":"ego","platform":"x","observations":[{"url":"https://x.com/demo/status/123","body":"An observed quotation"}]}`.
Replace the demo URL and text with the original link and observed quotation.
Optional fields include `query`, `published_at` when visible, and
`comments` containing `{"text":"…","url":"…"}`. The comment URL is optional.

For a public web page such as a WeChat article, call `import_web_observations`
with `{"origin":"ego","observations":[{"url":"https://example.org/ferry","kind":"article","title":"Page title","excerpt":"An observed quotation"}]}`.
Search by `sources=["ego-x"]` or `sources=["open-web"]` respectively. Pass
the match's `item_ref` and `snapshot_ref` to `get_evidence(section="body")`
or `get_evidence(section="comments")` and cite the original URL. The
coverage of imported excerpts is `sampled`.

To inspect a page with the Ego CLI, replace the example address with the
original public page. Use the snapshot to locate the content to import.

```bash
ego-browser nodejs <<'EOF'
const task = await taskSpace("Read original source");
const page = task.page("p1");
await page.goto("https://example.org/");
console.log(await page.snapshot());
EOF
```

Ego and MediaCrawler keep independent login sessions. Browser imports
are one-time observations. Scheduled collection uses the supported native
or feed sources. Stop the lane on upstream refusal, verification or rate
limits. HTTP clients can read the imported index. Import through local stdio.

## Remote MCP: loopback tunnel

Expose the read-only MCP endpoint privately. Example, run on the machine
hosting Media Watch:

```bash
ssh -N -o ExitOnForwardFailure=yes -R 127.0.0.1:18892:127.0.0.1:8000 operator@relay.example
```

The peer can use `http://127.0.0.1:18892/mcp` **on the relay**. If a proxy
fronts it, require authentication and TLS and pass the expected local Host
header. For example, in a protected nginx location:

```nginx
location /mcp {
    auth_basic "Media Watch";
    auth_basic_user_file /etc/nginx/media-watch.htpasswd;
    proxy_pass http://127.0.0.1:18892;
    proxy_http_version 1.1;
    proxy_set_header Host 127.0.0.1:8000;
    proxy_buffering off;
    proxy_read_timeout 120s;
}
```

A 421 usually means the incoming Host differs from the local MCP listener's
expected host and port. Fix the proxy Host; keep DNS rebinding and origin
checks on. Public proxies and tunneling of the login control page are outside
this setup.

### Authenticated collection

HTTP defaults to read-only. Set `MEDIA_WATCH_QUEUE_TOKEN` in the MCP server's
environment to open the authenticated queue. Generate a secret with
`python -c "import secrets; print(secrets.token_urlsafe(32))"` and configure
the MCP client to send it as `Authorization: Bearer TOKEN` on every request.
Keep the listener on loopback. If you use a TLS reverse proxy, forward the
Bearer header and use a location without HTTP Basic authentication. The same
header cannot carry both credentials.

Use `queue_collect(platform="bili", query="…")` to submit a single search
sample. Poll `get_research(job_id=…)` for results, delays and gaps. The worker
uses the local connector configuration and request budgets. YouTube and Reddit
use configured official API credentials. Authenticated HTTP also exposes
`search_amap_places` when an AMap key is configured. Deletion, imports, manual
caption writes and label writes use local stdio or the CLI. Check
`get_capabilities.tool_names` for the current connection.

### Request what a video actually said

1. Enable the platform for details and set local media retention. For Douyin,
   merge `"media":{"retain":true,"platforms":{"dy":["video"]}}` into
   `collector.json` and include `"dy"` in `detail_platforms`. Retention still
   requires a supported source, a valid local session where required, and a
   downloadable asset within the local media budget.
2. Install FFmpeg and FFprobe, then set `speech.model` and `speech.whisper`
   to absolute paths to local Whisper `.pt` weights and the Whisper executable.
3. Call `queue_item_evidence(item_ref=REF, comments=5, transcribe=true,
   start_seconds=0, seconds=45)`, then poll `get_research` using the returned
   job ID. Use `comments=0` to skip comments, or `transcribe=false` for
   comments alone. Read `get_evidence(item_ref=REF, section="transcript")`
   for timed cues and `get_item` for `coverage.transcript.ranges_ms`.

`get_media_manifest` reports `retained` separately from `playback`. The latter
reports observed direct playback, a browser blob (`mse_blob`), an explicit
author download restriction (`prohibited`), or `unknown` when evidence is
missing. Existing references are classified when observed again. Browser
streams require an authorized file supplied locally with `attach-file` for
transcription. The local host handles collection and processing. Authenticated
HTTP `extract_media_audio` returns the local asset ID and source time range.
Use `transcribe_media` with the retained original asset ID for a single
window, up to 60 seconds, without another platform request. `attach_captions`
is available on local stdio and as `media_watch attach-captions`.

### Browse the local index and score existing records

`media_watch --db PATH data-web` opens the read-only browser console at
`http://127.0.0.1:18894/`. Use the same database path as your MCP server.
After upgrading, open the index with MCP or run a regular query once to apply
schema migrations before using the viewer.

```bash
media_watch --db PATH tag-backfill export usefulness-v1 your-model
media_watch --db PATH tag-backfill apply usefulness-v1 your-model --file assessments.json
```

Pass `next_before` as `--before` to continue exporting. The model returns
a JSON array of up to 20 records, each containing `item_ref`, `content_hash`,
`relevance`, and `value` (`low`, `medium` or `high` for both labels).
Review `results` for per-item outcomes. Re-export and assess items marked
`stale_content`. Each new agent assessment counts against
`MEDIA_WATCH_TAG_DAILY_LIMIT`.

The account page lists profile status and reports short setup diagnostics.
Profiles with a recorded foreign operating system are moved aside before
launch. Older profiles without a marker show that their origin is unknown.
If Tieba has no readable QR element, use its normal desktop window to sign in.
