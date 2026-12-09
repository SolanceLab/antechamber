# More ways to run it

[← back to the README](../README.md)

### Advanced: the HTTP service

For several clients at once, run the service yourself.

1. Get the code and make your settings file:

```
git clone https://github.com/SolanceLab/antechamber.git
cd antechamber
mkdir -p ~/.config/antechamber
cp antechamber.example.toml ~/.config/antechamber/config.toml
```

2. Edit the settings (point `[[adapters.notes]]` at your notes), check them, and start the service:

```
python3 engine/antechamber_recall.py --check
python3 engine/recall_service.py
```

3. Connect any MCP client to the service (see the next section). The plugin from the Quick start does not use the service; it runs its own copy.

### Connect other assistants

The HTTP service answers MCP clients on the same computer that hold a room key. The shared key and channel keys are retired. Install the command once with `uv tool install git+https://github.com/SolanceLab/antechamber@v2.0.2` (or prefix each command below with `uvx --from git+https://github.com/SolanceLab/antechamber@v2.0.2`). Run `antechamber connect claude-code` (or `codex`) once; it makes that app's room key, keeps it in your keychain, and the plugin sends it for you.

- **Any other MCP client:** run `antechamber connect "<a name for it>"`. Its key is kept in your keychain under the name connect prints. The client sends it as `Authorization: Bearer <room key>` to `http://127.0.0.1:8790/mcp`.

### Remote access and tunnels

**Tunnels come in a later version.** The local port (`127.0.0.1:8790`) is for this computer only: do not point a Cloudflare tunnel or reverse proxy at it. Any request carrying forwarding or tunnel headers (`Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `CF-Connecting-IP`, `Cf-Access-Jwt-Assertion`, `CF-Ray`, `True-Client-IP`, `Via`) is treated as remote and refused on the local port. Remote access (for claude.ai, ChatGPT, phone, or a second computer) will get its own remote-only port in the tunnel release.
