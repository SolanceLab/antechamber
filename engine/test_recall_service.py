# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The generic recall service: route registry, hooks, extensions, /health and 404 — no House routes here.
Run: python3 -m unittest test_recall_service -v   (from engine/)"""
import os, tempfile, types, unittest
from unittest import mock
import recall_service as R
import rooms


def call(method, path, routes=None, headers=None):
    import io
    h = R.H.__new__(R.H)
    h.path, h.command = path, method.upper()
    h.headers, h.rfile = {"Content-Length": "0", **(headers or {})}, io.BytesIO(b"")
    out = {}
    h._send = lambda code, obj: out.update(code=code, obj=obj)
    getattr(h, "do_" + method)()
    return out


def clean():
    """An engine service with only its own two routes and no hooks (whatever this machine's settings loaded)."""
    return mock.patch.multiple(R, GET_ROUTES={"/antechamber/recall": R.route_recall, "/health": R.route_health},
                               POST_ROUTES={}, VERB_ROUTES={}, HOOKS={"before_recall": [], "after_recall": [], "on_error": [], "health_extra": []},
                               LIVE_CHRONO=False)


class Routes(unittest.TestCase):
    def test_unknown_paths_are_404_for_get_and_post(self):
        with clean():
            self.assertEqual(call("GET", "/nowhere")["code"], 404)
            self.assertEqual(call("POST", "/antechamber/recall-seen")["code"], 404)

    def test_an_empty_question_is_400(self):
        with clean():
            self.assertEqual(call("GET", "/antechamber/recall?q=")["code"], 400)

    def test_an_added_route_answers(self):
        with clean():
            R.add_get("/x", lambda h, qs: h._send(200, {"x": qs.get("a")}))
            R.add_post("/y", lambda h: h._send(201, {}))
            self.assertEqual(call("GET", "/x?a=1"), {"code": 200, "obj": {"x": ["1"]}})
            self.assertEqual(call("POST", "/y")["code"], 201)


    def test_add_verb_dispatches_put_delete_patch_and_post(self):
        with clean():
            seen = []
            for m in ("PUT", "DELETE", "PATCH", "POST"):
                R.add_verb(m, "/x", lambda h, m=m: (seen.append(m), h._send(200, {}))[1])
            for m in ("PUT", "DELETE", "PATCH", "POST"):
                self.assertEqual(call(m, "/x")["code"], 200)
            self.assertEqual(seen, ["PUT", "DELETE", "PATCH", "POST"])
            with self.assertRaises(ValueError):
                R.add_verb("GET", "/x", lambda h: None)


class Recall(unittest.TestCase):
    OUT = {"query": "q", "searched": "q", "winners": [{"kind": "message", "date": "2023-05-08",
           "lines": [{"message": "we went yesterday", "dates": ["yesterday = Sunday 7 May 2023"]}]}], "shelves": {}, "failed": []}

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(R.C._d, {"rooms": {"path": os.path.join(tmp, "rooms.json")}}))
        reg = rooms.default()
        owner = reg.create_owner(computer_id="desk")
        self.auth = {"Authorization": f"Bearer {reg.enrol(owner, 'claude-code', 'desk')['key']}"}

    def _recall(self, **kw):
        import copy
        return mock.patch.object(R.antechamber_recall, "recall",
                                 lambda q, n, windows, room=None, **extra: copy.deepcopy(self.OUT))

    def test_keyless_recall_is_refused(self):
        with clean(), self._recall():
            self.assertEqual(call("GET", "/antechamber/recall?q=q")["code"], 401)

    def test_dates_fold_into_the_line_text_and_hooks_run_in_order(self):
        seen = []
        with clean(), self._recall():
            R.add_hook("before_recall", lambda q: (None, {"extra": 1}))
            R.add_hook("after_recall", lambda q, out: seen.append(list(out)) or out.update(after=True))
            out = call("GET", "/antechamber/recall?q=q", headers=self.auth)["obj"]
        self.assertEqual(out["winners"][0]["lines"][0], {"message": "we went yesterday  (yesterday = Sunday 7 May 2023)"})
        self.assertEqual(list(out), ["query", "searched", "winners", "shelves", "failed", "after", "extra"])
        self.assertEqual(seen, [["query", "searched", "winners", "shelves", "failed"]])

    def test_a_before_hook_can_answer_early(self):
        with clean(), self._recall():
            R.add_hook("before_recall", lambda q: ({"early": q}, {}))
            self.assertEqual(call("GET", "/antechamber/recall?q=hi", headers=self.auth)["obj"], {"early": "hi"})

    def test_a_before_hook_cannot_answer_a_named_shelf_request(self):
        calls = []
        def fake(q, n, windows, room=None, **extra):
            calls.append(extra)
            return {"query": q, "searched": q, "winners": [], "shelves": {}, "failed": []}
        with clean(), mock.patch.object(R.antechamber_recall, "recall", fake), \
                mock.patch.object(R.antechamber_recall, "SHELVES", {"requested": object()}):
            R.add_hook("before_recall", lambda q: ({"early": q}, {}))
            res = call("GET", "/antechamber/recall?q=hi&shelves=requested", headers=self.auth)
        self.assertEqual(res["code"], 200)
        self.assertEqual(res["obj"]["filtered"], {"shelves": ["requested"], "since": None})
        self.assertNotIn("early", res["obj"])
        self.assertEqual(len(calls), 1)

    def test_errors_are_500_unless_a_hook_shapes_them(self):
        def boom(*a, **k): raise RuntimeError("down")
        with clean(), mock.patch.object(R.antechamber_recall, "recall", boom):
            self.assertEqual(call("GET", "/antechamber/recall?q=q", headers=self.auth), {"code": 500, "obj": {"error": "down"}})
            R.add_hook("on_error", lambda q, e: (200, {"fallback": str(e)}))
            self.assertEqual(call("GET", "/antechamber/recall?q=q", headers=self.auth), {"code": 200, "obj": {"fallback": "down"}})

    def test_wide_and_caller_chrono_flags(self):
        with clean(), self._recall(), mock.patch.object(R.antechamber_recall, "WIDE", True):
            R.LIVE_CHRONO = True
            out = call("GET", "/antechamber/recall?q=how many times", headers=self.auth)["obj"]
        self.assertEqual((out["wide"], out["order"]), (True, "chrono"))

    def test_hook_recall_route_passes_sealed_marker_false(self):
        seen = []

        def fake_recall(q, n, windows, room=None, **extra):
            seen.append(extra)
            return {"query": q, "searched": q, "winners": [], "shelves": {}, "failed": []}

        with clean(), mock.patch.object(R.antechamber_recall, "recall", fake_recall):
            res = call("GET", "/antechamber/recall?q=hello", headers=self.auth)
        self.assertEqual(res["code"], 200)
        self.assertEqual(seen, [{"sealed_marker": False}])

    def _shelf_recall(self, calls):
        def fake(q, n, windows, room=None, **extra):
            calls.append(extra)
            names = extra.get("shelves") or ("default_a",)
            return {"query": q, "searched": q, "winners": [], "shelves": {x: 1 for x in names}, "failed": []}
        return mock.patch.object(R.antechamber_recall, "recall", fake)

    def _known(self):
        return mock.patch.dict(R.antechamber_recall.SHELVES, {"team_journal": object(), "other": object(), "default_a": object()})

    def test_a_named_opt_in_shelf_is_searched_alone_and_echoed(self):
        calls = []
        with clean(), self._known(), self._shelf_recall(calls):
            res = call("GET", "/antechamber/recall?q=q&shelves=%20team_journal,,other,team_journal", headers=self.auth)
        self.assertEqual(res["code"], 200)
        self.assertEqual(calls, [{"shelves": ["team_journal", "other"], "solo": True, "sealed_marker": False}])
        self.assertEqual(list(res["obj"]["shelves"]), ["team_journal", "other"])
        self.assertEqual(res["obj"]["filtered"], {"shelves": ["team_journal", "other"], "since": None})

    def test_unknown_empty_and_too_many_shelves_are_400_with_no_search(self):
        calls = []
        with clean(), self._known(), self._shelf_recall(calls):
            r = call("GET", "/antechamber/recall?q=q&shelves=team_journal,nope", headers=self.auth)
            self.assertEqual((r["code"], r["obj"]), (400, {"error": "unknown shelf: nope"}))
            for v in ("", "%20,%20"):
                r = call("GET", f"/antechamber/recall?q=q&shelves={v}", headers=self.auth)
                self.assertEqual((r["code"], r["obj"]), (400, {"error": "shelves is empty"}))
            many = ",".join(f"s{i}" for i in range(21))
            self.assertEqual(call("GET", f"/antechamber/recall?q=q&shelves={many}", headers=self.auth)["code"], 400)
        self.assertEqual(calls, [])

    def test_since_is_refused_never_ignored(self):
        calls = []
        with clean(), self._known(), self._shelf_recall(calls):
            for tail in ("since=2026-01-01", "since=", "shelves=team_journal&since=x"):
                r = call("GET", f"/antechamber/recall?q=q&{tail}", headers=self.auth)
                self.assertEqual((r["code"], r["obj"]), (400, {"error": "since is not supported by this engine", "reason": "narrowing_not_applied"}))
        self.assertEqual(calls, [])

    def test_without_shelves_nothing_changes(self):
        calls = []
        with clean(), self._known(), self._shelf_recall(calls):
            res = call("GET", "/antechamber/recall?q=q", headers=self.auth)
        self.assertEqual(calls, [{"sealed_marker": False}])
        self.assertNotIn("filtered", res["obj"])

    def test_keyless_path_passes_the_named_shelves(self):
        calls = []
        with clean(), self._known(), self._shelf_recall(calls), \
             mock.patch.dict(R.C._d, {"service": {"require_room_key": False}}):
            res = call("GET", "/antechamber/recall?q=q&shelves=other")
        self.assertEqual(res["code"], 200)
        self.assertEqual(calls, [{"shelves": ["other"], "solo": True, "sealed_marker": False}])


