# Changelog

## 2.1.1 — 23 December 2026

- When embedding fails (the model is unreachable or returns the wrong size), files that have not changed are no longer written to the index again on every refresh. They stay searchable by words and get their vectors once embedding works.
- An unreachable model now logs one warning per refresh for each index, with the number of files and one example, instead of one per file.

## 2.1.0 — 10 December 2026

- **The reader.** Tap a shelf on the Rooms page to browse and search what is on it, and read one item at a time. Owner only, inside the Rooms page and its owner login; it reads only and stores nothing. Shelves with no listing are search only.
- **Open one chat message by its id.** The reader shows the conversation around it, with earlier and later paging. An add-on can teach the engine other message ids (`resolve_message` hook); an id nothing can open says the full message isn't in the reader yet. A `can-open` route lets a host ask first.

## 2.0.5 — 10 December 2026

- The Rooms page lists shelves by plain name, with the short shelf id kept small underneath and a one-line description where the shelf has one. A shelf may carry an optional `label` and `about`; the built-in shelves have them, and `GET /antechamber/rooms/shelves` returns them.

## 2.0.4 — 10 December 2026

- Recall honours shelves you name (`?shelves=` on the recall door, the MCP `search_store` tool): exactly those shelves are searched, and the answer says which. An unknown shelf, an empty list or a start date (`since`, not supported yet) is refused with a plain reason instead of quietly searching everything.
- A shelf can join the default search for named agents: give it `default_for_agents` (agent ids) and automatic recall from a room whose badge names that agent searches it too. Matching is by agent id, never by display name, so a room that only calls its agent by the same name does not get the shelf. Shelves can also see which room is asking (`ctx.room`).

## 2.0.3 — 9 December 2026

- On macOS, `antechamber connect` now waits until the old engine's background service has stopped before starting the new one. Before, an upgrade could be refused by macOS and leave the engine down until it was started by hand.
- A configured embedding size (`dims`) is now always asked of the model. At start the engine checks the size the model returns; a mismatch is reported in plain words instead of every item failing to index.
- When embedding fails for a shelf, `/health` and `antechamber engine status` say so and name the shelf, instead of reporting healthy while search falls back to words only.

## 2.0.2 — 9 December 2026

- Recall through an app (the MCP `recall` tool) is fast again. In a room that may not see private records, the sealed marker is now decided from the ranked answer: recall ranks once with private records included, and if one of them would have been among the answers it is left out and the room gets the one marker. The old second pass read every note on each question and took 10 to 75 seconds on a large vault; now about a second.
- A private record counts toward the marker only when it is hidden solely for being private and holds at least two words of the question; another agent's siloed record, an unreadable file or a refused read never counts. The random reply and the hourly limit are unchanged, and the visible answers are the same as before.

## 2.0.1 — 9 December 2026

- `antechamber connect` now respects `ANTECHAMBER_CONFIG`: when set, the settings file, `rooms.json`, `engine.json`, `connect.lock`, `engine-index`, `logs`, and `extensions` all live in that file's folder, and legacy upgrade detection reads only that folder.
- Added `antechamber connect --port N` (1–65535) to choose the local port for a new engine. If something other than this engine already answers on the chosen port (or default 8790), or if the same account already holds an owner credential or an installed service for another settings file, `connect` stops without changing anything (exit 4). An existing engine keeps its port and stops if given a differing `--port`.
- With `ANTECHAMBER_CONFIG` unset, `connect` behaves exactly as 2.0.0, including restarting an engine that is not answering; the 1.5.0 upgrade guard still protects an older engine on its port.

## 2.0.0 — 8 December 2026

- **One engine per computer.** Run `antechamber connect claude-code` (or `codex`, or `antigravity`) once in a terminal. The first run starts a background engine and makes that app's key; each later app adds only its own key. Nothing to paste.
- **Rooms and agents.** Each app setup on each computer is a room with its own key. Agents get ids from the engine, so a room that types a name gets a new agent with an empty journal, never someone else's.
- **One read rule for every path.** Shelves are shared unless you mark one siloed; you can let one agent read another's siloed records. An agent's own journal opens in every room that carries it. Private facts reach only rooms whose private switch is on.
- **A sealed marker.** A room without private access may see that something private matched, never what it says or its topic. The marker is randomized and limited per hour, so guessing is slow and unreliable.
- **The Rooms page** lists apps, agents and shelves: cancel a key, set a shelf siloed, make a one-time code for a second computer (15 minutes).
- **Your folders from a terminal:** `antechamber store look`, `store add`, `store list`, `store remove`, and `antechamber engine status`.
- **Antigravity plugin**, beside Claude Code and Codex.
- **Scriptorium on the same engine:** `connect <app> --plugin scriptorium` adds Scriptorium's journal and people tools to the one engine, with the same key.
- **The first install looks for an embedder** in Ollama and says plainly when search works by words only.
- **Upgrading from 1.5.0:** run `connect` once; it moves your install over and keeps your notes (see `docs/updating.md`). The shared key, channel keys and the per-session engine are retired.
- Limits: reaching the engine from claude.ai or a phone (tunnel or cloud) comes later. On one computer under one user account, a program with shell access can read the files directly. Agents that share one app setup share one key and can speak as each other.

## 1.5.0 — 5 December 2026

