# Settings

[← back to the README](../README.md)

The service reads one settings file: `~/.config/antechamber/config.toml` (the plugin uses `plugin.toml` beside it), or wherever `$ANTECHAMBER_CONFIG` points. Start from [antechamber.example.toml](../antechamber.example.toml).

| Section | What it sets |
|---|---|
| `[service]` | `port` (default 8790); `extensions = ["mcp_http:register"]` mounts the MCP endpoint |
| `[mcp]` | `key`: legacy bearer key for POST /mcp, also read from `ANTECHAMBER_MCP_KEY` |
| `[mcp.channel_keys]` | maps a server environment variable holding a bearer key to its channel name |
| `[embedder]` | `backend` (`ollama` or `openai`), `url`, `model`, `dims`; `api_key_env` names an environment variable, never the key |
| `[index]` | `dir` for the local search indexes; `refresh_minutes` (default 15) |
| `[recall]` | `extra_seat_shelves`, `extra_seats` (default 3): reserved seats, below |
| `[[adapters.*]]` | one table per store: `user_info`, `notes`, `chats`, `chatnotes`, `vaultmap`, `codemap`, `workmap`, `service`, `pgvector` (`codemap` reads a code map written by [Graphify](https://github.com/Graphify-Labs/graphify) with `graphify extract <dir> --code-only`: `graph = "path/to/graph.json"`; `workmap` reads the decisions, pipeline items, tasks and ships that [work-map](https://github.com/SolanceLab/work-map) indexes: `work_map = "path/to/work_map.py"`, `config = "path/to/work-map.json"`, optional `work_map_sha256`) |

Each adapter's file in `engine/adapters/` documents its full table. Ids are lower-case letters, digits, `-` or `_`, and never change once chosen.

**Reserved seats for a vault.** A vault's notes can be crowded out of the top results by chat lines. Give them their own seats:

```toml
[recall]
extra_seat_shelves = ["vault"]   # the id of your [[adapters.vaultmap]]
extra_seats = 3
```

Measured on our notes: vault notes in the final results went from 0 to 7 of 24 on a fresh question set, with no loss on 72 other questions.

### Chat notes

Use `[[adapters.chatnotes]]` for a folder of chat notes such as those written by [Scriptorium](https://github.com/SolanceLab/scriptorium). Existing `[[adapters.memories]]` tables work as an alias. Use one spelling per config and keep the existing store `id` when switching. The `[[adapters.notes]]` adapter still reads Markdown and text folders.

### User info

Point the shelf at the folder containing Scriptorium's `you.json`:

```toml
[[adapters.user_info]]
id = "user-info"
name = "User info"
folder = "~/chatnotes"
```

Recall ranks each fact and each non-empty starting-page section alongside the other shelves. Facts include the original quote, date, and source. The shelf uses a local word index, refreshed on the usual schedule. The notebook supplies current visibility on every request, including when it changes between refreshes.

For legacy channel-based setups, give each HTTP channel its own bearer key. Put the keys in the server environment and map their variable names to the same channel names you use on Scriptorium's **You** page:

```toml
[mcp.channel_keys]
ANTECHAMBER_DESKTOP_KEY = "desktop"
ANTECHAMBER_GROUP_KEY = "group"
```

The client sends its assigned key in the `Authorization: Bearer` header. Keep channel keys distinct from one another and from the shared MCP key. The shared key and Cloudflare Access alone give no channel identity. For local stdio, set `ANTECHAMBER_CHANNEL` in the server's trusted launch environment to the assigned channel name. Tool arguments and channel-name headers have no effect on identity.

Each fact carries its own `private` flag (private by default until switched to Public), and only rooms listed under **Allowed rooms** (`allowed_channels`, empty by default) on Scriptorium's **You** page see private facts. Any unlisted room, or a caller without a verified channel, sees only public facts and starting-page sections. Private facts' cited message IDs, including recorded aliases, are also hidden from the built-in chat and chat-notes adapters for unlisted rooms. The filter covers chat windows and whole-conversation opens. A missing or unreadable configured notebook temporarily hides results from those adapters because their private citations cannot be checked. The same information can still appear in an uncited message or another store.

For rooms registered with the engine, **Allowed rooms** controls access to private facts and their cited chat records. In rooms without private access, a search or recall may show a sealed marker. While the indexed and live content stays the same, identical asks agree until the room reaches its hourly limit. Every search or recall counts, including repeats and searches with no matches. The default is 10 per room in a rolling hour. Set `sealed_probes_per_hour` under `[rooms]` to change it. Past the limit, no marker appears. Every word of the question, including words that match nothing, changes which way the marker leans, so a fixed question cannot be reused to test one private guess after another; someone who rewords a question many times can still estimate an answer, which is what the hourly limit slows down.

Rooms with private access always see the actual results and have no marker limit. In rooms without private access, a direct read by ID answers “not found” for both private and missing IDs.
