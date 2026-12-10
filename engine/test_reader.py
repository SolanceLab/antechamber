# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The reader: owner-only, read-only browsing and search of every shelf, and opening one message by id.
Run: python3 -m unittest test_reader -v   (from engine/)."""
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import adapters
import antechamber_recall as recall
import recall_service
import rooms_ui
from test_rooms_page import RoomsPageCase, _dispatch

FIX = Path(__file__).resolve().parent / "tests" / "fixtures"
logging.getLogger("antechamber.adapters").setLevel(logging.CRITICAL)
logging.getLogger("antechamber.reader").setLevel(logging.CRITICAL)

NOT_YET = "The full message isn't in the reader yet."
LONG = "marmalade " * 450      # cut into three parts by the chats reader


def _message(mid, text, n):
    return {"uuid": mid, "sender": "human" if n % 2 == 0 else "assistant",
            "created_at": f"2025-08-01T10:{n // 60:02d}:{n % 60:02d}Z", "text": text,
            "content": [{"type": "text", "text": text}]}


class ReaderCase(RoomsPageCase):
    def setUp(self):
        super().setUp()
        shutil.copytree(FIX / "notes", self.root / "notes")
        export = self.root / "export"
        export.mkdir()
        convs = json.loads((FIX / "claude" / "conversations.json").read_text(encoding="utf-8"))
        messages = [_message(f"m-long-{n}", f"Step {n} of the jam making log.", n) for n in range(300)]
        messages[250] = _message("m-long-250", LONG.strip(), 250)
        convs.append({"uuid": "c-long-0003", "name": "Jam log", "chat_messages": messages})
        (export / "conversations.json").write_text(json.dumps(convs), encoding="utf-8")
        (self.root / "chatnotes").mkdir()
        (self.root / "chatnotes" / "trip.json").write_text(json.dumps({
            "conversation_id": "c-trip-0001", "title": "Trip to the coast", "session_date": "2025-06-01",
            "memories": [{"topic": "Travel", "summary": "Rae likes the early train.",
                          "source_line_ids": ["m-trip-3"]}]}), encoding="utf-8")
        (self.root / "you").mkdir()
        (self.root / "you" / "you.json").write_text(json.dumps({
            "sections": [{"id": "s", "name": "Food", "starting_page": ""}],
            "facts": [{"id": "f1", "section": "s", "fact": "Likes plum jam.", "quote": "plum is the best jam",
                       "private": True, "said_on": "2025-08-02",
                       "source": {"site": "chat", "conversation_id": "elsewhere", "message_id": "other-123",
                                  "message_ids": []}}]}), encoding="utf-8")
        cfg = {"_config_dir": str(self.root), "index": {"dir": "idx"}, "adapters": {
            "notes": [{"id": "notes", "folder": "notes"}],
            "chats": [{"id": "chats", "path": "export", "format": "claude"}],
            "chatnotes": [{"id": "chatnotes", "folder": "chatnotes", "export": "export"}],
            "user_info": [{"id": "about", "folder": "you"}],
            "codemap": [{"id": "code", "graph": str(FIX / "codemap-graph.json")}]}}
        shelves = adapters.load(cfg)
        adapters.refresh_all(shelves)
        self.enterContext(patch.dict(recall.SHELVES, {s.name: s for s in shelves}, clear=True))
        self.enterContext(patch.dict(recall.KINDS))
        adapters.register_kinds(shelves, recall.register_kind)
        self.bearer = {"Authorization": f"Bearer {self.owner}"}

    def get(self, name, headers=None, **params):
        r = _dispatch("GET", f"/antechamber/rooms/reader/{name}?{urlencode(params)}",
                      headers=self.bearer if headers is None else headers)
        self.assertEqual(r["status"], 200, r["body"])
        return json.loads(r["body"])


class OwnerOnly(ReaderCase):
    ROUTES = ("list?shelf=notes", "search?shelf=notes&q=soup", "open?shelf=notes&path=garden.md",
              "message?id=m-trip-3", "can-open?id=m-trip-3")

    def test_everyone_but_the_owner_gets_the_same_not_found(self):
        _, cookie, csrf, _ = self._mint_and_exchange()
        self.reg.set_room_private(self.owner, self.room_id, False)
        page = {"Cookie": cookie, "X-Antechamber-CSRF": csrf}
        unknown = _dispatch("GET", "/antechamber/rooms/reader/nothing-here", headers=self.bearer)
        callers = (
            ("nobody", {}, "127.0.0.1"),
            ("room key", {"Authorization": f"Bearer {self.room_key}"}, "127.0.0.1"),
            ("room key and badge", {"Authorization": f"Bearer {self.room_key}",
                                    "X-Antechamber-Badge": self.badge}, "127.0.0.1"),
            ("wrong owner", {"Authorization": "Bearer ak_owner_wrong"}, "127.0.0.1"),
            ("cookie without CSRF", {"Cookie": cookie}, "127.0.0.1"),
            ("owner from another computer", self.bearer, "10.0.0.5"),
            ("session through a proxy", dict(page, **{"X-Forwarded-For": "1.2.3.4"}), "127.0.0.1"),
        )
        for route in self.ROUTES:
            for label, headers, peer in callers:
                with self.subTest(route=route, caller=label):
                    r = _dispatch("GET", f"/antechamber/rooms/reader/{route}", headers=headers, peer=peer)
                    self.assertEqual((r["status"], r["body"]), (404, unknown["body"]))
            for headers in (page, self.bearer):
                self.assertEqual(_dispatch("GET", f"/antechamber/rooms/reader/{route}", headers=headers)["status"], 200)

    def test_shell_holds_no_data_and_is_local_only(self):
        r = _dispatch("GET", "/antechamber/rooms/page/reader?message=m-trip-3")
        self.assertEqual(r["status"], 200)
        html = r["body"].decode("utf-8")
        for private in ("m-trip-3", "Harbour", self.owner, str(self.root)):
            self.assertNotIn(private, html)
        self.assertIn("default-src 'none'", dict(r["headers"])["Content-Security-Policy"])
        for path in ("/antechamber/rooms/page/reader", "/antechamber/rooms/page/reader.js"):
            self.assertEqual(_dispatch("GET", path)["status"], 200)
            self.assertEqual(_dispatch("GET", path, peer="10.0.0.5")["status"], 404)


class Browsing(ReaderCase):
    def test_notes_list_search_and_open(self):
        listed = self.get("list", shelf="notes")
        paths = [i["open"]["path"] for i in listed["items"]]
        self.assertTrue(listed["listing"])
        self.assertEqual(sorted(paths), ["bikes/repair-log.md", "garden.md", "kitchen/soup.md"])
        opened = self.get("open", shelf="notes", path="kitchen/soup.md")
        self.assertEqual(opened["text"], (self.root / "notes" / "kitchen" / "soup.md").read_text(encoding="utf-8"))
        word = max(re.findall(r"[a-z]{5,}", opened["text"].lower()), key=len)
        hit = self.get("search", shelf="notes", q=word)["items"][0]
        self.assertTrue(self.get("open", shelf="notes", **hit["open"])["found"])
        for bad in ("../you/you.json", ".trash/old.md", "/etc/hosts", "kitchen/shopping.txt"):
            self.assertFalse(self.get("open", shelf="notes", path=bad)["found"], bad)

    def test_conversations_list_and_page_both_ways(self):
        listed = self.get("list", shelf="chats")
        jam = next(i for i in listed["items"] if i["title"] == "Jam log")
        self.assertEqual((jam["detail"], len(listed["items"])), ("300 messages", 3))
        first = self.get("open", shelf="chats", **jam["open"])
        self.assertEqual((first["start"], len(first["messages"]), first["earlier"], first["later"]), (0, 40, None, 40))
        second = self.get("open", shelf="chats", thread=jam["open"]["thread"], **{"from": first["later"]})
        self.assertEqual((second["messages"][0]["id"], second["earlier"]), ("m-long-40", 0))

    def test_chat_note_shows_its_fields_and_source_lines(self):
        [entry] = self.get("list", shelf="chatnotes")["items"]
        note = self.get("open", shelf="chatnotes", **entry["open"])
        self.assertEqual(note["view"], "chatnote")
        self.assertIn("Rae likes the early train.", note["text"])
        self.assertIn({"name": "Topic", "value": "Travel"}, note["fields"])
        self.assertEqual([ln["id"] for ln in note["lines"]], ["m-trip-3"])

    def test_a_shelf_with_no_listing_can_be_searched(self):
        for shelf, q in (("code", "parse config"), ("about", "plum jam")):
            with self.subTest(shelf=shelf):
                listed = self.get("list", shelf=shelf)
                self.assertEqual((listed["found"], listed["listing"], listed["items"]), (True, False, []))
        word = json.loads((FIX / "codemap-graph.json").read_text(encoding="utf-8"))["nodes"][0]["label"]
        found = self.get("search", shelf="code", q=word)["items"]
        self.assertTrue(found)
        self.assertIsNone(found[0]["open"])
        [fact] = self.get("search", shelf="about", q="plum jam")["items"]
        self.assertIn("plum is the best jam", self.get("open", shelf="about", **fact["open"])["text"])

    def test_search_ignores_recall_extra_seat_limits(self):
        expected = len(self.get("search", shelf="notes", q="soup")["items"])
        self.assertTrue(expected)
        kind = recall.SHELVES["notes"].key({"id": "x"})[0]
        with patch.object(recall, "EXTRA_SEAT_NS", {kind, "notes"}), patch.object(recall, "EXTRA_SEATS", 0):
            self.assertEqual(len(self.get("search", shelf="notes", q="soup")["items"]), expected)
            self.assertEqual(recall.recall("soup", shelves=["notes"], solo=True, sealed_marker=False)["winners"], [])

    def test_a_shelf_row_on_the_rooms_page_leads_to_the_reader(self):
        js = (Path(rooms_ui.PAGE_DIR) / "rooms.js").read_text(encoding="utf-8")
        self.assertIn('href="${READER_PAGE}?shelf=${encodeURIComponent(sh.name)}"', js)
        _, cookie, csrf, _ = self._mint_and_exchange()
        headers = {"Cookie": cookie, "X-Antechamber-CSRF": csrf}
        rows = json.loads(_dispatch("GET", "/antechamber/rooms/shelves", headers=headers)["body"])["shelves"]
        for row in rows:
            self.assertTrue(self.get("list", headers=headers, shelf=row["name"])["found"], row["name"])
        self.assertFalse(self.get("list", shelf="no-such-shelf")["found"])

    def test_a_tapped_id_is_kept_through_sign_in(self):
        page = Path(rooms_ui.PAGE_DIR)
        reader, rooms_js = ((page / n).read_text(encoding="utf-8") for n in ("reader.js", "rooms.js"))
        self.assertIn("query: window.location.search", reader)
        self.assertIn("window.location.replace(READER_PAGE + back)", rooms_js)
        for js in (reader, rooms_js):
            self.assertIn('"antechamber-reader-return"', js)


class OpenByMessageId(ReaderCase):
    def test_a_late_split_message_opens_whole_in_its_conversation(self):
        for asked in ("m-long-250", "m-long-250#2"):
            with self.subTest(asked=asked):
                got = self.get("message", id=asked)
                self.assertEqual((got["found"], got["title"], got["hit"], got["total"]),
                                 (True, "Jam log", "m-long-250", 300))
                self.assertEqual((got["start"], got["earlier"], got["later"]), (240, 200, 280))
                hit = next(m for m in got["messages"] if m["id"] == got["hit"])
                self.assertEqual(hit["text"], LONG.strip())
                self.assertEqual(len(got["messages"]), 40)
        self.assertEqual(self.get("can-open", id="m-long-250"), {"can_open": True})

    def test_a_split_message_keeps_its_line_breaks_and_indentation(self):
        code = "def stir():\n" + "".join(f"    jam_{n} = {n}\n\n        pass  # {'x' * 40}\n" for n in range(120))
        path = self.root / "export" / "conversations.json"
        convs = json.loads(path.read_text(encoding="utf-8"))
        convs[-1]["chat_messages"][5] = _message("m-long-5", code, 5)
        path.write_text(json.dumps(convs), encoding="utf-8")
        adapters.refresh_all(list(recall.SHELVES.values()))
        got = self.get("message", id="m-long-5")
        self.assertEqual(next(m for m in got["messages"] if m["id"] == "m-long-5")["text"], code.strip())
        self.assertIsNone(got["note"])
        path.write_text("[]", encoding="utf-8")        # changed and not yet re-indexed: the stored text, said so
        got = self.get("message", id="m-long-5")
        self.assertIn("jam_119", next(m for m in got["messages"] if m["id"] == "m-long-5")["text"])
        self.assertIn("Spacing", got["note"])

    def test_text_added_after_indexing_waits_for_the_next_refresh(self):
        path = self.root / "export" / "conversations.json"
        convs = json.loads(path.read_text(encoding="utf-8"))
        indexed = "a" * 2000 + "b" * 2000                   # two full parts, so more text only adds a third
        convs[-1]["chat_messages"][5] = _message("m-long-5", indexed, 5)
        path.write_text(json.dumps(convs), encoding="utf-8")
        adapters.refresh_all(list(recall.SHELVES.values()))
        convs[-1]["chat_messages"][5] = _message("m-long-5", indexed + "not indexed yet", 5)
        path.write_text(json.dumps(convs), encoding="utf-8")
        got = self.get("message", id="m-long-5")
        self.assertEqual(next(m for m in got["messages"] if m["id"] == "m-long-5")["text"], indexed)
        self.assertIn("Spacing", got["note"])

    def test_an_unknown_id_says_so_and_shows_the_saved_quote(self):
        got = self.get("message", id="other-123")
        self.assertEqual((got["found"], got["message"]), (False, NOT_YET))
        self.assertEqual([q["quote"] for q in got["quotes"]], ["plum is the best jam"])
        self.assertEqual(self.get("message", id="nobody-knows")["quotes"], [])
        self.assertEqual(self.get("can-open", id="other-123"), {"can_open": False, "message": NOT_YET})

    def test_an_add_on_resolves_its_own_ids(self):
        def broken(message_id):
            raise RuntimeError("down")

        def translate(message_id):
            return {"id": message_id[3:]} if message_id.startswith("xx-") else None

        def served(message_id):
            if message_id != "other-123":
                return None
            return {"title": "A channel", "messages": [{"id": "other-123", "sender": "Sam", "text": "plum is best"}],
                    "later": "other-124"}

        with patch.dict(recall_service.HOOKS, {"resolve_message": [broken, translate, served]}):
            got = self.get("message", id="xx-m-trip-3")
            self.assertEqual((got["title"], got["hit"]), ("Trip to the coast", "m-trip-3"))
            got = self.get("message", id="other-123")
            self.assertEqual((got["title"], got["hit"], got["later_id"]), ("A channel", "other-123", "other-124"))
            self.assertEqual(self.get("can-open", id="other-123"), {"can_open": True})
            self.assertFalse(self.get("can-open", id="xx-missing")["can_open"])


class WritesNothing(ReaderCase):
    def _state(self):
        files = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in self.root.rglob("*") if p.is_file() and p.parent.name != "idx"}
        rows = {}
        for path in sorted((self.root / "idx").glob("*.sqlite")):
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            try:
                for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                    rows[path.name, table] = sorted(map(repr, db.execute(f"SELECT * FROM {table}")))
            finally:
                db.close()
        return files, rows

    def test_a_whole_visit_leaves_every_file_and_row_as_it_was(self):
        before = self._state()
        for shelf in list(recall.SHELVES):
            for entry in self.get("list", shelf=shelf)["items"][:3]:
                self.get("open", shelf=shelf, **entry["open"])
            self.get("search", shelf=shelf, q="jam soup train")
        self.get("message", id="m-long-250")
        self.get("message", id="other-123")
        self.assertEqual(self._state(), before)


if __name__ == "__main__":
    unittest.main()
