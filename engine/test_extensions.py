# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Scriptorium engine add-on installation, upgrade, version checks, root migration, disconnect and uninstall.
All fakes: no network, launchd/systemd or real keychain."""
import importlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.parse
from unittest.mock import patch

import connect
import extensions
import mcp_http
import recall_service
import rooms
from test_connect import Case, FakeHttp, LOCAL, World, _read, _write, kn


def make_bundle(parent, version="2.3.0", name="scriptorium", folder="bundle", omit=(), symlink_inside=False):
    """Create a realistic Scriptorium add-on bundle whose mcp/engine_extension.py imports its engine/ folder
    and registers POST /mcp/scriptorium requiring a valid room key."""
    root = os.path.join(parent, folder)
    os.makedirs(root, exist_ok=True)
    if "marker" not in omit:
        with open(os.path.join(root, extensions.MARKER), "w", encoding="utf-8") as f:
            json.dump({"name": name, "version": version}, f)
    if "mcp" not in omit:
        mcp_dir = os.path.join(root, "mcp")
        os.makedirs(mcp_dir, exist_ok=True)
        if "engine_extension" not in omit:
            with open(os.path.join(mcp_dir, "engine_extension.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import json, os, sys\n"
                    "HERE = os.path.dirname(os.path.abspath(__file__))\n"
                    "REPO = os.path.dirname(HERE)\n"
                    "if REPO not in sys.path:\n"
                    "    sys.path.append(REPO)\n"
                    "from engine.fake_pen import BUNDLE_VERSION\n"
                    "def register(service):\n"
                    "    import rooms\n"
                    "    root = service.C.get('scriptorium', 'root')\n"
                    "    if not root or not os.path.isdir(root):\n"
                    "        raise RuntimeError('missing scriptorium root')\n"
                    "    def route(h):\n"
                    "        token = rooms.bearer_token((h.headers.get('Authorization') or ''))\n"
                    "        caller = rooms.default().identify(token, h.headers.get('X-Antechamber-Badge') or None) if token else None\n"
                    "        if caller is None:\n"
                    "            return h._send(401, {'error': 'unauthorized'})\n"
                    "        size = int(h.headers.get('Content-Length') or 0)\n"
                    "        msg = json.loads(h.rfile.read(size) or b'null')\n"
                    "        h._send(200, {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': {'version': BUNDLE_VERSION, 'root': root, 'from': HERE}})\n"
                    "    service.add_post('/mcp/scriptorium', route)\n"
                )
    if "engine" not in omit:
        eng_dir = os.path.join(root, "engine")
        os.makedirs(eng_dir, exist_ok=True)
        with open(os.path.join(eng_dir, "__init__.py"), "w", encoding="utf-8") as f:
            f.write("")
        with open(os.path.join(eng_dir, "fake_pen.py"), "w", encoding="utf-8") as f:
            f.write(f"BUNDLE_VERSION = {version!r}\n")
        if symlink_inside:
            outside = os.path.join(parent, "outside-secret.txt")
            _write(outside, "nope")
            os.symlink(outside, os.path.join(eng_dir, "leak.py"))
    return root


class ExtensionAwareHttp(FakeHttp):
    """FakeHttp that reloads configured [service] extensions and extension_paths from engine.toml after each
    service start/restart, so /mcp/scriptorium genuinely loads through recall_service.load_extensions."""

    def __init__(self, engines, ollama=None):
        super().__init__(engines, ollama=ollama)
        self._loaded_gen = {}
        self._post_routes = {}

    def _sync_extensions(self, base_url, world, paths, settings):
        gen = (world.installs, world.restarts)
        if self._loaded_gen.get(base_url) == gen:
            return
        routes = dict(recall_service.POST_ROUTES)
        routes.pop("/mcp/scriptorium", None)
        svc_cfg = settings.get("service") if isinstance(settings.get("service"), dict) else {}
        specs = [s for s in (svc_cfg.get("extensions") or []) if s != "mcp_http:register"]
        ext_paths = svc_cfg.get("extension_paths") or []
        saved_path = list(sys.path)
        saved_mods = {k: sys.modules.pop(k) for k in ("engine_extension", "engine", "engine.fake_pen") if k in sys.modules}
        try:
            with patch.dict(recall_service.C._d, settings, clear=True), \
                    patch.dict(recall_service.POST_ROUTES, routes, clear=True), \
                    patch.object(recall_service, "EXTENSIONS_LOADED", []), \
                    patch.dict(recall_service.EXTENSIONS_FAILED, {}, clear=True):
                recall_service.load_extensions(specs=specs, extension_paths=ext_paths, config_dir=paths.config_dir)
                self._post_routes[base_url] = dict(recall_service.POST_ROUTES)
        finally:
            sys.path[:] = saved_path
            for k in ("engine_extension", "engine", "engine.fake_pen"):
                sys.modules.pop(k, None)
            sys.modules.update(saved_mods)
        self._loaded_gen[base_url] = gen

    def _engine(self, method, url, body, headers):
        u = urllib.parse.urlsplit(url)
        base_url = f"{u.scheme}://{u.netloc}"
        found = self.engines.get(base_url)
        if found is None:
            return None, None
        world, paths = found
        if not world.running:
            return None, None
        try:
            with open(paths.settings, "rb") as f:
                settings = tomllib.load(f)
        except FileNotFoundError:
            settings = {}
        self._sync_extensions(base_url, world, paths, settings)
        raw = json.dumps(body).encode() if body is not None else b""
        sent = {}
        h = recall_service.H.__new__(recall_service.H)
        h.path, h.command = u.path + ("?" + u.query if u.query else ""), method
        h.headers = {"Host": u.netloc, "Content-Type": "application/json",
                     "Content-Length": str(len(raw)), **(headers or {})}
        h.rfile = io.BytesIO(raw)
        h._send = lambda code, obj: sent.update(code=code, obj=obj)
        health = lambda hh, qs: hh._send(200, {"ok": world.healthy, "indexing": world.indexing, "config": paths.settings})
        post_routes = {**self._post_routes.get(base_url, {}), "/mcp": mcp_http.route_mcp}
        with self.LOCK, patch.dict(recall_service.C._d, settings, clear=True), \
                patch.object(rooms, "default", lambda: rooms.Registry(paths.rooms)), \
                patch.dict(recall_service.GET_ROUTES, {"/health": health}), \
                patch.dict(recall_service.POST_ROUTES, post_routes, clear=True):
            self.requests.append((method, url))
            getattr(h, "do_" + method)()
        return sent.get("code"), sent.get("obj")


class ScriptoriumAddonTests(Case):
    def setUp(self):
        super().setUp()
        self.http = ExtensionAwareHttp({LOCAL: (self.world, self.paths)}, ollama=["qwen3-embedding:4b"])
        self.bundles = os.path.join(self.tmp, "bundles")
        os.makedirs(self.bundles, exist_ok=True)

    def _ping_scriptorium(self, key):
        return self.http.post(
            LOCAL + "/mcp/scriptorium",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {key}"},
        )

    def test_valid_bundle_copies_with_owner_only_perms_registers_and_reuses_key(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        first = self.stored("claude-code")
        self.assertEqual(self._ping_scriptorium(first["key"])[0], 404)

        src = make_bundle(self.bundles, version="2.3.0")
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)

        # App key is reused, plugin recorded
        second = self.stored("claude-code")
        self.assertEqual(second["key"], first["key"])
        self.assertEqual(second["room"], first["room"])
        state = json.loads(_read(self.paths.state))
        self.assertEqual(state["apps"]["claude-code"]["plugins"], ["antechamber", "scriptorium"])

        # Bundle copied into extensions/scriptorium/ with owner-only permissions
        dst = self.paths.scriptorium_ext
        self.assertTrue(os.path.isdir(dst))
        self.assertEqual(stat.S_IMODE(os.stat(self.paths.extensions).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(dst).st_mode), 0o700)
        for cur, dirs, files in os.walk(dst):
            for d in dirs:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(cur, d)).st_mode), 0o700)
            for fn in files:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(cur, fn)).st_mode), 0o600)

        # engine.toml carries extensions, extension_paths (inside config_dir, never DIR), and [scriptorium] root
        cfg = tomllib.loads(_read(self.paths.settings))
        self.assertIn("mcp_http:register", cfg["service"]["extensions"])
        self.assertIn("engine_extension:register", cfg["service"]["extensions"])
        ext_mcp = os.path.join(dst, "mcp")
        self.assertEqual(cfg["service"]["extension_paths"], [ext_mcp])
        self.assertNotIn(src, _read(self.paths.settings))
        want_root = os.path.join(self.home, "scriptorium")
        self.assertEqual(cfg["scriptorium"]["root"], want_root)
        self.assertTrue(os.path.isdir(want_root))

        # Delete the source DIR and force a reload to prove the engine runs only from its own copy
        shutil.rmtree(src)
        self.world.restarts += 1
        code, body = self._ping_scriptorium(first["key"])
        self.assertEqual(code, 200)
        self.assertEqual(body["result"]["version"], "2.3.0")
        self.assertEqual(body["result"]["root"], want_root)
        self.assertEqual(os.path.realpath(body["result"]["from"]), os.path.realpath(ext_mcp))

    def test_first_install_with_scriptorium_starts_engine_and_installs_addon(self):
        src = make_bundle(self.bundles, version="2.3.0")
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        got = self.stored("claude-code")
        self.assertIsNotNone(got)
        state = json.loads(_read(self.paths.state))
        self.assertEqual(state["apps"]["claude-code"]["plugins"], ["scriptorium"])
        code, body = self._ping_scriptorium(got["key"])
        self.assertEqual(code, 200)
        self.assertEqual(body["result"]["version"], "2.3.0")

    def test_invalid_bundles_are_refused_and_nothing_changes(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        before_toml = _read(self.paths.settings)
        before_state = _read(self.paths.state)
        before_restarts = self.world.restarts

        bad_cases = [
            os.path.join(self.bundles, "does-not-exist"),
            make_bundle(self.bundles, folder="no-marker", omit=("marker",)),
            make_bundle(self.bundles, folder="wrong-name", name="other"),
            make_bundle(self.bundles, folder="bad-version", version="not-a-version"),
            make_bundle(self.bundles, folder="no-ext-py", omit=("engine_extension",)),
            make_bundle(self.bundles, folder="no-engine", omit=("engine",)),
            make_bundle(self.bundles, folder="has-symlink", symlink_inside=True),
        ]
        for bad in bad_cases:
            self.out.clear()
            rc = self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", bad])
            self.assertEqual(rc, 2, f"expected refusal for {bad}: {self.text()}")
            self.assertIn("Nothing was changed", self.text())
            self.assertFalse(os.path.exists(self.paths.scriptorium_ext))
            self.assertEqual(_read(self.paths.settings), before_toml)
            self.assertEqual(_read(self.paths.state), before_state)
            self.assertEqual(self.world.restarts, before_restarts)

        # --extension-dir without --plugin scriptorium is also refused
        good = make_bundle(self.bundles, folder="good")
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code", "--extension-dir", good]), 2)
        self.assertIn("--plugin scriptorium", self.text())
        self.assertFalse(os.path.exists(self.paths.scriptorium_ext))
        self.assertEqual(_read(self.paths.settings), before_toml)

    def test_root_carried_from_earlier_antechamber_config(self):
        old_root = os.path.join(self.home, "old-scriptorium")
        os.makedirs(self.paths.config_dir, exist_ok=True)
        _write(
            os.path.join(self.paths.config_dir, "config.toml"),
            f'[scriptorium]\nroot = "{old_root}"\ncards = "folks"\n',
        )
        src = make_bundle(self.bundles, version="2.3.0")
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        cfg = tomllib.loads(_read(self.paths.settings))
        self.assertEqual(cfg["scriptorium"]["root"], old_root)
        self.assertEqual(cfg["scriptorium"]["cards"], "folks")
        self.assertTrue(os.path.isdir(old_root))

    def test_root_carried_from_standalone_scriptorium_config(self):
        standalone_root = os.path.join(self.home, "standalone-scr")
        scr_cfg = os.path.join(self.home, ".config", "scriptorium")
        os.makedirs(scr_cfg, exist_ok=True)
        _write(os.path.join(scr_cfg, "config.toml"), f'root = "{standalone_root}"\n')
        src = make_bundle(self.bundles, version="2.3.0")
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        cfg = tomllib.loads(_read(self.paths.settings))
        self.assertEqual(cfg["scriptorium"]["root"], standalone_root)
        self.assertTrue(os.path.isdir(standalone_root))

    def test_root_carried_from_scriptorium_root_env_and_existing_root_preserved(self):
        env_root = os.path.join(self.home, "env-scr")
        src1 = make_bundle(self.bundles, version="2.3.0", folder="v230")
        self.assertEqual(
            self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src1],
                     environ={"SCRIPTORIUM_ROOT": env_root}),
            0,
        )
        cfg = tomllib.loads(_read(self.paths.settings))
        self.assertEqual(cfg["scriptorium"]["root"], env_root)

        # Updating later with a different SCRIPTORIUM_ROOT keeps the configured root
        src2 = make_bundle(self.bundles, version="2.4.0", folder="v240")
        self.assertEqual(
            self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src2],
                     environ={"SCRIPTORIUM_ROOT": os.path.join(self.home, "other-scr")}),
            0,
        )
        cfg2 = tomllib.loads(_read(self.paths.settings))
        self.assertEqual(cfg2["scriptorium"]["root"], env_root)

    def test_newer_bundle_updates_and_older_is_refused(self):
        v23 = make_bundle(self.bundles, version="2.3.0", folder="v23")
        v24 = make_bundle(self.bundles, version="2.4.0", folder="v24")
        v210 = make_bundle(self.bundles, version="2.10.0", folder="v210")

        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", v23]), 0)
        key = self.stored("claude-code")["key"]
        self.assertEqual(self._ping_scriptorium(key)[1]["result"]["version"], "2.3.0")

        # Newer version updates atomically and restarts engine
        restarts_before = self.world.restarts
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", v24]), 0)
        self.assertGreater(self.world.restarts, restarts_before)
        self.assertIn("2.3.0", self.text())
        self.assertIn("2.4.0", self.text())
        self.assertEqual(self._ping_scriptorium(key)[1]["result"]["version"], "2.4.0")
        # No leftover staging/backup directories
        self.assertEqual(os.listdir(self.paths.extensions), ["scriptorium"])

        # Multi-digit minor version 2.10.0 > 2.4.0 updates cleanly
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", v210]), 0)
        self.assertEqual(self._ping_scriptorium(key)[1]["result"]["version"], "2.10.0")

        # Older version (2.4.0 < 2.10.0) is refused and leaves installed copy & engine untouched
        restarts_before = self.world.restarts
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", v24])
        self.assertEqual(rc, 2)
        self.assertIn("older version 2.4.0", self.text())
        self.assertIn("2.10.0", self.text())
        self.assertIn("Nothing was changed", self.text())
        self.assertEqual(self.world.restarts, restarts_before)
        self.assertEqual(extensions.installed_bundle(self.paths.scriptorium_ext)["version"], "2.10.0")
        self.assertEqual(self._ping_scriptorium(key)[1]["result"]["version"], "2.10.0")

    def test_disconnect_scriptorium_keeps_antechamber_working(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        src = make_bundle(self.bundles, version="2.3.0")
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        key = self.stored("claude-code")["key"]

        # Disconnecting scriptorium removes only scriptorium; Antechamber keeps working
        self.out.clear()
        self.assertEqual(self.cli(["disconnect", "claude-code", "--plugin", "scriptorium"]), 0)
        self.assertIn("keeps its key", self.text())
        self.assertEqual(self.stored("claude-code")["key"], key)
        self.assertIsNotNone(self.reg().identify(key))
        # Last app dropped scriptorium: engine.toml lines and add-on copy are removed, /mcp/scriptorium answers 404
        cfg_after = tomllib.loads(_read(self.paths.settings))
        self.assertNotIn("scriptorium", cfg_after)
        self.assertNotIn("engine_extension:register", cfg_after["service"].get("extensions", []))
        self.assertIn("mcp_http:register", cfg_after["service"].get("extensions", []))
        self.assertNotIn("extension_paths", cfg_after["service"])
        self.assertFalse(os.path.exists(self.paths.scriptorium_ext))
        self.assertEqual(self._ping_scriptorium(key)[0], 404)
        code, body = self.http.post(
            LOCAL + "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": f"Bearer {key}"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["result"], {})

        # Disconnecting scriptorium again does not revoke Antechamber's key
        self.assertEqual(self.cli(["disconnect", "claude-code", "--plugin", "scriptorium"]), 0)
        self.assertIsNotNone(self.reg().identify(key))

        # Disconnecting the last plugin revokes the key and stops the service
        self.assertEqual(self.cli(["disconnect", "claude-code", "--plugin", "antechamber"]), 0)
        self.assertIsNone(self.reg().identify(key))
        self.assertFalse(self.world.running)

    def test_disconnect_keeps_addon_while_another_app_uses_it_and_removes_on_last(self):
        src = make_bundle(self.bundles, version="2.3.0")
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        self.assertEqual(self.cli(["connect", "codex"]), 0)
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        claude_key = self.stored("claude-code")["key"]
        codex_key = self.stored("codex")["key"]

        # User data inside ~/scriptorium is never removed by disconnect
        scr_note = os.path.join(self.home, "scriptorium", "pen", "keep.md")
        os.makedirs(os.path.dirname(scr_note), exist_ok=True)
        _write(scr_note, "keep my journal")

        # Disconnect Scriptorium on Claude Code while Codex still uses it -> lines and copy stay
        self.assertEqual(self.cli(["disconnect", "claude-code", "--plugin", "scriptorium"]), 0)
        cfg_mid = tomllib.loads(_read(self.paths.settings))
        self.assertIn("scriptorium", cfg_mid)
        self.assertIn("engine_extension:register", cfg_mid["service"]["extensions"])
        self.assertTrue(cfg_mid["service"].get("extension_paths"))
        self.assertTrue(os.path.isdir(self.paths.scriptorium_ext))
        self.assertEqual(self._ping_scriptorium(codex_key)[0], 200)

        # Disconnect Scriptorium on Codex (last app using it) -> lines and copy removed, /mcp keeps serving
        self.assertEqual(self.cli(["disconnect", "codex", "--plugin", "scriptorium"]), 0)
        cfg_end = tomllib.loads(_read(self.paths.settings))
        self.assertNotIn("scriptorium", cfg_end)
        self.assertNotIn("engine_extension:register", cfg_end["service"].get("extensions", []))
        self.assertIn("mcp_http:register", cfg_end["service"].get("extensions", []))
        self.assertNotIn("extension_paths", cfg_end["service"])
        self.assertFalse(os.path.exists(self.paths.scriptorium_ext))
        self.assertTrue(os.path.exists(scr_note))
        self.assertEqual(self._ping_scriptorium(codex_key)[0], 404)
        for k in (claude_key, codex_key):
            code, body = self.http.post(
                LOCAL + "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": f"Bearer {k}"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(body["result"], {})

    def test_addon_raising_system_exit_is_skipped_and_engine_keeps_serving_mcp(self):
        import contextlib
        src = make_bundle(self.bundles, version="2.3.0")
        # Rewrite the bundle's register() to raise SystemExit when the Scriptorium root is missing
        with open(os.path.join(src, "mcp", "engine_extension.py"), "w", encoding="utf-8") as f:
            f.write(
                "import os\n"
                "def register(service):\n"
                "    root = service.C.get('scriptorium', 'root')\n"
                "    if not root or not os.path.isdir(root):\n"
                "        raise SystemExit('scriptorium root missing')\n"
                "    service.add_post('/mcp/scriptorium', lambda h: h._send(200, {'jsonrpc': '2.0', 'id': 1, 'result': {}}))\n"
            )
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        key = self.stored("claude-code")["key"]
        self.assertEqual(self._ping_scriptorium(key)[0], 200)

        # Delete ~/scriptorium and restart the engine: add-on raises SystemExit, is skipped with 1 log line
        shutil.rmtree(os.path.join(self.home, "scriptorium"))
        self.world.restarts += 1
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            code_mcp, body_mcp = self.http.post(
                LOCAL + "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": f"Bearer {key}"},
            )
            code_scr, _ = self._ping_scriptorium(key)
        self.assertEqual(code_mcp, 200)
        self.assertEqual(body_mcp["result"], {})
        self.assertEqual(code_scr, 404)
        lines = [ln for ln in err_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("engine_extension:register", lines[0])
        self.assertIn("SystemExit", lines[0])

    def test_uninstall_removes_addon_copy_and_keeps_notes_and_journals(self):
        src = make_bundle(self.bundles, version="2.3.0")
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", src]), 0)
        ante_note = os.path.join(self.paths.notes, "a.md")
        _write(ante_note, "keep antechamber note")
        scr_root = os.path.join(self.home, "scriptorium")
        scr_note = os.path.join(scr_root, "notes", "chat.md")
        scr_journal = os.path.join(scr_root, "pen", "agent_1", "2026-12-08.md")
        os.makedirs(os.path.dirname(scr_note), exist_ok=True)
        os.makedirs(os.path.dirname(scr_journal), exist_ok=True)
        _write(scr_note, "keep scriptorium note")
        _write(scr_journal, "keep scriptorium journal")

        self.out.clear()
        self.assertEqual(self.cli(["uninstall"]), 0)
        self.assertFalse(os.path.exists(self.paths.extensions))
        self.assertFalse(os.path.exists(self.paths.scriptorium_ext))
        self.assertTrue(os.path.exists(ante_note))
        self.assertTrue(os.path.exists(scr_note))
        self.assertTrue(os.path.exists(scr_journal))
        text = self.text()
        self.assertIn("add-on", text)
        self.assertIn("notes", text)
        self.assertIn("journals", text)
        self.assertIn(scr_root, text)


if __name__ == "__main__":
    unittest.main()
