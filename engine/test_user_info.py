# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Exercise the configured User info shelf and its privacy rules at the service doors. The callers are rooms: "group"
(private access off) and "desktop" (on). Typed channel names, the shared key and channel keys grant nothing."""

import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import adapters
import antechamber_recall as recall
import mcp_http
import recall_service
import rooms


class UserInfo(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.notebook = root / "you.json"
        self.doc = {
            "sections": [
                {"id": "hobbies", "name": "Hobbies", "starting_page": "Canoeing checklist"},
                {"id": "home", "name": "Home", "starting_page": "Moonstone cupboard"},
            ],
            "allowed_channels": ["desktop"],
            "facts": [
                self.fact("fact-hobby", "hobbies", "I collect astrolabes", "Astrolabes are my favourite",
                          "hobby-turn", private=False),
                self.fact("fact-home", "home", "I keep a sunstone", "My sunstone lives here",
                          "capture-turn", aliases=["export-turn"], private=True),
            ],
        }
        self.save_notebook()
        chat_rows = [
            ("hobby-turn", "Astrolabes are my favourite"),
            ("next-turn", "The shared marmalade recipe"),
            ("export-turn", "My sunstone lives here. " + "Filler " * 400 + " CitrineMarker"),
        ]
        (root / "conversations.json").write_text(json.dumps([{
            "uuid": "conversation", "name": "Weekend chat",
            "chat_messages": [{"uuid": mid, "sender": "human", "text": text, "created_at": "2026-12-01"}
                              for mid, text in chat_rows],
        }]), encoding="utf-8")
        notes = root / "notes"
        notes.mkdir()
        (notes / "guide.md").write_text("Astronomy guide for telescopes and sundials.", encoding="utf-8")
        chatnotes = root / "chatnotes"
        chatnotes.mkdir()
        (chatnotes / "conversation.json").write_text(json.dumps({
            "conversation_id": "conversation", "title": "Weekend chat",
            "memories": [{"topic": "Rocks", "summary": "A sunstone", "source_line_ids": ["export-turn"]}],
        }), encoding="utf-8")
        cfg = {
            "_config_dir": str(root), "index": {"dir": "indexes"},
            "adapters": {
                "user_info": [{"id": "user-info", "folder": "."}],
                "chats": [{"id": "history", "format": "claude", "path": "conversations.json"}],
                "chatnotes": [{"id": "chatnotes", "folder": "chatnotes", "export": "conversations.json"}],
                "notes": [{"id": "notes", "folder": "notes"}],
            },
        }
        self.enterContext(patch.dict(recall.SHELVES, clear=True))
        self.enterContext(patch.dict(recall.KINDS))
        self.enterContext(patch.object(recall, "PUBLIC_SHELVES", []))
        self.enterContext(patch.dict(mcp_http.C._d, {"adapters": cfg["adapters"], "mcp": {
            "channel_keys": {"TEST_GROUP_BEARER": "group", "TEST_DESKTOP_BEARER": "desktop"},
        }, "remote": {}, "rooms": {"path": str(root / "rooms.json")}}))
        self.enterContext(patch.dict(os.environ, {
            "TEST_GROUP_BEARER": "old-group", "TEST_DESKTOP_BEARER": "old-desktop",
            "ANTECHAMBER_MCP_KEY": "test-legacy", "ANTECHAMBER_CHANNEL": "desktop",
        }))
        self.reg = rooms.default()
        self.owner = self.reg.create_owner(computer_id="desk")
        group = self.reg.enrol(self.owner, "remote:group", "desk", kind="remote", name="group")
        desktop = self.reg.enrol(self.owner, "remote:desktop", "desk", kind="remote", name="desktop")
        self.reg.set_room_private(self.owner, desktop["room"]["id"], True)
        self.rooms = {"test-group": group, "test-desktop": desktop}
        # the randomized sealed marker has its own tests (test_rooms); here it stays off so the filtering is exact
        self.enterContext(patch.object(rooms.Registry, "_sealed_coin", return_value=None))
        self.assertEqual(adapters.check_config(cfg), [])
        recall.load_configured(specs=[], cfg=cfg)
        refreshed = adapters.refresh_all(recall.PUBLIC_SHELVES)
        self.assertTrue(all("error" not in result for result in refreshed.values()), refreshed)

    def fact(self, fact_id, section, fact, quote, message, aliases=(), private=True):
        return {"id": fact_id, "section": section, "fact": fact, "quote": quote, "status": "automatic",
                "private": private, "said_on": "2026-12-01", "recorded_on": "2026-12-03",
                "message_keys": ["scriptorium-digest"],
                "source": {"site": "claude", "conversation_id": "conversation", "title": "Weekend chat",
                           "message_id": message, "message_ids": [message, *aliases]}}

    def save_notebook(self):
        self.notebook.write_text(json.dumps(self.doc), encoding="utf-8")

    def request(self, tool, **arguments):
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments}}

    def http(self, tool, bearer="test-group", access=None, **arguments):
        raw = json.dumps(self.request(tool, **arguments)).encode()
        responses = []
        bearer = self.rooms[bearer]["key"] if bearer in self.rooms else bearer
        h = SimpleNamespace(remote_identity=access, rfile=io.BytesIO(raw), headers={
            "Authorization": f"Bearer {bearer}", "Content-Length": str(len(raw)), "X-Channel": "desktop",
        }, _send=lambda code, obj: responses.append((code, obj)))
        mcp_http.route_mcp(h)
        return responses[0]

    def result(self, tool, **arguments):
        code, response = self.http(tool, **arguments)
        self.assertEqual(code, 200)
        return response["result"]

    def content(self, tool, **arguments):
        return self.result(tool, **arguments)["content"][0]["text"]

    def test_normal_recall_and_search(self):
        self.assertEqual(recall.default_shelves()[0], "user-info")
        self.assertEqual(recall.SHELVES["user-info"].pins([], None), [])
        text = self.content("recall", query="what do I collect? astrolabes")
        self.assertIn("I collect astrolabes", text)
        self.assertIn("Astrolabes are my favourite", text)
        self.assertIn("2026-12-01 · claude / Weekend chat", text)
        self.assertIn("Canoeing checklist", self.content("search_store", store="user-info", query="canoeing"))

    def test_unlisted_channel_cannot_read_private_facts_while_starting_pages_stay_shared(self):
        self.assertIn("No matches", self.content("recall", query="sunstone", channel="desktop"))
        self.assertIn("No matches", self.content("search_store", query="sunstone", store="user-info"))
        self.assertTrue(self.result("open_item", store="user-info", id="fact-home")["isError"])
        self.assertIn("Moonstone cupboard", self.content("recall", query="moonstone"))
        self.assertIn("Moonstone cupboard", self.content("search_store", query="moonstone", store="user-info"))
        self.assertIn("Moonstone cupboard", self.content("open_item", store="user-info", id="starting-page/home"))
        self.assertIn("Canoeing checklist", self.content("open_item", store="user-info", id="starting-page/hobbies"))

    def test_private_candidates_do_not_fill_notebook_search_limit(self):
        self.doc["facts"].extend(
            self.fact(f"earlier-{i}", "home", "Private astrolabes inventory", "Private inventory", f"turn-{i}")
            for i in range(45)
        )
        self.save_notebook()
        adapters.refresh_all(recall.PUBLIC_SHELVES)
        text = self.content("search_store", store="user-info", query="astrolabes inventory", limit=1)
        self.assertIn("I collect astrolabes", text)
        self.assertNotIn("Private inventory", text)

    def test_chat_alias_chunks_windows_and_full_thread_are_filtered(self):
        for tool in ("recall", "search_store"):
            args = {"store": "history"} if tool == "search_store" else {}
            with self.subTest(tool=tool):
                for query in ("sunstone", "citrinemarker"):
                    self.assertIn("No matches", self.content(tool, query=query, **args))
                text = self.content(tool, query="marmalade", **args)
                self.assertIn("The shared marmalade recipe", text)
                self.assertNotIn("My sunstone lives here", text)
        for item in ("export-turn", "export-turn#2"):
            self.assertTrue(self.result("open_item", store="history", id=item)["isError"])
        opened = self.content("open_item", store="history", id="next-turn")
        self.assertIn("The shared marmalade recipe", opened)
        self.assertNotIn("sunstone", opened)
        self.assertNotIn("CitrineMarker", opened)

    def test_allowed_channel_can_read_notebook_and_chat(self):
        self.assertIn("I keep a sunstone", self.content("recall", bearer="test-desktop", query="sunstone"))
        self.assertIn("Moonstone cupboard", self.content("search_store", bearer="test-desktop",
                                                       store="user-info", query="moonstone"))
        self.assertIn("Moonstone cupboard", self.content("open_item", bearer="test-desktop",
                                                       store="user-info", id="starting-page/home"))
        self.assertIn("I keep a sunstone", self.content("open_item", bearer="test-desktop",
                                                     store="user-info", id="fact-home"))
        self.assertIn("CitrineMarker", self.content("open_item", bearer="test-desktop",
                                                  store="history", id="export-turn"))

    def test_identity_comes_from_server_credentials(self):
        args = {"store": "user-info", "id": "fact-home", "channel": "desktop"}
        # a wrong key, the retired shared key, the old channel keys and Access alone are all refused
        for bearer, access in (("bad-key", None), ("test-legacy", None), ("old-desktop", None), ("old-group", None),
                               ("bad-key", "verified"), ("", "verified")):
            with self.subTest(bearer=bearer, access=access):
                self.assertEqual(self.http("open_item", bearer=bearer, access=access, **args)[0], 401)
        self.assertTrue(self.result("open_item", bearer="test-group", **args)["isError"])   # a channel argument: nothing
        self.assertFalse(self.result("open_item", bearer="test-desktop", **args).get("isError", False))

    def test_policy_changes_without_reindexing(self):
        self.assertIn("I collect astrolabes", self.content("recall", query="astrolabes"))
        self.assertIn("Astrolabes are my favourite", self.content("open_item", store="history", id="hobby-turn"))
        self.doc["facts"][0]["private"] = True
        self.save_notebook()
        self.assertIn("No matches", self.content("recall", query="astrolabes"))
        self.assertIn("No matches", self.content("search_store", store="user-info", query="astrolabes"))
        self.assertTrue(self.result("open_item", store="history", id="hobby-turn")["isError"])
        self.assertIn("I collect astrolabes", self.content("recall", bearer="test-desktop", query="astrolabes"))
        self.doc["allowed_channels"] = ["desktop", "group"]        # a typed name grants nothing
        self.save_notebook()
        self.assertIn("No matches", self.content("recall", query="astrolabes"))
        group = self.rooms["test-group"]["room"]["id"]
        self.reg.set_room_private(self.owner, group, True)          # the room's switch does, on its next call
        self.assertIn("I collect astrolabes", self.content("recall", query="astrolabes"))
        self.assertIn("I keep a sunstone", self.content("recall", query="sunstone"))
        self.reg.set_room_private(self.owner, group, False)
        self.assertIn("No matches", self.content("recall", query="astrolabes"))

    def test_chat_notes_cannot_return_a_private_source_line(self):
        allowed = self.content("search_store", store="chatnotes", query="sunstone", bearer="test-desktop")
        self.assertIn("My sunstone lives here", allowed)
        item_id = allowed.split(" | id: ", 1)[1].split("]", 1)[0]
        self.assertIn("My sunstone lives here", self.content("open_item", store="chatnotes", id=item_id,
                                                            bearer="test-desktop"))
        self.assertTrue(self.result("open_item", store="chatnotes", id=item_id)["isError"])

    def test_unreadable_notebook_fails_closed(self):
        self.notebook.write_text("{", encoding="utf-8")
        self.assertIn("No matches", self.content("recall", query="sunstone", bearer="test-desktop"))
        self.assertTrue(self.result("open_item", store="history", id="export-turn")["isError"])

    def test_recall_service_uses_the_room_key(self):
        for bearer, code, visible in [("test-group", 200, False), ("test-desktop", 200, True), ("bad-key", 401, False),
                                      ("old-desktop", 401, False), ("test-legacy", 401, False)]:
            responses = []
            key = self.rooms[bearer]["key"] if bearer in self.rooms else bearer
            handler = SimpleNamespace(headers={"Authorization": f"Bearer {key}", "X-Channel": "desktop"},
                                      _send=lambda code, obj: responses.append((code, obj)))
            recall_service.route_recall(handler, {"q": ["sunstone"]})
            self.assertEqual(responses[0][0], code, bearer)
            self.assertEqual("I keep a sunstone" in json.dumps(responses[0][1]), visible)


class VisibilityRules(unittest.TestCase):
    def notebook(self, doc):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "you.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return SimpleNamespace(name="User info", notebook_path=str(path))

    def doc(self, **extra):
        doc = {"sections": [{"id": "home", "name": "Home", "starting_page": ""},
                            {"id": "hobbies", "name": "Hobbies", "starting_page": ""}],
               "facts": [], "allowed_channels": ["Desktop"]}
        doc.update(extra)
        return doc

    def test_removed_private_fact_keeps_its_chat_line_hidden(self):
        removed = [{"id": "gone", "section": "home", "private": True, "source": {"message_id": "m1", "message_ids": ["m1b"]}},
                   {"id": "public", "section": "hobbies", "private": False, "source": {"message_id": "m2", "message_ids": []}},
                   {"id": "old", "source": {"message_id": "m3", "message_ids": []}},
                   {"id": "bad-flag", "section": "hobbies", "private": "no", "source": {"message_id": "m4", "message_ids": []}}]
        from adapters.user_info import Visibility
        vis = Visibility([self.notebook(self.doc(removed=removed))], "group")
        self.assertFalse(vis.allows_message("m1"))
        self.assertFalse(vis.allows_message("m1b"))
        self.assertTrue(vis.allows_message("m2"))
        self.assertFalse(vis.allows_message("m3"))   # missing private flag: kept hidden
        self.assertFalse(vis.allows_message("m4"))   # invalid private flag: kept hidden

    def test_typed_channel_names_grant_nothing(self):
        from adapters.user_info import Visibility
        removed = [{"id": "gone", "section": "home", "private": True, "source": {"message_id": "m1", "message_ids": []}}]
        shelf = self.notebook(self.doc(removed=removed))
        for channel in (" DESKTOP ", "Desktop", "group", ""):
            self.assertFalse(Visibility([shelf], channel).allows_message("m1"), channel)

    def test_legacy_excluded_channels_without_allowed_channels_fails_closed(self):
        from adapters.user_info import Visibility
        doc = {"sections": [{"id": "home", "name": "Home", "private": True, "starting_page": ""}],
               "facts": [{"id": "f1", "section": "home", "fact": "Secret", "quote": "Secret",
                          "source": {"site": "claude", "conversation_id": "c1", "message_id": "m0", "message_ids": []}}],
               "removed": [{"id": "gone", "section": "home", "source": {"message_id": "m1", "message_ids": []}}],
               "excluded_channels": ["group"]}
        shelf = self.notebook(doc)
        for ch in ("desktop", "group", ""):
            vis = Visibility([shelf], ch)
            self.assertEqual(vis.items["User info"], {})
            self.assertFalse(vis.allows_message("m0"))
            self.assertFalse(vis.allows_message("m1"))

    def test_fact_without_private_flag_defaults_to_private(self):
        from adapters.user_info import Visibility
        doc = self.doc(facts=[{"id": "f1", "section": "hobbies", "fact": "Default private", "quote": "Default private",
                               "source": {"site": "claude", "conversation_id": "c1", "message_id": "m1", "message_ids": []}}])
        shelf = self.notebook(doc)
        self.assertNotIn("f1", Visibility([shelf], "group").items["User info"])
        self.assertNotIn("f1", Visibility([shelf], "desktop").items["User info"])   # a listed typed name: nothing
