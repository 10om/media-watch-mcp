# Public web, feeds, and releases

## Search

Split a research question into a few distinct angles with short queries. By default `start_research` reads the index. Select relevant configured sources for live evidence. Inspect quality, coverage and followups with `get_research`; look for first-hand accounts, original product documents and counterexamples instead of taking the top-ranked posts.

For web coverage outside the configured collectors, use the host's search and reading tools. Submit actual excerpts with `import_web_observations`: original HTTPS URL, title, excerpt, and the PDF page or publication date if known. A search snippet is a lead, not an observed page. Search the `open-web` source and use `get_evidence` to cite it. Media Watch does not fetch these submitted URLs.

## Tracking

Use the native topic, creator, or thread monitor when supported. Separate a verified profile's updates from third-party mentions. Save the cursor from `get_monitor_events`. For configured RSS or GitHub release sources, the local `media_watch poll CONFIG` process refreshes the index. Check `list_sources`, establish the first sample, then use `put_watch` with an author, keyword or `all_items=true`; read `get_updates`. GitHub samples up to ten releases, and HN RSS is a front-page window. External changedetection.io snapshots can be submitted as observations; there is no built-in receiver for incoming webhooks.

## Discovery

Use `discover_activity(rubric=…)` to compare equal first-observed windows. For unclustered samples, inspect `list_untagged` and assign stable `story_cluster` labels with `put_tags`. The tool excludes tagged ads and reposts and collapses identifiable exact matches. Check publication time, access gaps and independent authors manually before treating sample growth as an emerging platform trend. Follow up demand leads with actual asking prices, buyer requests and verifiable purchase evidence.
