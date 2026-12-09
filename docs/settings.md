# Settings

[← back to the README](../README.md)

The engine started by `connect` reads `~/.config/antechamber/engine.toml` (or wherever `$ANTECHAMBER_CONFIG` points; if you run the HTTP service by hand without `connect`, its default file is `~/.config/antechamber/config.toml`). Start from [antechamber.example.toml](../antechamber.example.toml) if you write one yourself. To run the `antechamber` commands below on a clean machine, install the command once with `uv tool install git+https://github.com/SolanceLab/antechamber@v2.0.3` (or prefix each command with `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3`).

## Managing stores in `engine.toml`

Add, inspect, list, and remove searchable folders with owner commands (local computer only; your owner credential is checked against `rooms.json`). `store add` and `store remove` update `~/.config/antechamber/engine.toml` and reload the running engine right away:

```
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber store look ~/notes
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber store add notes ~/notes --name "My notes"
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber store add chats ~/exports/claude --format claude
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber store list
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber store remove <id>
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber engine status
```

`store add` accepts `notes`, `chats` (`--format claude` or `chatgpt`), `chatnotes` (alias `memories`), and `vault` (Obsidian vault containing `.obsidian`). Only folders inside your home folder are accepted — never the home folder itself or private folders such as `.ssh`, `.config`, or `Library/Keychains`. Hand edits to `engine.toml` are kept until you run `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber uninstall`.

## Running a second engine beside another

The background service label and keychain service name are currently shared per OS user account, so running a second engine beside an existing one requires a separate OS user account (with its own keychain and service manager). On that account, point `ANTECHAMBER_CONFIG` at a settings file in its own folder and pass `--port` with a free port (1–65535):

```
ANTECHAMBER_CONFIG=~/second-engine/engine.toml uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.3 antechamber connect claude-code --port 8791
```

`connect` keeps `rooms.json`, `engine.json`, `connect.lock`, `engine-index`, `logs`, and `extensions` beside that settings file and leaves `~/.config/antechamber` untouched. If something else already answers on the chosen port (or on 8790 when `--port` is omitted), or if the same account already has an installed Antechamber service or owner credential, `connect` stops without changing anything. An existing engine keeps its port; pass the same `ANTECHAMBER_CONFIG` for later commands (`store`, `engine status`, `rooms`).

## Sections in `engine.toml`

| Section | What it sets |
|---|---|
| `[service]` | `port` (default 8790, local-only — do not point a tunnel at it; tunnels come in a later version on their own port); `extensions = ["mcp_http:register"]` mounts the MCP endpoint; `require_room_key` (default `true`) requires a room key on `GET /antechamber/recall` too |
| `[rooms]` | `path` for `rooms.json`; `sealed_probes_per_hour` (default 10) limits sealed markers per barred room in a rolling hour |
| `[mcp]` | retired: the shared `key` (and `ANTECHAMBER_MCP_KEY`) is refused; every caller uses a room key from `antechamber connect claude-code` (or `codex`, `antigravity`) |
| `[mcp.channel_keys]` | retired: channel keys are refused; `antechamber connect claude-code` turns each channel into a room on upgrade (see [Updating](updating.md)) |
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

Each fact carries its own `private` flag (private by default until switched to Public). Only a room whose private switch is on sees private facts (`antechamber room private <room> on`). The typed names in Scriptorium's **Allowed rooms** list (`allowed_channels`) grant nothing any more: when you upgrade from 1.5.0, running `antechamber connect claude-code` (or `codex`, `antigravity`) switches on only the rooms made from channels that list named, and shows the other names once as "from your old list, not connected". The shared key, channel keys, `ANTECHAMBER_CHANNEL` and a Cloudflare sign-in on its own are refused. Private facts' cited message IDs, including recorded aliases, are also hidden from the built-in chat and chat-notes adapters for rooms without private access. The filter covers chat windows and whole-conversation opens. A missing or unreadable configured notebook temporarily hides results from those adapters because their private citations cannot be checked. The same information can still appear in an uncited message or another store.

For rooms registered with the engine, **Allowed rooms** controls access to private facts and their cited chat records. In rooms without private access, a search or recall may show a sealed marker. While the indexed and live content stays the same, identical asks agree until the room reaches its hourly limit. Every search or recall counts, including repeats and searches with no matches. The default is 10 per room in a rolling hour. Set `sealed_probes_per_hour` under `[rooms]` to change it. Past the limit, no marker appears. Every word of the question, including words that match nothing, changes which way the marker leans, so a fixed question cannot be reused to test one private guess after another; someone who rewords a question many times can still estimate an answer, which is what the hourly limit slows down.

Rooms with private access always see the actual results and have no marker limit. In rooms without private access, a direct read by ID answers “not found” for both private and missing IDs.
