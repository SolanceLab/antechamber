# Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
import unittest
from unittest import mock

import antechamber_recall as A
from shelves import FnShelf


class Caller:
    def __init__(self, agent_id, agent=None):
        self.agent_id, self.agent, self.private = agent_id, agent, False
    def spend_sealed_probe(self):
        return False


BASE = {"id": "a1", "path": "notes/a1.md", "title": "A", "snippet": "one"}
ITEM = {"id": "j1", "path": "journal/j1.md", "title": "J", "snippet": "mine"}


class DefaultForAgents(unittest.TestCase):
    def _reg(self):
        seen = []
        a = FnShelf("a", lambda c: [BASE], "note", "path")
        j = FnShelf("j", lambda c: (seen.append(c.room), [ITEM])[1], "note", "path", default=False)
        j.default_for_agents = frozenset({"agent-one-id"})
        return mock.patch.dict(A.SHELVES, {"a": a, "j": j}, clear=True), seen

    def test_without_room_it_is_today(self):
        reg, _ = self._reg()
        with reg:
            self.assertEqual(A.default_shelves(), ("a",))
            self.assertEqual(A.default_shelves(Caller(None)), ("a",))

    def test_listed_agent_id_joins(self):
        reg, _ = self._reg()
        with reg:
            self.assertEqual(A.default_shelves(Caller("agent-one-id")), ("a", "j"))

    def test_other_id_or_same_name_does_not(self):
        reg, _ = self._reg()
        with reg:
            self.assertEqual(A.default_shelves(Caller("other")), ("a",))
            self.assertEqual(A.default_shelves(Caller("fake-id", agent="Agent One")), ("a",))

    def test_recall_searches_it_and_named_shelves_unchanged(self):
        reg, seen = self._reg()
        room = Caller("agent-one-id")
        with reg:
            out = A.recall("x", windows=False, room=room)
            self.assertEqual(list(out["shelves"]), ["a", "j"])
            self.assertIs(seen[-1], room)
            self.assertEqual(list(A.recall("x", windows=False, room=room, shelves=("a",))["shelves"]), ["a"])
            self.assertEqual(list(A.recall("x", windows=False, shelves=None)["shelves"]), ["a"])

    def test_the_read_rule_still_applies_to_its_items(self):
        private = dict(ITEM, metadata={"private": True})
        j = FnShelf("j", lambda c: [private], "note", "path", default=False)
        j.default_for_agents = ("agent-one-id",)
        with mock.patch.dict(A.SHELVES, {"j": j}, clear=True):
            out = A.recall("x", windows=False, room=Caller("agent-one-id"), sealed_marker=False)
        self.assertEqual(out["winners"], [])


if __name__ == "__main__":
    unittest.main()
