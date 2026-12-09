# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Room registry, badges, owner-only management, join codes, old typed names, and the sealed marker on every path."""

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import access
import adapters
import antechamber_recall as recall
import mcp_http
import recall_service
import rooms
from adapters import user_info
from adapters.user_info import SEALED_MARKER, Visibility

CONTRACT = {"id", "name", "app", "kind", "setup", "computer_id", "computer_name", "this_computer", "engine_location",
            "tunnel", "created", "last_seen", "private"}
LISTED = CONTRACT | {"agents", "shared_key", "reconnect_command"}   # listRooms also shows each room's agents, shared key and reconnect line


def badge(got, name):
    """The badge of the one agent named `name` in an enrol/join result or a keychain entry (badges keyed by id)."""
    agents = got["agents"]
    ids = [a["id"] for a in agents if a["name"] == name] if isinstance(agents, list) else \
        [i for i, n in agents.items() if n == name]
    assert len(ids) == 1, (name, agents)
    return got["badges"][ids[0]]


def aid(got, name):
    """The id of the one agent named `name` in a keychain entry ({id: name})."""
    ids = [i for i, n in got["agents"].items() if n == name]
    assert len(ids) == 1, (name, got["agents"])
    return ids[0]


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class RegistryCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "rooms.json"
        self.clock = Clock()
        self.reg = rooms.Registry(str(self.path), clock=self.clock)
        self.owner = self.reg.create_owner(computer_id="desk", computer_name="Desk Mac")

    def enrol(self, app="claude-code", computer="desk", name="", **kw):
        return self.reg.enrol(self.owner, app, computer, name or "Desk Mac", **kw)


class Registry(RegistryCase):
    def test_sealed_secret_is_created_once_and_owner_only(self):
        caller = self.reg.identify(self.enrol()["key"])
        path = Path(self.reg.seal_secret_path)
        self.assertEqual(path.parent, self.path.parent)
        self.assertFalse(path.exists())
        with patch.object(rooms.secrets, "token_bytes", return_value=b"s" * 32) as generate:
            first = caller.sealed_coin({"garnet", "drawer"})
            other_process = rooms.Registry(str(self.path), clock=self.clock)
            self.assertEqual(first, other_process._sealed_coin(caller.room_id, {"drawer", "garnet"}))
            generate.assert_called_once_with(32)
        self.assertIn(first, range(4))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn("s" * 32, self.path.read_text())

    def test_invalid_sealed_secret_warns_once_and_disables_the_marker(self):
        caller = self.reg.identify(self.enrol()["key"])
        path = Path(self.reg.seal_secret_path)
        words = {"garnet", "drawer"}
        self.assertIn(caller.sealed_coin(words), range(4))
        info = path.stat()
        for failure in ("mode", "owner", "read"):
            with self.subTest(failure=failure):
                path.chmod(0o644 if failure == "mode" else 0o600)
                with self.assertLogs("antechamber.rooms", "WARNING") as logs:
                    with contextlib.ExitStack() as stack:
                        if failure == "owner":
                            stack.enter_context(patch.object(rooms.os, "fstat", return_value=SimpleNamespace(
                                st_mode=info.st_mode, st_uid=info.st_uid + 1)))
                        if failure == "read":
                            stack.enter_context(patch.object(self.reg, "_seal_secret", side_effect=PermissionError))
                        self.assertIsNone(caller.sealed_coin(words))
                        self.assertIsNone(caller.sealed_coin(words))
                self.assertEqual(len(logs.output), 1)
                self.assertIn("could not read a valid secret", logs.output[0])
                path.chmod(0o600)
                self.assertIn(caller.sealed_coin(words), range(4))

    def test_hourly_limit_is_per_room_and_survives_registry_reload(self):
        first, second = (self.reg.identify(self.enrol(app)["key"]) for app in ("codex", "claude-code"))
        for _ in range(10):
            self.assertTrue(first.spend_sealed_probe())
        reopened = rooms.Registry(str(self.path), clock=self.clock)
        self.assertFalse(reopened._spend_sealed_probe(first.room_id))
        self.assertTrue(second.spend_sealed_probe())
        self.clock.now += 3599
        self.assertFalse(first.spend_sealed_probe())
        self.clock.now += 1
        self.assertTrue(first.spend_sealed_probe())

    def test_file_is_owner_only_and_keeps_only_hashes(self):
        got = self.enrol(agents=["helper"])
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        raw = self.path.read_text()
        for secret in (self.owner, got["key"], badge(got, "helper")):
            self.assertNotIn(secret, raw)

    def test_a_new_room_starts_without_private_access(self):
        room = self.enrol()["room"]
        self.assertEqual(set(room), CONTRACT)
        self.assertFalse(room["private"])
        self.assertIsNone(room["last_seen"])
        self.assertEqual(room["name"], "Claude Code · Desk Mac")

    def test_one_room_per_app_and_computer(self):
        first = self.enrol()
        self.reg.set_room_private(self.owner, first["room"]["id"], True)
        again = self.enrol()                         # a second plugin, a reinstall or an upgrade on the same app
        self.assertEqual(again["room"]["id"], first["room"]["id"])
        self.assertTrue(again["room"]["private"])     # the grant stays
        with self.assertRaises(ValueError):           # still one record per (app, computer), whatever the kind
            self.enrol(kind="remote")
        other_app = self.enrol(app="codex")
        other_computer = self.enrol(computer="laptop", name="Travel laptop")
        ids = {first["room"]["id"], other_app["room"]["id"], other_computer["room"]["id"]}
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(self.reg.list_rooms(self.owner)), 3)

    def test_two_plugins_on_one_app_share_the_key_and_badges(self):
        first = self.enrol(agents=["helper"])
        second = self.enrol(agents=["helper", "scribe"])      # the second plugin reuses the key it finds
        self.assertIsNone(second["key"])
        self.assertEqual([a["name"] for a in second["agents"]], ["scribe"])   # only the agent with no badge yet gets one
        self.assertEqual(self.reg.identify(first["key"], badge(first, "helper")).agent, "helper")
        self.assertEqual(self.reg.identify(first["key"], badge(second, "scribe")).agent, "scribe")

    def test_explicit_rotation_replaces_the_key(self):
        first = self.enrol(agents=["helper"])
        self.reg.set_room_private(self.owner, first["room"]["id"], True)
        with self.assertRaises(rooms.NotOwner):
            self.reg.rotate_room_key(first["key"], first["room"]["id"])
        rotated = self.reg.rotate_room_key(self.owner, first["room"]["id"], agents=["helper"])
        self.assertEqual(rotated["room"]["id"], first["room"]["id"])
        self.assertTrue(rotated["room"]["private"])
        self.assertIsNone(self.reg.identify(first["key"]))
        self.assertIsNone(self.reg.identify(rotated["key"], badge(first, "helper")))
        self.assertEqual(self.reg.identify(rotated["key"], badge(rotated, "helper")).agent, "helper")

    def test_rotation_voids_badges_of_agents_left_out(self):
        first = self.enrol(agents=["helper", "scribe"])
        for agents in (["helper"], []):
            with self.subTest(agents=agents):
                old = first if agents else self.reg.rotate_room_key(self.owner, first["room"]["id"], ["scribe"])
                rotated = self.reg.rotate_room_key(self.owner, first["room"]["id"], agents=agents)
                for old_badge in old["badges"].values():
                    self.assertIsNone(self.reg.identify(rotated["key"], old_badge))
                self.assertIsNotNone(self.reg.identify(rotated["key"]))

    def test_cancel_is_for_good_and_leaves_other_rooms(self):
        a, b = self.enrol(agents=["helper"]), self.enrol(app="codex", agents=["helper"])
        self.reg.set_room_private(self.owner, a["room"]["id"], True)
        self.reg.cancel_room_key(self.owner, a["room"]["id"])
        self.assertIsNone(self.reg.identify(a["key"]))
        self.assertIsNone(self.reg.identify(a["key"], badge(a, "helper")))
        self.assertEqual(self.reg.identify(b["key"], badge(b, "helper")).agent, "helper")
        back = self.enrol(agents=["helper"])
        self.assertNotEqual(back["room"]["id"], a["room"]["id"])
        self.assertFalse(back["room"]["private"])     # enrolling again inherits nothing
        self.assertIsNone(self.reg.identify(back["key"], badge(a, "helper")))


class Badges(RegistryCase):
    def test_writer_comes_from_the_badge_never_the_request(self):
        got = self.enrol(agents=["helper", "scribe"])
        caller = self.reg.identify(got["key"], badge(got, "scribe"))
        scribe = {"id": caller.agent_id, "name": "scribe"}
        self.assertTrue(caller.agent_id.startswith("agent_"))
        self.assertEqual(rooms.writer(caller, requested="helper"), scribe)
        self.assertEqual(rooms.writer(caller, requested=None), scribe)
        self.assertEqual({a["id"] for a in got["agents"]}, {caller.agent_id,
                         self.reg.identify(got["key"], badge(got, "helper")).agent_id})
        with self.assertRaises(PermissionError):
            rooms.writer(self.reg.identify(got["key"]), requested="helper")   # no badge: no write

    def test_badge_from_another_room_is_refused(self):
        a, b = self.enrol(agents=["helper"]), self.enrol(app="codex", agents=["helper"])
        self.assertIsNone(self.reg.identify(a["key"], badge(b, "helper")))
        self.assertIsNone(self.reg.identify(a["key"], "ak_badge_made_up"))

    def test_owner_adds_a_badge_and_a_new_one_replaces_the_old(self):
        got = self.enrol(agents=["helper"])
        fresh = self.reg.add_badge(self.owner, got["room"]["id"], "helper")
        self.assertIsNone(self.reg.identify(got["key"], badge(got, "helper")))
        self.assertEqual(self.reg.identify(got["key"], fresh).agent, "helper")
        with self.assertRaises(rooms.NotOwner):
            self.reg.add_badge(got["key"], got["room"]["id"], "intruder")


