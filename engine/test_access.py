# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The read rule (access.can_read) on every read path: shared and siloed shelves, session claims, May-read grants,
journals (pen/), private tags, derived notes, and auto-recall with a missing or bad badge."""

from email.message import Message
import io
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import access
import adapters
from adapters import vaultmap
import antechamber_recall as recall
import connect
import mcp_http
import recall_service
import rooms

WAIT = 10   # seconds: every thread join is bounded

FAKE_VAULT_MAP = """
import os
def section_index(folder):
    docs = {}
    for dp, _, fs in os.walk(folder):
        for f in fs:
            if f.endswith(".md"):
                p = os.path.join(dp, f)
                with open(p, encoding="utf-8") as fh:
                    docs[os.path.relpath(p, folder)] = fh.read()
    return {"n": len(docs), "docs": docs}
def search_sections(terms, folder, k, index=None):
    out = []
    for rel, text in sorted(index["docs"].items()):
        if all(t in text.lower() for t in terms):
            out.append({"path": rel, "section": "", "title": rel, "snippet": text.split("---")[-1].strip()[:150]})
    return {"results": out[:k]}
"""


def note(path, text, **front):
    path.parent.mkdir(parents=True, exist_ok=True)
    head = "---\n" + "".join(f"{k}: {v}\n" for k, v in front.items()) + "---\n\n" if front else ""
    path.write_text(head + text + "\n", encoding="utf-8")


def conversation(uuid, *lines):
    return {"uuid": uuid, "name": f"Talk {uuid}", "chat_messages": [
        {"uuid": f"{uuid}-m{i}", "sender": "human", "text": text, "created_at": f"2026-12-0{i + 1}T10:00:00Z"}
        for i, text in enumerate(lines)]}


class ReadRule(unittest.TestCase):
    def setUp(self):
        root = self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note(root / "notes" / "shared.md", "The lighthouse keeper polishes brass lamps every evening.")
        note(root / "notes" / "a.md", "Alpha planned the copper kettle restoration carefully.", session="sess-a")
        note(root / "notes" / "b.md", "Beta sketched the willow basket pattern slowly.", session="sess-b")
        note(root / "notes" / "hush.md", "A private note about the vermilion teapot.", private="true")
        note(root / "notes" / "collide.md", "Someone wrote about the juniper ladder repairs.",
             session="sess-a", agent="beta")
        pen = root / "scriptorium" / "pen"
        note(pen / "alpha" / "day.md", "Alpha journal: the amber compass glowed tonight.")
        note(pen / "alpha" / "secret.md", "Alpha private entry: the obsidian locket stays hidden.", private="true")
        note(pen / "beta" / "day.md", "Beta journal: the teal umbrella dried by the door.")
        note(pen / "loose.md", "Nobody's journal: the granite sundial cracked.")
        (root / "conversations.json").write_text(json.dumps([
            conversation("sess-a", "Alpha asked about the saffron lantern festival.",
                         "Alpha also mentioned the cobalt kite."),
            conversation("sess-b", "Beta asked about the walnut harbor ferry."),
        ]), encoding="utf-8")
        (root / "chatnotes").mkdir()
        (root / "chatnotes" / "a.json").write_text(json.dumps({
            "conversation_id": "sess-a", "title": "Alpha talk",
            "memories": [{"topic": "Plans", "summary": "Festival plans with marigold garlands",
                          "source_line_ids": ["sess-a-m0"]}]}), encoding="utf-8")
        cfg = {"_config_dir": str(root), "index": {"dir": "indexes"},
               "adapters": {"notes": [{"id": "notes", "folder": "notes"},
                                      {"id": "journal", "folder": "scriptorium/pen"},
                                      {"id": "whole", "folder": "scriptorium", "glob": "pen/**/*.md"}],
                            "chats": [{"id": "history", "format": "claude", "path": "conversations.json"}],
                            "chatnotes": [{"id": "chatnotes", "folder": "chatnotes",
                                           "export": "conversations.json"}]}}
        self.enterContext(patch.dict(recall.SHELVES, clear=True))
        self.enterContext(patch.dict(recall.KINDS))
        self.enterContext(patch.object(recall, "PUBLIC_SHELVES", []))
        self.enterContext(patch.dict(mcp_http.C._d, {"adapters": cfg["adapters"], "mcp": {}, "remote": {},
                                                     "rooms": {"path": str(root / "rooms.json")}}))
        self.enterContext(patch.dict(os.environ, {"ANTECHAMBER_MCP_KEY": "", "ANTECHAMBER_CHANNEL": ""}))
        self.enterContext(patch.object(rooms.Registry, "_sealed_coin", return_value=3))   # never a marker here
        self.assertEqual(adapters.check_config(cfg), [])
        recall.load_configured(specs=[], cfg=cfg)
        refreshed = adapters.refresh_all(recall.PUBLIC_SHELVES)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        self.reg = rooms.default()
        self.owner = self.reg.create_owner(computer_id="desk", computer_name="Desk Mac")
        self.a_room = self.reg.enrol(self.owner, "claude-code", "desk", "Desk Mac", agents=["alpha", "gamma"])
        self.b_room = self.reg.enrol(self.owner, "codex", "desk", "Desk Mac", agents=["beta"])
        self.alpha = self._id(self.a_room, "alpha")
        self.gamma = self._id(self.a_room, "gamma")
        self.beta = self._id(self.b_room, "beta")
        self.allowed = self.reg.enrol(self.owner, "antigravity", "desk", "Desk Mac", agents=[self.alpha])
        self.reg.set_room_private(self.owner, self.allowed["room"]["id"], True)
        (pen / ".agents.json").write_text(json.dumps({"agents": {self.alpha: "alpha", self.beta: "beta"}}),
                                          encoding="utf-8")
        self.A = (self.a_room["key"], self.a_room["badges"][self.alpha])
        self.G = (self.a_room["key"], self.a_room["badges"][self.gamma])
        self.B = (self.b_room["key"], self.b_room["badges"][self.beta])
        self.A_allowed = (self.allowed["key"], self.allowed["badges"][self.alpha])
        self.A_nobadge = (self.a_room["key"], None)
        self.reg.assign_session(self.owner, "sess-a", self.alpha)      # imported: only the owner gives them out
        self.reg.assign_session(self.owner, "sess-b", self.beta)

    @staticmethod
    def _id(got, name):
        return next(a["id"] for a in got["agents"] if a["name"] == name)

    # ---- the read paths
    def call(self, who, tool, **arguments):
        key, badge = who
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": arguments}}).encode()
        headers = {"Authorization": f"Bearer {key}", "Content-Length": str(len(raw))}
        if badge:
            headers["X-Antechamber-Badge"] = badge
        out = []
        h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw), headers=headers,
                            _send=lambda code, obj: out.append((code, obj)))
        mcp_http.route_mcp(h)
        code, response = out[0]
        self.assertEqual(code, 200, response)
        text = response["result"]["content"][0]["text"]
        return "" if text.startswith("No matches for:") else text      # never the question echoed back

    def auto_recall(self, key, badge, q):
        headers = {"Authorization": f"Bearer {key}"}
        if badge is not None:
            headers["X-Antechamber-Badge"] = badge
        out = []
        h = SimpleNamespace(headers=headers, _send=lambda c, o: out.append((c, o)))
        recall_service.route_recall(h, {"q": [q]})
        code, body = out[0]
        return code, {k: v for k, v in body.items() if k not in ("query", "searched")}   # winners, never the question

    def search(self, who, store, q):
        return self.call(who, "search_store", store=store, query=q)

    def opened(self, who, store, item_id):
        return self.call(who, "open_item", store=store, id=item_id)

    def owner_ids(self, store, q):
        """The ids the owner credential finds for a question on one store (the owner reads everything)."""
        out = recall.recall(q, room=self.reg.owner_caller(self.owner), shelves=[store], solo=True)
        return [w["id"] for w in out["winners"]]

    def flip(self, store, on):
        self.reg.set_shelf_siloed(self.owner, store, on, recall.SHELVES.values())

    # ---- (b) shared shelves, F8 unowned items
    def test_shared_shelf_reaches_every_agent_badgeless_too_and_unowned_items_are_read_together(self):
        for who in (self.A, self.B, self.A_nobadge, self.G):
            with self.subTest(who=who[1]):
                for word in ("lighthouse keeper", "copper kettle", "willow basket"):
                    self.assertIn(word, self.search(who, "notes", word))

    # ---- (c) siloed shelves by session claims
    def test_siloed_shelf_gives_each_agent_only_its_own_sessions(self):
        self.flip("notes", True)
        self.assertIn("copper kettle", self.search(self.A, "notes", "copper kettle"))
        self.assertNotIn("willow", self.search(self.A, "notes", "willow basket"))
        self.assertIn("willow basket", self.search(self.B, "notes", "willow basket"))
        self.assertNotIn("copper", self.search(self.B, "notes", "copper kettle"))
        for who in (self.A_nobadge, self.G):          # badgeless, and an agent with no claim
            for word in ("copper kettle", "willow basket", "lighthouse keeper"):
                self.assertNotIn(word.split()[0], self.search(who, "notes", word))
        # an unmarked item (no session) on a siloed shelf: only the owner credential
        for who in (self.A, self.B):
            self.assertNotIn("lighthouse", self.search(who, "notes", "lighthouse keeper"))
        self.assertTrue(self.owner_ids("notes", "lighthouse keeper"))
        # flipped back: every agent again, on the next read
        self.flip("notes", False)
        self.assertIn("willow basket", self.search(self.A, "notes", "willow basket"))

    def test_a_grant_is_one_way_and_a_revoke_applies_on_the_next_read(self):
        self.flip("notes", True)
        self.reg.set_grant(self.owner, self.beta, self.alpha, True)
        self.assertIn("copper kettle", self.search(self.B, "notes", "copper kettle"))
        self.assertNotIn("willow", self.search(self.A, "notes", "willow basket"))      # one way
        self.assertEqual(self.reg.list_grants(self.owner), [{"reader": self.beta, "of": self.alpha}])
        self.reg.set_grant(self.owner, self.beta, self.alpha, False)
        self.assertNotIn("copper", self.search(self.B, "notes", "copper kettle"))
        with self.assertRaises(rooms.NotOwner):
            self.reg.set_grant(self.A[0], self.beta, self.alpha, True)

    def test_a_self_declared_agent_never_takes_a_session_claimed_by_another(self):
        self.flip("notes", True)
        self.assertNotIn("juniper", self.search(self.B, "notes", "juniper ladder"))
        self.assertIn("juniper ladder", self.search(self.A, "notes", "juniper ladder"))

    # ---- (d) journals, F2 and F3
    def test_a_journal_configured_as_a_notes_shelf_gives_another_agent_nothing(self):
        self.reg.set_grant(self.owner, self.beta, self.alpha, True)    # grants never reach journals
        for store in ("journal", "whole"):
            with self.subTest(store=store):
                self.assertIn("amber compass", self.search(self.A, store, "amber compass"))
                self.assertNotIn("amber", self.search(self.B, store, "amber compass"))
                self.assertNotIn("amber", self.search(self.A_nobadge, store, "amber compass"))
                self.assertNotIn("teal", self.search(self.A, store, "teal umbrella"))
                self.assertNotIn("granite", self.search(self.A, store, "granite sundial"))   # bound to no agent
                for item_id in self.owner_ids(store, "amber compass"):
                    self.assertIn("amber compass", self.opened(self.A, store, item_id))
                    self.assertIn("could not open", self.opened(self.B, store, item_id))
        self.assertNotIn("amber", self.call(self.B, "recall", query="amber compass"))
        self.assertIn("amber compass", self.call(self.A, "recall", query="amber compass"))
        self.assertNotIn("amber", self.auto_recall(self.B[0], self.B[1], "amber compass")[1].__repr__())
        # a journal is always per agent: its switch cannot be changed, and it lists as siloed
        with self.assertRaises(ValueError):
            self.flip("journal", False)
        listed = {s["name"]: s for s in self.reg.list_shelves(self.owner, recall.SHELVES.values())}
        self.assertEqual((listed["journal"]["journal"], listed["journal"]["siloed"]), (True, True))
        self.assertEqual((listed["notes"]["journal"], listed["notes"]["siloed"]), (False, False))

    def test_a_journal_reads_from_a_barred_room_with_its_badge_but_private_entries_need_private_access(self):
        self.assertIn("amber compass", self.search(self.A, "journal", "amber compass"))          # barred room
        self.assertNotIn("obsidian", self.search(self.A, "journal", "obsidian locket"))
        self.assertIn("obsidian locket", self.search(self.A_allowed, "journal", "obsidian locket"))
        self.assertNotIn("obsidian", self.search(self.B, "journal", "obsidian locket"))
        for item_id in self.owner_ids("journal", "obsidian locket"):
            self.assertIn("could not open", self.opened(self.A, "journal", item_id))
            self.assertIn("obsidian locket", self.opened(self.A_allowed, "journal", item_id))

    def test_a_crafted_id_opens_nothing_the_file_itself_would_refuse(self):
        # an id the index never issued still names a whole file: the rule reads that file's own front matter
        for who, store, item_id in ((self.A, "journal", "alpha/secret.md#000000000000"),
                                    (self.A, "whole", "pen/alpha/secret.md#000000000000"),
                                    (self.A, "notes", "hush.md#000000000000"),
                                    (self.B, "journal", "alpha/day.md#000000000000")):
            with self.subTest(store=store, id=item_id):
                self.assertIn("could not open", self.opened(who, store, item_id))
        self.assertIn("obsidian locket", self.opened(self.A_allowed, "journal", "alpha/secret.md#000000000000"))
        self.assertIn("vermilion teapot", self.opened(self.A_allowed, "notes", "hush.md#000000000000"))
        self.flip("notes", True)
        self.assertIn("could not open", self.opened(self.B, "notes", "a.md#000000000000"))
        self.assertIn("copper kettle", self.opened(self.A, "notes", "a.md#000000000000"))
        for store, item_id in (("history", "made-up-id"), ("chatnotes", "sess-a/000000000000")):
            self.assertIn("could not open", self.opened(self.A, store, item_id))

    # ---- every path, before and after a shelf flip
    def test_the_same_content_on_every_path_before_and_after_a_flip(self):
        history_ids = self.owner_ids("history", "saffron lantern")
        memory_ids = self.owner_ids("chatnotes", "marigold garlands")
        self.assertTrue(history_ids and memory_ids)

        def reach(who):
            return {
                "search": "saffron lantern" in self.search(who, "history", "saffron lantern"),
                "window": "cobalt kite" in self.search(who, "history", "saffron lantern"),
                "export": "cobalt kite" in self.opened(who, "history", history_ids[0]),
                "derived search": "Alpha talk" in self.search(who, "chatnotes", "marigold garlands"),
                "derived open": "marigold" in self.opened(who, "chatnotes", memory_ids[0]),
                "recall": "saffron lantern" in self.call(who, "recall", query="saffron lantern"),
                "auto-recall": "saffron lantern" in json.dumps(self.auto_recall(who[0], who[1], "saffron lantern")),
            }

        everything = dict.fromkeys(reach(self.A), True)
        nothing = dict.fromkeys(everything, False)
        self.assertEqual(reach(self.A), everything)
        self.assertEqual(reach(self.B), everything)
        self.flip("history", True)                      # the export: its chat notes follow it
        self.assertEqual(reach(self.A), everything)
        self.assertEqual(reach(self.B), nothing)
        self.assertEqual(reach(self.A_nobadge), nothing)
        self.flip("history", False)
        self.flip("chatnotes", True)                    # the derived shelf on its own
        got = reach(self.B)
        self.assertFalse(got["derived search"] or got["derived open"])
        self.assertTrue(got["search"] and got["export"])
        self.flip("chatnotes", False)
        self.assertEqual(reach(self.B), everything)

    def test_an_imported_copy_whose_session_two_agents_claimed_goes_to_neither(self):
        self.flip("history", True)
        with self.reg._edit() as data:            # a registry from before claims were refused across rooms
            data["sessions"]["legacy-b"] = {"room": self.b_room["room"]["id"], "setup": "", "session": "sess-a",
                                            "agent": self.beta, "at": "2026-12-01T00:00:00Z"}
        for who in (self.A, self.B):
            self.assertNotIn("saffron", self.search(who, "history", "saffron lantern"))
        self.assertTrue(self.owner_ids("history", "saffron lantern"))

    # ---- the security fix of 8 Dec: imported sessions are the owner's to give, one session is one room's
    def test_a_badge_cannot_claim_a_session_a_siloed_shelf_already_holds(self):
        self.flip("history", True)
        self.flip("notes", True)
        note(self.root / "notes" / "old.md", "An imported record about the cedar loom.", session="imported-1")
        (self.root / "conversations.json").write_text(json.dumps([
            conversation("sess-a", "Alpha asked about the saffron lantern festival.",
                         "Alpha also mentioned the cobalt kite."),
            conversation("sess-b", "Beta asked about the walnut harbor ferry."),
            conversation("export-9", "Someone asked about the plum orchard gate."),
        ]), encoding="utf-8")
        self.refresh()
        for who, sid in ((self.A, "imported-1"), (self.B, "export-9"), (self.A, "sess-b")):
            with self.subTest(session=sid):
                with self.assertRaises(rooms.ClaimRefused):
                    self.reg.claim_session(self.reg.identify(*who), sid)
        refused = [(r["session"], r["agent"]) for r in self.reg.list_claim_refusals(self.owner)]
        self.assertIn(("imported-1", self.alpha), refused)
        self.assertIn(("export-9", self.beta), refused)
        for who in (self.A, self.B):                    # still owner-only
            self.assertNotIn("cedar", self.search(who, "notes", "cedar loom"))
            self.assertNotIn("plum", self.search(who, "history", "plum orchard"))
        self.assertTrue(self.owner_ids("history", "plum orchard"))

    def test_the_owner_assigns_an_imported_session_and_it_is_recorded(self):
        self.flip("history", True)
        (self.root / "conversations.json").write_text(json.dumps([
            conversation("sess-a", "Alpha asked about the saffron lantern festival."),
            conversation("export-9", "Someone asked about the plum orchard gate."),
        ]), encoding="utf-8")
        self.refresh()
        with self.assertRaises(rooms.NotOwner):
            self.reg.assign_session(self.A[0], "export-9", self.beta)
        with self.assertRaises(KeyError):
            self.reg.assign_session(self.owner, "export-9", "agent_nobody")
        got = self.reg.assign_session(self.owner, "export-9", self.beta)
        self.assertEqual(got, {"session": "export-9", "agent": self.beta, "assigned": True})
        self.assertIn("plum orchard", self.search(self.B, "history", "plum orchard"))
        self.assertNotIn("plum", self.search(self.A, "history", "plum orchard"))
        self.assertEqual([(r["session"], r["agent"]) for r in self.reg.list_session_assignments(self.owner)][-1],
                         ("export-9", self.beta))
        with self.assertRaises(rooms.NotOwner):
            self.reg.list_session_assignments(self.A[0])
        with self.assertRaises(rooms.ClaimRefused):     # an assigned session is never a badge's to take
            self.reg.claim_session(self.reg.identify(*self.A), "export-9")
        a_live = self.reg.claim_session(self.reg.identify(*self.A), "live-7")
        with self.assertRaises(ValueError):             # a live claim is not overridden by an assignment
            self.reg.assign_session(self.owner, "live-7", self.beta)
        self.assertTrue(a_live["bound"])

    def test_the_assign_route_is_owner_only(self):
        def route(bearer, body):
            raw = json.dumps(body).encode()
            out = []
            h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw),
                                headers={"Authorization": f"Bearer {bearer}", "Content-Length": str(len(raw))},
                                _send=lambda c, o: out.append((c, o)))
            rooms._managed(rooms.ROUTES[("POST", "/antechamber/rooms/sessions/assign")])(h)
            return out[0]

        self.assertEqual(route(self.A[0], {"session": "x-1", "agent": self.alpha})[0], 403)
        code, got = route(self.owner, {"session": "x-1", "agent": self.alpha})
        self.assertEqual((code, got["agent"]), (200, self.alpha))

    def test_a_session_claimed_in_one_room_is_refused_from_another(self):
        self.assertTrue(self.reg.claim_session(self.reg.identify(*self.A), "live-9")["bound"])
        for who in (self.B, self.A_allowed):            # another agent, and the same agent from another room
            with self.subTest(room=who[0][:8]):
                with self.assertRaises(rooms.ClaimRefused):
                    self.reg.claim_session(self.reg.identify(*who), "live-9")
        refused = [(r["room"], r["session"]) for r in self.reg.list_claim_refusals(self.owner)]
        self.assertIn((self.b_room["room"]["id"], "live-9"), refused)
        self.assertIn((self.allowed["room"]["id"], "live-9"), refused)
        claims = [c for c in self.reg._read()["sessions"].values() if c["session"] == "live-9"]
        self.assertEqual([(c["room"], c["agent"]) for c in claims], [(self.a_room["room"]["id"], self.alpha)])

    def test_a_fresh_live_session_still_binds_first_claim_wins(self):
        a = self.reg.identify(*self.A)
        self.assertEqual(self.reg.claim_session(a, "fresh-1")["bound"], True)
        note(self.root / "notes" / "fresh.md", "Alpha live record about the brass astrolabe.",
             session="fresh-1", room=self.a_room["room"]["id"])
        self.refresh()
        self.assertEqual(self.reg.claim_session(a, "fresh-1")["bound"], False)       # resume, now on a shelf
        with self.assertRaises(rooms.ClaimRefused):
            self.reg.claim_session(self.reg.identify(*self.G), "fresh-1")
        self.flip("notes", True)
        self.assertIn("brass astrolabe", self.search(self.A, "notes", "brass astrolabe"))
        self.assertNotIn("brass", self.search(self.B, "notes", "brass astrolabe"))

    def test_another_setup_of_the_same_agent_cannot_bind_an_indexed_session(self):
        a = self.reg.identify(*self.A)
        self.assertTrue(self.reg.claim_session(a, "imported-2")["bound"])           # not on a shelf yet
        note(self.root / "notes" / "imp2.md", "An imported record about the basalt fountain.", session="imported-2")
        self.refresh()
        self.assertFalse(self.reg.claim_session(a, "imported-2")["bound"])          # the exact scope: a resume
        with self.assertRaises(rooms.ClaimRefused):
            self.reg.claim_session(a, "imported-2", setup_id="setup-2")
        claims = [c for c in self.reg._read()["sessions"].values() if c["session"] == "imported-2"]
        self.assertEqual([c["setup"] for c in claims], [""])

    def test_a_badge_claim_never_binds_an_import_indexed_after_it(self):
        self.flip("notes", True)
        self.assertTrue(self.reg.claim_session(self.reg.identify(*self.A), "later-1")["bound"])
        note(self.root / "notes" / "later.md", "An imported record about the quartz bellows.", session="later-1")
        self.refresh()
        for who in (self.A, self.B):
            self.assertNotIn("quartz", self.search(who, "notes", "quartz bellows"))
        self.assertTrue(self.owner_ids("notes", "quartz bellows"))
        self.reg.assign_session(self.owner, "later-1", self.alpha)                  # the owner's act binds it
        self.assertIn("quartz bellows", self.search(self.A, "notes", "quartz bellows"))

    def test_the_claim_route_does_not_tell_a_badge_whether_a_shelf_holds_a_session(self):
        def post(who, body):
            raw = json.dumps(body).encode()
            out = []
            h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw),
                                headers={"Authorization": f"Bearer {who[0]}", "Content-Length": str(len(raw)),
                                         "X-Antechamber-Badge": who[1]},
                                _send=lambda c, o: out.append((c, o)))
            rooms._claim(h)
            return out[0]

        def shape(got, sid):
            return got[0], {k: (sid if k == "session" else v) for k, v in got[1].items()}

        held, unused = post(self.B, {"session": "sess-a"}), post(self.B, {"session": "never-seen"})
        self.assertEqual(shape(held, "x"), shape(unused, "x"))
        self.assertEqual(shape(post(self.B, {"session": "sess-a"}), "x"),
                         shape(post(self.B, {"session": "never-seen"}), "x"))          # the repeat too
        self.assertEqual(access.Snapshot(self.reg._read()).bound("sess-a"), self.alpha)    # nothing was bound
        reasons = [r.get("reason") for r in self.reg.list_claim_refusals(self.owner) if r["session"] == "sess-a"]
        self.assertTrue(reasons and all("shelf" in r for r in reasons))                 # the owner's log only

    def test_a_held_id_answers_every_badge_as_a_real_claim_would(self):
        def outcome(who, sid):
            try:
                got = self.reg.claim_session(self.reg.identify(*who), sid)
                return ("ok", got["bound"])
            except rooms.ClaimRefused as e:
                return ("ok", e.outcome["bound"]) if isinstance(e, rooms.SessionHeld) else ("refused", None)

        self.flip("notes", True)
        note(self.root / "notes" / "held.md", "An imported record about the cobalt sundial.", session="held-1")
        self.refresh()
        for sid in ("held-1", "unused-1"):              # first, repeat, another agent, the same agent elsewhere
            with self.subTest(sid=sid):
                self.assertEqual([outcome(self.A, sid), outcome(self.A, sid), outcome(self.B, sid),
                                  outcome(self.A_allowed, sid)],
                                 [("ok", True), ("ok", False), ("refused", None), ("refused", None)])
        self.assertIsNone(access.Snapshot(self.reg._read()).bound("held-1"))          # nothing was bound
        self.assertNotIn("cobalt", self.search(self.A, "notes", "cobalt sundial"))

    def test_a_cross_room_refusal_stays_a_refusal_after_indexing(self):
        self.assertTrue(self.reg.claim_session(self.reg.identify(*self.A), "live-x")["bound"])
        with self.assertRaises(rooms.ClaimRefused) as before:
            self.reg.claim_session(self.reg.identify(*self.A_allowed), "live-x")
        note(self.root / "notes" / "livex.md", "Alpha live record about the amber loom.", session="live-x",
             room=self.a_room["room"]["id"])
        self.refresh()
        with self.assertRaises(rooms.ClaimRefused) as after:
            self.reg.claim_session(self.reg.identify(*self.A_allowed), "live-x")
        self.assertNotIsInstance(before.exception, rooms.SessionHeld)
        self.assertNotIsInstance(after.exception, rooms.SessionHeld)

    # ---- the race fix of 8 Dec: a live claim binds only copies indexed at or after it
    def test_a_copy_indexed_a_moment_before_a_claim_stays_owner_only_and_one_indexed_after_is_the_claimers(self):
        index = recall.SHELVES["notes"].index
        a_room = self.a_room["room"]["id"]
        self.flip("notes", True)
        index.clock = lambda: 5000.0
        note(self.root / "notes" / "race.md", "Alpha raced record about the vellum orrery.", session="race-1",
             room=a_room)
        self.refresh()
        self.reg.clock = lambda: 5000.001       # one moment later; the race let the copy past the shelf check
        self.assertTrue(self.reg.claim_session(self.reg.identify(*self.A), "race-1", held=lambda s: False)["bound"])
        for who in (self.A, self.B):
            self.assertNotIn("vellum", self.search(who, "notes", "vellum orrery"))
        self.assertIn("could not open", self.opened(self.A, "notes", "race.md#000000000000"))
        self.assertTrue(self.owner_ids("notes", "vellum orrery"))
        self.reg.assign_session(self.owner, "race-1", self.alpha)          # the owner's act binds it
        self.assertIn("vellum orrery", self.search(self.A, "notes", "vellum orrery"))
        self.assertNotIn("vellum", self.search(self.B, "notes", "vellum orrery"))

        self.reg.clock = lambda: 6000.0
        self.assertTrue(self.reg.claim_session(self.reg.identify(*self.A), "race-2")["bound"])
        index.clock = lambda: 6000.0                                        # at the claim's time: the claimer's
        note(self.root / "notes" / "after.md", "Alpha live record about the gilded metronome.", session="race-2",
             room=a_room)
        self.refresh()
        self.assertIn("gilded metronome", self.search(self.A, "notes", "gilded metronome"))
        self.assertIn("gilded metronome", self.opened(self.A, "notes", "after.md#000000000000"))
        self.assertNotIn("gilded", self.search(self.B, "notes", "gilded metronome"))

    def test_a_copy_already_indexed_before_the_upgrade_stays_owner_only_after_a_later_refresh(self):
        index = recall.SHELVES["notes"].index
        a_room = self.a_room["room"]["id"]
        self.flip("notes", True)
        index.clock = lambda: 5000.0
        path = self.root / "notes" / "old.md"
        note(path, "Alpha older record about the pewter astrolabe.", session="old-1", room=a_room)
        self.refresh()
        with index._db() as db:                    # an index from before sessions_seen existed
            db.execute("DROP TABLE sessions_seen")
            index._schema(db)
            self.assertEqual(db.execute("SELECT first FROM sessions_seen WHERE session='old-1'").fetchone()[0], None)
        self.reg.clock = lambda: 6000.0
        self.assertTrue(self.reg.claim_session(self.reg.identify(*self.A), "old-1", held=lambda s: False)["bound"])
        index.clock = lambda: 7000.0                # an ordinary refresh after the claim reindexes the old copy
        note(path, "Alpha older record about the pewter astrolabe, edited.", session="old-1", room=a_room)
        os.utime(path, (7000.0, 7000.0))
        self.refresh()
        self.assertIsNone(index.first_indexed("old-1"))
        for who in (self.A, self.B):
            self.assertNotIn("pewter", self.search(who, "notes", "pewter astrolabe"))
        self.assertTrue(self.owner_ids("notes", "pewter astrolabe"))

    def _post_claim(self, who, session):
        raw = json.dumps({"session": session}).encode()
        out = []
        h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw),
                            headers={"Authorization": f"Bearer {who[0]}", "Content-Length": str(len(raw)),
                                     "X-Antechamber-Badge": who[1]},
                            _send=lambda c, o: out.append((c, o)))
        rooms._claim(h)
        return out[0]

    def _claim_state(self):
        data = self.reg._read()
        return (json.dumps(data.get("sessions"), sort_keys=True), json.dumps(data.get("held_claims"), sort_keys=True),
                json.dumps(data.get("claim_refusals"), sort_keys=True))

    def test_a_failed_shelf_lookup_answers_503_records_nothing_and_a_retry_binds(self):
        import sqlite3
        index = recall.SHELVES["notes"].index
        db = sqlite3.connect(index.path)
        with db:          # a metadata row that names the session but cannot be read
            db.execute("INSERT INTO passages(id, path, text, metadata) VALUES(?,?,?,?)",
                       ("bad-row", "bad.md", "unreadable", '{"session": "retry-1", '))
        before = self._claim_state()
        self.assertEqual(self._post_claim(self.A, "retry-1"), (503, {"error": "try again"}))
        self.assertEqual(self._post_claim(self.A, "retry-1")[0], 503)          # still failing: still nothing kept
        self.assertEqual(self._claim_state(), before)
        with db:
            db.execute("DELETE FROM passages WHERE id='bad-row'")
        db.close()
        code, got = self._post_claim(self.A, "retry-1")
        self.assertEqual((code, got["bound"], got["agent"]), (200, True, self.alpha))
        claims = [c for c in self.reg._read()["sessions"].values() if c["session"] == "retry-1"]
        self.assertEqual([(c["room"], c["agent"]) for c in claims], [(self.a_room["room"]["id"], self.alpha)])
        self.assertNotIn("retry-1", json.dumps(self.reg._read().get("held_claims")))

    def test_a_held_claim_from_an_earlier_round_is_checked_again_never_reused(self):
        a_room = self.a_room["room"]["id"]
        with self.reg._edit() as data:          # stored by an earlier round for a lookup that failed
            data.setdefault("held_claims", {})[json.dumps([a_room, "", "stale-1"], separators=(",", ":"))] = {
                "room": a_room, "setup": "", "session": "stale-1", "agent": self.alpha, "at": "2026-12-08T00:00:00+00:00"}
        code, got = self._post_claim(self.A, "stale-1")
        self.assertEqual((code, got["bound"]), (200, True))
        data = self.reg._read()
        self.assertEqual([c["agent"] for c in data["sessions"].values() if c["session"] == "stale-1"], [self.alpha])
        self.assertNotIn("stale-1", json.dumps(data.get("held_claims")))
        self.assertFalse([r for r in data.get("claim_refusals") or () if r["session"] == "stale-1"])
        # a held claim for an id a shelf does hold stays, and keeps answering as before
        note(self.root / "notes" / "held2.md", "An imported record about the slate abacus.", session="held-2")
        self.refresh()
        self.assertEqual(self._post_claim(self.A, "held-2"), self._post_claim(self.A, "never-2")[:1] + (
            {"session": "held-2", "agent": self.alpha, "bound": True},))
        self.assertIsNone(access.Snapshot(self.reg._read()).bound("held-2"))
        self.assertIn("held-2", json.dumps(self.reg._read().get("held_claims")))

    # ---- session claims
    def test_claims_first_wins_repeat_is_a_no_op_and_another_badge_is_refused_and_recorded(self):
        a = self.reg.identify(*self.A)
        self.assertEqual(self.reg.claim_session(a, "s1")["bound"], True)
        self.assertEqual(self.reg.claim_session(a, "s1")["bound"], False)
        with self.assertRaises(rooms.ClaimRefused):
            self.reg.claim_session(self.reg.identify(*self.G), "s1")        # a valid badge of another agent
        refused = self.reg.list_claim_refusals(self.owner)
        self.assertEqual([(r["session"], r["agent"]) for r in refused], [("s1", self.gamma)])
        with self.assertRaises(rooms.ClaimRefused):    # another setup of the same room: still one session, one agent
            self.reg.claim_session(self.reg.identify(*self.G), "s1", setup_id="setup-2")
        self.assertEqual(self.reg.claim_session(a, "s1", setup_id="setup-2")["bound"], True)   # its own agent
        with self.assertRaises(PermissionError):
            self.reg.claim_session(self.reg.identify(self.A[0]), "s2")       # no badge
        with self.assertRaises(rooms.NotOwner):
            self.reg.list_claim_refusals(self.A[0])

    def test_two_concurrent_first_claims_bind_exactly_one(self):
        results, start = [], threading.Barrier(2, timeout=WAIT)

        def claim(who):
            caller = self.reg.identify(*who)
            start.wait()
            try:
                results.append(self.reg.claim_session(caller, "race")["agent"])
            except rooms.ClaimRefused:
                results.append("refused")

        threads = [threading.Thread(target=claim, args=(w,), daemon=True) for w in (self.A, self.G)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT)
            self.assertFalse(t.is_alive())
        self.assertEqual(sorted(results, key=str)[-1:], ["refused"])
        self.assertEqual(len([r for r in results if r in (self.alpha, self.gamma)]), 1)

    def test_claim_route_takes_a_room_key_or_the_owner_credential_with_a_badge(self):
        def post(bearer, badge, body):
            raw = json.dumps(body).encode()
            headers = {"Authorization": f"Bearer {bearer}", "Content-Length": str(len(raw))}
            if badge:
                headers["X-Antechamber-Badge"] = badge
            out = []
            h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw), headers=headers,
                                _send=lambda c, o: out.append((c, o)))
            rooms._claim(h)
            return out[0]

        self.assertEqual(post(self.A[0], self.A[1], {"session": "r1"})[0], 200)
        self.assertEqual(post(self.G[0], self.G[1], {"session": "r1"})[0], 409)
        self.assertEqual(post(self.owner, self.B[1], {"session": "r2", "setup": "s"})[1]["agent"], self.beta)
        self.assertEqual(post(self.A[0], self.B[1], {"session": "r3"})[0], 401)       # another room's badge
        self.assertEqual(post(self.A[0], None, {"session": "r3"})[0], 401)
        self.assertEqual(post("nope", self.A[1], {"session": "r3"})[0], 401)

    # ---- auto-recall (R4)
    def test_auto_recall_with_a_missing_revoked_other_room_or_ambiguous_badge_gets_shared_shelves_only(self):
        self.flip("notes", True)
        good = self.auto_recall(self.A[0], self.A[1], "copper kettle lighthouse")
        self.assertEqual(good[0], 200)
        self.assertIn("copper kettle", json.dumps(good[1]))
        revoked = self.A[1]
        self.reg.add_badge(self.owner, self.a_room["room"]["id"], self.alpha)     # a new badge revokes the old
        for badge in (None, revoked, self.B[1], f"{self.A[1]}, {self.G[1]}", "ak_badge_unknown"):
            with self.subTest(badge=badge):
                code, out = self.auto_recall(self.A[0], badge, "copper kettle saffron lantern")
                self.assertEqual(code, 200)
                text = json.dumps(out)
                self.assertNotIn("copper", text)
                self.assertIn("saffron lantern", text)               # the shared export still answers
                self.assertNotIn("error", out)
        self.assertEqual(self.auto_recall("ak_room_unknown", self.A[1], "copper kettle")[0], 401)

    # ---- the owner's shelf switch
    def test_shelf_switch_is_owner_only_and_served_to_the_dashboard(self):
        def route(method, path, bearer, body=None):
            raw = json.dumps(body or {}).encode()
            out = []
            h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw),
                                headers={"Authorization": f"Bearer {bearer}", "Content-Length": str(len(raw))},
                                _send=lambda c, o: out.append((c, o)))
            rooms._managed(rooms.ROUTES[(method, path)])(h, *(() if method == "POST" else ({},)))
            return out[0]

        code, got = route("GET", "/antechamber/rooms/shelves", self.owner)
        self.assertEqual(code, 200)
        self.assertEqual({s["name"] for s in got["shelves"]}, set(recall.SHELVES))
        self.assertEqual(route("POST", "/antechamber/rooms/shelves/siloed", self.A[0],
                               {"name": "notes", "on": True})[0], 403)
        self.assertIn("willow basket", self.search(self.A, "notes", "willow basket"))
        self.assertEqual(route("POST", "/antechamber/rooms/shelves/siloed", self.owner,
                               {"name": "notes", "on": True})[0], 200)
        self.assertNotIn("willow", self.search(self.A, "notes", "willow basket"))      # on the next read
        self.assertEqual(route("POST", "/antechamber/rooms/shelves/siloed", self.owner,
                               {"name": "journal", "on": False})[0], 400)
        self.assertEqual(route("POST", "/antechamber/rooms/shelves/siloed", self.owner,
                               {"name": "nope", "on": True})[0], 400)
        self.assertEqual(route("POST", "/antechamber/rooms/grants", self.owner,
                               {"reader": self.beta, "of": self.alpha, "on": True})[0], 200)
        self.assertEqual(route("GET", "/antechamber/rooms/grants", self.B[0])[0], 403)

    # ---- review fixes
    def refresh(self):
        refreshed = adapters.refresh_all(recall.PUBLIC_SHELVES)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)

    def test_a_live_record_is_bound_only_by_the_claim_in_its_own_scope(self):
        a_room, b_room = self.a_room["room"]["id"], self.b_room["room"]["id"]
        self.reg.claim_session(self.reg.identify(*self.A), "live-1")
        with self.reg._edit() as data:                  # the same id, another room (a registry from before the fix)
            data["sessions"]["legacy-b"] = {"room": b_room, "setup": "", "session": "live-1", "agent": self.beta,
                                            "at": "2026-12-01T00:00:00Z"}
        note(self.root / "notes" / "live-a.md", "Alpha live record about the indigo sextant.",
             session="live-1", room=a_room)
        note(self.root / "notes" / "live-b.md", "Beta live record about the hazel trellis.",
             session="live-1", room=b_room)
        note(self.root / "notes" / "stray.md", "A record about the pewter weathervane.", session="sess-b", room=a_room)
        note(self.root / "notes" / "setup.md", "Alpha in a second setup wrote of the larch canoe.",
             session="sess-a", room=a_room, setup="other-setup")
        self.refresh()
        self.flip("notes", True)
        self.assertIn("indigo sextant", self.search(self.A, "notes", "indigo sextant"))   # another room's claim: no harm
        self.assertNotIn("indigo", self.search(self.B, "notes", "indigo sextant"))
        self.assertIn("hazel trellis", self.search(self.B, "notes", "hazel trellis"))
        self.assertNotIn("hazel", self.search(self.A, "notes", "hazel trellis"))
        for who in (self.A, self.B):        # no claim in its own scope: never another scope's claim
            self.assertNotIn("pewter", self.search(who, "notes", "pewter weathervane"))
            self.assertNotIn("larch", self.search(who, "notes", "larch canoe"))
        self.assertIn("could not open", self.opened(self.B, "notes", "stray.md#000000000000"))
        self.assertIn("indigo sextant", self.opened(self.A, "notes", "live-a.md#000000000000"))
        self.assertTrue(self.owner_ids("notes", "pewter weathervane"))

    def test_vault_search_and_open_read_the_same_private_flag_and_session(self):
        vault = self.root / "vault"
        note(vault / "hush.md", "The vault keeps the tangerine abacus.", private="true")
        note(vault / "claimed.md", "Beta wrote of the mulberry gazebo.", session="sess-b")
        vm = self.root / "fake-vault-map.py"
        vm.write_text(FAKE_VAULT_MAP, encoding="utf-8")
        shelf = vaultmap.from_config({"adapters": {"vaultmap": [{"id": "vault", "folder": str(vault),
                                                                 "vault_map": str(vm)}]}})[0]
        shelf.index.refresh()
        recall.install([shelf])
        adapters.register_kinds([shelf], recall.register_kind)
        self.assertNotIn("tangerine", self.search(self.A, "vault", "tangerine abacus"))          # barred room
        self.assertIn("tangerine abacus", self.search(self.A_allowed, "vault", "tangerine abacus"))
        self.assertIn("could not open", self.opened(self.A, "vault", "hush.md#"))
        self.flip("vault", True)
        self.assertIn("mulberry gazebo", self.search(self.B, "vault", "mulberry gazebo"))
        self.assertIn("mulberry gazebo", self.opened(self.B, "vault", "claimed.md#"))
        self.assertNotIn("mulberry", self.search(self.A, "vault", "mulberry gazebo"))
        self.assertIn("could not open", self.opened(self.A, "vault", "claimed.md#"))

    def test_crlf_front_matter_keeps_private_and_session(self):
        (self.root / "notes" / "crlf.md").write_bytes(
            b"---\r\nprivate: true\r\n---\r\n\r\nA windows note about the chartreuse gondola.\r\n")
        (self.root / "notes" / "crlf-b.md").write_bytes(
            b"---\r\nsession: sess-b\r\n---\r\n\r\nBeta windows note about the russet carousel.\r\n")
        self.refresh()
        self.assertNotIn("chartreuse", self.search(self.A, "notes", "chartreuse gondola"))
        self.assertIn("could not open", self.opened(self.A, "notes", "crlf.md#000000000000"))
        self.assertIn("chartreuse gondola", self.search(self.A_allowed, "notes", "chartreuse gondola"))
        self.flip("notes", True)
        self.assertIn("russet carousel", self.search(self.B, "notes", "russet carousel"))
        self.assertNotIn("russet", self.search(self.A, "notes", "russet carousel"))

    def test_a_derived_note_follows_every_source_and_is_withheld_when_its_provenance_is_unknown(self):
        one, two = SimpleNamespace(name="one", export_path="/x"), SimpleNamespace(name="two", export_path="/x")
        derived = SimpleNamespace(name="notes-of-x", export_path="/x", derived_from=[])
        adapters.link_derived([one, two, derived])
        self.assertEqual(derived.derived_from, ["one", "two"])
        shelf = recall.SHELVES["chatnotes"]
        good = {"id": "sess-a/1", "thread": "sess-a", "metadata": {"source_line_ids": ["sess-a-m0"]}}
        missing = dict(good, metadata={"source_line_ids": ["sess-a-m0", "no-such-line"]})
        a = self.reg.identify(*self.A)
        shelves = list(recall.SHELVES.values())
        self.flip("history", True)
        self.assertTrue(access.can_read(a, good, shelf, shelves=shelves))
        self.assertFalse(access.can_read(a, missing, shelf, shelves=shelves))     # a quoted line not found
        self.assertFalse(access.can_read(a, good, shelf, shelves=[shelf]))        # the source shelf not loaded

    def test_an_agents_journal_stays_readable_inside_a_siloed_parent_shelf(self):
        self.flip("whole", True)
        self.assertIn("amber compass", self.search(self.A, "whole", "amber compass"))
        for item_id in self.owner_ids("whole", "amber compass"):
            self.assertIn("amber compass", self.opened(self.A, "whole", item_id))
            self.assertIn("could not open", self.opened(self.B, "whole", item_id))
        self.assertNotIn("amber", self.search(self.B, "whole", "amber compass"))
        self.assertNotIn("obsidian", self.search(self.A, "whole", "obsidian locket"))        # private still needs it

    def test_repeated_badge_header_fields_read_as_ambiguous_in_auto_recall(self):
        self.flip("notes", True)

        def recall_with(*badges):
            headers = Message()
            headers["Authorization"] = f"Bearer {self.A[0]}"
            for b in badges:
                headers["X-Antechamber-Badge"] = b
            out = []
            recall_service.route_recall(SimpleNamespace(headers=headers, _send=lambda c, o: out.append((c, o))),
                                        {"q": ["copper kettle saffron lantern"]})
            code, body = out[0]
            return code, {k: v for k, v in body.items() if k not in ("query", "searched")}   # never the question

        code, body = recall_with(self.A[1])
        self.assertEqual(code, 200)
        self.assertIn("copper kettle", json.dumps(body))
        code, body = recall_with(self.A[1], self.G[1])
        self.assertEqual(code, 200)
        self.assertNotIn("copper", json.dumps(body))
        self.assertIn("saffron lantern", json.dumps(body))

    def test_the_owner_reads_unmarked_siloed_items_through_http_and_the_command_line(self):
        self.flip("notes", True)
        owner = (self.owner, None)
        self.assertIn("lighthouse keeper", self.search(owner, "notes", "lighthouse keeper"))
        self.assertIn("lighthouse keeper", self.call(owner, "recall", query="lighthouse keeper"))
        self.assertIn("lighthouse keeper", self.opened(owner, "notes", "shared.md#000000000000"))
        self.assertIn("lighthouse keeper", json.dumps(self.auto_recall(self.owner, None, "lighthouse keeper")))
        self.assertEqual(self.auto_recall("ak_owner_wrong", None, "lighthouse keeper")[0], 401)
        self.assertEqual(mcp_http.owner_reader(f"Bearer {self.owner}", remote=True), (None, False))

        class Http:
            def post(_, url, body, timeout=10, headers=None):
                raw = json.dumps(body).encode()
                out = []
                h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw),
                                    headers=dict(headers or {}, **{"Content-Length": str(len(raw))}),
                                    _send=lambda c, o: out.append((c, o)))
                mcp_http.route_mcp(h)
                return out[0]

        class Keys:
            def get(_, account):
                return self.owner if account == "owner" else None

        said = []
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.assertEqual(connect.main(["read", "lighthouse keeper", "--store", "notes"], home=home, http=Http(),
                                      keychain=Keys(), say=said.append, run=lambda *a, **k: None, environ={}), 0)
        self.assertIn("lighthouse keeper", "".join(said))

    def test_a_private_markdown_or_journal_match_feeds_the_sealed_marker(self):
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):    # a marker only on a real match
            def sealed(who, store, q):
                return "sealed" in recall.recall(q, room=self.reg.identify(*who), shelves=[store], solo=True)
            self.assertTrue(sealed(self.A, "notes", "vermilion teapot"))
            self.assertTrue(sealed(self.A, "journal", "obsidian locket"))
            self.assertFalse(sealed(self.B, "journal", "obsidian locket"))   # another agent's journal: not a match
            self.assertFalse(sealed(self.A, "notes", "lighthouse keeper"))

    def test_a_private_item_another_rule_also_refuses_never_marks(self):
        # On a siloed shelf an unmarked private note is refused by the silo rule too, so privacy is not the only
        # reason it is withheld: no marker, even with the coin forced to 1.
        self.flip("notes", True)
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1):
            for who in (self.A, self.B):
                out = recall.recall("vermilion teapot", room=self.reg.identify(*who), shelves=["notes"], solo=True)
                self.assertNotIn("sealed", out)
                self.assertEqual(out["winners"], [])

    def test_a_denied_chat_note_another_rule_refuses_never_marks(self):
        # A chat note whose quoted line is held back as private, on a siloed export or with unresolved provenance,
        # is refused by the silo / provenance rule too: it never sets the marker, coin forced to 1. A note that only
        # the private rule refuses (the other export's, open to everyone) does.
        exports, notes_dir = self.root / "exports", self.root / "foldernotes"
        exports.mkdir()
        notes_dir.mkdir()
        (exports / "conversations-1.json").write_text(json.dumps([
            conversation("sess-a", "Alpha spoke of the indigo canoe.")]), encoding="utf-8")
        (exports / "conversations-2.json").write_text(json.dumps([
            conversation("sess-z", "Someone spoke of the pewter windmill.")]), encoding="utf-8")
        for name, cid, summary, lines in (
                ("a", "sess-a", "Indigo canoe trip with Alpha", ["sess-a-m0"]),
                ("z", "sess-z", "Pewter windmill repairs noted", ["sess-z-m0"]),
                ("q", "sess-q", "Unplaced saffron bellows remark", ["nowhere-m9"])):
            (notes_dir / f"{name}.json").write_text(json.dumps({"conversation_id": cid, "memories": [
                {"topic": "Notes", "summary": summary, "source_line_ids": lines}]}), encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-denied"},
               "adapters": {"chats": [{"id": "one", "format": "claude", "path": "exports/conversations-1.json"}],
                            "chatnotes": [{"id": "foldernotes", "folder": "foldernotes", "export": "exports"}]}}
        shelves = adapters.load(cfg)
        adapters.refresh_all(shelves)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)
        self.flip("one", True)

        def marked(who, query):
            with patch.object(rooms.Registry, "_sealed_coin", return_value=1), \
                    patch.object(recall.Visibility, "allows_message", return_value=False):
                out = recall.recall(query, room=self.reg.identify(*who), shelves=["foldernotes"], solo=True)
            return "sealed" in out
        self.assertFalse(marked(self.B, "indigo canoe"))       # Alpha's siloed export
        self.assertFalse(marked(self.A, "saffron bellows"))    # unresolved provenance
        self.assertTrue(marked(self.B, "pewter windmill"))     # only the private rule refuses it

    def _marked(self, who, shelf, query, denied=True):
        """Whether a recall on one shelf carries the sealed marker, coin forced to 1; `denied` makes every chat
        line count as held back by the private rule."""
        with patch.object(rooms.Registry, "_sealed_coin", return_value=1), \
                patch.object(recall.Visibility, "allows_message", return_value=not denied):
            out = recall.recall(query, room=self.reg.identify(*who), shelves=[shelf], solo=True)
        self.assertEqual(out["winners"], [])
        return "sealed" in out

    def test_a_denied_direct_chat_line_another_rule_refuses_never_marks(self):
        # Direct chat lines (a `chats` shelf, not notes drawn from it): a line on another agent's siloed export is
        # refused by the silo too, so it never marks. The same kind of line on an export open to everyone does.
        self._two_exports()
        self.flip("one", True)
        self.assertFalse(self._marked(self.B, "one", "indigo canoe"))       # Alpha's siloed export
        self.assertTrue(self._marked(self.B, "two", "pewter windmill"))     # only the private rule refuses it

    def test_a_denied_chat_note_whose_source_is_removed_never_marks(self):
        # A note drawn from a siloed export whose shelf is removed (provenance cannot be verified) is refused by
        # the provenance rule too: no marker for another agent.
        self._two_exports()
        self.flip("one", True)
        self.assertTrue(self._marked(self.A, "spannotes", "indigo canoe"))     # Alpha's own note: only privacy refuses it
        del recall.SHELVES["one"]
        self.assertFalse(self._marked(self.A, "spannotes", "indigo canoe"))    # same query, provenance now missing

    def test_a_removed_export_file_never_marks(self):
        exports = self._two_exports()
        self.flip("one", True)
        self.assertTrue(self._marked(self.A, "spannotes", "indigo canoe"))     # control: Alpha's own, only privacy refuses
        self.assertTrue(self._marked(self.A, "one", "indigo canoe"))
        (exports / "conversations-1.json").rename(self.root / "moved-away.json")    # no refresh
        self.assertFalse(self._marked(self.A, "spannotes", "indigo canoe"))     # the note's provenance is gone
        # (a direct line on the shelf itself carries its own session, so for Alpha only privacy refuses it)

    def test_an_unreadable_registry_never_marks(self):
        # With the registry unreadable nothing but the owner's reads passes, so privacy is not the only refusal.
        self._two_exports()
        broken = access.Snapshot(unreadable=True)
        with patch.object(access.Snapshot, "load", return_value=broken):
            for shelf, query in (("two", "pewter windmill"), ("spannotes", "canoe windmill tangerine"),
                                 ("notes", "vermilion teapot")):
                with self.subTest(shelf=shelf):
                    self.assertFalse(self._marked(self.A, shelf, query))

    def test_can_read_by_itself(self):
        shelf = recall.SHELVES["notes"]
        item = {"id": "a.md#000000000000", "metadata": {"session": "sess-a"}}
        self.flip("notes", True)
        self.assertTrue(access.can_read(self.reg.identify(*self.A), item, shelf))
        self.assertFalse(access.can_read(self.reg.identify(*self.B), item, shelf))
        self.assertFalse(access.can_read(None, item, shelf))
        self.assertTrue(access.can_read(self.reg.owner_caller(self.owner), item, shelf))
        self.assertFalse(access.can_read(self.reg.identify(*self.A), dict(item, metadata={"session": "sess-a",
                                                                                     "private": True}), shelf))

    # ---- a hit is judged by the exact file and revision it came from
    def test_a_note_made_public_before_the_index_refreshes_never_shows_its_old_private_text(self):
        note(self.root / "notes" / "turn.md", "The ultramarine harpsichord is a private matter.", private="true")
        self.refresh()
        note(self.root / "notes" / "turn.md", "Nothing to see here about any instrument today.", private="false")
        self.assertNotIn("ultramarine", self.search(self.A, "notes", "ultramarine harpsichord"))
        self.assertNotIn("ultramarine", self.search(self.A_allowed, "notes", "ultramarine harpsichord"))

    def test_a_vault_hit_is_judged_by_the_file_that_gave_its_snippet(self):
        vault = self.root / "vault"
        note(vault / "turn.md", "The vault hides the cerulean metronome.", private="true")
        vm = self.root / "fake-vault-map.py"
        vm.write_text(FAKE_VAULT_MAP, encoding="utf-8")
        shelf = vaultmap.from_config({"adapters": {"vaultmap": [{"id": "vault", "folder": str(vault),
                                                                 "vault_map": str(vm)}]}})[0]
        shelf.index.refresh()
        recall.install([shelf])
        adapters.register_kinds([shelf], recall.register_kind)
        note(vault / "turn.md", "Plain public words only.", private="false")      # index not refreshed
        self.assertNotIn("cerulean", self.search(self.A, "vault", "cerulean metronome"))
        visibility = recall.Visibility(recall.SHELVES.values(), None, self.reg.identify(*self.A))
        hit = {"id": "turn.md#", "text": "The vault hides the cerulean metronome.",
               "metadata": {"path": "turn.md"}}
        self.assertEqual(visibility.filter_pool(shelf, [hit]), [])

    # ---- derived notes are linked by the files they come from
    def test_chat_notes_over_a_folder_follow_a_chats_shelf_over_one_file_in_it(self):
        folder = self.root / "exports"
        folder.mkdir()
        (folder / "conversations-1.json").write_text("[]", encoding="utf-8")
        (self.root / "conversations-other.json").write_text("[]", encoding="utf-8")
        one = SimpleNamespace(name="one", export_path=str(folder / "conversations-1.json"))
        other = SimpleNamespace(name="other", export_path=str(self.root / "conversations-other.json"))
        derived = SimpleNamespace(name="notes-of-folder", export_path=str(folder), derived_from=[])
        unknown = SimpleNamespace(name="notes-of-nothing", export_path=None, derived_from=[])
        adapters.link_derived([one, other, derived, unknown])
        self.assertEqual(derived.derived_from, ["one"])
        self.assertEqual(unknown.derived_from, ["one", "other"])     # no provenance: held to every source

    # ---- the sealed marker is decided from the ranked search (rare-word rarity tests retired with the whole-vault hunt)
    # ---- reviewer fixes: stale titles, per-note export provenance, complete vault candidates, live rarity, case
    def test_a_note_made_public_without_its_old_title_and_heading_never_shows_them(self):
        note(self.root / "notes" / "renamed.md", "# Zircon Title\n\n## Hidden Heading Words\n\n"
             "The lavender paddle rests by the shed today.", private="true")
        self.refresh()
        note(self.root / "notes" / "renamed.md", "The lavender paddle rests by the shed today.", private="false")
        for who in (self.A, self.A_allowed):
            got = self.search(who, "notes", "lavender paddle")
            self.assertNotIn("Zircon", got)
            self.assertNotIn("Hidden Heading", got)

    def test_legacy_vault_search_keeps_a_lower_cased_snippet_of_an_unchanged_passage(self):
        vault = self.root / "vault"
        note(vault / "ops.md", "Monthly Backup Checklist for the shared drive.")
        vm = self.root / "legacy-vault-map.py"
        vm.write_text("import os\n"
                      "def search(terms, folder, n):\n"
                      "    p = os.path.join(folder, 'ops.md')\n"
                      "    with open(p, encoding='utf-8') as fh:\n"
                      "        text = fh.read().lower()\n"
                      "    ok = all(t in text for t in terms)\n"
                      "    return {'results': [{'path': 'ops.md', 'title': 'ops', 'snippet': text.strip()}] if ok else []}\n",
                      encoding="utf-8")
        shelf = vaultmap.from_config({"adapters": {"vaultmap": [{"id": "vault", "folder": str(vault),
                                                                 "vault_map": str(vm)}]}})[0]
        recall.install([shelf])
        adapters.register_kinds([shelf], recall.register_kind)
        self.assertIn("monthly backup checklist", self.search(self.A, "vault", "backup checklist"))

    def test_a_siloed_export_file_holds_only_the_chat_notes_drawn_from_it(self):
        exports, notes_dir = self.root / "exports", self.root / "foldernotes"
        exports.mkdir()
        notes_dir.mkdir()
        (exports / "conversations-1.json").write_text(json.dumps([
            conversation("sess-a", "Alpha spoke of the indigo canoe.")]), encoding="utf-8")
        (exports / "conversations-2.json").write_text(json.dumps([
            conversation("sess-z", "Someone spoke of the pewter windmill.")]), encoding="utf-8")
        for name, cid, summary, lines in (
                ("a", "sess-a", "Indigo canoe trip with Alpha", ["sess-a-m0"]),
                ("z", "sess-z", "Pewter windmill repairs noted", ["sess-z-m0"]),
                ("q", "sess-q", "Unplaced saffron bellows remark", ["nowhere-m9"])):
            (notes_dir / f"{name}.json").write_text(json.dumps({"conversation_id": cid, "memories": [
                {"topic": "Notes", "summary": summary, "source_line_ids": lines}]}), encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-provenance"},
               "adapters": {"chats": [{"id": "one", "format": "claude", "path": "exports/conversations-1.json"}],
                            "chatnotes": [{"id": "foldernotes", "folder": "foldernotes", "export": "exports"}]}}
        shelves = adapters.load(cfg)
        refreshed = adapters.refresh_all(shelves)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)
        self.assertEqual(recall.SHELVES["foldernotes"].derived_from, ["one"])
        self.flip("one", True)
        self.assertIn("pewter windmill", self.search(self.B, "foldernotes", "pewter windmill"))   # another file
        self.assertNotIn("indigo", self.search(self.B, "foldernotes", "indigo canoe"))          # Alpha's, siloed
        self.assertIn("indigo canoe", self.search(self.A, "foldernotes", "indigo canoe"))
        self.assertNotIn("saffron", self.search(self.A, "foldernotes", "saffron bellows"))      # unresolved

    # ---- second review: returned fields from the same read, removed exports, multi-export notes, live rarity text
    def test_a_search_hit_returns_the_date_its_file_holds_now_not_the_indexed_one(self):
        note(self.root / "notes" / "dated.md", "The mahogany sextant hangs above the desk.", date="1999-03-04")
        self.refresh()
        self.assertIn("1999-03-04", self.search(self.A, "notes", "mahogany sextant"))      # control
        note(self.root / "notes" / "dated.md", "The mahogany sextant hangs above the desk.")
        for who in (self.A, self.A_allowed):
            got = self.search(who, "notes", "mahogany sextant")
            self.assertIn("mahogany sextant", got)
            self.assertNotIn("1999-03-04", got)

    def _two_exports(self, exists_ok=False):
        exports, notes_dir = self.root / "exports", self.root / "spannotes"
        exports.mkdir(exist_ok=exists_ok)
        notes_dir.mkdir()
        (exports / "conversations-1.json").write_text(json.dumps([
            conversation("sess-a", "Alpha spoke of the indigo canoe.")]), encoding="utf-8")
        (exports / "conversations-2.json").write_text(json.dumps([
            conversation("sess-b", "Beta spoke of the pewter windmill.")]), encoding="utf-8")
        (notes_dir / "a.json").write_text(json.dumps({"conversation_id": "sess-a", "memories": [
            {"topic": "Notes", "summary": "Indigo canoe trip with Alpha", "source_line_ids": ["sess-a-m0"]}]}),
            encoding="utf-8")
        (notes_dir / "card.json").write_text(json.dumps({"conversation_id": "card-1", "memories": [
            {"topic": "People", "summary": "Canoe and windmill both came up with the tangerine card",
             "source_line_ids": ["sess-a-m0", "sess-b-m0"]}]}), encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-span"},
               "adapters": {"chats": [{"id": "one", "format": "claude", "path": "exports/conversations-1.json"},
                                      {"id": "two", "format": "claude", "path": "exports/conversations-2.json"}],
                            "chatnotes": [{"id": "spannotes", "folder": "spannotes", "export": "exports"}]}}
        shelves = adapters.load(cfg)
        refreshed = adapters.refresh_all(shelves)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)
        return exports

    def test_a_moved_or_removed_siloed_export_still_holds_its_chat_notes(self):
        exports = self._two_exports()
        self.flip("one", True)
        self.assertNotIn("indigo", self.search(self.B, "spannotes", "indigo canoe"))
        self.assertIn("indigo canoe", self.search(self.A, "spannotes", "indigo canoe"))
        (exports / "conversations-1.json").rename(self.root / "moved-away.json")    # no refresh
        self.assertNotIn("indigo", self.search(self.B, "spannotes", "indigo canoe"))
        self.assertNotIn("indigo", self.search(self.A, "spannotes", "indigo canoe"))   # cannot be verified

    def test_a_siloed_export_folder_replaced_by_a_link_still_holds_its_chat_notes(self):
        exports = self._two_exports()
        self.flip("one", True)
        elsewhere = self.root / "elsewhere"
        exports.rename(elsewhere)                                   # no refresh
        exports.symlink_to(elsewhere, target_is_directory=True)     # the configured path now points elsewhere
        self.assertNotIn("indigo", self.search(self.B, "spannotes", "indigo canoe"))

    def _held_from_b_seen_by_owner(self, a_verifiable=False):
        self.assertNotIn("indigo", self.search(self.B, "spannotes", "indigo canoe"))
        got_a = self.search(self.A, "spannotes", "indigo canoe")
        if a_verifiable:     # the source shelf still reads the file it was stamped with: Alpha's own session
            self.assertIn("indigo canoe", got_a)
        else:                # cannot be verified
            self.assertNotIn("indigo", got_a)
        self.assertTrue(any(i.startswith("sess-a/") for i in self.owner_ids("spannotes", "indigo canoe")))

    def _built_through_a_link(self):
        real = self.root / "real-exports"
        real.mkdir()
        (self.root / "exports").symlink_to(real, target_is_directory=True)
        exports = self._two_exports(exists_ok=True)
        self.flip("one", True)
        self.assertNotIn("indigo", self.search(self.B, "spannotes", "indigo canoe"))       # control
        self.assertIn("indigo canoe", self.search(self.A, "spannotes", "indigo canoe"))
        return exports, real

    def test_a_note_built_through_a_link_is_withheld_when_the_link_is_retargeted(self):
        exports, real = self._built_through_a_link()
        other = self.root / "other-exports"
        other.mkdir()
        (other / "conversations-9.json").write_text(json.dumps([
            conversation("sess-x", "Unrelated talk.")]), encoding="utf-8")
        exports.unlink()                                                    # no refresh
        exports.symlink_to(other, target_is_directory=True)
        self._held_from_b_seen_by_owner(a_verifiable=True)

    def test_a_note_built_through_a_link_is_withheld_when_the_link_is_removed(self):
        exports, _ = self._built_through_a_link()
        exports.unlink()                                                    # no refresh
        self._held_from_b_seen_by_owner(a_verifiable=True)

    def test_a_note_whose_source_shelf_is_removed_is_withheld(self):
        self._two_exports()
        self.flip("one", True)
        self.assertNotIn("indigo", self.search(self.B, "spannotes", "indigo canoe"))       # control
        del recall.SHELVES["one"]                                           # the source shelf is gone
        self._held_from_b_seen_by_owner()

    def test_a_note_whose_source_shelf_leaves_the_config_is_withheld_after_the_rebuild(self):
        self._two_exports()
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))     # control: shared
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-span"},          # "one" removed, export kept
               "adapters": {"chats": [{"id": "two", "format": "claude", "path": "exports/conversations-2.json"}],
                            "chatnotes": [{"id": "spannotes", "folder": "spannotes", "export": "exports"}]}}
        recall.SHELVES.pop("one", None)
        shelves = adapters.load(cfg)
        refreshed = adapters.refresh_all(shelves)                         # settings changed: the index is rebuilt
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)
        self._held_from_b_seen_by_owner()

    def _rebuild_without_one(self, index_dir):
        cfg = {"_config_dir": str(self.root), "index": {"dir": index_dir},
               "adapters": {"chats": [{"id": "two", "format": "claude", "path": "exports/conversations-2.json"}],
                            "chatnotes": [{"id": "spannotes", "folder": "spannotes", "export": "exports"}]}}
        recall.SHELVES.pop("one", None)
        shelves = adapters.load(cfg)
        refreshed = adapters.refresh_all(shelves)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)

    def test_a_shared_export_gone_at_refresh_withholds_its_note_from_everyone_but_the_owner(self):
        exports = self._two_exports()
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))     # control: shared
        (exports / "conversations-1.json").rename(self.root / "moved-away.json")
        refreshed = adapters.refresh_all([recall.SHELVES["spannotes"]])                   # refreshed this time
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        self._held_from_b_seen_by_owner()

    def test_a_removed_siloed_shelf_keeps_its_silo_through_a_rebuild_into_a_fresh_index(self):
        self._two_exports()
        self.flip("one", True)
        self.assertNotIn("indigo", self.search(self.B, "spannotes", "indigo canoe"))       # control
        self._rebuild_without_one("indexes-fresh")              # "one" gone, export kept, a new index folder
        self._held_from_b_seen_by_owner()
        self.assertNotIn("card-1/", self.search(self.B, "spannotes", "tangerine card"))
        with self.assertRaises(rooms.NotOwner):                                       # only the owner forgets
            self.reg.forget_silo_memory(self.A[0], "one")
        self.reg.forget_silo_memory(self.owner, "one")
        refreshed = adapters.refresh_all([recall.SHELVES["spannotes"]])      # the same index, an ordinary refresh
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))

    def test_forgetting_a_removed_siloed_shelf_takes_effect_on_refresh_of_the_index_that_stamped_it(self):
        self._two_exports()
        self.flip("one", True)
        self._rebuild_without_one("indexes-span")       # the same index folder: its kept stamps still name "one"
        self._held_from_b_seen_by_owner()
        self.reg.forget_silo_memory(self.owner, "one")
        refreshed = adapters.refresh_all([recall.SHELVES["spannotes"]])
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))

    def test_an_export_added_to_a_siloed_shelf_before_any_chat_notes_keeps_its_silo(self):
        late, notes_dir = self.root / "late", self.root / "spannotes"
        late.mkdir()
        notes_dir.mkdir()
        (late / "conversations-1.json").write_text(json.dumps([
            conversation("sess-z", "Someone spoke of the pewter windmill.")]), encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-late"},
               "adapters": {"chats": [{"id": "late", "format": "claude", "path": "late"}]}}
        shelves = adapters.load(cfg)
        recall.install(shelves)
        self.flip("late", True)                                  # siloed; no chat notes configured yet
        (late / "conversations-2.json").write_text(json.dumps([
            conversation("sess-a", "Alpha spoke of the indigo canoe.")]), encoding="utf-8")
        refreshed = adapters.refresh_all(adapters.load(cfg))     # the shelf loads and refreshes with the new export
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        (notes_dir / "a.json").write_text(json.dumps({"conversation_id": "sess-a", "memories": [
            {"topic": "Notes", "summary": "Indigo canoe trip with Alpha", "source_line_ids": ["sess-a-m0"]}]}),
            encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-late-notes"},     # shelf removed
               "adapters": {"chatnotes": [{"id": "spannotes", "folder": "spannotes", "export": "late"}]}}
        recall.SHELVES.pop("late", None)
        shelves = adapters.load(cfg)
        refreshed = adapters.refresh_all(shelves)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)
        self._held_from_b_seen_by_owner()

    def test_a_siloed_chat_export_is_not_indexed_when_its_silo_cannot_be_recorded(self):
        late = self.root / "late"
        late.mkdir()
        (late / "conversations-1.json").write_text(json.dumps([
            conversation("sess-z", "Someone spoke of the pewter windmill.")]), encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-late"},
               "adapters": {"chats": [{"id": "late", "format": "claude", "path": "late"}]}}
        recall.install(adapters.load(cfg))
        self.flip("late", True)
        (late / "conversations-2.json").write_text(json.dumps([
            conversation("sess-a", "Alpha spoke of the indigo canoe.")]), encoding="utf-8")
        shelves = adapters.load(cfg)
        recall.install(shelves)
        with patch.object(rooms.Registry, "remember_siloed", side_effect=OSError("disk full")):
            refreshed = adapters.refresh_all(shelves)
        self.assertIn("error", refreshed["late"])
        owner_sees = lambda: "sess-a" in json.dumps(recall.recall(       # noqa: E731
            "indigo canoe", room=self.reg.owner_caller(self.owner), shelves=["late"], solo=True)["winners"])
        self.assertFalse(owner_sees())                                # not indexed unrecorded
        refreshed = adapters.refresh_all(shelves)                     # recorded first, then indexed
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        memory, _ = self.reg.silo_memory()
        self.assertIn(os.path.realpath(late / "conversations-2.json"), memory)
        self.assertTrue(owner_sees())

    def test_an_owner_forget_drops_the_old_stamp_when_the_shelf_id_is_reused_for_another_export(self):
        self._two_exports()
        self.flip("one", True)
        self._rebuild_without_one("indexes-span")       # the same index keeps "one" stamped on conversations-1
        self._held_from_b_seen_by_owner()
        self.reg.forget_silo_memory(self.owner, "one")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-span"},    # "one" re-added, another export
               "adapters": {"chats": [{"id": "one", "format": "claude", "path": "exports/conversations-2.json"}],
                            "chatnotes": [{"id": "spannotes", "folder": "spannotes", "export": "exports"}]}}
        shelves = adapters.load(cfg)
        refreshed = adapters.refresh_all(shelves)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))   # the old stamp is gone
        self.assertIn(os.path.realpath(self.root / "exports" / "conversations-2.json"),
                      self.reg.forgotten_map()["one"])                                  # held since, per file

    def test_an_export_that_was_never_siloed_reads_normally_after_a_fresh_rebuild(self):
        self._two_exports()
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))
        self._rebuild_without_one("indexes-stranger")
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))
        self.assertIn("indigo canoe", self.search(self.A, "spannotes", "indigo canoe"))

    def test_a_missing_export_on_a_shared_source_withholds_its_stamped_note(self):
        exports = self._two_exports()
        self.assertIn("indigo canoe", self.search(self.B, "spannotes", "indigo canoe"))     # control: shared
        (exports / "conversations-1.json").rename(self.root / "moved-away.json")          # no refresh
        self._held_from_b_seen_by_owner()

    def test_a_note_quoting_two_siloed_exports_checks_each_against_its_own_quotes(self):
        self._two_exports()
        self.flip("one", True)
        self.flip("two", True)
        self.assertNotIn("card-1/", self.search(self.A, "spannotes", "tangerine card"))      # Beta's quote too
        self.reg.set_grant(self.owner, self.alpha, self.beta, True)
        self.assertIn("card-1/", self.search(self.A, "spannotes", "tangerine card"))
        self.assertNotIn("card-1/", self.search(self.B, "spannotes", "tangerine card"))      # no grant of Alpha

    def test_a_removed_siloed_export_does_not_hide_notes_from_a_shared_export(self):
        exports, notes_dir = self.root / "exports", self.root / "mixnotes"
        exports.mkdir()
        notes_dir.mkdir()
        (exports / "conversations-1.json").write_text(json.dumps([
            conversation("sess-a", "Alpha spoke of the indigo canoe.")]), encoding="utf-8")
        (exports / "conversations-2.json").write_text(json.dumps([
            conversation("sess-z", "Someone spoke of the pewter windmill.")]), encoding="utf-8")
        for name, cid, summary in (("a", "sess-a", "Indigo canoe trip with Alpha"),
                                   ("z", "sess-z", "Pewter windmill repairs noted")):
            (notes_dir / f"{name}.json").write_text(json.dumps({"conversation_id": cid, "memories": [
                {"topic": "Notes", "summary": summary, "source_line_ids": [f"{cid}-m0"]}]}), encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "indexes-mix"},
               "adapters": {"chats": [{"id": "one", "format": "claude", "path": "exports/conversations-1.json"},
                                      {"id": "two", "format": "claude", "path": "exports/conversations-2.json"}],
                            "chatnotes": [{"id": "mixnotes", "folder": "mixnotes", "export": "exports"}]}}
        shelves = adapters.load(cfg)
        refreshed = adapters.refresh_all(shelves)
        self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)
        recall.install(shelves)
        adapters.register_kinds(shelves, recall.register_kind)
        self.flip("one", True)
        self.assertIn("pewter windmill", self.search(self.B, "mixnotes", "pewter windmill"))
        (exports / "conversations-1.json").rename(self.root / "moved-away.json")    # no refresh
        self.assertIn("pewter windmill", self.search(self.B, "mixnotes", "pewter windmill"))   # shared source
        self.assertNotIn("indigo", self.search(self.B, "mixnotes", "indigo canoe"))
        self.assertNotIn("indigo", self.search(self.A, "mixnotes", "indigo canoe"))          # cannot be verified

class LoopbackHttp(unittest.TestCase):
    def test_the_owner_cli_reaches_this_computer_without_any_proxy(self):
        import http.server

        class Answer(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.dumps({"ok": self.headers.get("Authorization") == "Bearer secret"}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Answer)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            proxy = "http://127.0.0.1:9"        # nothing listens: a request sent to it fails
            with patch.dict(os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy, "no_proxy": "", "NO_PROXY": ""}):
                status, body = connect.Http().post(f"http://127.0.0.1:{server.server_port}/mcp", {},
                                                   timeout=5, headers={"Authorization": "Bearer secret"})
            self.assertEqual((status, body), (200, {"ok": True}))
        finally:
            server.shutdown()
            server.server_close()
            t.join(WAIT)


class ShelfCheckFailureIsNotPermanent(unittest.TestCase):
    def test_a_failed_shelf_check_refuses_once_and_a_retry_binds(self):
        import rooms
        calls = {"n": 0}

        def flaky(session_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("index busy")
            return False

        with self.assertRaises(rooms.ShelfCheckFailed):
            rooms._held(flaky, "s-1")
        self.assertFalse(rooms._held(flaky, "s-1"))


if __name__ == "__main__":
    unittest.main()