class Health(unittest.TestCase):
    def test_ok_needs_settings_adapters_and_every_extension(self):
        # Hermetic since 5 Nov: /health also needs public_ready() (98c5cad), and this machine's settings now install unrefreshed public shelves (vaultsec 22 Oct, code 7b86959), so PUBLIC_SHELVES/REFRESHED are pinned here.
        with clean(), mock.patch.object(R.C, "LOADED", True), mock.patch.dict(R.antechamber_recall.SHELVES, {"a": object()}, clear=True), \
             mock.patch.object(R.C, "SERVICE_EXTENSIONS", []), mock.patch.object(R, "EXTENSIONS_LOADED", []), \
             mock.patch.dict(R.EXTENSIONS_FAILED, {}, clear=True), \
             mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", []), mock.patch.object(R, "REFRESHED", set()), \
             mock.patch.object(R, "REFRESH_ERRORS", set()):
            h = call("GET", "/health")["obj"]
            self.assertIs(h["ok"], True)
            self.assertIs(h["indexing"], False)
            with mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", [types.SimpleNamespace(name="p", index=object())]):
                hi = call("GET", "/health")["obj"]
                self.assertIs(hi["ok"], False)   # an unrefreshed public index keeps /health not-ok
                self.assertIs(hi["indexing"], True)  # reported separately from ok so connect never restarts it
                R._note_round({"p": {"error": "boom"}})
                he = call("GET", "/health")["obj"]
                self.assertIs(he["ok"], False)
                self.assertIs(he["indexing"], False)  # a refresh error is not indexing
                R._note_round({"p": {"added": 1}})
                hd = call("GET", "/health")["obj"]
                self.assertIs(hd["ok"], True)
                self.assertIs(hd["indexing"], False)
            with mock.patch.object(R.C, "SERVICE_EXTENSIONS", ["missing:register"]):
                self.assertIs(call("GET", "/health")["obj"]["ok"], False)
                self.assertIs(call("GET", "/health")["obj"]["indexing"], False)
            with mock.patch.dict(R.antechamber_recall.SHELVES, {}, clear=True):
                self.assertIs(call("GET", "/health")["obj"]["ok"], False)
                self.assertIs(call("GET", "/health")["obj"]["indexing"], False)
            R.add_hook("health_extra", lambda: {"extra": 1})
            self.assertEqual(list(call("GET", "/health")["obj"]), ["ok", "indexing", "config", "extra"])

    def test_failing_addon_is_skipped_with_one_log_line_and_engine_keeps_serving(self):
        import contextlib, io, sys
        with tempfile.TemporaryDirectory() as tmp:
            ext_dir = os.path.join(tmp, "extensions", "broken", "mcp")
            os.makedirs(ext_dir, exist_ok=True)
            mod_name = "_test_ext_mod_sysexit"
            with open(os.path.join(ext_dir, f"{mod_name}.py"), "w", encoding="utf-8") as f:
                f.write(
                    "def register(svc):\n"
                    "    svc.add_post('/mcp/partial_broken', lambda h: h._send(200, {'ok': True}))\n"
                    "    raise SystemExit('missing data folder')\n"
                )
            saved_path = list(sys.path)
            buf = io.StringIO()
            try:
                with clean(), mock.patch.object(R.C, "LOADED", True), \
                        mock.patch.dict(R.antechamber_recall.SHELVES, {"a": object()}, clear=True), \
                        mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", []), \
                        mock.patch.object(R, "EXTENSIONS_LOADED", []), \
                        mock.patch.dict(R.EXTENSIONS_FAILED, {}, clear=True), \
                        mock.patch.object(R.C, "SERVICE_EXTENSIONS",
                                          ["mcp_http:register", "no_such_extension_module:register", f"{mod_name}:register"]), \
                        contextlib.redirect_stderr(buf):
                    R.load_extensions(
                        ["mcp_http:register", "no_such_extension_module:register", f"{mod_name}:register"],
                        extension_paths=["extensions/broken/mcp"],
                        config_dir=tmp,
                    )
                    # Engine stays healthy and serves /mcp; failing add-on routes (even partial ones) answer 404
                    self.assertIs(call("GET", "/health")["obj"]["ok"], True)
                    self.assertIn("/mcp", R.POST_ROUTES)
                    self.assertEqual(call("POST", "/mcp/partial_broken")["code"], 404)
                    self.assertEqual(call("POST", "/mcp/scriptorium")["code"], 404)
                    self.assertIn("no_such_extension_module:register", R.EXTENSIONS_FAILED)
                    self.assertIn(f"{mod_name}:register", R.EXTENSIONS_FAILED)
                lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 2, lines)
                self.assertIn("no_such_extension_module:register", lines[0])
                self.assertIn(f"{mod_name}:register", lines[1])
                self.assertIn("SystemExit", lines[1])
            finally:
                sys.path[:] = saved_path
                sys.modules.pop(mod_name, None)

    def test_extension_paths_inside_config_folder_loads_extension(self):
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            ext_dir = os.path.join(tmp, "extensions", "sample", "mcp")
            os.makedirs(ext_dir, exist_ok=True)
            mod_name = "_test_ext_mod_inside"
            with open(os.path.join(ext_dir, f"{mod_name}.py"), "w", encoding="utf-8") as f:
                f.write("def register(svc):\n    svc.add_post('/mcp/sample_ext', lambda h: h._send(200, {'ok': True}))\n")
            saved_path = list(sys.path)
            try:
                with clean(), mock.patch.object(R, "EXTENSIONS_LOADED", []):
                    R.load_extensions([f"{mod_name}:register"], extension_paths=["extensions/sample/mcp"], config_dir=tmp)
                    self.assertIn(os.path.realpath(ext_dir), sys.path)
                    self.assertEqual(call("POST", "/mcp/sample_ext"), {"code": 200, "obj": {"ok": True}})
            finally:
                sys.path[:] = saved_path
                sys.modules.pop(mod_name, None)

    def test_extension_paths_outside_config_folder_are_refused(self):
        import sys
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            link_path = os.path.join(tmp, "extensions", "escape")
            os.makedirs(os.path.dirname(link_path), exist_ok=True)
            os.symlink(outside, link_path)
            saved_path = list(sys.path)
            try:
                for bad in (
                    [outside],
                    ["../outside"],
                    [tmp],
                    ["."],
                    ["extensions/escape"],
                    [link_path],
                    "extensions/not_a_list",
                    [""],
                ):
                    with mock.patch.object(R, "EXTENSIONS_LOADED", []):
                        with self.assertRaises(ValueError, msg=f"expected refusal for {bad!r}"):
                            R.load_extensions([], extension_paths=bad, config_dir=tmp)
                self.assertEqual(sys.path, saved_path)
            finally:
                sys.path[:] = saved_path