class OwnerOnly(RegistryCase):
    def test_room_keys_badges_and_strangers_cannot_manage(self):
        got = self.enrol(agents=["helper"])
        rid = got["room"]["id"]
        for cred in (got["key"], badge(got, "helper"), "", None, "ak_owner_wrong"):
            with self.subTest(cred=cred):
                self.assertFalse(self.reg.is_owner(cred))
                for call in (lambda: self.reg.list_rooms(cred), lambda: self.reg.set_room_private(cred, rid, True),
                             lambda: self.reg.cancel_room_key(cred, rid), lambda: self.reg.make_join_code(cred, "codex"),
                             lambda: self.reg.legacy_names(cred), lambda: self.reg.clear_legacy_names(cred),
                             lambda: self.reg.enrol(cred, "codex", "desk")):
                    with self.assertRaises(rooms.NotOwner):
                        call()
        self.assertFalse(self.reg.list_rooms(self.owner)[0]["private"])
        self.assertIsNotNone(self.reg.identify(got["key"]))

    def test_one_owner_credential_per_engine(self):
        with self.assertRaises(FileExistsError):
            self.reg.create_owner()


class Contract(RegistryCase):
    def test_list_rooms_fields_order_and_last_seen(self):
        here = self.enrol()
        laptop = self.enrol(computer="laptop", name="Travel laptop")
        phone = self.enrol(app="phone", computer="phone-1", kind="remote", name="Phone via tunnel")
        listed = self.reg.list_rooms(self.owner)
        self.assertTrue(all(set(r) == LISTED for r in listed))
        self.assertEqual([r["id"] for r in listed], [here["room"]["id"], laptop["room"]["id"], phone["room"]["id"]])
        self.assertEqual([r["this_computer"] for r in listed], [True, False, False])
        self.assertEqual({r["engine_location"] for r in listed}, {"local"})
        self.assertEqual(listed[2]["name"], "Phone via tunnel")
        self.assertEqual(listed[0]["reconnect_command"], rooms.run_command(["connect", "claude-code"]))
        self.assertEqual(listed[2]["reconnect_command"], rooms.run_command(["connect", "Phone via tunnel"]))
        self.assertIn("'Phone via tunnel'", listed[2]["reconnect_command"])
        self.assertIsNone(listed[1]["last_seen"])          # "Not seen yet"
        self.reg.identify(laptop["key"])
        seen = {r["id"]: r for r in self.reg.list_rooms(self.owner)}
        self.assertIsNotNone(seen[laptop["room"]["id"]]["last_seen"])

    def test_list_rooms_order_is_oldest_first_with_id_tiebreak_and_ignores_last_seen(self):
        first = self.enrol(app="claude-code")
        self.clock.now += 10
        second = self.enrol(app="codex")
        self.clock.now += 10
        third = self.enrol(app="antigravity")
        # Updating last_seen on newer rooms never moves them ahead of older ones
        self.clock.now += 100
        self.reg.identify(third["key"])
        self.clock.now += 100
        self.reg.identify(second["key"])
        want = [first["room"]["id"], second["room"]["id"], third["room"]["id"]]
        for _ in range(3):
            self.assertEqual([r["id"] for r in self.reg.list_rooms(self.owner)], want)
        # Ties in created timestamp break deterministically by room id
        tied_a = self.enrol(app="claude-code", computer="laptop", name="Laptop")
        tied_b = self.enrol(app="codex", computer="laptop", name="Laptop")
        self.assertEqual(tied_a["room"]["created"], tied_b["room"]["created"])
        self.reg.identify(tied_b["key"])
        self.clock.now += 100
        self.reg.identify(tied_a["key"])
        tied_want = sorted([tied_a["room"]["id"], tied_b["room"]["id"]])
        listed_ids = [r["id"] for r in self.reg.list_rooms(self.owner)]
        self.assertEqual(listed_ids, want + tied_want)

    def test_private_switch_persists_after_a_fresh_read(self):
        got = self.enrol()
        self.reg.set_room_private(self.owner, got["room"]["id"], True)
        again = rooms.Registry(str(self.path))
        self.assertTrue(again.list_rooms(self.owner)[0]["private"])
        self.assertTrue(again.identify(got["key"]).private)
        with self.assertRaises(KeyError):
            self.reg.set_room_private(self.owner, "room_missing", True)

    def test_cancelling_the_last_room_leaves_the_engine_usable(self):
        got = self.enrol()
        self.assertEqual(self.reg.cancel_room_key(self.owner, got["room"]["id"])["rooms_left"], 0)
        self.assertEqual(self.reg.list_rooms(self.owner), [])
        self.assertIsNone(self.reg.identify(got["key"]))
        with self.assertRaises(KeyError):
            self.reg.cancel_room_key(self.owner, got["room"]["id"])
        self.assertIsNotNone(self.reg.identify(self.enrol()["key"]))


class JoinCodes(RegistryCase):
    def test_code_joins_once_with_private_access_off(self):
        made = self.reg.make_join_code(self.owner, "antigravity")
        self.assertEqual(set(made), {"code", "command", "expires_at"})
        self.assertEqual(made["command"], rooms.run_command(["connect", "antigravity", "--join", made["code"]]))
        self.assertIn("uvx --from git+https://github.com/SolanceLab/antechamber@v", made["command"])
        self.assertEqual(rooms._parse(made["expires_at"]), self.clock.now + 15 * 60)
        joined = self.reg.redeem_join_code(made["code"].lower(), "Travel laptop", agents=["helper"])
        self.assertEqual(joined["room"]["app"], "antigravity")
        self.assertFalse(joined["room"]["private"])
        self.assertFalse(joined["room"]["this_computer"])
        self.assertEqual(self.reg.identify(joined["key"], badge(joined, "helper")).agent, "helper")
        with self.assertRaises(rooms.JoinRefused):
            self.reg.redeem_join_code(made["code"], "Second laptop")
        self.assertTrue(self.reg.is_owner(self.owner))        # joining never starts a second engine
        self.assertEqual(json.loads(self.path.read_text())["computer_id"], "desk")

    def test_code_cannot_replace_an_existing_room_or_inherit_its_grant(self):
        here = self.enrol(agents=["helper"])
        self.reg.set_room_private(self.owner, here["room"]["id"], True)
        made = self.reg.make_join_code(self.owner, "claude-code")
        with self.assertRaises(rooms.JoinRefused):
            self.reg.redeem_join_code(made["code"], "Desk Mac", agents=["helper"], computer_key=here["key"])
        caller = self.reg.identify(here["key"], badge(here, "helper"))   # the existing key and badge still work
        self.assertEqual((caller.room_id, caller.agent, caller.private), (here["room"]["id"], "helper", True))
        self.assertEqual(len(self.reg.list_rooms(self.owner)), 1)
        joined = self.reg.redeem_join_code(made["code"], "Travel laptop")   # unused, still good elsewhere
        self.assertNotEqual(joined["room"]["id"], here["room"]["id"])
        self.assertFalse(joined["room"]["private"])
        self.assertFalse(self.reg.identify(joined["key"]).private)

    def test_expired_and_replaced_codes_are_refused(self):
        old = self.reg.make_join_code(self.owner, "codex")
        new = self.reg.make_join_code(self.owner, "codex")
        with self.assertRaises(rooms.JoinRefused):
            self.reg.redeem_join_code(old["code"], "Travel laptop")
        self.clock.now += 15 * 60
        with self.assertRaises(rooms.JoinRefused):
            self.reg.redeem_join_code(new["code"], "Travel laptop")
        with self.assertRaises(rooms.JoinRefused):
            self.reg.redeem_join_code("NOPE-NOPE-NOPE", "Travel laptop")
        self.assertEqual(self.reg.list_rooms(self.owner), [])


class LegacyNames(RegistryCase):
    def test_read_once_reported_and_clearable(self):
        calls = []

        def read_old():
            calls.append(1)
            return [" desktop ", "group", ""]
        self.assertEqual(self.reg.legacy_names(self.owner, read_old), ["desktop", "group"])
        self.assertEqual(self.reg.legacy_names(self.owner, read_old), ["desktop", "group"])
        self.assertEqual(len(calls), 1)
        self.reg.clear_legacy_names(self.owner)
        self.assertEqual(self.reg.legacy_names(self.owner, read_old), [])
        self.assertEqual(len(calls), 1)


