# Platform coverage and data boundaries

[简体中文](PLATFORMS.zh-CN.md)

Capabilities describe adapter behavior in this release; actual access depends on configuration, source availability, account state, API terms, and upstream changes. A listed capability is not a promise of full-site coverage.

| Source | Discovery / monitoring | Evidence and media | Setup and limitations |
|---|---|---|---|
| Bilibili | Keyword search; creator video window; known-post detail; topic, creator, and indexed-thread monitoring | Post fields, sampled comments/danmaku where supported, captions/media references; optional retained media, audio windows and local transcription | External MediaCrawler runtime and saved session may be required. Search returns capped samples; no guarantee of all matching videos or comments. |
| Xiaohongshu | Keyword search; creator note window; direct note URL | Note fields, limited root-comment sample on selected paths, image/video references and optional media retention | External MediaCrawler. Direct links can require current access parameters; the service does not retain them for scheduled comment monitoring. |
| Douyin | Keyword search; creator works; known-post detail | Post fields, sampled comments and available media; optional local audio/visual processing | External MediaCrawler and authorized session may be required. Source limits and fields vary. |
| Kuaishou | Keyword search; creator works; known-post detail | Post fields, sampled comments and available media | External MediaCrawler. No claim of full comments or all search results. |
| Weibo | Keyword search; creator timeline; known-post detail | Text/long text, sampled comments and available media references; optional local processing | External MediaCrawler. Search and thread windows are bounded. |
| Baidu Tieba | Keyword search; author-post window; known-post detail | Thread text and sampled replies | External MediaCrawler. Media is not automatically downloaded. |
| Zhihu | Keyword search; creator answers; known URL detail | Answer/article/video page text and sampled comments where exposed | External MediaCrawler. Date sorting and thread availability depend on the current upstream adapter. |
| Reddit | Public community Atom sample and monitor; optional official cross-community API search and topic monitor | Post metadata/text; no API comment fetching in this release | Atom follows community feeds. Supply an authorized OAuth access token and User-Agent. Automatic token refresh is not implemented. |
| YouTube | Official Data API search; configured channel RSS feed; video comment sampling and thread monitor | Video metadata, comments, captions when separately provided/imported, media references; local audio processing for authorized local files | API key and quota apply. Search snippets are not transcript. No promise of arbitrary video download. |
| AMap | Official place search | Place name, address and provider fields | A Web Service API key is required. Dianping reviews are not supported. |
| X / other unlisted sites | No automatic collector | X accepts imported excerpts already read in a browser; other sites may supply a public feed or JSON input | Sign-in does not enable automated search, creator tracking, or comment monitoring. |
| RSS/Atom | Poll a configured HTTPS feed; monitor new entries | Text, dates, links, enclosures and recognized media references | Only public feeds the operator may access. Embedded media are references unless separately retained. |
| Local JSON / platform exports | One-shot import or scheduled local file polling | Fields present in the input | Import does not fetch additional data. Inputs must be lawfully obtained and sanitized. |
| Agent-Reach result | Import selected schema-v1 result envelopes already produced elsewhere | Text, links, image references, sampled comments | Compatibility import only. Does not launch Agent-Reach or share browser/account budgets. |
| browser-use / Ego / Playwright | Optional agent-controlled manual page reading | Only what the page visibly exposes and the agent records | Not an adapter, scheduler, or shared-budget collector. Stop on refusal, verification, or rate limits; do not use to bypass a paused adapter. |

## Additional source coverage

| Area | Available routes | Dedicated connectors pending |
|---|---|---|
| Overseas communities and creators | Import observed X posts and comments in Ego. Import excerpts from accessible public pages. | Native search or monitoring for Telegram, Discord, LinkedIn, Facebook, Instagram, Threads, TikTok, Bluesky, Mastodon and Lemon8. |
| Technology and startups | Poll releases from selected public GitHub repositories and the Hacker News front-page RSS feed. | GitHub repository and issue search, HN archive search, Product Hunt, V2EX, SegmentFault, Juejin, DEV, Lobsters, Indie Hackers, Starter Story and YC. |
| Media, independent authors and podcasts | Subscribe to available RSS/Atom feeds. Import observed excerpts from public WeChat articles. | Dedicated search for Google News, Toutiao, Douban, Xueqiu, finance and tech news outlets, Substack or Medium. WeChat account tracking is pending. |
| Local businesses, products and reviews | Find places with AMap. Import observed excerpts from accessible product and review pages. | Xianyu, Dianping, Meituan, ecommerce sites, complaint sites, app stores and review sites such as G2. |
| Jobs and hiring | Import observed excerpts from accessible job listings. | BOSS, Zhaopin, 51job, Liepin, LinkedIn Jobs, Indeed, Glassdoor and Maimai. |

Government sites, announcements and procurement sources are out of scope.
Feed coverage depends on the publisher. Call `get_capabilities()` to identify
the tools and configuration visible to the current connection.

## Evidence sections

The index can hold title, body, transcript/captions, image text, visual observations, comments, danmaku, and platform fields as separate evidence sections. A section only exists when an enabled adapter, imported file, or explicit local media task produced it. A title or cover is not evidence of spoken content. OCR and visual description are observations, not a substitute for opening the original media.

## Status and completeness

Tools return source status, observed counts, limits, and gap reasons when known. `ok` means the source operation succeeded within its bounded scope, not that a platform was exhaustively searched. `partial`, `rate_limited`, `cooldown`, `login_required`, `not_configured`, or failure states must be preserved in the agent's report. No-results on one query is not evidence that no relevant content exists.

A writable local MCP can import visible page excerpts via
`import_browser_observations` (for example `browser="ego"` followed by
`search(sources=["ego-xhs"], …)`). No browser account is transferred. See
[setup](SETUP.md#using-a-browser-you-are-already-signed-into).
