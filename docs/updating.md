# Updating

[← back to the README](../README.md)

On each new session the plugin makes one request for its public version file (`plugin/.claude-plugin/plugin.json` on GitHub), at most once a day (once an hour while the request fails), and shows one line when a newer version is out. It sends nothing about you. To switch the check off, set `PLUGIN_UPDATE_CHECK=0`.

## Upgrading from 1.5.0

Install the command once with `uv tool install git+https://github.com/SolanceLab/antechamber@v1.5.0`, then run `antechamber connect claude-code` (or `codex`) once in a terminal (or run it directly without installing: `uvx --from git+https://github.com/SolanceLab/antechamber@v1.5.0 antechamber connect claude-code`). To see what it would change first, add `--dry-run`: it prints the plan and changes nothing.

- Your stores move in place. The engine carries the stores, `[embedder]` and `[recall]` from `~/.config/antechamber/config.toml` and `plugin.toml`, and leaves those files as they were. Service-only settings (`[shelves]`, extra `[service]` lines, `[remote]`) are named and not moved.
- Each channel key becomes its own room with a new key, kept in your keychain. Its private switch is on only when your old **Allowed rooms** list named that channel. The other typed names are shown once as "from your old list, not connected" and grant nothing.
- The shared key (`[mcp] key`, `ANTECHAMBER_MCP_KEY`) and the channel keys stop working.
- Notes with no recorded agent stay unowned and are read together, as before.
- Apps no longer run a private engine each session. The old stdio entry (`python3 engine/mcp_stdio.py`) now forwards to the one engine, or says how to connect.
- If an older Antechamber service is still running on port 8790, connect says so and stops. Stop it, then run connect again.