- A **User info** shelf: it reads the notebook about you that Scriptorium 2.1.0 writes (`[[adapters.user_info]]`, see `docs/settings.md`). Each fact and each starting-page section is one item, ranked like everything else, with no reserved place.
- One key per channel (`[mcp.channel_keys]`): the channel comes from the key the caller holds, never from a name it sends. A local stdio server takes its channel from `ANTECHAMBER_CHANNEL`.
- Private sections stay out of the rooms you exclude: a channel listed on Scriptorium's **You** page, or a caller with no verified channel, gets no private fact, no private starting-page section, and none of the chat lines a private fact quotes, in recall, store search and item opening. A removed private fact keeps its chat line hidden. Changes apply on the next request.
- Limits: the same thing said in an uncited message or another store can still appear. The User info shelf searches by words, not meaning.

## 1.4.2 — 2 December 2026

- Fixed a crash on import on native Windows: the index no longer requires `fcntl`, and uses a Windows file lock for refreshes there. The rest of Antechamber is still untested on Windows.
- The package and marketplace version numbers, left at 1.3.0, now match the plugin's.
- Thanks to Lady Viper & Piper for catching and reporting both while testing Antechamber with Hermes.

## 1.4.1 — 23 November 2026

Docs: What you need lists work-map as an optional source for the `workmap` store, next to vault-map and Graphify.

## 1.4.0

- The shelf that reads [Scriptorium](https://github.com/SolanceLab/scriptorium)'s chat notes is now called `chatnotes` (`[[adapters.chatnotes]]`). The old name `memories` still works; a config with both is refused so nothing is read twice.
- The README opens with the line between the two: Scriptorium writes, Antechamber finds and writes nothing.
- Score page: real token counts beside every text size, counted with Anthropic's token counter on the text the answering model received. The notes results name the instructions measured (October 2026) and say plainly that notes help at equal text is not proven.

## 1.3.0

- Added the `workmap` shelf: decisions, pipeline items, tasks and ships from work-map, searched by keyword.

## 1.2.1

- **The plugin no longer crashes when a service settings file exists.** 1.2.0 read `~/.config/antechamber/config.toml` for the plugin too, so a person who also runs the HTTP service (whose settings name extra modules under `[shelves] adapters` and `[service] extensions`) got `ModuleNotFoundError` at start.
- The plugin now keeps its own settings file, `~/.config/antechamber/plugin.toml`, so a service `config.toml` is never read or overwritten by it. `ANTECHAMBER_CONFIG` still wins when you set it. A `config.toml` that 1.2.0's setup wrote (it starts with the line "# Written by Antechamber setup_stores.") is still used when there is no `plugin.toml`, so an upgrade keeps your stores.
- The plugin ignores service-only settings (`[shelves] adapters`, `[service] extensions`): it never imports them and prints one line to stderr saying so. The HTTP service is unchanged.
- `setup_stores` replaces a settings file only if it wrote it; any other existing file is left untouched.
- `antechamber-mcp --help` prints a short usage and exits without starting the engine.
- New test `engine/test_installed_entry.py` installs the package into a clean virtual environment and runs the installed `antechamber-mcp`; the stranger test now keeps a service settings file in its home.

## 1.2.0

- **Plug and play.** Installing the plugin in Claude Code or Codex is enough: the app starts Antechamber itself (MCP over stdio, run with `uvx`), so there is no service to start, no key and no port. The only prerequisite is `uv`.
- **First-run setup.** With no stores configured, `recall` says so and the new `setup_stores` tool lets the assistant ask which folders to search, write the settings file (mode 0600) and load them at once. The tool works only until stores exist: once the settings name stores, `setup_stores` and `look_for_stores` leave the tool list and a call is refused, so the assistant cannot repoint Antechamber. Later changes are made by editing the settings file. A settings file with no stores yet may be replaced (a `.bak` copy is kept).
- **Folder rules.** Setup and `look_for_stores` accept only folders inside your home folder (or `ANTECHAMBER_HOME_ROOT`), after following links. They refuse the home folder itself and private folders such as `.ssh`, `.gnupg`, `.aws`, `.config`, `Library/Keychains` and `Library/Application Support`.
- `pip`/`uvx` packaging: `antechamber-mcp` console script.
- The HTTP service and the remote door are unchanged; claude.ai cannot run local programs, so it keeps using the remote door.

## 1.1.0

- **Use it from claude.ai or ChatGPT.** An opt-in remote door: behind a Cloudflare Tunnel and a Cloudflare Access sign-in (Managed OAuth), Antechamber answers `POST /mcp` on one named host, only with a valid sign-in pass whose signature it checks itself. Off unless `[remote]` is set; local use is unchanged. README: "Use it from claude.ai or ChatGPT". Tested with claude.ai and the ChatGPT desktop app.
- **Two more tools:** `search_store` (search one connected store) and `open_item` (one item's full text, from notes, chats, memories or a vault).
- **A code-map store:** the `codemap` adapter reads a Graphify `graph.json`, so one question can find functions and files beside your notes.
- **Codex plugin:** the plugin now carries Codex's own files, and this repo works as a Codex plugin marketplace.
- Tests no longer read your own settings file.

## 1.0.0

First public release: the recall engine, the public adapters (notes, chats, memories, vault-map, search service, pgvector), the local recall service with its MCP endpoint, and the Claude Code plugin. A new Claude Code session says in one line when a newer plugin is out (at most once a day, sends nothing about you, off with `PLUGIN_UPDATE_CHECK=0`); the README Updates section has the auto-update steps.
