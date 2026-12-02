# Changelog

## 0.9.6

- Let authenticated HTTP clients queue a bounded comment sample or timed transcript for a specific indexed item. Keep files, manual caption imports and labels local.
- Distinguish retained media, observed direct playback, browser blob playback, explicit download restrictions and unknown playback. Preserve multiple transcript windows on the same timeline.
- Show restored Windows collector variables and Node.js readiness. Detect and isolate marked profiles from another operating system before launch.
- Accept `media_watch collect TARGET` with the managed configuration and keep the existing two-argument form.

## 0.9.5

- Show API providers, feed sources and evidence imports on the bilingual account page.
- Add `get_capabilities` to report the current MCP connection's tools and offline source readiness.
- Document how Hermes can use Ego to read a page and store attributable excerpts through stdio.

## 0.9.4

- Add a bilingual, read-only index console and CLI tag backfill.
- Separate social posts from opt-in reference sources in research and search.
- Add an authenticated HTTP collection queue for configured sources.
- Add frame-aware Tieba QR lookup, browser profile isolation, and safe setup diagnostics.

## 0.9.3

- Fix web QR login in services without a graphical desktop. The login window
  still runs in an interactive session.
- Preserve Windows variables required by the collector and diagnose a missing
  Node.js runtime from the collector's own environment.
- Improve the local accounts page with responsive platform cards, login
  progress, account actions, and retry delays.
- Report missing QR images, scan timeouts, manual verification, and
  unsuccessful session checks separately.

## 0.9.2

- Use consistent relative filenames in collector diagnostics on Windows and POSIX.
- Close the temporary SQLite connection used by the legacy database migration test.

## 0.9.1

- Added a wheel-only offline demo and generated Hermes and standard MCP client
  configurations with absolute interpreter and data paths.
- Reorganized the bilingual documentation around installation, source coverage,
  operations, and the optional task-based Agent Skill.

## 0.9.0

- Added public web excerpt import with revision history and document-page citations.
- Added public GitHub release polling and a reusable HN/RSS sample pack.
- Added on-demand task routes, source-wide index subscriptions, and a bounded
  discovery view over labeled first-observation windows.
- Split the bilingual Agent Skill into small task references.

## 0.8.1

- Research using configured sources now includes configured YouTube and Reddit
  search APIs, even without a MediaCrawler installation. Index-only remains the
  default; callers can explicitly exclude API search.
- Added offline source readiness to doctor and MCP, guarded API health probes,
  and portable stdio client configuration output without credentials.
- Documented per-platform capability limits, including Reddit token handling
  and the distinction between Ego observation import and scheduled collection.

## 0.8.0

- Added Windows file leases, subprocess tree cleanup and time zone data.
- Added managed initialization, offline diagnostics, guarded ingestion probes,
  verified local login, and per-user MCP autostart.
- Added a separate local-only QR login page with cancellation and profile logout.
- Added query provenance, separate publication time and duration fields, and
  versioned relevance/value labels with human overrides.
- Added a writable MCP import for visible Ego, browser-use, and Playwright
  observations. Browser sessions stay in their original browsers.
- Added bilingual onboarding and deployment guides, source boundaries, and
  third-party notices.
