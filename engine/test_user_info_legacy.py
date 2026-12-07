# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""An unmigrated notebook's private section keeps its starting page private."""

import unittest

from adapters.user_info import notebook_items


def doc(sections):
    return {"sections": sections, "facts": []}


class LegacySectionStartingPage(unittest.TestCase):
    def pages(self, sections):
        return {item["id"]: private for private, item, _ in notebook_items(doc(sections))}

    def test_legacy_private_section_keeps_starting_page_private(self):
        got = self.pages([{"id": "home", "name": "Home", "starting_page": "Moonstone cupboard", "private": True}])
        self.assertTrue(got["starting-page/home"])

    def test_section_without_flag_stays_shared(self):
        got = self.pages([{"id": "hobbies", "name": "Hobbies", "starting_page": "Canoeing checklist"}])
        self.assertFalse(got["starting-page/hobbies"])

    def test_legacy_shared_section_stays_shared(self):
        got = self.pages([{"id": "work", "name": "Work", "starting_page": "Desk plan", "private": False}])
        self.assertFalse(got["starting-page/work"])

    def test_non_boolean_section_flag_is_refused(self):
        with self.assertRaises(ValueError):
            self.pages([{"id": "x", "name": "X", "starting_page": "y", "private": "yes"}])


if __name__ == "__main__":
    unittest.main()
