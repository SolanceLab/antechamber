# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The upgrade from 1.5.0 and the retired ways in: `antechamber connect` moves a 1.5.0 install in place (stores kept,
channel keys become rooms, private access carried only where the old Allowed list named the channel, old keys refused
after), `--dry-run` changes nothing, and the local door decides "local" by the peer address, never by Host. Fakes
only: no real keychain, service manager or network."""
from email.message import Message
import io
import json
import os
import tomllib
from types import SimpleNamespace
from unittest.mock import patch

import adapters
import antechamber_recall as recall
import connect
import mcp_http
import recall_service
import rooms
from test_connect import Case, LOCAL, _read

OLD_SERVICE = """[service]
port = 8790
extensions = ["mcp_http:register"]
allowed_hosts = ["desk.example"]

[mcp]
key = "old-shared"

[mcp.channel_keys]
OLD_DESKTOP_KEY = "Desktop"
OLD_GROUP_KEY = "group"

[[adapters.notes]]
id = "mynotes"
name = "My old notes"
folder = "{notes}"

[[adapters.user_info]]
id = "user-info"
folder = "{you}"
"""


class Upgrade(Case):
    def setUp(self):
        super().setUp()
        self.http.ollama = None                      # words only: nothing here calls an embedder
        cfg_dir = self.paths.config_dir
        os.makedirs(cfg_dir)
        self.notes = os.path.join(self.tmp, "old-notes")
        self.you = os.path.join(self.tmp, "you")
        os.makedirs(self.notes)
        os.makedirs(self.you)
        with open(os.path.join(self.notes, "zebra.md"), "w") as f:
            f.write("# Backups\n\nWe rotate the zebra backups every Thursday.\n")
        with open(os.path.join(self.you, "you.json"), "w") as f:
            json.dump({"sections": [{"id": "home", "name": "Home", "starting_page": ""}],
                       "allowed_channels": [" desktop ", "phone"],
                       "facts": [{"id": "fact-home", "section": "home", "fact": "I keep a sunstone",
                                  "quote": "My sunstone", "private": True, "said_on": "2026-12-01",
                                  "source": {"site": "claude", "conversation_id": "c", "message_id": "m1",
                                             "message_ids": ["m1"]}}]}, f)
        self.old = os.path.join(cfg_dir, "config.toml")
        with open(self.old, "w") as f:
            f.write(OLD_SERVICE.format(notes=self.notes, you=self.you))

    def snapshot(self):
        files = {}
        for root, _, names in os.walk(self.home):
            for n in names:
                p = os.path.join(root, n)
                with open(p, "rb") as f:
                    files[p] = f.read()
        return files, dict(self.kc.data), list(self.http.requests), list(self.world.cmds)

    def rooms_by_name(self):
        return {r["name"]: r for r in self.reg().list_rooms(self.kc.get("owner"))}

    def engine(self):
        """The engine as its settings file configures it, for reads through its real /mcp route."""
        with open(self.paths.settings, "rb") as f:
            cfg = tomllib.load(f)
        cfg["_config_dir"] = self.paths.config_dir
        self.assertEqual(adapters.check_config(cfg), [])
        self.enterContext(patch.dict(recall.SHELVES, clear=True))
        self.enterContext(patch.dict(recall.KINDS))
        self.enterContext(patch.object(recall, "PUBLIC_SHELVES", []))
        self.enterContext(patch.dict(mcp_http.C._d, {
            "adapters": cfg["adapters"], "remote": {}, "rooms": {"path": self.paths.rooms},
            "mcp": {"key": "old-shared", "channel_keys": {"OLD_DESKTOP_KEY": "desktop", "OLD_GROUP_KEY": "group"}}}))
        self.enterContext(patch.dict(os.environ, {"ANTECHAMBER_MCP_KEY": "old-shared",
                                                  "OLD_DESKTOP_KEY": "old-desktop", "OLD_GROUP_KEY": "old-group"}))
        recall.load_configured(specs=[], cfg=cfg)
        refreshed = adapters.refresh_all(recall.PUBLIC_SHELVES)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)

    def ask(self, key, query, badge=None):
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "recall", "arguments": {"query": query}}}).encode()
        headers = {"Authorization": f"Bearer {key}", "Content-Length": str(len(raw))}
        if badge:
            headers["X-Antechamber-Badge"] = badge
        out = []
        mcp_http.route_mcp(SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw), headers=headers,
                                           _send=lambda c, o: out.append((c, o))))
        code, body = out[0]
        return code, (body["result"]["content"][0]["text"] if code == 200 else body)

    def test_a_1_5_0_install_migrates_in_place(self):
        before = _read(self.old)
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        settings = _read(self.paths.settings)
        self.assertIn('id = "mynotes"', settings)
        self.assertIn("[[adapters.user_info]]", settings)
        self.assertNotIn("old-shared", settings)                  # the shared key is not carried
        self.assertNotIn("channel_keys", settings)
        self.assertEqual(_read(self.old), before)                 # the earlier file is left as it was
        # channel keys became rooms; private access only where the old Allowed list named the channel
        by_name = self.rooms_by_name()
        self.assertEqual((by_name["Desktop"]["kind"], by_name["Desktop"]["private"]), ("remote", True))
        self.assertEqual((by_name["group"]["kind"], by_name["group"]["private"]), ("remote", False))
        app_room = [r for r in by_name.values() if r["app"] == "claude-code"][0]
        self.assertFalse(app_room["private"])
        # typed names that name no channel: shown once, grant nothing
        self.assertEqual(self.reg().legacy_names(self.kc.get("owner")), ["phone"])
        self.assertIn("From your old list, not connected (they grant nothing): phone.", self.text())
        self.assertIn(connect.RETIRED_KEYS, self.text())
        # keyless recall is refused by the engine the upgrade made
        self.assertEqual(self.http.get(LOCAL + "/antechamber/recall?q=sunstone")[0], 401)
        # each new channel key is in the keychain, never in the output
        desk = json.loads(self.kc.get(connect.key_name(by_name["Desktop"]["app"],
                                                        connect.resolve_setup(by_name["Desktop"]["app"], {},
                                                                              self.home).id)))
        group = json.loads(self.kc.get(connect.key_name(by_name["group"]["app"],
                                                         connect.resolve_setup(by_name["group"]["app"], {},
                                                                               self.home).id)))
        for key in (desk["key"], group["key"]):
            self.assertNotIn(key, self.text())
        # notes still readable; items with no recorded agent are unowned and read together, from any room
        self.engine()
        app = self.stored("claude-code")
        self.assertIn("zebra backups", self.ask(app["key"], "zebra backups", next(iter(app["badges"].values())))[1])
        self.assertIn("zebra backups", self.ask(group["key"], "zebra backups")[1])
        self.assertIn("I keep a sunstone", self.ask(desk["key"], "sunstone")[1])
        self.assertNotIn("I keep a sunstone", self.ask(group["key"], "sunstone")[1])
        # the shared key and the old channel keys are refused once migrated
        for old in ("old-shared", "old-desktop", "old-group"):
            code, body = self.ask(old, "sunstone")
            self.assertEqual(code, 401, old)
            self.assertIn("antechamber connect", body["error"])
        # a second connect moves nothing again
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex"]), 0, self.text())
        self.assertNotIn("is now the room", self.text())
        self.assertEqual(len([r for r in self.reg().list_rooms(self.kc.get("owner")) if r["kind"] == "remote"]), 2)

    def test_channels_with_no_ascii_letters_become_their_own_rooms(self):
        with open(self.old, "w") as f:
            f.write(OLD_SERVICE.format(notes=self.notes, you=self.you)
                    .replace('OLD_GROUP_KEY = "group"', 'OLD_GROUP_KEY = "日本"\nOLD_SMILE_KEY = "🙂"'))
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        by_name = self.rooms_by_name()
        self.assertTrue(by_name["日本"]["app"].startswith("remote:channel-"))
        self.assertTrue(by_name["🙂"]["app"].startswith("remote:channel-"))
        self.assertNotEqual(by_name["日本"]["app"], by_name["🙂"]["app"])
        self.assertIn("claude-code", {r["app"] for r in by_name.values()})

    def test_a_non_default_port_is_carried(self):
        other = "http://127.0.0.1:9123"
        self.http.engines[other] = (self.world, self.paths)
        with open(self.old, "w") as f:
            f.write(OLD_SERVICE.format(notes=self.notes, you=self.you).replace("port = 8790", "port = 9123"))
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        with open(self.paths.settings, "rb") as f:
            self.assertEqual(tomllib.load(f)["service"]["port"], 9123)
        self.assertEqual(self.stored("claude-code")["engine"], other)
        self.assertIn("Kept the port from your earlier settings: 9123.", self.text())

    def test_an_old_service_on_a_non_default_port_is_named(self):
        other = "http://127.0.0.1:9123"
        self.http.engines[other] = (self.world, self.paths)
        self.world.running = True
        with open(self.old, "w") as f:
            f.write(OLD_SERVICE.format(notes=self.notes, you=self.you).replace("port = 8790", "port = 9123"))
        self.http.engines.pop(LOCAL)                 # nothing on the default port
        self.assertEqual(self.cli(["connect", "claude-code"]), 4)
        self.assertIn("is running at " + other, self.text())
        self.assertFalse(os.path.exists(self.paths.rooms))

    def test_a_port_that_is_not_a_number_is_listed_as_not_moved(self):
        with open(self.old, "w") as f:
            f.write(OLD_SERVICE.format(notes=self.notes, you=self.you).replace("port = 8790", 'port = "high"'))
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        with open(self.paths.settings, "rb") as f:
            self.assertEqual(tomllib.load(f)["service"]["port"], connect.DEFAULT_PORT)
        self.assertIn('[service] port = "high" (not a port number; the engine uses 8790)', self.text())

    def test_an_odd_adapter_kind_is_written_as_a_quoted_key(self):
        with open(self.old, "a") as f:
            f.write('\n[[adapters."odd kind"]]\nid = "odd"\n')
        legacy = connect.find_legacy(self.paths)
        self.setup()._write_settings(8790, None, legacy)
        with open(self.paths.settings, "rb") as f:
            self.assertEqual(tomllib.load(f)["adapters"]["odd kind"], [{"id": "odd"}])

    def test_dry_run_changes_nothing(self):
        before = self.snapshot()
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"]), 0, self.text())
        self.assertEqual(self.snapshot(), before)
        text = self.text()
        self.assertIn("Dry run: nothing was changed.", text)
        self.assertIn("stores: notes:mynotes, user_info:user-info", text)
        self.assertIn("The channel Desktop would become its own room with a new key; it would see your private facts",
                      text)
        self.assertIn("The channel group would become its own room with a new key; it would not see", text)
        self.assertIn("not connected (they would grant nothing): phone.", text)
        self.assertIn("Not moved (service-only settings): [service].", text)
        self.assertFalse(os.path.exists(self.paths.rooms))

    def test_dry_run_after_the_move_says_it_is_done(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.out.clear()
        before = self.snapshot()
        self.assertEqual(self.cli(["connect", "codex", "--dry-run"]), 0)
        self.assertEqual(self.snapshot(), before)
        self.assertIn("already moved into rooms", self.text())

    def test_no_earlier_install_dry_run(self):
        os.unlink(self.old)
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"]), 0)
        self.assertIn("nothing to move", self.text())
        self.assertFalse(os.path.exists(self.paths.settings))

    def test_an_old_service_still_running_is_named(self):
        self.world.running = True                    # the 1.5.0 service answers on the engine's port
        self.assertEqual(self.cli(["connect", "claude-code"]), 4)
        self.assertIn("An older Antechamber service (1.5.0 or before) is running at " + LOCAL, self.text())
        self.assertFalse(os.path.exists(self.paths.rooms))
        self.assertIsNone(self.kc.get("owner"))

    def test_casefold_duplicate_channels_deduplicated_in_find_dry_run_and_migrate(self):
        with open(self.old, "w") as f:
            f.write(OLD_SERVICE.format(notes=self.notes, you=self.you)
                    .replace('OLD_GROUP_KEY = "group"', 'OLD_DUP_KEY = "desktop"\nOLD_GROUP_KEY = "group"'))
        with open(os.path.join(self.paths.config_dir, "plugin.toml"), "w") as f:
            f.write('[mcp.channel_keys]\nPLUGIN_DUP = "  DESKTOP  "\n')
        legacy = connect.find_legacy(self.paths)
        self.assertEqual(legacy.channels, ["Desktop", "group"])
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"]), 0, self.text())
        self.assertEqual(self.text().lower().count("the channel desktop would become"), 1)
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        remotes = [r for r in self.reg().list_rooms(self.kc.get("owner")) if r["kind"] == "remote"]
        self.assertEqual(sorted(r["name"] for r in remotes), ["Desktop", "group"])
        # Direct migrate_legacy uses the same shared rooms.dedupe_channels function too.
        fresh = rooms.Registry(os.path.join(self.tmp, "direct-rooms.json"))
        owner = fresh.create_owner(computer_id="desk")
        s1 = connect.resolve_setup("remote:desktop", {}, self.home).id
        got = fresh.migrate_legacy(owner, "desk", "Desk",
                                   [("remote:desktop", "Desktop", s1), ("remote:desktop", "desktop", s1)], [])
        self.assertEqual([m["channel"] for m in got["rooms"]], ["Desktop"])

    def test_distinct_names_mapping_to_same_id_get_distinct_ids_and_dry_run_shows_both(self):
        with open(self.old, "w") as f:
            f.write(OLD_SERVICE.format(notes=self.notes, you=self.you).replace(
                'OLD_DESKTOP_KEY = "Desktop"\nOLD_GROUP_KEY = "group"',
                'K1 = "foo-bar"\nK2 = "foo_bar"\nK3 = "codex"\nK4 = "codex channel"',
            ))
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"]), 0, self.text())
        dry = self.text()
        for ch in ("foo-bar", "foo_bar", "codex", "codex channel"):
            self.assertIn(f"The channel {ch} would become its own room", dry)
        ch_lines = [ln for ln in dry.splitlines() if ln.startswith("The channel ")]
        self.assertEqual(len(ch_lines), 4)
        ids_in_dry = [ln.rsplit("[", 1)[1].rstrip("]") for ln in ch_lines]
        self.assertEqual(len(set(ids_in_dry)), 4, ids_in_dry)
        self.assertTrue(all(i.startswith("remote:foo-bar-") for i in ids_in_dry[:2]), ids_in_dry)
        self.assertTrue(all(i.startswith("remote:codex-channel-") for i in ids_in_dry[2:]), ids_in_dry)
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        by_name = self.rooms_by_name()
        apps = [by_name[ch]["app"] for ch in ("foo-bar", "foo_bar", "codex", "codex channel")]
        self.assertEqual(apps, ids_in_dry)
        self.assertEqual(len({by_name[ch]["id"] for ch in ("foo-bar", "foo_bar", "codex", "codex channel")}), 4)
        for ch in ("foo-bar", "foo_bar", "codex", "codex channel"):
            app = by_name[ch]["app"]
            raw = self.kc.get(connect.key_name(app, connect.resolve_setup(app, {}, self.home).id))
            self.assertIsNotNone(raw, ch)
            self.assertEqual(self.reg().identify(json.loads(raw)["key"]).room_id, by_name[ch]["id"])

    def test_upgrade_order_stores_keys_then_registers_then_marks_migrated(self):
        events = []
        orig_set = self.kc.set
        orig_migrate = rooms.Registry.migrate_legacy
        orig_mark = rooms.Registry.mark_legacy_migrated

        def track_set(account, value):
            if account.startswith("room:remote:"):
                events.append(("key", account))
            return orig_set(account, value)

        def track_migrate(reg, *a, **kw):
            events.append(("register", kw.get("mark", True)))
            return orig_migrate(reg, *a, **kw)

        def track_mark(reg, *a, **kw):
            events.append(("mark",))
            return orig_mark(reg, *a, **kw)

        with patch.object(self.kc, "set", side_effect=track_set), \
                patch.object(rooms.Registry, "migrate_legacy", track_migrate), \
                patch.object(rooms.Registry, "mark_legacy_migrated", track_mark):
            self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertEqual([e[0] for e in events], ["key", "key", "register", "mark"])
        self.assertEqual(events[2], ("register", False))

    def test_keychain_failure_leaves_nothing_marked_and_retries_cleanly(self):
        orig_set = self.kc.set
        remote_writes = 0

        def fail_on_second_channel(account, value):
            nonlocal remote_writes
            if account.startswith("room:remote:"):
                remote_writes += 1
                if remote_writes == 2:
                    raise connect.KeychainUnavailable("The keychain can't be written to (KeyringLocked).", 3)
            return orig_set(account, value)

        with patch.object(self.kc, "set", side_effect=fail_on_second_channel):
            self.assertEqual(self.cli(["connect", "claude-code"]), 3)
        # Nothing registered, nothing marked migrated, partial channel key cleaned up.
        self.assertIsNone(self.reg().legacy_migrated())
        self.assertEqual(self.reg().list_rooms(self.kc.get("owner")), [])
        self.assertEqual([k for k in self.kc.data if k.startswith("room:remote:")], [])
        # Once the keychain works again, re-running connect retries cleanly.
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertIsNotNone(self.reg().legacy_migrated())
        by_name = self.rooms_by_name()
        self.assertEqual(set(by_name) & {"Desktop", "group"}, {"Desktop", "group"})
        for ch in ("Desktop", "group"):
            app = by_name[ch]["app"]
            stored = json.loads(self.kc.get(connect.key_name(app, connect.resolve_setup(app, {}, self.home).id)))
            self.assertEqual(self.reg().identify(stored["key"]).room_id, by_name[ch]["id"])

    def test_require_room_key_defaults_to_true_everywhere(self):
        # Example config has require_room_key = true.
        example = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "antechamber.example.toml")
        with open(example, "rb") as f:
            self.assertIs(tomllib.load(f)["service"]["require_room_key"], True)
        # Migrated engine.toml has require_room_key = true.
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        with open(self.paths.settings, "rb") as f:
            self.assertIs(tomllib.load(f)["service"]["require_room_key"], True)
        # Code default with an empty [service] table refuses keyless GET /antechamber/recall with 401.
        with patch.dict(recall_service.C._d, {"service": {}, "rooms": {"path": self.paths.rooms}}):
            out = []
            h = SimpleNamespace(headers={"Host": "127.0.0.1:8790"}, client_address=("127.0.0.1", 50000),
                                _send=lambda code, obj: out.append((code, obj)))
            recall_service.route_recall(h, {"q": ["sunstone"]})
        self.assertEqual(out[0][0], 401)

    def test_uninstall_then_reconnect_never_recreates_old_channel_rooms_or_private_grants(self):
        # 1. First connect migrates 1.5.0 channels: Desktop gets private=True, group gets private=False
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        by_name = self.rooms_by_name()
        self.assertEqual(by_name["Desktop"]["private"], True)
        self.assertIn("group", by_name)
        self.assertTrue(os.path.exists(self.reg().legacy_migrated_path))
        # 2. Uninstall removes rooms.json, keeps the migration mark outside rooms.json
        self.out.clear()
        self.assertEqual(self.cli(["uninstall"]), 0, self.text())
        self.assertFalse(os.path.exists(self.paths.rooms))
        self.assertTrue(os.path.exists(self.reg().legacy_migrated_path))
        self.assertTrue(os.path.exists(self.old))     # the 1.5.0 config.toml is still on disk
        # Dry run after uninstall still reports the channels were already moved
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"]), 0, self.text())
        self.assertIn("already moved into rooms", self.text())
        # 3. Reconnect never re-creates Desktop/group rooms and grants no room private access
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        after = self.reg().list_rooms(self.kc.get("owner"))
        self.assertEqual([r["app"] for r in after], ["claude-code"])
        self.assertFalse(after[0]["private"])
        self.assertNotIn("is now the room", self.text())

    def test_uninstall_preserves_legacy_mark_that_lived_only_in_rooms_json(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        # Simulate an install upgraded before the external mark existed (mark inside rooms.json only)
        os.unlink(self.reg().legacy_migrated_path)
        self.assertIsNotNone(self.reg().legacy_migrated())
        self.assertEqual(self.cli(["uninstall"]), 0, self.text())
        self.assertFalse(os.path.exists(self.paths.rooms))
        self.assertTrue(os.path.exists(self.reg().legacy_migrated_path))
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        after = self.reg().list_rooms(self.kc.get("owner"))
        self.assertEqual([r["app"] for r in after], ["claude-code"])
        self.assertFalse(after[0]["private"])


class PeerAddress(Case):
    """F1 & security review rules 1 & 5: local means loopback peer AND no forwarding/tunnel headers; malformed Host is 400."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(mcp_http.C._d, {"rooms": {"path": self.paths.rooms}, "remote": {},
                                                     "service": {"allowed_hosts": ["desk.example"]}}))
        reg = rooms.default()
        self.owner = reg.create_owner(computer_id="desk")
        self.key = reg.enrol(self.owner, "claude-code", "desk")["key"]

    def request(self, method, path, peer, cred, host="127.0.0.1:8790", body=None, extra_headers=None):
        raw = json.dumps(body).encode() if body is not None else b""
        h = recall_service.H.__new__(recall_service.H)
        h.path, h.command, h.client_address = path, method, (peer, 50000)
        if isinstance(extra_headers, Message):
            h.headers = extra_headers
        else:
            h.headers = {"Content-Length": str(len(raw))}
            if host is not None:
                h.headers["Host"] = host
            if cred is not None:
                h.headers["Authorization"] = f"Bearer {cred}"
            if extra_headers:
                h.headers.update(extra_headers)
        h.rfile = io.BytesIO(raw)
        out = {}
        h._send = lambda code, obj: out.update(code=code, obj=obj)
        getattr(h, "do_" + method)()
        return out.get("code")

    def test_host_rewritten_to_localhost_from_another_computer_is_refused(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        for peer in ("203.0.113.5", "192.168.1.20", "::ffff:198.51.100.7", "fe80::1"):
            for host in ("127.0.0.1:8790", "localhost", "desk.example"):
                with self.subTest(peer=peer, host=host):
                    self.assertEqual(self.request("GET", "/antechamber/rooms", peer, self.owner, host), 403)
                    self.assertEqual(self.request("POST", "/antechamber/rooms/code", peer, self.owner, host,
                                                  {"app": "codex"}), 403)
                    self.assertEqual(self.request("POST", "/mcp", peer, self.key, host, ping), 403)
        for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):       # this computer: the owner's routes answer
            with self.subTest(peer=peer):
                self.assertEqual(self.request("GET", "/antechamber/rooms", peer, self.owner), 200)

    def test_a_local_peer_still_needs_a_local_host(self):
        self.assertEqual(self.request("GET", "/antechamber/rooms", "127.0.0.1", self.owner, "evil.example"), 403)

    def test_forwarding_or_tunnel_headers_make_loopback_request_remote(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        headers_to_test = [
            ("Forwarded", "for=203.0.113.5"),
            ("X-Forwarded-For", "203.0.113.5"),
            ("x-forwarded-host", "antechamber.example.com"),
            ("X-Forwarded-Proto", "https"),
            ("X-Real-IP", "203.0.113.5"),
            ("CF-Connecting-IP", "203.0.113.5"),
            ("Cf-Access-Jwt-Assertion", "eyJ.eyJ.sig"),
            ("CF-Ray", "8abc123-SIN"),
            ("True-Client-IP", "203.0.113.5"),
            ("Via", "1.1 cloudflare"),
        ]
        for hdr, val in headers_to_test:
            with self.subTest(header=hdr):
                # Through the local port: owner routes, /mcp, /health, /antechamber/recall are all refused (403).
                self.assertEqual(self.request("GET", "/antechamber/rooms", "127.0.0.1", self.owner,
                                              extra_headers={hdr: val}), 403)
                self.assertEqual(self.request("POST", "/antechamber/rooms/code", "127.0.0.1", self.owner,
                                              body={"app": "codex"}, extra_headers={hdr: val}), 403)
                self.assertEqual(self.request("POST", "/mcp", "127.0.0.1", self.owner,
                                              body=ping, extra_headers={hdr: val}), 403)
                self.assertEqual(self.request("POST", "/mcp", "127.0.0.1", self.key,
                                              body=ping, extra_headers={hdr: val}), 403)
                self.assertEqual(self.request("GET", "/antechamber/recall?q=x", "127.0.0.1", self.owner,
                                              extra_headers={hdr: val}), 403)
                self.assertEqual(self.request("GET", "/health", "127.0.0.1", None,
                                              extra_headers={hdr: val}), 403)
                # Even on direct handler dispatch: owner routes get 403, owner cred refused on /mcp and /recall,
                # room key required.
                out = []
                h_owner = SimpleNamespace(
                    client_address=("127.0.0.1", 50000), remote_identity=None,
                    headers={"Host": "127.0.0.1:8790", "Authorization": f"Bearer {self.owner}", hdr: val,
                             "Content-Length": str(len(json.dumps(ping)))},
                    rfile=io.BytesIO(json.dumps(ping).encode()),
                    _send=lambda code, obj: out.append((code, obj)),
                )
                recall_service.GET_ROUTES["/antechamber/rooms"](h_owner, {})
                self.assertEqual(out[-1][0], 403)
                mcp_http.route_mcp(h_owner)
                self.assertEqual(out[-1][0], 401)
                recall_service.route_recall(h_owner, {"q": ["sunstone"]})
                self.assertEqual(out[-1][0], 401)
                h_room = SimpleNamespace(
                    client_address=("127.0.0.1", 50000), remote_identity=None,
                    headers={"Host": "127.0.0.1:8790", "Authorization": f"Bearer {self.key}", hdr: val,
                             "Content-Length": str(len(json.dumps(ping)))},
                    rfile=io.BytesIO(json.dumps(ping).encode()),
                    _send=lambda code, obj: out.append((code, obj)),
                )
                mcp_http.route_mcp(h_room)
                self.assertEqual(out[-1][0], 200)

    def test_malformed_host_header_is_400_never_an_exception(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        bad_hosts = [
            "[::1", "[::1]:", "[::1]:abc", "[::1]:99999", "[::1]extra", "[not-ipv6]",
            "localhost:", "localhost:abc", "localhost:0", "localhost:65536",
            "127.0.0.1:8790:8790", "::1", "127.0.0.1]", "bad host",
            "user@127.0.0.1", "127.0.0.1/path", "",
        ]
        for host in bad_hosts:
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/health", "127.0.0.1", None, host=host), 400)
                self.assertEqual(self.request("GET", "/antechamber/rooms", "127.0.0.1", self.owner, host=host), 400)
                self.assertEqual(self.request("POST", "/mcp", "127.0.0.1", self.key, host=host, body=ping), 400)
                # Direct local_request call also never raises an exception.
                h = SimpleNamespace(headers={"Host": host}, client_address=("127.0.0.1", 50000))
                self.assertFalse(recall_service.local_request(h))
        # Duplicate Host headers are also 400.
        dup = Message()
        dup["Host"] = "127.0.0.1:8790"
        dup["Host"] = "evil.example"
        self.assertEqual(self.request("GET", "/health", "127.0.0.1", None, extra_headers=dup), 400)
        # Valid IPv6 loopback Host still works.
        self.assertEqual(self.request("GET", "/antechamber/rooms", "::1", self.owner, host="[::1]:8790"), 200)