class EnginePaths(unittest.TestCase):
    """The rooms at the engine's doors: MCP tools, the recall route and the management routes."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.notebook = root / "you.json"
        fact = lambda fid, section, text, quote, mid, private: {
            "id": fid, "section": section, "fact": text, "quote": quote, "private": private,
            "said_on": "2026-12-01", "source": {"site": "claude", "conversation_id": "conversation",
                                                "title": "Weekend chat", "message_id": mid, "message_ids": [mid]}}
        self.doc = {
            "sections": [{"id": "home", "name": "Home", "starting_page": "Moonstone cupboard"},
                         {"id": "hobbies", "name": "Hobbies", "starting_page": ""}],
            "allowed_channels": ["desktop", "Claude Code · Desk Mac"],
            "facts": [fact("fact-hobby", "hobbies", "I collect astrolabes", "Astrolabes are my favourite",
                           "hobby-turn", False),
                      fact("fact-home", "home", "I keep a sunstone", "My sunstone lives in the garnet drawer",
                           "home-turn", True)],
        }
        self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")
        (root / "conversations.json").write_text(json.dumps([{
            "uuid": "conversation", "name": "Weekend chat",
            "chat_messages": [{"uuid": mid, "sender": "human", "text": text, "created_at": "2026-12-01"}
                              for mid, text in [("hobby-turn", "Astrolabes are my favourite"),
                                                ("home-turn", "My sunstone lives in the garnet drawer by crystal lanterns"),
                                                ("next-turn", "The shared marmalade recipe")]],
        }]), encoding="utf-8")
        chatnotes = root / "chatnotes"
        chatnotes.mkdir()
        (chatnotes / "conversation.json").write_text(json.dumps({
            "conversation_id": "conversation", "title": "Weekend chat",
            "memories": [{"topic": "Rocks", "summary": "A quartz geode", "source_line_ids": ["home-turn"]}],
        }), encoding="utf-8")
        cfg = {"_config_dir": str(root), "index": {"dir": "indexes"},
               "adapters": {"user_info": [{"id": "user-info", "folder": "."}],
                            "chats": [{"id": "history", "format": "claude", "path": "conversations.json"}],
                            "chatnotes": [{"id": "chatnotes", "folder": "chatnotes", "export": "conversations.json"}]}}
        self.enterContext(patch.dict(recall.SHELVES, clear=True))
        self.enterContext(patch.dict(recall.KINDS))
        self.enterContext(patch.object(recall, "PUBLIC_SHELVES", []))
        self.enterContext(patch.dict(mcp_http.C._d, {"adapters": cfg["adapters"], "mcp": {}, "remote": {},
                                                     "rooms": {"path": str(root / "rooms.json")}}))
        self.enterContext(patch.dict(os.environ, {"ANTECHAMBER_MCP_KEY": "", "ANTECHAMBER_CHANNEL": ""}))
        self.assertEqual(adapters.check_config(cfg), [])
        recall.load_configured(specs=[], cfg=cfg)
        refreshed = adapters.refresh_all(recall.PUBLIC_SHELVES)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        self.reg = rooms.default()
        self.owner = self.reg.create_owner(computer_id="desk", computer_name="Desk Mac")
        self.barred = self.reg.enrol(self.owner, "claude-code", "desk", "Desk Mac", agents=["helper"])
        self.allowed = self.reg.enrol(self.owner, "codex", "desk", "Desk Mac", agents=["helper"])
        self.reg.set_room_private(self.owner, self.allowed["room"]["id"], True)

    def call(self, key, tool, badge=None, access=None, **arguments):
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": arguments}}).encode()
        headers = {"Authorization": f"Bearer {key}", "Content-Length": str(len(raw))}
        if badge:
            headers["X-Antechamber-Badge"] = badge
        out = []
        h = SimpleNamespace(remote_identity=access, rfile=io.BytesIO(raw), headers=headers,
                            _send=lambda code, obj: out.append((code, obj)))
        mcp_http.route_mcp(h)
        return out[0]

    def text(self, key, tool, **arguments):
        code, response = self.call(key, tool, **arguments)
        self.assertEqual(code, 200, response)
        return response["result"]["content"][0]["text"]

    def assert_sealed(self, text):
        self.assertEqual(text.count(SEALED_MARKER), 1)
        for leak in ("sunstone", "garnet", "drawer", "fact-home", "home-turn", "Home", "Weekend chat", "2026-12-01"):
            self.assertNotIn(leak, text.replace(SEALED_MARKER, ""))

    def test_marker_text_carries_nothing_but_private(self):
        for word in ("sunstone", "garnet", "Home", "1", "facts", "records"):
            self.assertNotIn(word, SEALED_MARKER)
        self.assertIn("private", SEALED_MARKER)
        self.assertIn("own words", SEALED_MARKER)

    def test_a_two_word_match_can_seal_on_each_search_path(self):
        key = self.barred["key"]
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            self.assertEqual(self.text(key, "recall", query="garnet drawer"), SEALED_MARKER)
            self.assert_sealed(self.text(key, "search_store", store="user-info", query="garnet drawer"))
            self.assert_sealed(self.text(key, "search_store", store="history", query="garnet drawer"))
            out = recall.recall("garnet drawer", room=self.reg.identify(key))
        self.assertEqual((out["winners"], out["sealed"]), ([], SEALED_MARKER))

    def test_hidden_chat_lines_and_notes_can_seal_on_each_search_path(self):
        for store, query in (("history", "crystal lanterns"), ("chatnotes", "quartz geode")):
            with self.subTest(store=store), patch.object(rooms.Registry, "_sealed_coin", return_value=2):
                self.assertEqual(self.text(self.barred["key"], "recall", query=query), SEALED_MARKER)
                result = self.text(self.barred["key"], "search_store", store=store, query=query)
                self.assert_sealed(result)
                self.assertNotIn(query, result)
                allowed = self.text(self.allowed["key"], "search_store", store=store, query=query)
                self.assertIn("crystal lanterns", allowed)  # search displays the cited line for both adapters
                self.assertNotIn(SEALED_MARKER, allowed)

    def test_identical_word_sets_agree_across_search_routes(self):
        key = self.barred["key"]
        expected = SEALED_MARKER in self.text(key, "recall", query="garnet drawer")
        for _ in range(3):
            self.assertEqual(SEALED_MARKER in self.text(key, "recall", query="garnet drawer"), expected)
            self.assertEqual(SEALED_MARKER in self.text(key, "search_store", store="user-info",
                                                     query="DRAWER, the garnet drawer!"), expected)
            self.assertNotIn("sealed", self.route_recall(key, q="garnet drawer")[1])

    def test_marker_rates_for_distinct_probes(self):
        with patch.object(rooms.secrets, "token_hex", return_value="0000000000000001"):
            room = self.reg.enrol(self.owner, "antigravity", "desk", "Desk Mac")
        self.enterContext(patch.object(rooms.Registry, "_seal_secret", return_value=b"s" * 32))
        self.enterContext(patch.dict(mcp_http.C._d["rooms"], sealed_probes_per_hour=1000))
        probes = [f"probe{i}" for i in range(500)]
        vis = Visibility(recall.SHELVES.values(), None, self.reg.identify(room["key"]))
        # The marker's match now comes from the ranked search (recall decides it) and is passed in; the coin is unchanged.
        for words, matched, expected in (("garnet drawer", True, 0.75), ("garnet marmalade", False, 0.25)):
            with self.subTest(words=words):
                rate = sum(vis.room.spend_sealed_probe() and vis.sealed_marker(f"{words} {probe}", matched)
                           for probe in probes) / len(probes)
                self.assertAlmostEqual(rate, expected, delta=0.09)

    def test_coin_uses_all_normalized_query_words_with_one_probe_per_search(self):
        people = SimpleNamespace(name="people", people=True, fact_ids=lambda: ["note"],
                                 fact=lambda item_id: {"text": "sapphire", "metadata": {"private": True}})
        self.enterContext(patch.dict(recall.SHELVES, people=people))
        key, room_id = self.barred["key"], self.barred["room"]["id"]
        with patch.object(self.reg, "_sealed_coin", wraps=self.reg._sealed_coin) as coin:
            for i, word in enumerate(("", "sunstone", "lanterns", "geode", "sapphire", "zqxmadeup"), 1):
                recall.recall(f"astrolabes marmalade {word}", room=self.reg.identify(key),
                              shelves=["user-info"], solo=True)
                coin.assert_called_with(room_id, set(f"astrolabes marmalade {word}".split()))
                self.assertEqual(len(self.reg._read_required()["rooms"][room_id]["sealed_probes"]), i)
            self.assertEqual(coin.call_count, 6)

    def test_hidden_notebook_and_chat_words_do_not_change_coin_or_probe_cost(self):
        key, room_id = self.barred["key"], self.barred["room"]["id"]
        chat_path = self.notebook.with_name("conversations.json")
        chats = json.loads(chat_path.read_text(encoding="utf-8"))
        attempts = []
        sealed_coin = rooms.Registry._sealed_coin

        def record_coin(registry, room, words):
            bucket = sealed_coin(registry, room, words)
            attempts.append((room, words, bucket))
            return bucket

        def search(word, spent):
            self.text(key, "recall", query=f"ASTROLABES, garnet and {word}!")
            self.assertEqual(len(self.reg._read_required()["rooms"][room_id]["sealed_probes"]), spent)

        with patch.object(rooms.Registry, "_sealed_coin", autospec=True, side_effect=record_coin):
            search("notebookonly", 1)
            search("chatonly", 2)
            self.doc["facts"][1]["quote"] += " notebookonly"
            self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")
            chats[0]["chat_messages"][1]["text"] += " chatonly"
            chat_path.write_text(json.dumps(chats), encoding="utf-8")
            self.assertNotIn("error", adapters.refresh_all(recall.PUBLIC_SHELVES)["history"])
            search("notebookonly", 3)
            search("chatonly", 4)
        self.assertEqual(len(attempts), 4)
        self.assertEqual(attempts[:2], attempts[2:])
        for (room, words, _), word in zip(attempts[:2], ("notebookonly", "chatonly")):
            self.assertEqual((room, words), (room_id, {"astrolabes", "garnet", word}))

    def test_every_coin_bucket_runs_the_same_second_ranking(self):
        # Replaces the rare-word hunt check: whatever the coin says, the marker work is one extra fusion.
        key = self.barred["key"]
        real = recall._fuse
        for bucket in (0, 1, 2, 3, None):
            for query, matched in (("crystal lanterns", True), ("zqxmadeup xyzunknown", False)):
                with (self.subTest(bucket=bucket, query=query),
                      patch.object(recall, "_fuse", wraps=real) as fuse,
                      patch.object(rooms.Registry, "_sealed_coin", return_value=bucket)):
                    out = recall.recall(query, room=self.reg.identify(key), shelves=["history"], solo=True)
                    self.assertEqual(fuse.call_count, 2)
                    self.assertEqual("sealed" in out, bucket == 0 or (bucket in (1, 2) and matched))

    def test_a_single_distinct_content_word_spends_a_probe_but_never_marks(self):
        room_id = self.barred["room"]["id"]
        with patch.object(rooms.Registry, "_sealed_coin", return_value=0) as coin:
            for i, query in enumerate(("sunstone", "Sunstone, SUNSTONE!", "tell me about the sunstone"), 1):
                self.assertNotIn(SEALED_MARKER, self.text(self.barred["key"], "recall", query=query))
                self.assertEqual(len(self.reg._read_required()["rooms"][room_id]["sealed_probes"]), i)
            coin.assert_not_called()

    def test_search_routes_share_the_configured_probe_budget(self):
        key = self.barred["key"]
        self.enterContext(patch.dict(mcp_http.C._d["rooms"], sealed_probes_per_hour=2))
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            self.assertNotIn(SEALED_MARKER, self.text(key, "recall", query="zqxmadeup xyzunknown"))
            self.assertEqual(self.text(key, "recall", query="garnet drawer"), SEALED_MARKER)
        mixed = self.text(key, "search_store", store="user-info", query="garnet drawer")
        self.assertNotIn(SEALED_MARKER, mixed)
        self.assertNotIn("I keep a sunstone", mixed)
        self.assertIn("I keep a sunstone", self.text(self.allowed["key"], "recall", query="garnet drawer"))

    def test_probe_is_spent_before_the_notebook_is_read(self):
        key, room_id = self.barred["key"], self.barred["room"]["id"]
        read_notebook = user_info.read_notebook

        def read_after_probe(path):
            self.assertEqual(len(self.reg._read_required()["rooms"][room_id]["sealed_probes"]), 1)
            return read_notebook(path)

        with patch.object(user_info, "read_notebook", side_effect=read_after_probe) as read:
            self.text(key, "recall", query="zqxmadeup xyzunknown")
            read.assert_called_once()

    def test_a_private_fact_marks_only_when_it_ranks_and_holds_two_words_of_the_question(self):
        # The marker follows the ranked search, and the fact must hold two distinct words of the question: one shared
        # word plus filler marks nothing. The coin still sees the full word sets.
        self.doc["facts"][0]["private"] = True
        self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1) as coin:
            for query in ("garnet astrolabes", "garnet zeppelin"):
                self.assertNotIn(SEALED_MARKER, self.text(self.barred["key"], "recall", query=query))
            self.assertIn(SEALED_MARKER, self.text(self.barred["key"], "recall", query="garnet drawer astrolabes"))
            self.assertEqual([call.args[1] for call in coin.call_args_list],
                             [{"garnet", "astrolabes"}, {"garnet", "zeppelin"}, {"garnet", "drawer", "astrolabes"}])

    def test_a_private_notebook_fact_on_a_siloed_or_unreadable_shelf_never_marks(self):
        # The silo (or an unreadable registry) refuses the private fact too, so privacy is not the only reason it
        # is withheld: no marker for the barred agent, coin forced to 1. Control: on a shared shelf it marks.
        key = self.barred["key"]
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            self.assert_sealed(self.text(key, "search_store", store="user-info", query="garnet drawer"))
            self.reg.set_shelf_siloed(self.owner, "user-info", True, recall.SHELVES.values())
            self.assertNotIn(SEALED_MARKER, self.text(key, "search_store", store="user-info", query="garnet drawer"))
            self.reg.set_shelf_siloed(self.owner, "user-info", False, recall.SHELVES.values())
            self.assertEqual(self.text(key, "search_store", store="user-info", query="garnet drawer"), SEALED_MARKER)
            with patch.object(access.Snapshot, "load", return_value=access.Snapshot(unreadable=True)):
                self.assertNotIn(SEALED_MARKER, self.text(key, "search_store", store="user-info", query="garnet drawer"))

    def test_a_barred_room_cannot_tell_a_private_id_from_a_missing_one(self):
        key = self.barred["key"]
        for store, hidden in (("user-info", "fact-home"), ("history", "home-turn")):
            self.assertEqual(self.call(key, "open_item", store=store, id="no-such-id"),
                             self.call(key, "open_item", store=store, id=hidden))
        self.assertTrue(self.call(self.allowed["key"], "open_item", store="user-info", id="no-such-id")[1]
                        ["result"]["isError"])                    # a room with access still gets "not found"

    def test_chat_note_drawn_from_a_private_line_is_hidden_on_open(self):
        allowed = recall.recall("quartz geode", room=self.reg.identify(self.allowed["key"]),
                                shelves=["chatnotes"], solo=True)
        note_id = allowed["winners"][0]["id"]
        self.assertIn("quartz geode", self.text(self.allowed["key"], "open_item", store="chatnotes", id=note_id))
        self.assertEqual(self.call(self.barred["key"], "open_item", store="chatnotes", id=note_id),
                         self.call(self.barred["key"], "open_item", store="chatnotes", id="missing"))

    def test_an_edit_not_yet_refreshed_leaves_no_stale_marker(self):
        key = self.barred["key"]
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            self.doc["facts"][1]["quote"] = "Tucked in the sandstone cabinet"
            self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")
            adapters.refresh_all(recall.PUBLIC_SHELVES)
            self.assertEqual(self.text(key, "recall", query="sandstone cabinet"), SEALED_MARKER)
            self.doc["facts"][1]["quote"] = "It moved to the oak chest"   # the index still holds the old words
            self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")
            self.assertNotIn(SEALED_MARKER, self.text(key, "search_store", store="user-info", query="sandstone cabinet"))
            # Ranking reads the index, so words only in the unrefreshed file rank nothing yet (the old whole-vault
            # hunt read the file); after a refresh the edited private fact ranks and marks.
            self.assertNotIn(SEALED_MARKER, self.text(key, "recall", query="oak chest"))
            adapters.refresh_all(recall.PUBLIC_SHELVES)
            self.assertEqual(self.text(key, "recall", query="oak chest"), SEALED_MARKER)

    def test_people_facts_are_checked_by_the_engine(self):
        facts = {"card-name": ("Robin Vale, they/them", {"identity": True}),
                 "card-shared": ("Robin plays the oboe", {"private": False}),
                 "card-private": ("Robin is moving to Lisbon", {"private": True}),
                 "card-unflagged": ("Robin's sister is Ada", {})}
        items = {fid: {"id": fid, "kind": "note", "text": text, "title": "Robin", "metadata": meta}
                 for fid, (text, meta) in facts.items()}
        people = SimpleNamespace(
            name="people", people=True, rides_with=None, seeded_by=None, index=None,
            active=lambda: True, search=lambda q, ctx: [it for it in items.values()
                                                       if set(q.lower().split()) & set(it["text"].lower().split())],
            fact=lambda fid: items.get(fid), open=lambda fid: items[fid]["text"])
        vis = lambda key: recall_service.antechamber_recall.Visibility(  # noqa: E731
            recall.SHELVES.values(), None, self.reg.identify(key))
        barred, allowed = vis(self.barred["key"]), vis(self.allowed["key"])
        pool = list(items.values())
        self.assertEqual({it["id"] for it in allowed.filter_pool(people, pool)}, set(items))
        self.assertFalse(allowed.sealed_marker("moving Lisbon"))
        self.assertEqual({it["id"] for it in barred.filter_pool(people, pool)}, {"card-name", "card-shared"})
        # Private facts stay in the ranked pool (held), at their place, for the marker; nothing else does.
        held = {it["id"] for it in barred.ranked_pools["people"] if id(it) in barred.private_held["people"]}
        self.assertEqual(held, {"card-private", "card-unflagged"})
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            self.assertTrue(barred.sealed_marker("moving Lisbon", True))
            self.assertFalse(barred.sealed_marker("moving Lisbon", False))
            self.assertFalse(barred.sealed_marker("moving", True))      # one word: no coin, no marker
        for item_id in ("card-private", "card-unflagged", "card-missing"):
            with self.assertRaisesRegex(ValueError, "^not found$"):
                barred.open_item(people, item_id)
        self.assertEqual(vis(self.barred["key"]).open_item(people, "card-name"), "Robin Vale, they/them")
        self.assertEqual(vis(self.allowed["key"]).open_item(people, "card-private"), "Robin is moving to Lisbon")
        legacy = recall_service.antechamber_recall.Visibility(recall.SHELVES.values(), None)   # shared key
        self.assertEqual({it["id"] for it in legacy.filter_pool(people, pool)}, {"card-name", "card-shared"})
        self.assertFalse(legacy.sealed_marker("moving Lisbon", True))

    def test_people_search_takes_the_live_flag_not_the_index(self):
        indexed = {"card-oboe": {"id": "card-oboe", "kind": "note", "text": "Robin plays the oboe", "title": "Robin",
                                 "metadata": {"private": False}},
                   "card-gone": {"id": "card-gone", "kind": "note", "text": "Robin had a kite", "title": "Robin",
                                 "metadata": {"private": False}}}
        live = {"card-oboe": dict(indexed["card-oboe"], metadata={"private": False})}
        people = SimpleNamespace(name="people", people=True, fact=lambda fid: live.get(fid))
        vis = lambda: recall_service.antechamber_recall.Visibility(  # noqa: E731
            recall.SHELVES.values(), None, self.reg.identify(self.barred["key"]))
        pool = list(indexed.values())
        shared = vis()
        self.assertEqual([it["id"] for it in shared.filter_pool(people, pool)], ["card-oboe"])
        live["card-oboe"] = dict(indexed["card-oboe"], metadata={"private": True})   # switched; index not refreshed
        switched = vis()
        self.assertEqual(switched.filter_pool(people, pool), [])
        live["card-oboe"] = dict(indexed["card-oboe"], metadata={"private": False})
        indexed["card-oboe"]["text"] = "Robin plays the oboe and is moving to Lisbon"   # old private text, indexed
        edited = vis()           # shared after the edit; the index still holds the private wording
        shown = edited.filter_pool(people, list(indexed.values()))
        self.assertEqual([it["text"] for it in shown], ["Robin plays the oboe"])
        self.assertNotIn("Lisbon", json.dumps(shown))
        indexed["card-oboe"]["lines"] = [{"id": "m1", "text": "I'm moving to Lisbon"}]   # stale private quote
        indexed["card-oboe"]["quote"] = "moving to Lisbon"
        shown = vis().filter_pool(people, list(indexed.values()))
        self.assertEqual([it["text"] for it in shown], ["Robin plays the oboe"])
        self.assertNotIn("Lisbon", json.dumps(shown))
        self.assertNotIn("lines", shown[0])
        no_fact = vis()          # a People shelf that cannot give its current record shows a barred room nothing
        self.assertEqual(no_fact.filter_pool(SimpleNamespace(name="people", people=True), pool), [])

    def test_room_key_scheme_is_case_insensitive(self):
        self.reg.cancel_room_key(self.owner, self.barred["room"]["id"])
        for scheme in ("bearer", "BEARER", "BeArEr"):
            with self.subTest(scheme=scheme):
                header = f"{scheme} {self.barred['key']}"
                self.assertEqual(mcp_http.room_auth(header), (None, True))
                for access in (None, "verified"):
                    raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "recall", "arguments": {"query": "astrolabes"}}}).encode()
                    out = []
                    mcp_http.route_mcp(SimpleNamespace(
                        remote_identity=access, rfile=io.BytesIO(raw),
                        headers={"Authorization": header, "Content-Length": str(len(raw))},
                        _send=lambda c, o: out.append((c, o))))
                    self.assertEqual(out[0][0], 401)
                out = []
                recall_service.route_recall(SimpleNamespace(headers={"Authorization": header},
                                                            _send=lambda c, o: out.append((c, o))), {"q": ["astrolabes"]})
                self.assertEqual(out[0][0], 401)
                room, refused = mcp_http.room_auth(f"{scheme} {self.allowed['key']}")
                self.assertEqual((room.room_id, refused), (self.allowed["room"]["id"], False))

    def test_decoy_marker_can_accompany_shared_entries(self):
        key = self.barred["key"]
        for tool, args in (("recall", {"query": "marmalade"}), ("recall", {"query": "astrolabes"}),
                           ("search_store", {"store": "user-info", "query": "moonstone"})):
            self.assertNotIn(SEALED_MARKER, self.text(key, tool, **args))
        self.assertIn("I collect astrolabes", self.text(key, "recall", query="astrolabes"))
        self.assertIn("Moonstone cupboard", self.text(key, "open_item", store="user-info", id="starting-page/home"))
        self.assertIn("No matches", self.text(key, "recall", query="zeppelin"))
        with patch.object(rooms.Registry, "_sealed_coin", return_value=0):
            mixed = self.text(key, "recall", query="astrolabes marmalade")
        self.assertIn("I collect astrolabes", mixed)
        self.assert_sealed(mixed)

    def test_allowed_room_reads_private_facts_and_gets_no_marker(self):
        key = self.allowed["key"]
        with patch.object(rooms.Registry, "_sealed_coin", side_effect=AssertionError("allowed room used a probe")):
            text = self.text(key, "recall", query="sunstone garnet")
        self.assertIn("I keep a sunstone", text)
        self.assertNotIn(SEALED_MARKER, text)
        self.assertIn("I keep a sunstone", self.text(key, "open_item", store="user-info", id="fact-home"))
        self.assertIn("garnet drawer", self.text(key, "open_item", store="history", id="home-turn"))

    def test_switch_takes_effect_on_the_next_call(self):
        key, rid = self.barred["key"], self.barred["room"]["id"]
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            self.assertEqual(self.text(key, "recall", query="garnet drawer"), SEALED_MARKER)
            self.reg.set_room_private(self.owner, rid, True)
            self.assertIn("I keep a sunstone", self.text(key, "recall", query="garnet drawer"))
            self.reg.set_room_private(self.owner, rid, False)
            self.assertEqual(self.text(key, "recall", query="garnet drawer"), SEALED_MARKER)

    def test_flipping_a_fact_changes_what_a_barred_room_sees(self):
        key = self.barred["key"]
        self.doc["facts"][1]["private"] = False
        self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")
        self.assertIn("I keep a sunstone", self.text(key, "recall", query="sunstone"))
        self.doc["facts"][0]["private"] = True
        self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            self.assertEqual(self.text(key, "recall", query="astrolabes favourite"), SEALED_MARKER)

    def test_old_typed_names_grant_nothing(self):
        key = self.barred["key"]          # the room's name and the typed "desktop" are both on the old list
        self.assertEqual(self.barred["room"]["name"], "Claude Code · Desk Mac")
        self.assertNotIn("I keep a sunstone", self.text(key, "recall", query="sunstone"))
        names = self.reg.legacy_names(self.owner, lambda: rooms.old_allowed_names(recall.SHELVES.values()))
        self.assertEqual(names, ["Claude Code · Desk Mac", "desktop"])
        self.assertNotIn("I keep a sunstone", self.text(key, "recall", query="sunstone"))
        self.reg.clear_legacy_names(self.owner)
        self.assertEqual(self.reg.legacy_names(self.owner), [])

    def route_recall(self, key=None, badge=None, q="astrolabes"):
        headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
        if badge:
            headers["X-Antechamber-Badge"] = badge
        out = []
        h = SimpleNamespace(headers=headers, _send=lambda c, o: out.append((c, o)))
        recall_service.route_recall(h, {"q": [q]})
        return out[0]

    def test_cancelled_key_stops_at_once_and_others_keep_working(self):
        self.reg.cancel_room_key(self.owner, self.barred["room"]["id"])
        self.assertEqual(self.call(self.barred["key"], "recall", query="astrolabes")[0], 401)
        self.assertEqual(self.call(self.barred["key"], "recall", access="verified", query="astrolabes")[0], 401)
        self.assertEqual(self.route_recall(self.barred["key"])[0], 401)
        # auto-recall (plan R4): a valid room key with a cancelled room's badge reads shared shelves, with no error
        code, out = self.route_recall(self.allowed["key"], badge=badge(self.barred, "helper"))
        self.assertEqual((code, "error" in out), (200, False))
        self.assertIn("I keep a sunstone", self.text(self.allowed["key"], "recall", query="sunstone"))
        self.assertEqual([r["id"] for r in self.reg.list_rooms(self.owner)], [self.allowed["room"]["id"]])
        self.assertIn("I keep a sunstone", json.dumps(self.route_recall(self.allowed["key"], q="sunstone")[1]))

    def test_legacy_credentials_are_retired(self):
        # R5: the shared key, channel keys and a verified Access identity on its own are refused on every route
        self.enterContext(patch.dict(os.environ, {"ANTECHAMBER_MCP_KEY": "test-legacy", "TEST_DESKTOP": "test-desktop"}))
        self.enterContext(patch.dict(mcp_http.C._d, {"mcp": {"channel_keys": {"TEST_DESKTOP": "desktop"}}}))
        for key in ("test-legacy", "test-desktop", "wrong"):
            with self.subTest(key=key):
                self.assertEqual(self.call(key, "recall", query="astrolabes")[0], 401)
                self.assertEqual(self.route_recall(key)[0], 401)
        self.assertEqual(self.call("", "recall", access="verified", query="astrolabes")[0], 401)   # Access alone
        self.assertEqual(self.call("test-legacy", "recall", access="verified", query="astrolabes")[0], 401)
        self.assertEqual(self.route_recall()[0], 401)       # keyless recall is refused by default (require_room_key=true)
        self.assertIn("astrolabes", self.text(self.barred["key"], "recall", query="astrolabes"))

    def test_badge_from_another_room_is_refused_at_the_door(self):
        code, _ = self.call(self.barred["key"], "recall", badge=badge(self.allowed, "helper"), query="astrolabes")
        self.assertEqual(code, 401)
        self.assertIn("astrolabes", self.text(self.barred["key"], "recall", badge=badge(self.barred, "helper"),
                                              query="astrolabes"))

    def test_recall_route_uses_the_room(self):
        for key, visible in ((self.barred["key"], False), (self.allowed["key"], True)):
            out = []
            h = SimpleNamespace(headers={"Authorization": f"Bearer {key}"}, _send=lambda c, o: out.append((c, o)))
            with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
                recall_service.route_recall(h, {"q": ["sunstone garnet"]})
            self.assertEqual(out[0][0], 200)
            self.assertEqual("I keep a sunstone" in json.dumps(out[0][1]), visible)
            self.assertNotIn("sealed", out[0][1])

    def manage(self, method, path, cred, body=None, access=None):
        raw = json.dumps(body or {}).encode()
        out = []
        h = SimpleNamespace(remote_identity=access, rfile=io.BytesIO(raw),
                            headers={"Authorization": f"Bearer {cred}", "Content-Length": str(len(raw))},
                            _send=lambda c, o: out.append((c, o)))
        fn = (recall_service.GET_ROUTES if method == "GET" else recall_service.POST_ROUTES)[path]
        fn(h, {}) if method == "GET" else fn(h)
        return out[0]

    def test_management_routes_are_owner_only(self):
        rid = self.barred["room"]["id"]
        calls = [("GET", "/antechamber/rooms", {}), ("POST", "/antechamber/rooms/private", {"id": rid, "on": True}),
                 ("POST", "/antechamber/rooms/code", {"app": "codex"}), ("GET", "/antechamber/rooms/old-names", {}),
                 ("POST", "/antechamber/rooms/old-names/clear", {}), ("POST", "/antechamber/rooms/cancel", {"id": rid})]
        for method, path, body in calls:
            for cred in (self.barred["key"], self.allowed["key"], badge(self.barred, "helper"), ""):
                with self.subTest(path=path, cred=cred[:12]):
                    self.assertEqual(self.manage(method, path, cred, body)[0], 403)
            with self.subTest(path=path, remote=True):   # through the tunnel, even holding the owner credential
                self.assertEqual(self.manage(method, path, self.owner, body, access="verified")[0], 403)
        self.assertFalse(self.reg.identify(self.barred["key"]).private)
        code, listed = self.manage("GET", "/antechamber/rooms", self.owner)
        self.assertEqual(code, 200)
        self.assertTrue(all(set(r) == LISTED for r in listed["rooms"]))
        code, room = self.manage("POST", "/antechamber/rooms/private", self.owner, {"id": rid, "on": True})
        self.assertEqual((code, room["id"], room["private"]), (200, rid, True))
        self.assertTrue(self.reg.identify(self.barred["key"]).private)
        code, made = self.manage("POST", "/antechamber/rooms/code", self.owner, {"app": "antigravity"})
        self.assertEqual((code, set(made)), (200, {"code", "command", "expires_at"}))
        self.assertEqual(self.manage("POST", "/antechamber/rooms/cancel", self.owner, {"id": rid})[0], 200)
        self.assertEqual(self.call(self.barred["key"], "recall", query="astrolabes")[0], 401)


class SealedMarkerFromWinningList(RegistryCase):
    """The marker is decided from the ranked search: a record held back only for being private counts when it would
    have been among the first n regular seats of the same search with it left in."""

    def setUp(self):
        super().setUp()
        self.barred = self.reg.enrol(self.owner, "claude-code", "desk", "Desk Mac", agents=["helper"])
        self.items = {
            "pub-1": {"id": "pub-1", "kind": "note", "text": "Robin plays the oboe", "title": "Public one",
                      "metadata": {"private": False}},
            "priv-1": {"id": "priv-1", "kind": "note", "text": "Robin hides a topaz secret", "title": "Hidden topaz",
                       "metadata": {"private": True}},
            "pub-2": {"id": "pub-2", "kind": "note", "text": "Robin owns a kayak", "title": "Public two",
                      "metadata": {"private": False}},
            "gone-1": {"id": "gone-1", "kind": "note", "text": "Robin once had a lamp", "title": "Gone lamp",
                       "metadata": {"private": False}},
        }
        self.order = ["pub-1", "priv-1", "pub-2"]
        self.live = dict(self.items)
        self.people = recall.FnShelf("people", lambda ctx: [dict(self.items[i]) for i in self.order], "people")
        self.people.people = True
        self.people.fact = lambda fid: self.live.get(fid)
        self.people.rides_with = self.people.seeded_by = self.people.index = None
        self.enterContext(patch.dict(recall.SHELVES, {"people": self.people}, clear=True))

    def ask(self, coin, n=2, sealed_marker=True, query="robin secret", badge=None):
        with patch.object(rooms.Registry, "_sealed_coin", return_value=coin):
            return recall.recall(query, n=n, room=self.reg.identify(self.barred["key"], badge), shelves=["people"],
                                 solo=True, sealed_marker=sealed_marker)

    def titles(self, out):
        return [w.get("title") for w in out["winners"]]

    def test_a_private_item_that_would_win_a_seat_marks(self):
        out = self.ask(1, n=2)
        self.assertEqual(out["sealed"], SEALED_MARKER)

    def test_a_private_item_below_the_winning_list_marks_only_when_the_coin_says_so(self):
        self.assertNotIn("sealed", self.ask(1, n=1))
        self.assertNotIn("sealed", self.ask(2, n=1))
        self.assertNotIn("sealed", self.ask(3, n=1))
        self.assertEqual(self.ask(0, n=1)["sealed"], SEALED_MARKER)
        self.assertNotIn("sealed", self.ask(3, n=2))      # coin 3 never marks, even for a winning private item

    def test_the_private_item_is_never_in_the_output(self):
        out = self.ask(1, n=2)
        blob = json.dumps(out)
        for leak in ("topaz", "priv-1", "Hidden"):
            self.assertNotIn(leak, blob)

    def test_an_item_withheld_for_another_reason_never_marks(self):
        self.items["gone-1"]["metadata"] = {"private": False}
        self.order = ["gone-1", "pub-1", "pub-2"]
        self.live.pop("gone-1")                            # gone from the shelf since it was indexed
        self.assertNotIn("sealed", self.ask(1, n=3))
        self.live["gone-1"] = None                         # a shelf that cannot say
        self.assertNotIn("sealed", self.ask(2, n=3))

    def test_a_private_item_on_a_siloed_shelf_never_marks_another_agent(self):
        # The silo refuses the private fact too, so privacy is not the only reason it is withheld: no marker.
        self.reg.set_shelf_siloed(self.owner, "people", True, recall.SHELVES.values())
        self.assertNotIn("sealed", self.ask(1, n=2))
        self.assertNotIn("sealed", self.ask(2, n=2))
        self.assertEqual(self.ask(0, n=2).get("sealed"), SEALED_MARKER)   # the coin-0 bucket marks whatever the list says

    def test_the_live_record_decides_not_the_indexed_copy(self):
        # The index copy says the topaz fact is shared; the shelf's live record says private: it is withheld and counts.
        indexed = lambda private: dict(self.items["priv-1"], metadata={"private": private})
        live = lambda private: dict(self.items["priv-1"], metadata={"private": private})
        self.items["priv-1"] = indexed(False)
        self.live["priv-1"] = live(True)
        out = self.ask(1, n=2)
        self.assertEqual(out["sealed"], SEALED_MARKER)
        self.assertNotIn("topaz", json.dumps(out))
        # The reverse: private in the index, shared live. It is shown and nothing is held back.
        self.items["priv-1"] = indexed(True)
        self.live["priv-1"] = live(False)
        out = self.ask(1, n=3)
        self.assertNotIn("sealed", out)
        self.assertIn("Hidden topaz", self.titles(out))
        # The indexed copy sits in a session the caller may read; the live record is private AND in a session the
        # caller may not read. Only the live record counts: the silo refuses it too, so coin 1 gives no marker.
        mine, badge = next(iter(self.barred["badges"].items()))
        other = self.reg.enrol(self.owner, "codex", "desk", "Desk Mac", agents=["rival"])
        self.reg.assign_session(self.owner, "sess-mine", mine)
        self.reg.assign_session(self.owner, "sess-other", next(iter(other["badges"])))
        self.items["priv-1"] = dict(self.items["priv-1"], metadata={"private": False, "session": "sess-mine"})
        self.live["priv-1"] = dict(self.items["priv-1"], metadata={"private": True, "session": "sess-other"})
        self.reg.set_shelf_siloed(self.owner, "people", True, recall.SHELVES.values())
        self.assertNotIn("sealed", self.ask(1, n=2, badge=badge))
        # Control: the same live record, private but in the caller's own session, does mark.
        self.live["priv-1"] = dict(self.items["priv-1"], metadata={"private": True, "session": "sess-mine"})
        self.assertEqual(self.ask(1, n=2, badge=badge)["sealed"], SEALED_MARKER)

    def test_auto_recall_fuses_once_and_never_marks(self):
        with patch.object(recall, "_fuse", wraps=recall._fuse) as fuse:
            out = self.ask(0, n=2, sealed_marker=False)
        self.assertEqual(fuse.call_count, 1)
        self.assertNotIn("sealed", out)
        with patch.object(recall, "_fuse", wraps=recall._fuse) as fuse:
            self.ask(3, n=2)
        self.assertEqual(fuse.call_count, 2)                # a tool call: one extra look, whatever the coin

    def test_the_shared_winners_are_the_same_with_or_without_the_marker(self):
        plain = self.ask(3, n=2, sealed_marker=False)["winners"]
        self.assertEqual(self.titles({"winners": plain}), ["Public one", "Public two"])
        for coin in (0, 1, 2, 3):
            for n in (1, 2, 3):
                with self.subTest(coin=coin, n=n):
                    out = self.ask(coin, n=n)
                    base = self.ask(3, n=n, sealed_marker=False)["winners"]
                    keep = lambda ws: [{k: v for k, v in w.items() if k not in recall._SOURCE_FIELDS} for w in ws]
                    self.assertEqual(keep(out["winners"]), keep(base))


class Agents(RegistryCase):
    """An agent is an engine-issued id; the name is only a label. Only the owner gives an existing agent to a room."""

    def agent_id(self, got, name):
        return self.reg.identify(got["key"], badge(got, name)).agent_id

    def test_one_agent_across_two_rooms_is_one_id(self):
        cc = self.enrol(agents=["Ivo"])
        codex = self.enrol(app="codex", agents=["Ivo"])          # the owner names Ivo again: the same Ivo
        self.assertEqual(self.agent_id(cc, "Ivo"), self.agent_id(codex, "Ivo"))
        listed = self.reg.list_agents(self.owner)
        self.assertEqual([a["name"] for a in listed], ["Ivo"])
        self.assertEqual(set(listed[0]["rooms"]), {cc["room"]["id"], codex["room"]["id"]})
        by_id = self.enrol(app="antigravity", agents=[self.agent_id(cc, "Ivo")])
        self.assertEqual(self.agent_id(by_id, "Ivo"), self.agent_id(cc, "Ivo"))

    def test_owner_can_make_a_second_agent_with_the_same_name(self):
        cc = self.enrol(agents=["Ivo"])
        other = self.enrol(app="codex", agents=[{"new": "Ivo"}])
        self.assertNotEqual(self.agent_id(cc, "Ivo"), self.agent_id(other, "Ivo"))
        with self.assertRaises(ValueError):                         # two Ivos now: a name alone is ambiguous
            self.enrol(app="antigravity", agents=["Ivo"])
        with self.assertRaises(ValueError) as e:                    # even reconnecting a room that holds one
            self.enrol(agents=["Ivo"])
        self.assertIn(self.agent_id(cc, "Ivo"), str(e.exception))
        self.assertIn(self.agent_id(other, "Ivo"), str(e.exception))
        self.assertEqual(self.agent_id(self.enrol(agents=[self.agent_id(cc, "Ivo")]) | {"key": cc["key"],
                         "badges": cc["badges"], "agents": cc["agents"]}, "Ivo"), self.agent_id(cc, "Ivo"))

    def test_joining_room_naming_ivo_without_the_owner_choosing_gets_a_new_id(self):
        ivo = self.agent_id(self.enrol(agents=["Ivo"]), "Ivo")
        made = self.reg.make_join_code(self.owner, "codex")
        with self.assertRaises(rooms.JoinRefused):                  # naming the real Ivo's id is not enough
            self.reg.redeem_join_code(made["code"], "Laptop", agents=[ivo])
        joined = self.reg.redeem_join_code(made["code"], "Laptop", agents=["Ivo"])   # the code stayed good
        self.assertNotEqual(self.agent_id(joined, "Ivo"), ivo)
        self.assertEqual(self.reg.identify(joined["key"], badge(joined, "Ivo")).agent, "Ivo")
        self.assertNotIn(ivo, {a["id"] for a in joined["agents"]})
        names = [a["name"] for a in self.reg.list_agents(self.owner)]
        self.assertEqual(names.count("Ivo"), 2)                     # the label repeats; the ids differ

    def test_code_with_two_ivos_binds_both_by_id(self):
        cc = self.enrol(agents=["Ivo"])
        other = self.enrol(app="codex", agents=[{"new": "Ivo"}])
        a, b = self.agent_id(cc, "Ivo"), self.agent_id(other, "Ivo")
        made = self.reg.make_join_code(self.owner, "antigravity", agents=[a, b])
        joined = self.reg.redeem_join_code(made["code"], "Laptop")
        self.assertEqual(set(joined["badges"]), {a, b})
        self.assertEqual({self.reg.identify(joined["key"], joined["badges"][i]).agent_id for i in (a, b)}, {a, b})

    def test_new_agent_in_a_join_is_kept_beside_the_codes_ivo(self):
        ivo = self.agent_id(self.enrol(agents=["Ivo"]), "Ivo")
        made = self.reg.make_join_code(self.owner, "codex", agents=["Ivo"])
        joined = self.reg.redeem_join_code(made["code"], "Laptop", agents=[{"new": "Ivo"}])
        ids = {a["id"] for a in joined["agents"]}
        self.assertEqual(len(ids), 2)
        self.assertIn(ivo, ids)
        self.assertEqual({a["name"] for a in joined["agents"]}, {"Ivo"})

    def test_bare_join_with_a_code_carrying_the_default_agent_makes_no_second_one(self):
        codex = self.agent_id(self.enrol(agents=["codex"]), "codex")
        made = self.reg.make_join_code(self.owner, "codex", agents=["codex"])
        joined = self.reg.redeem_join_code(made["code"], "Laptop", agents=[{"default": "codex"}])
        self.assertEqual(joined["agents"], [{"id": codex, "name": "codex"}])
        made = self.reg.make_join_code(self.owner, "antigravity", agents=["codex"])   # explicit --new-agent stays
        joined = self.reg.redeem_join_code(made["code"], "Phone", agents=[{"new": "codex"}])
        self.assertEqual(len({a["id"] for a in joined["agents"]}), 2)

    def test_default_agent_never_reaches_another_rooms_agent(self):
        cc = self.enrol(agents=["codex"])
        joined = self.enrol(app="codex", agents=[{"default": "codex"}])
        self.assertNotEqual(self.agent_id(joined, "codex"), self.agent_id(cc, "codex"))
        again = self.enrol(app="codex", agents=[{"default": "codex"}])      # reconnect: the room keeps its own
        self.assertEqual(again["agents"], [])

    def test_code_minted_with_ivo_binds_the_real_ivo(self):
        here = self.enrol(agents=["Ivo", "Orla"])
        ivo, orla = self.agent_id(here, "Ivo"), self.agent_id(here, "Orla")
        made = self.reg.make_join_code(self.owner, "codex", agents=["Ivo"])
        joined = self.reg.redeem_join_code(made["code"], "Laptop", agents=["Ivo", "Orla", "scout"])
        self.assertEqual(self.agent_id(joined, "Ivo"), ivo)
        self.assertEqual(rooms.writer(self.reg.identify(joined["key"], badge(joined, "Ivo"))),
                         {"id": ivo, "name": "Ivo"})
        self.assertEqual([a["name"] for a in self.reg.list_agents(self.owner)].count("Orla"), 2)
        self.assertNotEqual(self.agent_id(joined, "Orla"), orla)  # Orla was not chosen: the room's is new
        with self.assertRaises(ValueError):
            self.reg.make_join_code(self.owner, "codex", agents=["Nobody"])
        by_id = self.reg.make_join_code(self.owner, "antigravity", agents=[ivo])
        self.assertEqual(self.agent_id(self.reg.redeem_join_code(by_id["code"], "Phone"), "Ivo"), ivo)

    def test_binding_an_existing_agent_needs_the_owner(self):
        got = self.enrol(agents=["Ivo"])
        ivo = self.agent_id(got, "Ivo")
        for cred in (got["key"], badge(got, "Ivo"), "", None, "ak_owner_wrong"):
            with self.subTest(cred=cred):
                with self.assertRaises(rooms.NotOwner):
                    self.reg.enrol(cred, "codex", "desk", agents=[ivo])
                with self.assertRaises(rooms.NotOwner):
                    self.reg.add_badge(cred, got["room"]["id"], ivo)
                with self.assertRaises(rooms.NotOwner):
                    self.reg.make_join_code(cred, "codex", agents=[ivo])
                with self.assertRaises(rooms.NotOwner):
                    self.reg.list_agents(cred)
        self.assertEqual([a["id"] for a in self.reg.list_agents(self.owner)], [ivo])

    def test_list_rooms_shows_agents_by_name_and_id(self):
        cc = self.enrol(agents=["Ivo"])
        joined = self.reg.redeem_join_code(self.reg.make_join_code(self.owner, "codex")["code"], "laptop",
                                           agents=["Ivo"])
        listed = {r["id"]: r["agents"] for r in self.reg.list_rooms(self.owner)}
        self.assertEqual(listed[cc["room"]["id"]], [{"id": self.agent_id(cc, "Ivo"), "name": "Ivo",
                                                     "origin": "owner"}])
        self.assertEqual(listed[joined["room"]["id"]], [{"id": self.agent_id(joined, "Ivo"), "name": "Ivo",
                                                         "origin": "join"}])

    def test_badges_bound_by_name_are_migrated_once_keeping_same_names_one_agent(self):
        a, b = self.enrol(agents=["Ivo", "scribe"]), self.enrol(app="codex", agents=["Ivo"])
        data = json.loads(self.path.read_text())
        for old in data["badges"].values():                          # what an older engine wrote: names, no ids
            old["agent"] = data["agents"][old["agent"]]["name"]
        del data["agents"]
        self.path.write_text(json.dumps(data))
        with self.assertLogs("antechamber.rooms", "INFO") as logs:
            fresh = rooms.Registry(str(self.path), clock=self.clock)
            ivo_a, ivo_b = self.agent_id(a, "Ivo"), self.agent_id(b, "Ivo")
        self.assertIn("Ivo", "\n".join(logs.output))
        self.assertTrue(ivo_a.startswith("agent_"))
        self.assertEqual(ivo_a, ivo_b)                              # one Ivo, as before
        self.assertNotEqual(self.agent_id(a, "scribe"), ivo_a)
        self.assertEqual(fresh.identify(b["key"], badge(b, "Ivo")).agent_id, ivo_a)   # saved: stable ids
        self.assertEqual(sorted(x["name"] for x in fresh.list_agents(self.owner)), ["Ivo", "scribe"])
        saved = json.loads(self.path.read_text())
        self.assertTrue(all(x["agent"] in saved["agents"] for x in saved["badges"].values()))
        self.assertEqual({x["origin"] for x in saved["agents"].values()}, {"owner"})   # the owner's bindings

    def test_agents_recorded_before_origins_need_promotion(self):
        joined, impostor = self.join_impostor()          # made by a join, as 6258388 recorded it: no origin field
        cc = self.enrol(agents=[{"new": "scout"}])
        scout = self.agent_id(cc, "scout")
        data = json.loads(self.path.read_text())
        for a in data["agents"].values():
            del a["origin"]
        self.path.write_text(json.dumps(data))
        self.assertEqual({a["origin"] for a in self.reg.list_agents(self.owner)}, {"unknown"})
        self.assertTrue(all(a["origin"] == "unknown" for a in json.loads(self.path.read_text())["agents"].values()))
        real = self.agent_id(self.enrol(app="antigravity", agents=["Ivo"]), "Ivo")
        self.assertNotEqual(real, impostor)              # a name never reaches an agent of unknown origin
        with self.assertRaises(ValueError):
            self.reg.make_join_code(self.owner, "claude-code", agents=["scout"])
        again = self.enrol(agents=[{"default": "scout"}])   # the room's own default agent stays on reconnect
        self.assertEqual(again["badges"], {})
        self.reg.promote_agent(self.owner, scout)
        self.assertEqual(self.agent_id(self.enrol(app="codex", computer="desk2", agents=["scout"]), "scout"), scout)

    def join_impostor(self, name="Ivo"):
        made = self.reg.make_join_code(self.owner, "codex")
        joined = self.reg.redeem_join_code(made["code"], "Laptop", agents=[name])
        return joined, self.agent_id(joined, name)

    def test_impostor_from_a_join_is_never_picked_by_name(self):
        joined, impostor = self.join_impostor()         # no Ivo yet: a joining room makes one first
        self.assertEqual([a["origin"] for a in self.reg.list_agents(self.owner)], ["join"])
        real = self.enrol(agents=["Ivo"])               # owner --agent Ivo: a new owner Ivo, not the impostor
        ivo = self.agent_id(real, "Ivo")
        self.assertNotEqual(ivo, impostor)
        again = self.enrol(app="antigravity", agents=["Ivo"])
        self.assertEqual(self.agent_id(again, "Ivo"), ivo)   # binds the real Ivo, never the join one
        made = self.reg.make_join_code(self.owner, "codex", agents=["Ivo"])
        self.assertEqual(self.agent_id(self.reg.redeem_join_code(made["code"], "Phone"), "Ivo"), ivo)
        new = self.reg.add_badge(self.owner, real["room"]["id"], "Ivo")
        self.assertEqual(self.reg.identify(real["key"], new).agent_id, ivo)

    def test_impostor_alone_is_not_reachable_by_name_for_a_code(self):
        self.join_impostor()
        with self.assertRaises(ValueError):
            self.reg.make_join_code(self.owner, "antigravity", agents=["Ivo"])

    def test_join_agent_reachable_by_id_with_the_owner_credential_only(self):
        joined, impostor = self.join_impostor()
        got = self.enrol(app="antigravity", agents=[impostor])
        self.assertEqual(self.agent_id(got, "Ivo"), impostor)
        made = self.reg.make_join_code(self.owner, "codex", agents=[impostor])
        self.assertEqual(self.agent_id(self.reg.redeem_join_code(made["code"], "Phone"), "Ivo"), impostor)
        made = self.reg.make_join_code(self.owner, "codex")
        with self.assertRaises(rooms.JoinRefused):       # a joining room can't name it by id
            self.reg.redeem_join_code(made["code"], "Tablet", agents=[impostor])
        for cred in (joined["key"], badge(joined, "Ivo"), "", None, "ak_owner_wrong"):
            with self.subTest(cred=cred):
                with self.assertRaises(rooms.NotOwner):
                    self.reg.enrol(cred, "codex", "desk2", agents=[impostor])
                with self.assertRaises(rooms.NotOwner):
                    self.reg.promote_agent(cred, impostor)

    def test_two_owner_agents_with_one_name_are_refused_with_their_ids(self):
        a = self.agent_id(self.enrol(agents=["Ivo"]), "Ivo")
        b = self.agent_id(self.enrol(app="codex", agents=[{"new": "Ivo"}]), "Ivo")
        for attempt in (lambda: self.enrol(app="antigravity", agents=["Ivo"]),
                        lambda: self.reg.make_join_code(self.owner, "antigravity", agents=["Ivo"])):
            with self.assertRaises(ValueError) as e:
                attempt()
            self.assertIn(a, str(e.exception))
            self.assertIn(b, str(e.exception))

    def test_join_agent_does_not_make_an_owner_name_ambiguous(self):
        ivo = self.agent_id(self.enrol(agents=["Ivo"]), "Ivo")
        self.join_impostor()
        self.assertEqual(self.agent_id(self.enrol(app="antigravity", agents=["Ivo"]), "Ivo"), ivo)

    def test_owner_promotes_a_join_agent_by_id(self):
        joined, scout = self.join_impostor("scout")
        with self.assertRaises(ValueError):
            self.reg.make_join_code(self.owner, "antigravity", agents=["scout"])
        with self.assertRaises(KeyError):
            self.reg.promote_agent(self.owner, "agent_nobody")
        self.assertEqual(self.reg.promote_agent(self.owner, scout), {"id": scout, "name": "scout", "origin": "owner"})
        self.assertEqual(self.agent_id(self.enrol(app="antigravity", agents=["scout"]), "scout"), scout)
        listed = {r["id"]: r["agents"] for r in self.reg.list_rooms(self.owner)}
        self.assertEqual(listed[joined["room"]["id"]][0]["origin"], "owner")

    def test_join_agent_default_kept_on_reconnect_but_rotation_needs_its_id(self):
        made = self.reg.make_join_code(self.owner, "codex")
        joined = self.reg.redeem_join_code(made["code"], "Laptop", agents=[{"default": "Ivo"}])
        impostor = self.agent_id(joined, "Ivo")
        again = self.reg.enrol(self.owner, "codex", joined["room"]["computer_id"], "Laptop",   # engine-issued id
                               agents=[{"default": "Ivo"}])
        self.assertEqual((again["key"], again["badges"]), (None, {}))      # the binding stays, nothing issued
        self.assertEqual(self.reg.identify(joined["key"], badge(joined, "Ivo")).agent_id, impostor)
        with self.assertRaises(ValueError) as e:
            self.reg.rotate_room_key(self.owner, joined["room"]["id"], [{"default": "Ivo"}])
        self.assertIn(impostor, str(e.exception))
        self.assertIsNotNone(self.reg.identify(joined["key"], badge(joined, "Ivo")))   # refused: nothing changed
        rotated = self.reg.rotate_room_key(self.owner, joined["room"]["id"], [impostor])
        self.assertEqual(self.reg.identify(rotated["key"], rotated["badges"][impostor]).agent_id, impostor)


if __name__ == "__main__":
    unittest.main()
