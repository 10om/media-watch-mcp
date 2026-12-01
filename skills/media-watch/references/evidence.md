# Verifying source evidence / 核验证据

- `get_item` and `get_evidence`: cite the actual snapshot, section and passage. A sampled view is partial. Use `get_discussion(creator_only=true)` for verified creator replies in an indexed discussion. `search_sampled_comments` does not search anyone's complete platform comment history.
- `get_media_manifest`: distinguish references, retained files, and processed evidence. For a retained audio/video file, request a bounded `extract_media_audio` excerpt; write back ASR with `attach_captions`, the original asset ID, and the returned window offset. `preview_media_samples` checks selected frames. Cite original media time. A title, cover, or single frame cannot stand in for spoken content or the full sequence.
- `read_attached_document` reads a local attachment excerpt or PDF page. To cite an externally read public page without copying the file, use `import_web_observations` with software-visible text and a page number if applicable.
- 同一说法的转载不算新增证据。核验金额时区分挂牌、问价、声称成交与有据可查的支付。用 `search_trade_signals` 找候选，必要时用 `compare_trade_windows` 看样本变化；记下币种、规格、时间窗和缺失日期。
- Windows or cross-platform troubleshooting and actual platform capabilities are in the product setup and coverage guides, not inferred from missing search results.