class Refresher(unittest.TestCase):
    def test_none_without_public_adapters(self):
        with mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", []):
            self.assertIsNone(R.start_refresher())

    def test_starts_the_adapters_refresher_with_the_configured_minutes(self):
        fake = [object()]
        with mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", fake), mock.patch.object(R.C, "INDEX_REFRESH_MINUTES", 15.0), \
             mock.patch("adapters.start_refresher", return_value="stop") as sr:
            self.assertEqual(R.start_refresher(), "stop")
            sr.assert_called_once_with(fake, 15.0, on_round=R._note_round)
            R.start_refresher(2)
            self.assertEqual(sr.call_args, mock.call(fake, 2, on_round=R._note_round))


    def test_health_waits_for_the_first_good_refresh(self):
        shelf = types.SimpleNamespace(name="p", index=object())
        with mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", [shelf]), mock.patch.object(R, "REFRESHED", set()):
            self.assertFalse(R.public_ready())
            R._note_round({"p": {"error": "boom"}})
            self.assertFalse(R.public_ready())            # a failed first refresh never reads as ready
            R._note_round({"p": {"added": 1}})
            self.assertTrue(R.public_ready())
            R._note_round({"p": {"error": "boom"}})
            self.assertFalse(R.public_ready())
        with mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", []):
            self.assertTrue(R.public_ready())

    def test_health_ignores_shelves_without_an_index(self):
        svc = types.SimpleNamespace(name="svc")                       # service / pgvector shelves have no index
        idx = types.SimpleNamespace(name="n", index=object())
        with mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", [svc]), mock.patch.object(R, "REFRESHED", set()):
            self.assertTrue(R.public_ready())
        with mock.patch.object(R.antechamber_recall, "PUBLIC_SHELVES", [svc, idx]), mock.patch.object(R, "REFRESHED", set()):
            self.assertFalse(R.public_ready())                        # an indexed shelf still gates it
            R._note_round({"n": {"added": 1}})
            self.assertTrue(R.public_ready())

if __name__ == "__main__":
    unittest.main()



class RefreshReadiness(unittest.TestCase):
    """A refresh skipped because another process held the index lock is NOT a refresh (Codex review, 14 Oct)."""
    def setUp(self):
        self.saved = set(R.REFRESHED); R.REFRESHED.clear()

    def tearDown(self):
        R.REFRESHED.clear(); R.REFRESHED.update(self.saved)

    def test_locked_skip_never_marks_ready(self):
        R._note_round({"notes-a": {"skipped": "locked"}})
        self.assertNotIn("notes-a", R.REFRESHED)

    def test_locked_skip_keeps_earlier_readiness(self):
        R._note_round({"notes-a": {"added": 3}})
        R._note_round({"notes-a": {"skipped": "locked"}})
        self.assertIn("notes-a", R.REFRESHED)

    def test_an_error_clears_readiness(self):
        R._note_round({"notes-a": {"added": 3}})
        R._note_round({"notes-a": {"error": "boom"}})
        self.assertNotIn("notes-a", R.REFRESHED)
