The Antechamber recall service serves MCP over HTTP at `POST /mcp`. Its tools are `recall`, `search_store` and `open_item`.

Mount it with `[service] extensions = ["mcp_http:register"]`. The service listens on 127.0.0.1. Every request sends `Authorization: Bearer <room key>`, the key `antechamber connect` made for that app, and the agent's badge in `X-Antechamber-Badge`. The shared MCP key and channel keys are retired and refused. Whether a room sees private User info entries is its private switch. [User info settings](../docs/settings.md#user-info)

Address and key are the plugin's two settings (`plugin/.claude-plugin/plugin.json`).
