# More ways to run it

[← back to the README](../README.md)

### Advanced: the HTTP service

For several clients at once, a key, or the remote door, run the service yourself.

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

The HTTP service answers MCP clients on the same computer that hold a room key. The shared key and channel keys are retired. Run `antechamber connect claude-code` (or `codex`) once; it makes that app's room key, keeps it in your keychain, and the plugin sends it for you.

- **Any other MCP client:** run `antechamber connect "<a name for it>"`. Its key is kept in your keychain under the name connect prints. The client sends it as `Authorization: Bearer <room key>` to `http://127.0.0.1:8790/mcp`.

### Use it from claude.ai or ChatGPT (remote door)

**Paused in this version.** The door now needs a room key as well as the sign-in, and a Cloudflare sign-in on its own is refused. claude.ai and ChatGPT cannot send a room key through these steps yet; a way to connect them comes with the tunnel setup in a later version. The steps below are kept for reference.

Cloud apps cannot reach your computer, so Antechamber can open one door to the internet, locked by a sign-in. It stays closed until you set it up. You need a domain on Cloudflare (a free plan works) and `cloudflared` installed.

1. **A tunnel to your computer.** `cloudflared tunnel create antechamber`, then `cloudflared tunnel route dns antechamber antechamber.example.com`, and run it with a config that sends only `/mcp` to Antechamber:

   ```yaml
   tunnel: <tunnel id>
   credentials-file: /path/to/<tunnel id>.json
   ingress:
     - hostname: antechamber.example.com
       path: ^/mcp$
       service: http://127.0.0.1:8790
       originRequest:
         httpHostHeader: antechamber.example.com
     - service: http_status:404
   ```

2. **A sign-in in front of it.** In Cloudflare Zero Trust: add the **One-time PIN** login method, then add a **Self-hosted application** for `antechamber.example.com` with one **Allow** policy for your own email. In the application's advanced settings turn on **Managed OAuth** with dynamic client registration, and allow these return addresses: `https://claude.ai/api/mcp/auth_callback`, `https://claude.com/api/mcp/auth_callback`, plus "any localhost" and "any loopback" (the ChatGPT desktop app signs in through your own computer). Copy the application's **AUD tag**.
3. **Tell Antechamber about the door** in your settings file, then restart it:

   ```toml
   [remote]
   host = "antechamber.example.com"                    # exactly the tunnel's hostname
   access_team = "https://<your-team>.cloudflareaccess.com"
   access_aud = "<the application's AUD tag>"
   ```

   On that host Antechamber answers only `POST /mcp`, and only with a valid Cloudflare sign-in pass (whose signature it checks itself) and a room key. Everything else stays local, and local use still needs a room key.
4. **Connect the app.**
   - **claude.ai:** Settings, Connectors, Add custom connector, address `https://antechamber.example.com/mcp`. Leave the OAuth fields empty; it detects the sign-in.
   - **ChatGPT desktop:** Plugins, Add, Add MCP server, type Streamable HTTP, the same address, no token or headers.
   - Sign in with the email from step 2 and type the code it sends you promptly; a slow sign-in can expire. The sign-in lasts 24 hours.

Tested on 5 November 2026 with claude.ai and the ChatGPT desktop app. Grok's custom connectors use the same kind of sign-in but have not been tested.
