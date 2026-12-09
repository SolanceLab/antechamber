The Antechamber recall service serves MCP over HTTP at `POST /mcp`. Its tools are `recall`, `search_store` and `open_item`.

Install the command once with `uv tool install git+https://github.com/SolanceLab/antechamber@v2.0.4` (or prefix `antechamber` below with `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.4`).

Mount it with `[service] extensions = ["mcp_http:register"]`. The service listens on 127.0.0.1. Every request sends `Authorization: Bearer <room key>`, the key `antechamber connect` made for that app, and the agent's badge in `X-Antechamber-Badge`. The shared MCP key and channel keys are retired and refused. Whether a room sees private User info entries is its private switch. [User info settings](../docs/settings.md#user-info)

You don't type an address or a key. `antechamber connect` saves the engine's address, the app's room key and its badges in the system keychain, and the plugin reads them from there.
