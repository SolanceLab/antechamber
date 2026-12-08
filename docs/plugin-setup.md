# Setting up the plugin

[← back to the README](../README.md)

Every app plugin (Claude Code, Codex, Antigravity) connects to **one shared Antechamber engine** on your computer. The first app you connect starts that engine in the background and writes `~/.config/antechamber/engine.toml`. Later apps reuse the same engine and mint only their own key in your OS keychain.

## 1. Connect your app

After installing the plugin, connect it once in a terminal:

```
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber connect claude-code
```

Use `codex` or `antigravity` in place of `claude-code` for those apps. On the first connect on a computer, Antechamber checks Ollama for an embedding model (or starts words-only), creates your owner credential and this app's room key in your keychain, and starts the background service (launchd on macOS, systemd user service on Linux).

To check whether the engine is running, its port, and its indexing state:

```
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber engine status
```

To manage connected rooms, agents, shelf siloing, and private access in your browser:

```
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber rooms
```

## 2. Add your own folders

Stores are managed by you from a terminal using owner commands (your assistant never edits `engine.toml`). Your folders stay on your computer.

First, inspect the paths you want to search (read-only — it identifies notes folders, Obsidian vaults, Scriptorium chat notes, and Claude or ChatGPT exports, and prints the exact command to add each one):

```
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store look ~/notes ~/exports/claude
```

Then add each store. `store add` validates the path, writes the table into `~/.config/antechamber/engine.toml`, and reloads the engine right away so the store is searchable with no extra step:

```
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store add notes ~/notes --name "My notes"
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store add chats ~/exports/claude --format claude
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store add chats ~/exports/chatgpt --format chatgpt
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store add vault ~/Documents/Vault
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store add chatnotes ~/chatnotes
```

For a folder of chat notes from [Scriptorium](https://github.com/SolanceLab/scriptorium), `store add` accepts `chatnotes` and its legacy alias `memories`.

List or remove configured stores at any time (removing a store only updates `engine.toml`; your files on disk are never touched):

```
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store list
uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.0 antechamber store remove <id>
```

Only folders inside your home folder are accepted — never the home folder itself or private folders such as `.ssh`, `.gnupg`, `.aws`, `.config`, or `Library/Keychains`.

Advanced stores (`codemap`, `workmap`, `service`, `pgvector`) can be added directly to `~/.config/antechamber/engine.toml` (see [Settings](settings.md)). This setup is for assistants running on your own computer; remote access from claude.ai or ChatGPT is covered in [More ways to run it](run-it-yourself.md).

## Trying a version before it is released

The plugin files run the released version. To try the code in a checkout before its release, write a pre-release copy of the plugin whose commands run that checkout, then install it from that folder. The checkout is built once, when the copy is written; the plugin's commands run that build and install nothing when they start. The folder must be new or empty. After you edit the checkout, write a new copy into a new folder:

```
python3 tools/prerelease_plugin.py /tmp/antechamber-prerelease
claude plugin marketplace add /tmp/antechamber-prerelease
claude plugin install antechamber@antechamber-prerelease
```

In Codex: `codex plugin marketplace add /tmp/antechamber-prerelease`, then `codex plugin add antechamber@antechamber-prerelease`. Remove it afterwards with `claude plugin marketplace remove antechamber-prerelease` (or the Codex equivalent).
