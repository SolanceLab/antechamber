# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The connector (`antechamber-mcp`) and the plugin hooks (`antechamber-hook`): a fake keychain and a fake engine
on 127.0.0.1, never the real keychain, service manager or network."""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.parse
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cli_cmd
import connect as K
import connector as X

HERE = os.path.dirname(os.path.abspath(__file__))
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
ROOT = os.path.dirname(HERE)
CALL = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "recall", "arguments": {"query": "x"}}}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}


class Keys:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.asked = []

    def get(self, name):
        self.asked.append(name)
        return self.values.get(name)


def record(key="ak_room_test", badges=None, agents=None, engine=None):
    d = {"key": key, "badges": badges if badges is not None else {"agent_a": "badge_a"},
         "agents": agents if agents is not None else {"agent_a": "Ada"}, "room": "room_1"}
    if engine:
        d["engine"] = engine
    return json.dumps(d)


class FakeEngine:
    """An HTTP engine on 127.0.0.1 that records every request and answers from `answers`."""

    def __init__(self):
        self.seen = []
        self.status = {"/mcp": 200, "/antechamber/rooms/claim": 200, "/antechamber/recall": 200, "/health": 200}
        self.delay = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _answer(self, body):
                path = self.path.split("?")[0]
                outer.seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                   "body": body})
                if outer.delay:
                    threading.Event().wait(outer.delay)
                code = outer.status.get(path, 404)
                if path == "/health":
                    obj = {"ok": True}
                elif path in ("/mcp", "/mcp/scriptorium"):
                    if code == 200:
                        msg = json.loads(body or b"null")
                        obj = {"jsonrpc": "2.0", "id": msg.get("id"),
                               "result": {"echo": msg.get("method"), "route": path}}
                        if msg.get("id") is None:
                            code, obj = 202, None
                    else:
                        obj = {"error": "not found"} if code == 404 else {"error": "unauthorized"}
                elif path == "/antechamber/recall":
                    obj = {"winners": [{"date": "2026-12-01", "source": "notes", "title": "Plan", "text": "zebra plan"}]}
                else:
                    obj = {"error": "claim refused"} if code != 200 else {"bound": True}
                data = b"" if obj is None else json.dumps(obj).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def do_GET(self):
                self._answer(b"")

            def do_POST(self):
                self._answer(self.rfile.read(int(self.headers.get("Content-Length") or 0)))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ANTECHAMBER_CONFIG", None)
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.engine = FakeEngine()
        self.addCleanup(self.engine.close)
        self.default = K.resolve_setup("claude-code", {}, self.home)

    def keys_for(self, app="claude-code", environ=None, **kw):
        setup = K.resolve_setup(app, environ or {}, self.home)
        return Keys({K.key_name(app, setup.id): record(engine=self.engine.url, **kw)})

    def run_mcp(self, messages, environ, keys, run=None, argv=None, route=None):
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in messages))
        X.main(environ=environ, home=self.home, keys=keys, run=run or self.no_run, system="darwin",
               sleep=lambda s: None, stdin=stdin, stdout=out, stderr=err, argv=argv, route=route)
        return [json.loads(l) for l in out.getvalue().splitlines() if l.strip()], err.getvalue()

    def no_run(self, cmd):
        raise AssertionError(f"nothing may be run: {cmd}")


class Forwarder(Base):
    def test_forwards_with_room_key_and_badge(self):
        env = {"ANTECHAMBER_APP": "claude-code"}
        out, err = self.run_mcp([INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}, CALL], env,
                                self.keys_for())
        self.assertEqual([o["result"]["echo"] for o in out], ["initialize", "tools/call"])
        posts = [s for s in self.engine.seen if s["path"] == "/mcp"]
        self.assertEqual(len(posts), 3)
        for p in posts:
            self.assertEqual(p["headers"]["Authorization"], "Bearer ak_room_test")
            self.assertEqual(p["headers"]["X-Antechamber-Badge"], "badge_a")
        self.assertIn("forwarding to the engine", err.splitlines()[0])

    def test_never_starts_a_private_engine(self):
        code = ("import sys; sys.path.insert(0, %r); import connector; "
                "print(sorted(m for m in ('mcp_stdio', 'antechamber_recall', 'setup_stores', 'recall_service') "
                "if m in sys.modules))" % HERE)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.stdout.strip(), "[]", p.stderr)
        with open(os.path.join(ROOT, "antechamber_launch", "__init__.py")) as f:
            src = f.read()
        self.assertNotIn("mcp_stdio.main", src)

    def test_not_connected_says_how_and_exposes_one_tool(self):
        env = {"ANTECHAMBER_APP": "codex"}
        out, err = self.run_mcp([INIT, LIST, CALL], env, Keys())
        want = f"Antechamber is not connected in this app yet. Run once in a terminal: {X.run_command(['connect', 'codex'])}"
        self.assertIn(f"uvx --from git+https://github.com/SolanceLab/antechamber@v{cli_cmd.package_version()} antechamber connect codex", want)
        self.assertEqual(err.splitlines()[0], "antechamber: " + want)
        self.assertIn("result", out[0])
        self.assertEqual([t["name"] for t in out[1]["result"]["tools"]], ["antechamber_status"])
        self.assertEqual(out[2]["result"]["content"][0]["text"], want)
        self.assertEqual(self.engine.seen, [])

    def test_disconnected_key_says_run_connect_again(self):
        self.engine.status["/mcp"] = 401
        out, _ = self.run_mcp([CALL], {"ANTECHAMBER_APP": "claude-code"}, self.keys_for())
        self.assertIn("disconnected", out[0]["result"]["content"][0]["text"])
        self.assertIn(X.run_command(["connect", "claude-code"]), out[0]["result"]["content"][0]["text"])
        self.assertTrue(out[0]["result"]["isError"])

    def test_engine_down_starts_the_installed_service_and_waits(self):
        env = {"ANTECHAMBER_APP": "claude-code"}
        url = self.engine.url
        self.engine.close()               # nothing answers at the stored address
        svc = K.Launchd(K.Paths(self.home), lambda cmd: 1 if "print" in cmd else 0, 501)
        svc.install(*K.service_program(K.Paths(self.home)))
        ran = []
        out, err = self.run_mcp([CALL], env, self.keys_for(), run=lambda cmd: ran.append(cmd) or 0)
        self.assertTrue(ran and ran[0][:2] == ["launchctl", "kickstart"], ran)
        self.assertIn("isn't answering", out[0]["result"]["content"][0]["text"])
        self.assertIn(X.run_command(["connect", "claude-code"]), out[0]["result"]["content"][0]["text"])
        self.assertIn(url.rsplit(":", 1)[0], err)

    def test_engine_down_without_service_runs_nothing(self):
        self.engine.close()
        out, _ = self.run_mcp([CALL], {"ANTECHAMBER_APP": "claude-code"}, self.keys_for())
        self.assertIn("isn't answering", out[0]["result"]["content"][0]["text"])
        self.assertIn(X.run_command(["connect", "claude-code"]), out[0]["result"]["content"][0]["text"])


    def test_note_is_said_once_and_no_badge_header_is_sent(self):
        keys = self.keys_for(badges={"agent_a": "b1", "agent_b": "b2"}, agents={"agent_a": "Ada", "agent_b": "Bo"})
        _, err = self.run_mcp([CALL, CALL], {"ANTECHAMBER_APP": "claude-code"}, keys)
        self.assertEqual(err.count("ANTECHAMBER_AGENT"), 1)
        posts = [s for s in self.engine.seen if s["path"] == "/mcp"]
        self.assertTrue(posts and all("X-Antechamber-Badge" not in p["headers"] for p in posts))
        self.run_mcp([CALL], {"ANTECHAMBER_APP": "claude-code", "ANTECHAMBER_AGENT": "Bo"}, keys)
        self.assertEqual(self.engine.seen[-1]["headers"]["X-Antechamber-Badge"], "b2")


class Badges(unittest.TestCase):
    def test_one_agent_uses_its_badge(self):
        self.assertEqual(X.choose_badge({"badges": {"agent_a": "b1"}, "agents": {"agent_a": "Ada"}}), ("b1", None))

    def test_several_agents_without_choice_get_none_and_a_note(self):
        stored = {"badges": {"agent_a": "b1", "agent_b": "b2"}, "agents": {"agent_a": "Ada", "agent_b": "Bo"}}
        badge, note = X.choose_badge(stored)
        self.assertIsNone(badge)
        self.assertIn("ANTECHAMBER_AGENT", note)
        self.assertIn("shared shelves only", note)

    def test_antechamber_agent_by_name_or_id(self):
        stored = {"badges": {"agent_a": "b1", "agent_b": "b2"}, "agents": {"agent_a": "Ada", "agent_b": "Bo"}}
        self.assertEqual(X.choose_badge(stored, "Bo"), ("b2", None))
        self.assertEqual(X.choose_badge(stored, "agent_a"), ("b1", None))

    def test_antechamber_agent_only_among_this_setups_badges(self):
        stored = {"badges": {"agent_a": "b1", "agent_b": "b2"}, "agents": {"agent_a": "Ada", "agent_b": "Bo"}}
        self.assertIsNone(X.choose_badge(stored, "agent_zz")[0])           # another setup's agent
        twins = {"badges": {"agent_a": "b1", "agent_b": "b2"}, "agents": {"agent_a": "Ada", "agent_b": "Ada"}}
        badge, note = X.choose_badge(twins, "Ada")
        self.assertIsNone(badge)
        self.assertIn("several agents", note)

    def test_one_agent_ignores_a_stale_antechamber_agent(self):
        stored = {"badges": {"agent_a": "b1"}, "agents": {"agent_a": "Ada"}}
        self.assertEqual(X.choose_badge(stored, "Gone"), ("b1", None))
        self.assertEqual(X.choose_badge(stored, "agent_old"), ("b1", None))


class Setups(Base):
    def test_config_folders_select_different_setups(self):
        a, b = os.path.join(self.home, "claude-a"), os.path.join(self.home, "codex-b")
        os.makedirs(a), os.makedirs(b)
        ca = X.resolve({"ANTECHAMBER_APP": "claude-code", "CLAUDE_CONFIG_DIR": a}, self.home, Keys())
        cd = X.resolve({"ANTECHAMBER_APP": "claude-code"}, self.home, Keys())
        xb = X.resolve({"ANTECHAMBER_APP": "codex", "CODEX_HOME": b}, self.home, Keys())
        xd = X.resolve({"ANTECHAMBER_APP": "codex"}, self.home, Keys())
        self.assertEqual(len({ca.setup.id, cd.setup.id, xb.setup.id, xd.setup.id}), 4)
        self.assertFalse(ca.setup.default)
        self.assertTrue(cd.setup.default)

    def test_each_setup_reads_its_own_key(self):
        a = os.path.join(self.home, "claude-a")
        os.makedirs(a)
        env_a = {"ANTECHAMBER_APP": "claude-code", "CLAUDE_CONFIG_DIR": a}
        keys = self.keys_for(environ=env_a, key="ak_room_a")
        self.assertEqual(X.resolve(env_a, self.home, keys).key, "ak_room_a")
        other = X.resolve({"ANTECHAMBER_APP": "claude-code"}, self.home, keys)
        self.assertIsNone(other.key)
        self.assertIn("not connected", other.problem)

    def test_app_from_the_apps_own_variables(self):
        self.assertEqual(X.detect_app({"CLAUDECODE": "1"}), "claude-code")
        self.assertEqual(X.detect_app({"CODEX_THREAD_ID": "t"}), "codex")
        self.assertEqual(X.detect_app({"CODEX_THREAD_ID": "t"}, "claude-code"), "claude-code")   # --app wins
        both = {"CLAUDECODE": "1", "CODEX_THREAD_ID": "t"}
        self.assertEqual(X.detect_app(both, "codex"), "codex")
        self.assertEqual(X.detect_app({**both, "ANTECHAMBER_APP": "codex"}), "codex")
        self.assertEqual(X.detect_app({}, "codex"), "codex")
        self.assertIsNone(X.detect_app({}))

    def test_key_file_is_used_when_connect_chose_it(self):
        kf = K.KeyFile(os.path.join(self.home, "keys.json"))
        kf.set(K.key_name("codex", K.resolve_setup("codex", {}, self.home).id), record(key="ak_room_file"))
        os.makedirs(K.Paths(self.home).config_dir, exist_ok=True)
        with open(K.Paths(self.home).state, "w") as f:
            json.dump({"key_file": kf.path}, f)
        self.assertEqual(X.resolve({"ANTECHAMBER_APP": "codex"}, self.home).key, "ak_room_file")


class Hooks(Base):
    def hook(self, what, event, environ=None, keys=None):
        out = io.StringIO()
        code = X.hook([what, "--app", "claude-code"], environ=environ or {}, home=self.home,
                      keys=keys or self.keys_for(), stdin=io.StringIO(json.dumps(event)), stdout=out)
        self.assertEqual(code, 0)
        return out.getvalue()

    def log(self):
        try:
            with open(os.path.join(K.Paths(self.home).logs, "hooks.log")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def test_session_start_claims_with_the_badge(self):
        said = self.hook("claim", {"session_id": "s-1", "hook_event_name": "SessionStart"})
        self.assertEqual(said, "")
        claim = [s for s in self.engine.seen if s["path"] == "/antechamber/rooms/claim"][0]
        self.assertEqual(json.loads(claim["body"]), {"session": "s-1", "setup": self.default.id})
        self.assertEqual(claim["headers"]["X-Antechamber-Badge"], "badge_a")
        self.assertEqual(claim["headers"]["Authorization"], "Bearer ak_room_test")

    def test_refused_claim_is_silent_and_logged(self):
        self.engine.status["/antechamber/rooms/claim"] = 409
        self.assertEqual(self.hook("claim", {"session_id": "s-2"}), "")
        log = self.log()
        self.assertIn("s-2", log)
        self.assertIn("409", log)
        self.assertNotIn("ak_room_test", log)
        self.assertNotIn("badge_a", log)

    def test_recall_injects_context(self):
        said = json.loads(self.hook("recall", {"prompt": "the zebra plan", "hook_event_name": "UserPromptSubmit"}))
        ctx = said["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "UserPromptSubmit")
        self.assertIn("zebra plan", ctx["additionalContext"])
        get = [s for s in self.engine.seen if s["path"].startswith("/antechamber/recall")][0]
        self.assertIn("q=the+zebra+plan", get["path"])
        self.assertEqual(get["headers"]["X-Antechamber-Badge"], "badge_a")

    def test_recall_without_a_clear_badge_sends_none(self):
        keys = self.keys_for(badges={"agent_a": "b1", "agent_b": "b2"}, agents={"agent_a": "Ada", "agent_b": "Bo"})
        self.hook("recall", {"prompt": "zebra"}, keys=keys)
        get = [s for s in self.engine.seen if s["path"].startswith("/antechamber/recall")][0]
        self.assertNotIn("X-Antechamber-Badge", get["headers"])
        self.assertEqual(get["headers"]["Authorization"], "Bearer ak_room_test")

    def test_recall_times_out_quietly(self):
        self.engine.delay = 1.0
        old = X.HOOK_SECONDS
        X.HOOK_SECONDS = 0.2
        try:
            self.assertEqual(self.hook("recall", {"prompt": "zebra"}), "")
        finally:
            X.HOOK_SECONDS = old
        self.assertIn("recall gave nothing", self.log())

    def test_recall_engine_down_lets_the_prompt_go(self):
        self.engine.close()
        self.assertEqual(self.hook("recall", {"prompt": "zebra"}), "")

    def test_recall_off_switch(self):
        keys = Keys()
        self.assertEqual(self.hook("recall", {"prompt": "zebra"}, {"ANTECHAMBER_AUTO_RECALL": "0"}, keys), "")
        self.assertEqual(self.engine.seen, [])
        self.assertEqual(keys.asked, [])             # not even the keychain is read

    def test_not_connected_hooks_do_nothing(self):
        self.assertEqual(self.hook("recall", {"prompt": "zebra"}, keys=Keys()), "")
        self.assertEqual(self.hook("claim", {"session_id": "s"}, keys=Keys()), "")
        self.assertEqual(self.engine.seen, [])


class DownThenUp:
    """An HTTP stand-in for an engine that answers only after its service was started (`up`)."""

    def __init__(self, up=False):
        self.up, self.seen = up, []

    def get(self, url, timeout=2, headers=None):
        self.seen.append(("GET", url, dict(headers or {})))
        if not self.up:
            return None, None
        if url.endswith("/health"):
            return 200, {"ok": True}
        return 200, {"winners": [{"title": "Plan", "text": "zebra plan"}]}

    def post(self, url, body, timeout=10, headers=None):
        self.seen.append(("POST", url, dict(headers or {})))
        return (200, {"bound": True}) if self.up else (None, None)


class Sessions(Base):
    TWO = dict(badges={"agent_a": "b1", "agent_b": "b2"}, agents={"agent_a": "Ada", "agent_b": "Bo"})

    def hook(self, what, event, environ=None, keys=None, http=None, run=None):
        out = io.StringIO()
        X.hook([what, "--app", "claude-code"], environ=environ or {}, home=self.home, keys=keys or self.keys_for(),
               http=http, stdin=io.StringIO(json.dumps(event)), stdout=out, run=run or self.no_run, system="darwin",
               sleep=lambda s: None)
        return out.getvalue()

    def service(self):
        svc = K.Launchd(K.Paths(self.home), lambda cmd: 1 if "print" in cmd else 0, 501)
        svc.install(*K.service_program(K.Paths(self.home)))

    def claims(self, http):
        return [h for m, u, h in http.seen if m == "POST" and u.endswith("/antechamber/rooms/claim")]

    def recall_badge(self):
        get = [s for s in self.engine.seen if s["path"].startswith("/antechamber/recall")][-1]
        return get["headers"].get("X-Antechamber-Badge")

    def test_cold_start_claim_starts_the_service_and_claims(self):
        self.service()
        http = DownThenUp()
        self.hook("claim", {"session_id": "s-cold"}, http=http, run=lambda cmd: setattr(http, "up", True) or 0)
        got = self.claims(http)
        self.assertEqual(len(got), 2)
        self.assertEqual(got[-1]["X-Antechamber-Badge"], "badge_a")

    def test_badge_follows_the_setup_rules_with_no_local_state(self):
        keys = self.keys_for(**self.TWO)
        self.hook("claim", {"session_id": "s-ada"}, {"ANTECHAMBER_AGENT": "Ada"}, keys)
        self.hook("recall", {"session_id": "s-ada", "prompt": "zebra"}, {"ANTECHAMBER_AGENT": "Bo"}, keys)
        self.assertEqual(self.recall_badge(), "b2")         # the setup rules decide, not a stored binding
        self.hook("recall", {"session_id": "s-ada", "prompt": "zebra"}, {}, keys)
        self.assertIsNone(self.recall_badge())
        self.hook("recall", {"session_id": "s-one", "prompt": "zebra"})
        self.assertEqual(self.recall_badge(), "badge_a")
        cfg = K.Paths(self.home).config_dir
        self.assertFalse(os.path.exists(os.path.join(cfg, "sessions.json")))
        self.assertFalse(os.path.exists(os.path.join(cfg, "sessions.d")))

    def test_a_refused_claim_does_not_change_what_is_sent(self):
        self.engine.status["/antechamber/rooms/claim"] = 409       # another agent owns the session
        self.hook("claim", {"session_id": "s-theirs"})
        self.assertIn("s-theirs", self.log_text())
        self.hook("recall", {"session_id": "s-theirs", "prompt": "zebra"})
        self.assertEqual(self.recall_badge(), "badge_a")           # the engine's read rule decides what it reads
        claims = [s for s in self.engine.seen if s["path"] == "/antechamber/rooms/claim"]
        self.assertEqual(len(claims), 1)                           # recall never claims

    def test_claim_with_several_agents_and_no_choice_sends_nothing(self):
        self.hook("claim", {"session_id": "s-none"}, keys=self.keys_for(**self.TWO))
        self.assertEqual([s for s in self.engine.seen if s["path"] == "/antechamber/rooms/claim"], [])
        self.assertIn("claim skipped for session s-none", self.log_text())

    def log_text(self):
        try:
            with open(os.path.join(K.Paths(self.home).logs, "hooks.log")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def test_hook_reads_the_key_of_its_own_app(self):
        codex = K.resolve_setup("codex", {}, self.home)
        keys = Keys({K.key_name("codex", codex.id): record(engine=self.engine.url, key="ak_codex"),
                     K.key_name("claude-code", self.default.id): record(engine=self.engine.url, key="ak_claude")})
        X.hook(["claim", "--app", "codex"], environ={"CLAUDECODE": "1", "CODEX_THREAD_ID": "t"}, home=self.home,
               keys=keys, stdin=io.StringIO(json.dumps({"session_id": "s-x"})), stdout=io.StringIO())
        claim = [s for s in self.engine.seen if s["path"] == "/antechamber/rooms/claim"][0]
        self.assertEqual(claim["headers"]["Authorization"], "Bearer ak_codex")

    def test_the_whole_recall_hook_is_bounded_keychain_included(self):
        class SlowKeys(Keys):
            def get(self, name):
                time.sleep(1.0)
                return super().get(name)
        old = X.HOOK_SECONDS
        X.HOOK_SECONDS = 0.2
        try:
            began = time.monotonic()
            said = self.hook("recall", {"prompt": "zebra"}, keys=SlowKeys())
            took = time.monotonic() - began
        finally:
            X.HOOK_SECONDS = old
        self.assertEqual(said, "")
        self.assertLess(took, 0.8)


class PluginFiles(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(ROOT, "plugin", *parts)) as f:
            return json.load(f)

    def test_claude_code_hooks_keep_update_check_and_add_claim_and_recall(self):
        hooks = self.read("hooks", "hooks.json")["hooks"]
        start = json.dumps(hooks["SessionStart"])
        self.assertIn("update_check.py", start)
        self.assertIn("antechamber-hook claim --app claude-code", start)
        self.assertIn("antechamber-hook recall --app claude-code", json.dumps(hooks["UserPromptSubmit"]))
        self.assertLessEqual(hooks["UserPromptSubmit"][0]["hooks"][0]["timeout"], 3)

    def test_codex_plugin_carries_its_hooks_and_server_variables(self):
        plugin = self.read(".codex-plugin", "plugin.json")
        self.assertIn("antechamber-hook claim --app codex", json.dumps(plugin["hooks"]["hooks"]["SessionStart"]))
        self.assertIn("antechamber-hook recall --app codex", json.dumps(plugin["hooks"]["hooks"]["UserPromptSubmit"]))
        self.assertLessEqual(plugin["hooks"]["hooks"]["UserPromptSubmit"][0]["hooks"][0]["timeout"], 3)
        server = self.read(".mcp.json")["mcpServers"]["antechamber"]
        self.assertEqual(server["env"]["ANTECHAMBER_APP"], "codex")
        self.assertIn("CODEX_HOME", server["env_vars"])
        claude = self.read(".claude-plugin", "plugin.json")["mcpServers"]["antechamber"]
        self.assertEqual(claude["env"]["ANTECHAMBER_APP"], "claude-code")
        desc = self.read(".claude-plugin", "plugin.json")["description"]
        self.assertIn(X.run_command(["connect", "claude-code"]), desc)

    def test_antigravity_plugin_manifest_server_and_hooks(self):
        codex = self.read(".codex-plugin", "plugin.json")
        agy = self.read(".antigravity-plugin", "plugin.json")
        for field in ("name", "version", "description", "author", "license", "skills"):
            self.assertEqual(agy[field], codex[field], field)
        server = self.read("mcp_config.json")["mcpServers"]["antechamber"]
        self.assertEqual(server["command"], "uvx")
        self.assertEqual(server["args"], [
            "--from", f"git+https://github.com/SolanceLab/antechamber@v{agy['version']}", "antechamber-mcp",
        ])
        self.assertEqual(server["env"]["ANTECHAMBER_APP"], "antigravity")
        hooks = self.read("hooks.json")
        self.assertIn("antechamber", hooks)
        spec = hooks["antechamber"]
        self.assertIsInstance(spec["SessionStart"], list)
        self.assertIsInstance(spec["PreInvocation"], list)
        self.assertTrue(all("command" in h and "hooks" not in h for h in spec["SessionStart"]))
        self.assertTrue(all("command" in h and "hooks" not in h for h in spec["PreInvocation"]))
        start = json.dumps(spec["SessionStart"])
        self.assertIn("update_check.py", start)
        self.assertIn("--app antigravity", start)
        self.assertIn("antechamber-hook claim --app antigravity", start)
        pre = spec["PreInvocation"]
        self.assertEqual(len(pre), 1)
        self.assertIn("antechamber-hook recall --app antigravity", pre[0]["command"])
        self.assertLessEqual(pre[0]["timeout"], 3)

    def test_each_manifest_loads_only_its_own_hooks_and_servers(self):
        # Claude Code: inline mcpServers in .claude-plugin/plugin.json + hooks/hooks.json; never root hooks.json or mcp_config.json
        claude = self.read(".claude-plugin", "plugin.json")
        self.assertIsInstance(claude["mcpServers"], dict)
        self.assertEqual(claude["mcpServers"]["antechamber"]["env"]["ANTECHAMBER_APP"], "claude-code")
        self.assertNotIn("hooks", claude)
        claude_hooks = json.dumps(self.read("hooks", "hooks.json"))
        self.assertIn("--app claude-code", claude_hooks)
        self.assertNotIn("--app codex", claude_hooks)
        self.assertNotIn("--app antigravity", claude_hooks)

        # Codex: ./.mcp.json for mcpServers + inline hooks in .codex-plugin/plugin.json; never root hooks.json or mcp_config.json
        codex = self.read(".codex-plugin", "plugin.json")
        self.assertEqual(codex["mcpServers"], "./.mcp.json")
        self.assertEqual(self.read(".mcp.json")["mcpServers"]["antechamber"]["env"]["ANTECHAMBER_APP"], "codex")
        self.assertIsInstance(codex["hooks"], dict)
        codex_hooks = json.dumps(codex["hooks"])
        self.assertIn("--app codex", codex_hooks)
        self.assertNotIn("--app claude-code", codex_hooks)
        self.assertNotIn("--app antigravity", codex_hooks)

        # Antigravity: root mcp_config.json + root hooks.json (native plugin does not load .mcp.json or hooks/hooks.json)
        agy = self.read(".antigravity-plugin", "plugin.json")
        self.assertNotIn("mcpServers", agy)
        self.assertNotIn("hooks", agy)
        self.assertEqual(self.read("mcp_config.json")["mcpServers"]["antechamber"]["env"]["ANTECHAMBER_APP"], "antigravity")
        agy_hooks = json.dumps(self.read("hooks.json"))
        self.assertIn("--app antigravity", agy_hooks)
        self.assertNotIn("--app claude-code", agy_hooks)
        self.assertNotIn("--app codex", agy_hooks)


class AntigravityHooks(Base):
    def setUp(self):
        super().setUp()
        self.agy_setup = K.resolve_setup("antigravity", {}, self.home)

    def agy_keys(self, **kw):
        return self.keys_for(app="antigravity", **kw)

    def hook(self, what, event, environ=None, keys=None, http=None, app="antigravity"):
        out = io.StringIO()
        code = X.hook([what, "--app", app], environ=environ or {}, home=self.home,
                      keys=keys if keys is not None else self.agy_keys(), http=http,
                      stdin=io.StringIO(json.dumps(event)), stdout=out)
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_detect_app_and_resolve_antigravity(self):
        self.assertEqual(X.detect_app({"ANTECHAMBER_APP": "antigravity"}), "antigravity")
        self.assertEqual(X.detect_app({}, "antigravity"), "antigravity")
        conn = X.resolve({"ANTECHAMBER_APP": "antigravity"}, self.home, self.agy_keys(key="ak_agy"))
        self.assertEqual(conn.app, "antigravity")
        self.assertEqual(conn.setup.id, self.agy_setup.id)
        self.assertEqual(conn.key, "ak_agy")

    def test_claim_reads_conversation_id(self):
        said = self.hook("claim", {"conversationId": "conv-42", "hookEventName": "SessionStart"})
        self.assertEqual(said, "")
        claims = [s for s in self.engine.seen if s["path"] == "/antechamber/rooms/claim"]
        self.assertEqual(len(claims), 1)
        self.assertEqual(json.loads(claims[0]["body"]), {"session": "conv-42", "setup": self.agy_setup.id})
        self.assertEqual(claims[0]["headers"]["Authorization"], "Bearer ak_room_test")
        self.assertEqual(claims[0]["headers"]["X-Antechamber-Badge"], "badge_a")
        # snake_case session_id alone is ignored for Antigravity
        self.engine.seen.clear()
        self.assertEqual(self.hook("claim", {"session_id": "s-ignored"}), "")
        self.assertEqual(self.engine.seen, [])

    def test_recall_acts_only_on_invocation_num_zero_and_prints_strict_inject_steps(self):
        raw = self.hook("recall", {"conversationId": "conv-42", "invocationNum": 0,
                                   "lastUserInput": "the zebra plan", "hookEventName": "PreInvocation"})
        said = json.loads(raw)
        self.assertEqual(set(said.keys()), {"injectSteps"})
        self.assertEqual(len(said["injectSteps"]), 1)
        self.assertEqual(set(said["injectSteps"][0].keys()), {"systemMessage"})
        self.assertEqual(set(said["injectSteps"][0]["systemMessage"].keys()), {"systemMessage"})
        self.assertIn("zebra plan", said["injectSteps"][0]["systemMessage"]["systemMessage"])
        get = [s for s in self.engine.seen if s["path"].startswith("/antechamber/recall")][0]
        self.assertIn("q=the+zebra+plan", get["path"])
        self.assertEqual(get["headers"]["X-Antechamber-Badge"], "badge_a")

        # invocationNum != 0, missing, bool, string, or wrong hookEventName: nothing printed, no keychain or HTTP
        for event in (
            {"invocationNum": 1, "lastUserInput": "zebra", "hookEventName": "PreInvocation"},
            {"invocationNum": 2, "lastUserInput": "zebra", "hookEventName": "PreInvocation"},
            {"lastUserInput": "zebra", "hookEventName": "PreInvocation"},
            {"invocationNum": False, "lastUserInput": "zebra", "hookEventName": "PreInvocation"},
            {"invocationNum": "0", "lastUserInput": "zebra", "hookEventName": "PreInvocation"},
            {"invocationNum": 0, "lastUserInput": "zebra", "hookEventName": "PostInvocation"},
        ):
            self.engine.seen.clear()
            keys = self.agy_keys()
            self.assertEqual(self.hook("recall", event, keys=keys), "", event)
            self.assertEqual(self.engine.seen, [], event)
            self.assertEqual(keys.asked, [], event)

    def test_recall_prints_nothing_when_off_empty_or_on_timeout(self):
        ev = {"invocationNum": 0, "lastUserInput": "zebra", "hookEventName": "PreInvocation"}
        # off switch
        keys = Keys()
        self.assertEqual(self.hook("recall", ev, {"ANTECHAMBER_AUTO_RECALL": "0"}, keys=keys), "")
        self.assertEqual(self.engine.seen, [])
        self.assertEqual(keys.asked, [])
        # empty prompt
        self.assertEqual(self.hook("recall", {"invocationNum": 0, "lastUserInput": "   "}), "")
        self.assertEqual(self.engine.seen, [])
        # empty engine result (no winners, no sealed)
        class EmptyHttp:
            def get(self, url, timeout=2, headers=None):
                return 200, {"winners": []}
        self.assertEqual(self.hook("recall", ev, http=EmptyHttp()), "")
        # timeout
        self.engine.delay = 1.0
        old = X.HOOK_SECONDS
        X.HOOK_SECONDS = 0.2
        try:
            self.assertEqual(self.hook("recall", ev), "")
        finally:
            X.HOOK_SECONDS = old

    def test_claude_and_codex_hook_output_unchanged(self):
        for app in ("claude-code", "codex"):
            keys = self.keys_for(app=app)
            raw = self.hook("recall", {"prompt": "the zebra plan", "hook_event_name": "UserPromptSubmit"},
                            keys=keys, app=app)
            said = json.loads(raw)
            self.assertEqual(set(said.keys()), {"hookSpecificOutput"})
            self.assertEqual(said["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
            self.assertIn("zebra plan", said["hookSpecificOutput"]["additionalContext"])

    def test_antigravity_update_check_outputs_strict_inject_steps(self):
        import importlib.util
        script = os.path.join(ROOT, "plugin", "hooks", "update_check.py")
        spec = importlib.util.spec_from_file_location("update_check_test", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cache_dir = tempfile.mkdtemp(dir=self.home)
        env = {"PLUGIN_ROOT": os.path.join(ROOT, "plugin"), "PLUGIN_DATA": cache_dir}
        out = io.StringIO()
        with patch.object(mod, "lookup_latest", return_value="9.9.9"):
            mod.run(["--app", "antigravity", "https://example.invalid/plugin.json", "antechamber"], env, script, out)
        said = json.loads(out.getvalue())
        self.assertEqual(set(said.keys()), {"injectSteps"})
        self.assertEqual(len(said["injectSteps"]), 1)
        self.assertEqual(set(said["injectSteps"][0].keys()), {"systemMessage"})
        self.assertEqual(set(said["injectSteps"][0]["systemMessage"].keys()), {"systemMessage"})
        self.assertIn("9.9.9", said["injectSteps"][0]["systemMessage"]["systemMessage"])
        # off switch prints nothing
        out_off = io.StringIO()
        with patch.object(mod, "lookup_latest", return_value="9.9.9"):
            mod.run(["--app", "antigravity", "https://example.invalid/plugin.json", "antechamber"],
                    {**env, "PLUGIN_UPDATE_CHECK": "0"}, script, out_off)
        self.assertEqual(out_off.getvalue(), "")
        # Claude Code 2-arg call keeps {"systemMessage": "..."}
        out_cc = io.StringIO()
        cc_env = {"CLAUDE_PLUGIN_ROOT": os.path.join(ROOT, "plugin"), "CLAUDE_PLUGIN_DATA": tempfile.mkdtemp(dir=self.home)}
        with patch.object(mod, "lookup_latest", return_value="9.9.9"):
            mod.run(["https://example.invalid/plugin.json", "antechamber"], cc_env, script, out_cc)
        self.assertEqual(set(json.loads(out_cc.getvalue()).keys()), {"systemMessage"})


class PinnedCommands(unittest.TestCase):
    def test_run_command_pins_package_version_and_quotes_args(self):
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            ver = tomllib.load(f)["project"]["version"]
        self.assertEqual(cli_cmd.package_version(), ver)
        self.assertEqual(
            cli_cmd.run_command(["connect", "codex"]),
            f"uvx --from git+https://github.com/SolanceLab/antechamber@v{ver} antechamber connect codex",
        )
        self.assertEqual(
            cli_cmd.run_command(["connect", "Phone via tunnel"]),
            f"uvx --from git+https://github.com/SolanceLab/antechamber@v{ver} antechamber connect 'Phone via tunnel'",
        )
        with patch("importlib.metadata.version", return_value="9.8.7"):
            self.assertEqual(
                cli_cmd.run_command(["connect", "claude-code"]),
                "uvx --from git+https://github.com/SolanceLab/antechamber@v9.8.7 antechamber connect claude-code",
            )

    def test_no_file_outside_tests_contains_unpinned_uvx_antechamber(self):
        skip_dirs = {".git", "build", "__pycache__", ".venv", ".pytest_cache", "tests"}
        bad = []
        pattern = re.compile(r"\buvx\s+antechamber\b")
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.endswith(".egg-info")]
            rel_dir = os.path.relpath(dirpath, ROOT)
            for name in filenames:
                if rel_dir == "engine" and name.startswith("test_"):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    with open(path, encoding="utf-8") as f:
                        text = f.read()
                except (OSError, UnicodeDecodeError):
                    continue
                if pattern.search(text):
                    bad.append(os.path.relpath(path, ROOT))
        self.assertEqual(bad, [], f"unpinned `uvx antechamber` found in: {bad}")


class ServiceSyncAndAutoRecallProbes(Base):
    def test_connector_rewrites_on_missing_program_and_changed_version_not_when_unchanged(self):
        paths = K.Paths(self.home)
        svc = K.Launchd(paths, lambda cmd: 1 if "print" in cmd else 0, 501)
        svc.install(*K.service_program(paths))
        conn = X.resolve({"ANTECHAMBER_APP": "claude-code"}, self.home, self.keys_for())

        # Unchanged service + running engine: no rewrite, nothing run
        ran = []
        self.assertTrue(X.ensure_engine(conn, K.Http(), self.home, run=lambda cmd: ran.append(cmd) or 0,
                                        system="darwin", sleep=lambda s: None))
        self.assertEqual(ran, [])

        # Changed version (even while engine is running): rewrites plist and restarts
        prog, env = K.service_program(paths, version="0.0.1")
        svc.install(prog, env)
        ran.clear()
        self.assertTrue(X.ensure_engine(conn, K.Http(), self.home, run=lambda cmd: ran.append(cmd) or 0,
                                        system="darwin", sleep=lambda s: None))
        self.assertTrue(any("bootstrap" in c for c in ran), ran)
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_VERSION"], cli_cmd.package_version())

        # Missing program + engine down: start_service rewrites plist and restarts
        svc.install(["/nonexistent/uvx/python", "/nonexistent/uvx/recall_service.py"],
                    {"ANTECHAMBER_CONFIG": paths.settings, "ANTECHAMBER_VERSION": cli_cmd.package_version()})
        ran.clear()
        self.assertTrue(X.start_service(self.home, run=lambda cmd: ran.append(cmd) or 0, system="darwin", uid=501))
        self.assertTrue(any("bootstrap" in c for c in ran), ran)
        self.assertEqual(svc.read()["program"], K.service_program(paths)[0])

    def test_connector_never_downgrades_newer_or_equal_different_path_and_logs_once(self):
        paths = K.Paths(self.home)
        svc = K.Launchd(paths, lambda cmd: 1 if "print" in cmd else 0, 501)
        env = {"ANTECHAMBER_APP": "claude-code"}

        # Newer installed engine (9.9.9) with existing program files: left alone, logged once
        prog_new, env_new = K.service_program(paths, version="9.9.9")
        svc.install(prog_new, env_new)
        with open(svc.file, "rb") as f:
            newer_plist = f.read()
        ran = []
        _, err = self.run_mcp([CALL, CALL], env, self.keys_for(), run=lambda cmd: ran.append(cmd) or 0)
        self.assertEqual(ran, [])
        with open(svc.file, "rb") as f:
            self.assertEqual(f.read(), newer_plist)
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_VERSION"], "9.9.9")
        self.assertEqual(err.count("newer than this plugin"), 1, err)

        # Newer installed engine while down: starts via kickstart (never rewrites), still logged once across startup + retries
        self.engine.close()
        ran.clear()
        _, err_down = self.run_mcp([CALL, CALL], env, self.keys_for(), run=lambda cmd: ran.append(cmd) or 0)
        self.assertFalse(any("bootstrap" in c for c in ran), ran)
        self.assertTrue(any(c[:2] == ["launchctl", "kickstart"] for c in ran), ran)
        with open(svc.file, "rb") as f:
            self.assertEqual(f.read(), newer_plist)
        self.assertEqual(err_down.count("newer than this plugin"), 1, err_down)

        # Equal version at a DIFFERENT existing path: left alone, no rewrite, no older-plugin note
        other_dir = os.path.join(self.home, "other-uvx-env")
        os.makedirs(other_dir)
        other_py = os.path.join(other_dir, "python")
        other_srv = os.path.join(other_dir, "recall_service.py")
        with open(other_py, "w", encoding="utf-8") as f:
            f.write("")
        with open(other_srv, "w", encoding="utf-8") as f:
            f.write("")
        prog_eq, env_eq = K.service_program(paths, executable=other_py, engine_dir=other_dir,
                                            version=cli_cmd.package_version())
        svc.install(prog_eq, env_eq)
        with open(svc.file, "rb") as f:
            eq_plist = f.read()
        self.engine = FakeEngine()
        self.addCleanup(self.engine.close)
        ran.clear()
        _, err_eq = self.run_mcp([CALL], env, self.keys_for(), run=lambda cmd: ran.append(cmd) or 0)
        self.assertEqual(ran, [])
        with open(svc.file, "rb") as f:
            self.assertEqual(f.read(), eq_plist)
        self.assertEqual(svc.read()["program"], prog_eq)
        self.assertNotIn("newer than this plugin", err_eq)

        # Missing program even when version is newer (9.9.9): rewrites to current program
        svc.install(["/nonexistent/uvx-new/python", "/nonexistent/uvx-new/recall_service.py"],
                    {"ANTECHAMBER_CONFIG": paths.settings, "ANTECHAMBER_VERSION": "9.9.9"})
        ran.clear()
        conn = X.resolve(env, self.home, self.keys_for())
        self.assertTrue(X.ensure_engine(conn, K.Http(), self.home, run=lambda cmd: ran.append(cmd) or 0,
                                        system="darwin", sleep=lambda s: None))
        self.assertTrue(any("bootstrap" in c for c in ran), ran)
        self.assertEqual(svc.read()["program"], K.service_program(paths)[0])
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_VERSION"], cli_cmd.package_version())

    def test_connector_treats_indexing_engine_as_up(self):
        class IndexingHttp:
            def get(self, url, timeout=2, headers=None):
                return 200, {"ok": False, "indexing": True}

        conn = X.resolve({"ANTECHAMBER_APP": "claude-code"}, self.home, self.keys_for())
        self.assertTrue(X.ensure_engine(conn, IndexingHttp(), self.home, run=self.no_run, system="darwin",
                                        sleep=lambda s: None))

    def test_ten_hook_recalls_in_barred_room_never_show_marker_keep_sources_and_spend_no_probes(self):
        import adapters
        import antechamber_recall as recall
        import mcp_http
        import recall_service
        import rooms
        from types import SimpleNamespace

        root = tempfile.mkdtemp(dir=self.home)
        notes = os.path.join(root, "notes")
        os.makedirs(notes)
        with open(os.path.join(notes, "shared.md"), "w", encoding="utf-8") as f:
            f.write("---\ndate: 2026-12-01\ntitle: Harbour Plan\n---\n\nThe brass lantern hangs by the harbour gate.\n")
        with open(os.path.join(notes, "secret.md"), "w", encoding="utf-8") as f:
            f.write("---\nprivate: true\ntitle: Private Vault\n---\n\nThe brass lantern hides the obsidian compass.\n")
        cfg = {
            "_config_dir": root,
            "index": {"dir": os.path.join(root, "idx")},
            "adapters": {"notes": [{"id": "notes", "folder": notes}]},
        }
        reg = rooms.Registry(os.path.join(root, "rooms.json"))
        owner = reg.create_owner(computer_id="desk")
        barred = reg.enrol(owner, "claude-code", "desk")
        room_id = barred["room"]["id"]
        key = barred["key"]

        def call_hook_route(query):
            out = []
            h = SimpleNamespace(
                headers={"Authorization": f"Bearer {key}", "Host": "127.0.0.1:8790"},
                client_address=("127.0.0.1", 50000),
                _send=lambda code, obj: out.append((code, obj)),
            )
            recall_service.route_recall(h, {"q": [query], "limit": ["5"]})
            return out[0]

        class DirectHookHttp:
            def get(self, url, timeout=2, headers=None):
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                return call_hook_route(qs["q"][0])

        with patch.dict(recall.SHELVES, clear=True), \
                patch.dict(recall.KINDS), \
                patch.object(recall, "PUBLIC_SHELVES", []), \
                patch.dict(recall_service.C._d, {"adapters": cfg["adapters"], "rooms": {"path": reg.path},
                                                 "remote": {}, "service": {"require_room_key": True}}), \
                patch.object(rooms, "default", lambda: reg), \
                patch.object(rooms.Registry, "_sealed_coin", return_value=0):   # coin=0 would ALWAYS mark if enabled
            recall.load_configured(specs=[], cfg=cfg)
            refreshed = adapters.refresh_all(recall.PUBLIC_SHELVES)
            self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)

            conn = X.Connection("claude-code", self.default, "http://127.0.0.1:8790", key, None)
            for i in range(10):
                q = f"brass lantern obsidian compass {i}"
                code, body = call_hook_route(q)
                self.assertEqual(code, 200)
                self.assertNotIn("sealed", body)
                self.assertTrue(body["winners"])
                # Source fields are NOT stripped on the hook route, and private note is never returned
                w = body["winners"][0]
                self.assertEqual(w.get("date"), "2026-12-01")
                self.assertEqual(w.get("title"), "Harbour Plan")
                self.assertNotIn("obsidian compass", json.dumps(body["winners"]))
                # Connector's recall_context also emits no marker and keeps the date/title header
                ctx_text = X.recall_context({"prompt": q}, conn, DirectHookHttp(), self.home)
                self.assertIsNotNone(ctx_text)
                self.assertNotIn("[private]", ctx_text)
                self.assertIn("2026-12-01", ctx_text)
                self.assertIn("Harbour Plan", ctx_text)

            # Hourly probe count is completely unchanged (0 probes spent across 20 hook recalls)
            data = reg._read()
            self.assertEqual(data["rooms"][room_id].get("sealed_probes", []), [])

            # Even if an older engine returned "sealed" with no winners, connector.recall_context ignores it
            class OldSealedHttp:
                def get(self, url, timeout=2, headers=None):
                    return 200, {"winners": [], "sealed": "[private] sealed"}
            self.assertIsNone(X.recall_context({"prompt": "secret"}, conn, OldSealedHttp(), self.home))

            # Tool calls (MCP /mcp recall) STILL spend a probe, show the sealed marker and strip source fields
            raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "recall", "arguments": {"query": "brass lantern obsidian compass"}}}).encode()
            mcp_out = []
            h = SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw),
                                headers={"Authorization": f"Bearer {key}", "Content-Length": str(len(raw))},
                                _send=lambda code, obj: mcp_out.append((code, obj)))
            mcp_http.route_mcp(h)
            self.assertEqual(mcp_out[0][0], 200)
            tool_text = mcp_out[0][1]["result"]["content"][0]["text"]
            self.assertIn("[private]", tool_text)
            self.assertNotIn("2026-12-01", tool_text)
            self.assertEqual(len(reg._read()["rooms"][room_id].get("sealed_probes", [])), 1)


class ScriptoriumRoute(Base):
    def test_route_flag_and_env_forward_to_scriptorium_with_key_and_badge(self):
        self.engine.status["/mcp/scriptorium"] = 200
        env = {"ANTECHAMBER_APP": "claude-code"}
        out, err = self.run_mcp([INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}, CALL],
                                env, self.keys_for(), argv=["--route", "scriptorium"])
        self.assertEqual([o["result"] for o in out],
                         [{"echo": "initialize", "route": "/mcp/scriptorium"},
                          {"echo": "tools/call", "route": "/mcp/scriptorium"}])
        posts = [s for s in self.engine.seen if s["path"] == "/mcp/scriptorium"]
        self.assertEqual(len(posts), 3)
        for p in posts:
            self.assertEqual(p["headers"]["Authorization"], "Bearer ak_room_test")
            self.assertEqual(p["headers"]["X-Antechamber-Badge"], "badge_a")
        self.assertIn("scriptorium", err.splitlines()[0])

        # ANTECHAMBER_ROUTE=scriptorium works without --route flag
        self.engine.seen.clear()
        out2, _ = self.run_mcp([CALL], {"ANTECHAMBER_APP": "claude-code", "ANTECHAMBER_ROUTE": "scriptorium"},
                               self.keys_for())
        self.assertEqual(out2[0]["result"]["route"], "/mcp/scriptorium")
        posts2 = [s for s in self.engine.seen if s["path"] == "/mcp/scriptorium"]
        self.assertEqual(len(posts2), 1)
        self.assertEqual(posts2[0]["headers"]["Authorization"], "Bearer ak_room_test")
        self.assertEqual(posts2[0]["headers"]["X-Antechamber-Badge"], "badge_a")

        # --route=scriptorium syntax also works, and default route stays /mcp
        self.engine.seen.clear()
        out3, _ = self.run_mcp([CALL], env, self.keys_for(), argv=["--route=scriptorium"])
        self.assertEqual(out3[0]["result"]["route"], "/mcp/scriptorium")
        out4, _ = self.run_mcp([CALL], env, self.keys_for())
        self.assertEqual(out4[0]["result"]["route"], "/mcp")

    def test_missing_scriptorium_addon_exposes_single_tool_with_exact_connect_command(self):
        ext_dir = os.path.join(self.home, "my scriptorium bundle")
        env = {"ANTECHAMBER_APP": "claude-code", "SCRIPTORIUM_EXTENSION_DIR": ext_dir}
        # Default FakeEngine has no /mcp/scriptorium route -> 404
        out, err = self.run_mcp([INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}, LIST, CALL],
                                env, self.keys_for(), argv=["--route", "scriptorium"])
        want_cmd = cli_cmd.run_command(["connect", "claude-code", "--plugin", "scriptorium", "--extension-dir", ext_dir])
        self.assertEqual(out[0]["result"]["serverInfo"]["name"], "scriptorium")
        self.assertEqual([t["name"] for t in out[1]["result"]["tools"]], ["scriptorium_status"])
        answer = out[2]["result"]["content"][0]["text"]
        self.assertIn(want_cmd, answer)
        self.assertIn("Scriptorium add-on", answer)
        self.assertEqual(err.count(want_cmd), 1)

    def test_not_connected_scriptorium_route_names_exact_connect_command(self):
        ext_dir = os.path.join(self.home, "scr-ext")
        env = {"ANTECHAMBER_APP": "codex", "ANTECHAMBER_ROUTE": "scriptorium", "SCRIPTORIUM_EXTENSION_DIR": ext_dir}
        out, err = self.run_mcp([INIT, LIST, CALL], env, Keys())
        want_cmd = cli_cmd.run_command(["connect", "codex", "--plugin", "scriptorium", "--extension-dir", ext_dir])
        self.assertEqual([t["name"] for t in out[1]["result"]["tools"]], ["scriptorium_status"])
        self.assertIn(want_cmd, out[2]["result"]["content"][0]["text"])
        self.assertIn(want_cmd, err.splitlines()[0])
        self.assertEqual(self.engine.seen, [])

    def test_unknown_route_is_refused_without_forwarding(self):
        env = {"ANTECHAMBER_APP": "claude-code", "ANTECHAMBER_ROUTE": "../rooms"}
        out, _ = self.run_mcp([INIT, LIST, CALL], env, self.keys_for())
        self.assertIn("Unknown route", out[2]["result"]["content"][0]["text"])
        self.assertEqual(self.engine.seen, [])


if __name__ == "__main__":
    unittest.main()
