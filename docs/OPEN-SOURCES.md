# Public information sources by task

[简体中文](OPEN-SOURCES.zh-CN.md)

Use one evidence index to research a question, track a known source, or discover emerging topics. This rollout focuses on product, market, and community sources rather than government sites and records.

- **Research:** Use the host's search and browser/reader integrations to find and read company pages, pricing, product announcements, independent articles and PDFs. Send the observed text and original URL to writable MCP via `import_web_observations`. The server does not fetch submitted URLs or files. The indexed excerpts are partial evidence.
- **Track:** The local poller supports public GitHub Releases and native RSS/Atom, including the HN front-page feed. Run `media_watch poll examples/open-sources.json --once` to establish an initial sample, then keep `media_watch poll CONFIG` running separately. Use `put_watch` with an author, keyword, or `all_items=true` to read future indexed changes. The server does not launch this poller. Use a consistent data directory for all commands.
- **Discover:** Assign stable, versioned `story_cluster` labels via `put_tags`. `discover_activity` compares equal first-observed windows, collapses matching URLs/content, and excludes tagged promotion and reposts. It is a sample of the retained index, not a global trend feed. Check the actual publication date, sample coverage, and independent evidence.

Reuse [NewReleases](https://newreleases.io/) for release reminders, [RSSHub](https://docs.rsshub.app/) for individually verified feed routes, or [changedetection.io](https://github.com/dgtlmoon/changedetection.io) for selected page changes. Export an observed excerpt to the format in `examples/web-observations.json` and run `media_watch import-web-observations FILE`. There is no built-in webhook receiver. For public GitHub release targets, the config sets a minimum one-hour polling interval, with at most ten releases per poll. A 401/403/429 pauses this GitHub connector for the current database; review the provider response before running `resume-github-releases`.

The Skill documents each workflow separately. `get_source_routes` presents a compact guide for the installed MCP without changing its registered tools. HTTP defaults to read-only access. Authenticated mode exposes a limited collection queue. Importing captures requires the local stdio connection. Collection from retail, housing, local reviews, competitor app reviews or arbitrary social pages still depends on sources the agent may access; no new automated adapters are claimed for those sites.

### Source scope

The default index search and source list cover social posts. Sources with
another classification are available via explicit `sources` in search or
`include_non_social=true` in search and source listing. Use the latter to see
`source_kind` and `has_items` for excluded feeds. Declare `source_kind` in
each RSS or Atom poll target. A non-social target also needs
`allow_non_social: true` to make a request and ingest results. Known legacy
RSS and release records are reclassified during migration and kept in the
index. Restart searches that used a cursor from a previous release.
