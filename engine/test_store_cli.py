# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Owner store commands (`antechamber store look|add|list|remove`), `antechamber engine status`,
live store reload, updated Rooms page / README copy, and parser validation of every `antechamber`
command named in SKILL.md, docs/*.md, README.md, and rooms.js.
No real keychain, network, or launchd/systemd."""
import glob
import io
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
import threading
import tomllib
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import adapters
import antechamber_recall as recall
import cli_cmd
import config as C
import connect
import mcp_http
import recall_service
import rooms
import rooms_ui
import setup_stores
import stores as stores_mod
from test_connect import FakeHttp, FakeKeychain, LOCAL, World, _read, _write

ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(ENGINE_DIR)


def _snapshot_tree(root):
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root)
            if os.path.islink(p):
                snap[rel] = ("link", os.readlink(p))
            else:
                with open(p, "rb") as f:
                    snap[rel] = ("file", f.read())
    return snap


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ANTECHAMBER_CONFIG", None)
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.paths = connect.Paths(self.home)
        self.world = World()
        self.kc = FakeKeychain()
        self.http = FakeHttp({LOCAL: (self.world, self.paths)})
        self.out = []

    def cli(self, argv, **kw):
        self.out.clear()
        deps = dict(home=self.home, run=self.world.run, http=self.http, keychain=self.kc,
                    system="darwin", say=self.out.append, sleep=lambda s: None, interactive=False)
        deps.update(kw)
        return connect.main(argv, **deps)

    def text(self):
        return "\n".join(self.out)


class StoreLookTests(StoreCase):
    def test_store_look_reports_all_kinds_without_changing_anything(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())

        notes_dir = os.path.join(self.home, "my-notes")
        vault_dir = os.path.join(self.home, "my-vault")
        chatnotes_dir = os.path.join(self.home, "my-chatnotes")
        chatgpt_dir = os.path.join(self.home, "chatgpt-export")
        empty_dir = os.path.join(self.home, "empty-dir")
        ssh_dir = os.path.join(self.home, ".ssh")
        for d in (notes_dir, os.path.join(vault_dir, ".obsidian"), chatnotes_dir, chatgpt_dir, empty_dir, ssh_dir):
            os.makedirs(d, exist_ok=True)
        _write(os.path.join(notes_dir, "a.md"), "# Note\nhello")
        _write(os.path.join(vault_dir, "v.md"), "# Vault note")
        _write(os.path.join(chatnotes_dir, "c1.json"), json.dumps({"conversation_id": "c1", "memories": []}))
        claude_file = os.path.join(self.home, "claude.json")
        _write(claude_file, json.dumps([{"uuid": "1", "chat_messages": []}]))
        _write(os.path.join(chatgpt_dir, "conversations.json"), json.dumps([{"id": "1", "mapping": {}}]))
        link_dir = os.path.join(self.home, "notes-link")
        os.symlink(notes_dir, link_dir)
        missing_dir = os.path.join(self.home, "does-not-exist")

        before = _snapshot_tree(self.home)
        rc = self.cli(["store", "look", notes_dir, vault_dir, chatnotes_dir, claude_file,
                       chatgpt_dir, empty_dir, link_dir, ssh_dir, missing_dir])
        self.assertEqual(rc, 0, self.text())
        out = self.text()

        self.assertIn(f"{notes_dir}: notes, 1 notes", out)
        self.assertIn(cli_cmd.run_command(["store", "add", "notes", notes_dir]), out)
        self.assertIn(f"{vault_dir}: obsidian vault, 1 notes", out)
        self.assertIn(cli_cmd.run_command(["store", "add", "vault", vault_dir]), out)
        self.assertIn(f"{chatnotes_dir}: scriptorium chat notes", out)
        self.assertIn(cli_cmd.run_command(["store", "add", "chatnotes", chatnotes_dir]), out)
        self.assertIn(f"{claude_file}: claude export", out)
        self.assertIn(cli_cmd.run_command(["store", "add", "chats", claude_file, "--format", "claude"]), out)
        self.assertIn(f"{chatgpt_dir}: chatgpt export", out)
        self.assertIn(cli_cmd.run_command(["store", "add", "chats", chatgpt_dir, "--format", "chatgpt"]), out)
        self.assertIn(f"{empty_dir}: unknown", out)
        self.assertIn(f"{link_dir}: unknown (a link; give the real path)", out)
        self.assertIn(f"{ssh_dir}: not allowed", out)
        self.assertIn(f"{missing_dir}: missing", out)

        # Read-only guarantee: nothing on disk changed at all
        self.assertEqual(_snapshot_tree(self.home), before)

    def test_store_look_requires_owner_and_enforces_path_cap(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        notes_dir = os.path.join(self.home, "my-notes")
        os.makedirs(notes_dir)

        self.assertEqual(self.cli(["store", "look", notes_dir], keychain=FakeKeychain()), 4, self.text())
        wrong = FakeKeychain()
        wrong.set("owner", "ak_owner_wrong")
        self.assertEqual(self.cli(["store", "look", notes_dir], keychain=wrong), 4, self.text())

        too_many = [os.path.join(self.home, f"d{i}") for i in range(setup_stores.MAX_PATHS + 1)]
        self.assertEqual(self.cli(["store", "look", *too_many]), 2, self.text())
        self.assertIn("Too many paths", self.text())

    def test_first_install_connect_ends_with_store_look_command_and_second_does_not(self):
        want = cli_cmd.run_command("store look <path>")
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertIn(want, self.out[-1])

        # Second app on the same engine does not repeat the first-install store look hint
        self.assertEqual(self.cli(["connect", "codex"]), 0, self.text())
        self.assertNotIn(want, self.text())

        # Codex as the first install also ends with the exact store look command
        codex_home = os.path.join(self.tmp, "codex-first")
        os.makedirs(codex_home)
        codex_paths = connect.Paths(codex_home)
        codex_world = World()
        codex_http = FakeHttp({LOCAL: (codex_world, codex_paths)})
        self.assertEqual(
            self.cli(["connect", "codex"], home=codex_home, run=codex_world.run, http=codex_http,
                     keychain=FakeKeychain()),
            0, self.text(),
        )
        self.assertIn(want, self.out[-1])


class StoreAddListRemoveEndToEnd(unittest.TestCase):
    """Live local HTTP server (no real keychain, network or launchd): store add writes engine.toml,
    reloads the engine, and the added store is immediately searchable; remove drops it from search."""

    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ANTECHAMBER_CONFIG", None)
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.paths = connect.Paths(self.home)
        self.kc = FakeKeychain()
        self.world = World()
        self.out = []

        # Isolated engine state + real local loopback server
        self.enterContext(patch.dict(recall.SHELVES, clear=True))
        self.enterContext(patch.dict(recall.KINDS))
        self.enterContext(patch.object(recall, "PUBLIC_SHELVES", []))
        self.enterContext(patch.object(recall_service, "REFRESHED", set()))
        self.enterContext(patch.object(recall_service, "REFRESH_ERRORS", set()))
        self.enterContext(patch.object(recall_service, "_STOP_REFRESHER", [None]))
        self.enterContext(patch.object(recall_service, "_SERVING", False))
        self.enterContext(patch.object(C, "PATH", self.paths.settings))
        self.enterContext(patch.object(C, "_d", {}))
        self.enterContext(patch.object(C, "LOADED", False))
        self.enterContext(patch.object(C, "DIR", self.paths.config_dir))
        self.enterContext(patch.object(C, "SHELF_ADAPTERS", []))
        self.enterContext(patch.object(C, "SERVICE_EXTENSIONS", []))
        self.enterContext(patch.object(C, "SERVICE_EXTENSION_PATHS", []))
        self.enterContext(patch.object(C, "INDEX_REFRESH_MINUTES", 15.0))
        self.enterContext(patch.object(rooms, "default", lambda: rooms.Registry(self.paths.rooms)))

        self.enterContext(patch.dict(recall_service.POST_ROUTES))
        mcp_http.register(recall_service)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), recall_service.H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.addCleanup(self.srv.server_close)

        # Bootstrap engine.toml + rooms.json + owner + room key on this server's port before serving
        os.makedirs(self.paths.config_dir, mode=0o700, exist_ok=True)
        with open(self.paths.state, "w", encoding="utf-8") as f:
            json.dump({"port": self.port}, f)
        boot_http = FakeHttp({f"http://127.0.0.1:{self.port}": (self.world, self.paths)})
        self.http = boot_http
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        setup_id = connect.resolve_setup("claude-code", {}, self.home).id
        stored = json.loads(self.kc.get(connect.key_name("claude-code", setup_id)))
        self.room_key = stored["key"]
        # Allow private access on this test room so barred-room randomized sealed markers
        # (25% on misses) never replace "No matches" in the store add/remove assertions.
        self.assertEqual(self.cli(["room", "private", stored["room"], "on"]), 0, self.text())
        C.reload()
        recall_service.reload_stores()
        threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(self.srv.shutdown)
        self.http = connect.Http()

    def cli(self, argv, **kw):
        self.out.clear()
        deps = dict(home=self.home, run=self.world.run, http=self.http, keychain=self.kc,
                    system="darwin", say=self.out.append, sleep=lambda s: None, interactive=False)
        deps.update(kw)
        return connect.main(argv, **deps)

    def text(self):
        return "\n".join(self.out)

    def mcp_recall(self, query):
        code, body = self.http.post(
            f"http://127.0.0.1:{self.port}/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "recall", "arguments": {"query": query}}},
            headers={"Authorization": f"Bearer {self.room_key}"},
        )
        self.assertEqual(code, 200, body)
        return body["result"]["content"][0]["text"]

    def test_add_searchable_immediately_then_list_and_remove(self):
        work_notes = os.path.join(self.home, "work-notes")
        os.makedirs(work_notes)
        note_file = os.path.join(work_notes, "telescope.md")
        _write(note_file, "---\ndate: 2026-12-01\ntitle: Observatory\n---\n\nThe cobalt telescope blueprint is stored in drawer four.\n")

        claude_export = os.path.join(self.home, "claude-export.json")
        _write(claude_export, json.dumps([{
            "uuid": "conv-1",
            "name": "Velvet Compass",
            "created_at": "2026-12-02T10:00:00Z",
            "chat_messages": [
                {"uuid": "m1", "sender": "human", "text": "Where did we put the velvet compass memo?",
                 "created_at": "2026-12-02T10:00:00Z"},
                {"uuid": "m2", "sender": "assistant", "text": "The velvet compass memo is in the cedar chest.",
                 "created_at": "2026-12-02T10:01:00Z"},
            ],
        }]))

        # Add a hand-written comment to engine.toml to verify store add/remove preserve hand edits
        _write(self.paths.settings, "# custom user note\n" + _read(self.paths.settings))

        # Before adding: only the default empty notes store exists -> recall shows the no-stores help
        before_add = self.mcp_recall("cobalt telescope blueprint")
        self.assertIn("Antechamber has no stores yet.", before_add)
        self.assertIn(cli_cmd.run_command("store look <path>"), before_add)
        self.assertIn(cli_cmd.run_command("store add notes <path>"), before_add)

        # Add notes folder -> writes engine.toml, reloads running engine, immediately searchable
        rc = self.cli(["store", "add", "notes", work_notes, "--name", "Work notes"])
        self.assertEqual(rc, 0, self.text())
        self.assertIn("Added notes-2", self.text())
        self.assertIn("Reloaded the engine; this store is searchable now.", self.text())

        cfg_text = _read(self.paths.settings)
        self.assertIn("# custom user note", cfg_text)
        cfg = tomllib.loads(cfg_text)
        ids = [t["id"] for t in cfg["adapters"]["notes"]]
        self.assertEqual(ids, ["notes", "notes-2"])

        found = self.mcp_recall("cobalt telescope blueprint")
        self.assertIn("cobalt telescope blueprint", found)

        # Duplicate add is idempotent and does not duplicate engine.toml
        rc = self.cli(["store", "add", "notes", work_notes])
        self.assertEqual(rc, 0, self.text())
        self.assertIn("Already configured as notes-2", self.text())
        self.assertEqual(len(tomllib.loads(_read(self.paths.settings))["adapters"]["notes"]), 2)

        # Add Claude chat export -> immediately searchable
        rc = self.cli(["store", "add", "chats", claude_export, "--format", "claude", "--name", "Claude chats"])
        self.assertEqual(rc, 0, self.text())
        self.assertIn("Added chats", self.text())
        self.assertIn("velvet compass memo", self.mcp_recall("velvet compass memo"))

        # List shows all three stores
        rc = self.cli(["store", "list"])
        self.assertEqual(rc, 0, self.text())
        listed = self.text()
        self.assertIn("notes  [notes]", listed)
        self.assertIn("notes-2  [notes]  Work notes", listed)
        self.assertIn("chats  [chats, claude]  Claude chats", listed)

        # Remove notes-2 -> engine.toml updated, files untouched, no longer searchable
        rc = self.cli(["store", "remove", "notes-2"])
        self.assertEqual(rc, 0, self.text())
        self.assertIn("Removed store notes-2", self.text())
        self.assertIn("Your files on disk were not touched.", self.text())
        self.assertTrue(os.path.isfile(note_file))
        self.assertIn("# custom user note", _read(self.paths.settings))
        self.assertIn("No matches", self.mcp_recall("cobalt telescope blueprint"))
        # Other stores still searchable
        self.assertIn("velvet compass memo", self.mcp_recall("velvet compass memo"))

        # Removing an unknown id fails cleanly with a pinned store list hint
        rc = self.cli(["store", "remove", "no-such-id"])
        self.assertEqual(rc, 2, self.text())
        self.assertIn(cli_cmd.run_command(["store", "list"]), self.text())

        # Removing the remaining stores leaves 0 stores -> recall explains how to add stores
        self.assertEqual(self.cli(["store", "remove", "notes"]), 0, self.text())
        self.assertEqual(self.cli(["store", "remove", "chats"]), 0, self.text())
        self.assertEqual(self.cli(["store", "list"]), 0, self.text())
        self.assertIn("No stores are configured.", self.text())
        self.assertIn(cli_cmd.run_command("store look <path>"), self.text())

        empty_recall = self.mcp_recall("anything")
        self.assertIn("Antechamber has no stores yet.", empty_recall)
        self.assertIn(cli_cmd.run_command("store look <path>"), empty_recall)
        self.assertIn(cli_cmd.run_command("store add notes <path>"), empty_recall)

    def test_reload_route_requires_local_owner_credential(self):
        url = f"http://127.0.0.1:{self.port}/antechamber/stores/reload"
        # Anonymous -> 403
        self.assertEqual(self.http.post(url, {})[0], 403)
        # Room key -> 403
        self.assertEqual(self.http.post(url, {}, headers={"Authorization": f"Bearer {self.room_key}"})[0], 403)
        # Wrong owner credential -> 403
        self.assertEqual(self.http.post(url, {}, headers={"Authorization": "Bearer ak_owner_wrong"})[0], 403)
        # Forwarding header with real owner credential -> refused (403 from local_request)
        owner = self.kc.get("owner")
        self.assertIn(self.http.post(url, {}, headers={"Authorization": f"Bearer {owner}",
                                                       "X-Forwarded-For": "203.0.113.5"})[0], (403, 404))
        # Valid local owner -> 200
        code, body = self.http.post(url, {}, headers={"Authorization": f"Bearer {owner}"})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])

    def test_no_stores_help_fires_while_every_store_is_empty_and_stops_when_one_has_notes(self):
        # Default empty notes store -> shows no-stores help
        first = self.mcp_recall("anything at all")
        self.assertIn("Antechamber has no stores yet.", first)
        self.assertIn(cli_cmd.run_command("store look <path>"), first)

        # Adding a second empty notes store -> still every store is empty -> still shows no-stores help
        empty_dir = os.path.join(self.home, "empty-notes")
        os.makedirs(empty_dir)
        self.assertEqual(self.cli(["store", "add", "notes", empty_dir]), 0, self.text())
        still_empty = self.mcp_recall("anything at all")
        self.assertIn("Antechamber has no stores yet.", still_empty)

        # Adding one real note into that store and reloading -> miss now answers "No matches"
        _write(os.path.join(empty_dir, "hello.md"),
               "---\ntitle: Hello\n---\n\nThe amber lantern sits on the north windowsill.\n")
        owner = self.kc.get("owner")
        code, _ = self.http.post(f"http://127.0.0.1:{self.port}/antechamber/stores/reload", {},
                                 headers={"Authorization": f"Bearer {owner}"})
        self.assertEqual(code, 200)
        self.assertIn("No matches", self.mcp_recall("cobalt telescope blueprint"))
        self.assertIn("amber lantern", self.mcp_recall("amber lantern"))


class StoreSecurityAndFallbackTests(StoreCase):
    def test_store_add_enforces_path_policy_and_owner_credential(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        before_toml = _read(self.paths.settings)

        outside = os.path.join(self.tmp, "outside-home")
        os.makedirs(outside)
        ssh_dir = os.path.join(self.home, ".ssh")
        lib_keychains = os.path.join(self.home, "Library", "Keychains")
        nested_aws = os.path.join(self.home, "Documents", ".aws")
        not_vault = os.path.join(self.home, "plain-folder")
        good_notes = os.path.join(self.home, "good-notes")
        for d in (ssh_dir, lib_keychains, nested_aws, not_vault, good_notes):
            os.makedirs(d, exist_ok=True)
        escape_link = os.path.join(self.home, "escape-link")
        os.symlink(outside, escape_link)

        refused_cases = [
            (["store", "add", "notes", self.home], "not allowed"),
            (["store", "add", "notes", outside], "not allowed"),
            (["store", "add", "notes", ssh_dir], "not allowed"),
            (["store", "add", "notes", os.path.join(self.home, "Library")], "not allowed"),
            (["store", "add", "notes", lib_keychains], "not allowed"),
            (["store", "add", "notes", nested_aws], "not allowed"),
            (["store", "add", "notes", escape_link], "not allowed"),
            (["store", "add", "vault", not_vault], ".obsidian"),
            (["store", "add", "notes", good_notes, "--format", "claude"], "--format"),
        ]
        for argv, needle in refused_cases:
            with self.subTest(argv=argv):
                rc = self.cli(argv)
                self.assertEqual(rc, 2, self.text())
                self.assertIn(needle, self.text())
                self.assertEqual(_read(self.paths.settings), before_toml)

        # Owner credential required for add, list, remove
        for argv in (
            ["store", "add", "notes", good_notes],
            ["store", "list"],
            ["store", "remove", "notes"],
        ):
            with self.subTest(owner_missing=argv):
                self.assertEqual(self.cli(argv, keychain=FakeKeychain()), 4, self.text())
                wrong = FakeKeychain()
                wrong.set("owner", "ak_owner_wrong")
                self.assertEqual(self.cli(argv, keychain=wrong), 4, self.text())
                self.assertEqual(_read(self.paths.settings), before_toml)

    def test_store_add_restarts_service_when_reload_is_unavailable(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        good_notes = os.path.join(self.home, "good-notes")
        os.makedirs(good_notes)
        self.world.running = False
        restarts_before = self.world.restarts

        # Engine is stopped -> POST /antechamber/stores/reload gets None -> CLI restarts the service
        rc = self.cli(["store", "add", "notes", good_notes])
        self.assertEqual(rc, 0, self.text())
        self.assertEqual(self.world.restarts, restarts_before + 1)
        self.assertTrue(self.world.running)
        self.assertIn("Restarted the engine; this store is searchable now.", self.text())

    def test_vault_falls_back_to_plain_notes_when_download_fails(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        vault_dir = os.path.join(self.home, "my-vault")
        os.makedirs(os.path.join(vault_dir, ".obsidian"))
        self.world.running = False

        with patch.object(setup_stores, "_download", side_effect=OSError("offline")):
            rc = self.cli(["store", "add", "vault", vault_dir])
        self.assertEqual(rc, 0, self.text())
        self.assertIn("searched as plain notes", self.text())
        cfg = tomllib.loads(_read(self.paths.settings))
        self.assertEqual(len(cfg["adapters"]["notes"]), 2)

    def test_memories_alias_keeps_existing_section_to_avoid_duplicate_error(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        mem1 = os.path.join(self.home, "mem1")
        mem2 = os.path.join(self.home, "mem2")
        os.makedirs(mem1)
        os.makedirs(mem2)
        _write(self.paths.settings, _read(self.paths.settings) +
               f'\n[[adapters.memories]]\nid = "memories"\nfolder = {json.dumps(mem1)}\n')
        self.world.running = False

        rc = self.cli(["store", "add", "chatnotes", mem2])
        self.assertEqual(rc, 0, self.text())
        cfg = tomllib.loads(_read(self.paths.settings))
        self.assertNotIn("chatnotes", cfg["adapters"])
        self.assertEqual(len(cfg["adapters"]["memories"]), 2)
        self.assertEqual(adapters.check_config(dict(cfg, _config_dir=self.paths.config_dir)), [])


class EngineStatusAndCopyTests(StoreCase):
    def test_engine_status_reports_running_port_and_indexing_states(self):
        # Not set up yet
        self.assertEqual(self.cli(["engine", "status"]), 1, self.text())
        self.assertIn("8790", self.text())
        self.assertIn("not set up", self.text().lower())
        self.assertIn(cli_cmd.run_command(["connect", "claude-code"]), self.text())

        # Connected, running and ready
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertEqual(self.cli(["engine", "status"]), 0, self.text())
        self.assertIn("running", self.text().lower())
        self.assertIn("8790", self.text())
        self.assertIn("indexing: done", self.text())

        # Running and still indexing
        self.world.healthy = False
        self.world.indexing = True
        self.assertEqual(self.cli(["engine", "status"]), 0, self.text())
        self.assertIn("8790", self.text())
        self.assertIn("indexing: in progress", self.text())

        # Running but not ready
        self.world.indexing = False
        self.assertEqual(self.cli(["engine", "status"]), 1, self.text())
        self.assertIn("not ready", self.text().lower())
        self.assertIn("indexing: idle", self.text())

        # Stopped
        self.world.running = False
        self.assertEqual(self.cli(["engine", "status"]), 1, self.text())
        self.assertIn("not running", self.text().lower())
        self.assertIn("8790", self.text())
        self.assertIn(cli_cmd.run_command(["connect", "claude-code"]), self.text())

    def test_rooms_page_and_readme_wrong_words_are_fixed(self):
        js = Path(rooms_ui.PAGE_DIR, "rooms.js").read_text(encoding="utf-8")
        html_disk = Path(rooms_ui.PAGE_DIR, "index.html").read_text(encoding="utf-8")
        readme = Path(ROOT, "README.md").read_text(encoding="utf-8")

        self.assertNotIn("connects itself", js)
        self.assertNotIn(">engine status<", js)
        self.assertIn("antechamber engine status", js)
        self.assertIn('name="antechamber-connect-command"', html_disk)
        self.assertIn('name="antechamber-status-command"', html_disk)
        self.assertNotIn("update with `git pull`", readme)

        # Served HTML injects pinned commands via meta tags
        sent = {}
        class DummyHandler:
            remote_identity = None
            headers = {"Host": "127.0.0.1:8790"}
            client_address = ("127.0.0.1", 12345)
            def _send_bytes(self, code, body, ctype, headers=()):
                sent["code"] = code
                sent["body"] = body.decode("utf-8")
            def _send(self, code, obj):
                sent["code"] = code
                sent["obj"] = obj

        rooms_ui._serve_html(DummyHandler(), {})
        self.assertEqual(sent["code"], 200)
        self.assertIn(f'<meta name="antechamber-connect-command" content="{cli_cmd.run_command(["connect", "claude-code"])}">', sent["body"])
        self.assertIn(f'<meta name="antechamber-status-command" content="{cli_cmd.run_command(["engine", "status"])}">', sent["body"])


def _extract_antechamber_commands(text, is_js=False):
    """Extract every `antechamber <cmd...>` invocation from markdown code blocks/spans or JS <code> spans."""
    snippets = []
    if is_js:
        snippets.extend(re.findall(r"<code[^>]*>([^<]+)</code>", text))
    else:
        # Fenced code blocks
        for block in re.findall(r"```[^\n]*\n(.*?)```", text, flags=re.S):
            for line in block.splitlines():
                snippets.append(line.strip())
        # Inline backtick spans (outside fenced blocks)
        no_fences = re.sub(r"```[^\n]*\n.*?```", "", text, flags=re.S)
        snippets.extend(re.findall(r"`([^`\n]+)`", no_fences))

    found = []
    for raw in snippets:
        s = raw.strip()
        if not s or "${" in s:
            continue
        m = re.search(r"(?:^|\s)(?:uvx\s+--from\s+\S+\s+)?antechamber\s+(.+)$", s)
        if m:
            found.append((s, m.group(1).strip()))
        elif is_js:
            # Any literal command in a <code> tag in rooms.js that isn't a template expression must start with antechamber
            found.append((s, None))
    return found


class DocsAndSkillCommandsParseTest(unittest.TestCase):
    def test_every_antechamber_command_in_skill_docs_readme_and_rooms_js_parses(self):
        targets = [
            (Path(ROOT, "plugin", "skills", "antechamber", "SKILL.md"), False),
            (Path(ROOT, "README.md"), False),
            (Path(rooms_ui.PAGE_DIR, "rooms.js"), True),
        ] + [(Path(p), False) for p in sorted(glob.glob(os.path.join(ROOT, "docs", "*.md")))]

        parser = connect.parser()
        seen_cmds = set()
        total = 0

        for path, is_js in targets:
            text = path.read_text(encoding="utf-8")
            rel = os.path.relpath(path, ROOT)
            for snippet, rest in _extract_antechamber_commands(text, is_js=is_js):
                total += 1
                self.assertIsNotNone(rest, f"{rel}: non-antechamber command in <code>: {snippet!r}")
                argv = shlex.split(rest)
                try:
                    ns = parser.parse_args(argv)
                except SystemExit as e:
                    self.fail(f"{rel}: command failed to parse ({e}): {snippet!r} -> argv={argv!r}")
                sub = getattr(ns, "scmd", None) or getattr(ns, "ecmd", None) or getattr(ns, "rcmd", None) or getattr(ns, "jcmd", None)
                seen_cmds.add((ns.cmd, sub) if sub else (ns.cmd,))

        self.assertGreaterEqual(total, 15, f"expected >= 15 commands across docs/skill/rooms.js, got {total}")
        for expected in (
            ("connect",),
            ("store", "look"),
            ("store", "add"),
            ("store", "list"),
            ("store", "remove"),
            ("engine", "status"),
            ("rooms",),
            ("room", "private"),
        ):
            self.assertIn(expected, seen_cmds, f"expected command {expected} to appear in docs/skill/rooms.js")

    def test_skill_and_docs_never_reference_removed_setup_tools(self):
        for rel in ("plugin/skills/antechamber/SKILL.md", "docs/plugin-setup.md", "docs/settings.md"):
            text = Path(ROOT, rel).read_text(encoding="utf-8")
            self.assertNotIn("look_for_stores", text, rel)
            self.assertNotIn("setup_stores", text, rel)


if __name__ == "__main__":
    unittest.main()
