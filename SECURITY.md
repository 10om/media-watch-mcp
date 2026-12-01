# Security and privacy

Media Watch stores research records and optionally retained content locally. Treat the SQLite database, media vault, collector configuration, and browser profiles as private data. Never commit credentials, cookies, tokens, personal configuration, or real user exports.

The stdio server is intended for a trusted local MCP client. Streamable HTTP binds to loopback; do not expose it directly to an untrusted network. Use authenticated transport and a reviewed reverse proxy for remote access.

Report suspected security vulnerabilities privately to the repository maintainer rather than publishing exploit details. Include the affected version and a minimal reproduction without real credentials or private platform data.
