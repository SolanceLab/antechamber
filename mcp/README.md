The Antechamber recall service serves MCP over HTTP at `POST /mcp`. Its tools are `recall`, `search_store` and `open_item`.

Mount it with `[service] extensions = ["mcp_http:register"]`. The service listens on 127.0.0.1. Local requests send `Authorization: Bearer <key>` using a channel key or the shared MCP key (`ANTECHAMBER_MCP_KEY` or `[mcp] key`). Configure channel keys to use private User info entries. [User info settings](../docs/settings.md#user-info)

Address and key are the plugin's two settings (`plugin/.claude-plugin/plugin.json`).
