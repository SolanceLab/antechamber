# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The installed `antechamber-mcp` (the connector into the one engine), run from a clean virtual environment and never
from the repo folder. The temporary HOME names a key file, so the real keychain is never read.

Installs a copy of this package into a throwaway venv, then runs the console script with an empty working folder,
no PYTHONPATH and a temporary HOME. Every install and build here is offline: the build backend comes from the setuptools
wheel in tests/fixtures/wheels, keyring from a stand-in wheel written here (the tests use a key file, never the keychain),
no package index is asked and uv's cache starts empty. Skips with a message when the install still fails, unless
REQUIRE_CLEAN_VENV=1, which turns the skip into a failure."""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import connect as K

SERVICE_CONFIG = ('[shelves]\nadapters = ["house.adapters:SHELVES"]\n\n'
                  '[service]\nextensions = ["house.service:register"]\n')
REQUIRED = os.environ.get("REQUIRE_CLEAN_VENV") == "1"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
WHEELS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests", "fixtures", "wheels")
RECALL = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "recall", "arguments": {"query": "zebra"}}}
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PIN = re.compile(r"git\+https://github\.com/SolanceLab/antechamber@v(\d+\.\d+\.\d+)")


def wheelhouse(folder):
    """A folder of every build and runtime dependency: the vendored setuptools wheel and a keyring stand-in."""
    os.makedirs(folder)
    for name in os.listdir(WHEELS):
        if name.endswith(".whl"):
            shutil.copy(os.path.join(WHEELS, name), folder)
    dist, version = "keyring", "24.0+antechamber.standin"
    info = f"{dist}-{version}.dist-info"
    files = {f"{dist}/__init__.py": '"""Stand-in for keyring in offline tests; the tests read keys from a key file."""\n',
             f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n",
             f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: antechamber-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    with zipfile.ZipFile(os.path.join(folder, f"{dist}-{version}-py3-none-any.whl"), "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
        z.writestr(f"{info}/RECORD", "".join(f"{n},,\n" for n in files) + f"{info}/RECORD,,\n")
    return folder


def offline_env(tmp):
    """The environment for every install and build: no PYTHONPATH, an empty uv cache, no user pip or uv settings."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith(("PIP_", "UV_"))}
    env.update(UV_CACHE_DIR=os.path.join(tmp, "uv-cache"), UV_NO_CONFIG="1", UV_OFFLINE="1",
               PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1")
    return env


def manifest(*parts):
    with open(os.path.join(ROOT, "plugin", *parts)) as f:
        return json.load(f)


def prerelease():
    """The pre-release plugin writer (tools/prerelease_plugin.py)."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    try:
        import prerelease_plugin
    finally:
        sys.path.pop(0)
    return prerelease_plugin


class Engine:
    """A stand-in engine on 127.0.0.1 that records which room key and badge each request carried."""

    def __init__(self):
        self.seen = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _answer(self, body):
                outer.seen.append((self.path.split("?")[0], self.headers.get("Authorization"),
                                   self.headers.get("X-Antechamber-Badge")))
                path = self.path.split("?")[0]
                if path == "/mcp":
                    msg = json.loads(body or b"null")
                    obj = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"forwarded": msg.get("method")}}
                elif path == "/antechamber/recall":
                    obj = {"winners": [{"title": "Plan", "text": "zebra plan"}]}
                else:
                    obj = {"ok": True}
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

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


class InstalledEntry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="antechamber-installed-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.exe = None
        try:
            cls.exe = cls._install()
        except Exception as e:
            if REQUIRED:
                raise AssertionError(f"REQUIRE_CLEAN_VENV=1 but the clean install failed: {e}")
            raise unittest.SkipTest(f"clean venv install not possible here ({e}); set REQUIRE_CLEAN_VENV=1 to make this fail")

    @classmethod
    def _install(cls):
        src = os.path.join(cls.tmp, "src")        # a copy, so building never writes build/ or egg-info into the repo
        shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "build", "*.egg-info", ".venv"))
        cls.wheels = wheelhouse(os.path.join(cls.tmp, "wheels"))
        venv = os.path.join(cls.tmp, "venv")
        env = offline_env(cls.tmp)
        local = ["--no-index", "--find-links", cls.wheels]
        if shutil.which("uv"):
            steps = [["uv", "venv", "--offline", venv],
                     ["uv", "pip", "install", "--offline", *local, "--python", os.path.join(venv, "bin", "python"), src]]
        else:
            steps = [[sys.executable, "-m", "venv", venv],
                     [os.path.join(venv, "bin", "pip"), "install", "--no-cache-dir", *local, src]]
        for cmd in steps:
            p = subprocess.run(cmd, env=env, cwd=cls.tmp, capture_output=True, text=True, timeout=600)
            if p.returncode:
                raise RuntimeError(f"{' '.join(cmd[:3])} failed: {(p.stderr or p.stdout)[-300:]}")
        exe = os.path.join(venv, "bin", "antechamber-mcp")
        if not os.path.isfile(exe):
            raise RuntimeError("the install made no antechamber-mcp command")
        return exe

    def home(self, config=None):
        home = tempfile.mkdtemp(dir=self.tmp)
        if config is not None:
            d = os.path.join(home, ".config", "antechamber")
            os.makedirs(d)
            with open(os.path.join(d, "config.toml"), "w") as f:
                f.write(config)
        return home

    def run_exe(self, home, args=(), messages=(), config=None):
        state = os.path.join(home, ".config", "antechamber", "engine.json")
        os.makedirs(os.path.dirname(state), exist_ok=True)
        with open(state, "w") as f:                 # keys from a (missing) key file, never the real keychain
            json.dump({"key_file": os.path.join(home, "keys.json")}, f)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "TMPDIR": self.tmp,   # no PYTHONPATH
               "ANTECHAMBER_APP": "claude-code"}
        if config is not None:
            env["ANTECHAMBER_CONFIG"] = config
        p = subprocess.run([self.exe, *args], env=env, cwd=tempfile.mkdtemp(dir=self.tmp), capture_output=True,
                           text=True, timeout=60, input="".join(json.dumps(m) + "\n" for m in messages))
        return p, [json.loads(line) for line in p.stdout.splitlines() if messages and line.strip()]

    def test_help_exits_zero(self):
        for flag in ("--help", "-h"):
            p, _ = self.run_exe(self.home(), [flag])
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("usage: antechamber-mcp", p.stdout)
            self.assertIn(K.run_command(["connect", "claude-code"]), p.stdout)

    def test_handshake_before_connect_says_how_to_connect(self):
        p, out = self.run_exe(self.home(), messages=[INIT, RECALL])
        self.assertIn("result", out[0], p.stderr)
        self.assertIn(K.run_command(["connect", "claude-code"]), json.dumps(out[1]))
        self.assertIn("not connected in this app yet", p.stderr.splitlines()[0])

    def test_service_config_is_never_read(self):
        home = self.home(SERVICE_CONFIG)
        p, out = self.run_exe(home, messages=[INIT, RECALL])
        self.assertIn("result", out[0], p.stderr)
        said = [line for line in p.stderr.splitlines() if "house" in line.lower()]
        self.assertEqual(said, [], said)
        with open(os.path.join(home, ".config", "antechamber", "config.toml")) as f:
            self.assertEqual(f.read(), SERVICE_CONFIG)      # the service file is left alone

    def test_running_the_engine_file_directly_is_isolated_too(self):
        home = self.home(SERVICE_CONFIG)
        script = None
        for root, _, files in os.walk(os.path.join(os.path.dirname(self.exe), os.pardir)):
            if os.path.basename(root) == "_engine" and "mcp_stdio.py" in files:
                script = os.path.join(root, "mcp_stdio.py")
        self.assertTrue(script, "installed engine not found")
        self.run_exe(home, ["--where"])             # the key-file state, so no keychain is read
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "TMPDIR": self.tmp, "ANTECHAMBER_APP": "claude-code"}
        p = subprocess.run([os.path.join(os.path.dirname(self.exe), "python"), script], env=env,
                           cwd=tempfile.mkdtemp(dir=self.tmp), capture_output=True, text=True, timeout=60,
                           input="".join(json.dumps(m) + "\n" for m in [INIT, RECALL]))
        out = [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
        self.assertIn("result", out[0], p.stderr)
        self.assertIn("antechamber connect claude-code", json.dumps(out[1]))     # the old entry starts no engine
        self.assertNotIn("no stores yet", json.dumps(out[1]))
        self.assertNotIn("ModuleNotFoundError", p.stderr)

    def test_hook_command_is_installed_and_quiet(self):
        hook = os.path.join(os.path.dirname(self.exe), "antechamber-hook")
        self.assertTrue(os.path.isfile(hook))
        home = self.home()
        self.run_exe(home, ["--where"])             # writes the key-file state, so no keychain is read
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "TMPDIR": self.tmp}
        for what in ("claim", "recall"):
            p = subprocess.run([hook, what, "--app", "claude-code"], env=env, cwd=tempfile.mkdtemp(dir=self.tmp),
                               capture_output=True, text=True, timeout=60,
                               input=json.dumps({"session_id": "s", "prompt": "zebra"}))
            self.assertEqual((p.returncode, p.stdout), (0, ""), p.stderr)       # not connected: nothing said


    def connected_home(self, app, engine):
        """A temporary HOME whose key file holds a room key and one badge for `app`'s default setup."""
        home = self.home()
        self.run_exe(home, ["--where"])             # the key-file state, so no keychain is read
        kf = K.KeyFile(os.path.join(home, "keys.json"))
        kf.set(K.key_name(app, K.resolve_setup(app, {}, home).id), json.dumps(
            {"key": f"ak_{app}", "engine": engine.url, "badges": {"agent_a": f"badge_{app}"},
             "agents": {"agent_a": "Ada"}}))
        return home

    def test_manifests_pin_the_plugin_version(self):
        version = manifest(".claude-plugin", "plugin.json")["version"]
        texts = [json.dumps(manifest(*f)) for f in ((".claude-plugin", "plugin.json"), (".codex-plugin", "plugin.json"),
                                                     (".antigravity-plugin", "plugin.json"), (".mcp.json",),
                                                     ("mcp_config.json",), ("hooks", "hooks.json"), ("hooks.json",))]
        pins = {v for t in texts for v in PIN.findall(t)}
        self.assertEqual(pins, {version})           # the release step moves every pin with the version

    def generate(self, name):
        """A pre-release plugin built once from the source copy, every dependency from the local wheel folder, with
        no package index and an empty uv cache, so no network is used."""
        out = os.path.join(self.tmp, name)
        try:
            with unittest.mock.patch.dict(os.environ, offline_env(self.tmp), clear=True):
                return prerelease().write(out, os.path.join(self.tmp, "src"), offline=True, find_links=self.wheels)
        except SystemExit as e:
            if REQUIRED:
                raise AssertionError(f"REQUIRE_CLEAN_VENV=1 but the pre-release build failed: {e}")
            self.skipTest(f"the pre-release build is not possible here: {e}")

    def test_prerelease_plugin_commands_run_the_package_under_review(self):
        """The pre-release plugin's commands, run exactly as written, reach the code under review: the released tag
        has no `antechamber-hook`, so a claim or recall reaching the engine proves the source. Nothing is built or
        resolved when they run, so the recall hook answers within its deadline."""
        plugin = self.generate("prerelease")
        out = os.path.dirname(plugin)
        for rel in ((".claude-plugin", "marketplace.json"), (".agents", "plugins", "marketplace.json")):
            with open(os.path.join(out, *rel)) as f:
                self.assertEqual(json.load(f)["plugins"][0]["source"], "./plugin")

        def reader(plugin):
            def read(*parts):
                with open(os.path.join(plugin, *parts)) as f:
                    return json.load(f)
            return read
        read = reader(plugin)
        self.assertEqual(read(".claude-plugin", "plugin.json")["version"],
                         manifest(".claude-plugin", "plugin.json")["version"])
        self.assertEqual(read(".antigravity-plugin", "plugin.json")["version"],
                         manifest(".antigravity-plugin", "plugin.json")["version"])
        texts = [json.dumps(read(*f)) for f in ((".claude-plugin", "plugin.json"), (".codex-plugin", "plugin.json"),
                                                 (".antigravity-plugin", "plugin.json"), (".mcp.json",),
                                                 ("mcp_config.json",), ("hooks", "hooks.json"), ("hooks.json",))]
        self.assertEqual([t for t in texts if PIN.search(t) or "uvx --" in t], [])   # no release pin, no install step
        servers = {"claude-code": read(".claude-plugin", "plugin.json")["mcpServers"]["antechamber"],
                   "codex": read(".mcp.json")["mcpServers"]["antechamber"],
                   "antigravity": read("mcp_config.json")["mcpServers"]["antechamber"]}
        hooks = {"claude-code": read("hooks", "hooks.json")["hooks"],
                 "codex": read(".codex-plugin", "plugin.json")["hooks"]["hooks"],
                 "antigravity": read("hooks.json")["antechamber"]}
        engine = Engine()
        self.addCleanup(engine.close)
        base = {"PATH": "/usr/bin:/bin", "TMPDIR": self.tmp}        # no uv, no uvx on the path
        for app in ("claude-code", "codex", "antigravity"):
            home = self.connected_home(app, engine)
            env = {**base, "HOME": home}
            server = servers[app]
            p = subprocess.run([server["command"], *server["args"]],
                               env={**env, **server.get("env", {})}, cwd=tempfile.mkdtemp(dir=self.tmp),
                               capture_output=True, text=True, timeout=60, input=json.dumps(INIT) + "\n")
            lines = [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
            self.assertEqual(lines[0]["result"], {"forwarded": "initialize"}, p.stderr)
            self.assertIn(("/mcp", f"Bearer ak_{app}", f"badge_{app}"), engine.seen)
            events = (("SessionStart", "claim"), ("PreInvocation", "recall")) if app == "antigravity" \
                else (("SessionStart", "claim"), ("UserPromptSubmit", "recall"))
            for event, what in events:
                if app == "antigravity":
                    group = [h for h in hooks[app][event] if "antechamber-hook" in h["command"]]
                    payload = {"conversationId": f"s-{app}", "invocationNum": 0, "lastUserInput": "zebra",
                               "hookEventName": event}
                else:
                    group = [h for g in hooks[app][event] for h in g["hooks"] if "antechamber-hook" in h["command"]]
                    payload = {"session_id": f"s-{app}", "prompt": "zebra"}
                self.assertEqual(len(group), 1, group)
                began = time.monotonic()
                p = subprocess.run(["sh", "-c", group[0]["command"]], env=env, cwd=tempfile.mkdtemp(dir=self.tmp),
                                   capture_output=True, text=True, timeout=30, input=json.dumps(payload))
                took = time.monotonic() - began
                self.assertEqual(p.returncode, 0, p.stderr)
                path = "/antechamber/rooms/claim" if what == "claim" else "/antechamber/recall"
                self.assertIn((path, f"Bearer ak_{app}", f"badge_{app}"), engine.seen, (app, what, p.stderr))
                if what == "recall":
                    self.assertIn("zebra plan", p.stdout)
                    if app == "antigravity":
                        obj = json.loads(p.stdout)
                        self.assertEqual(set(obj.keys()), {"injectSteps"})
                    self.assertLess(took, group[0]["timeout"])        # inside the hook's own deadline
        # a source edit: generating again picks it up; the earlier build is unchanged
        init = os.path.join(self.tmp, "src", "antechamber_launch", "__init__.py")
        with open(init) as f:
            before = f.read()

        def restore():
            with open(init, "w") as f:
                f.write(before)
        self.addCleanup(restore)
        env = {**base, "HOME": self.connected_home("claude-code", engine)}

        def run_server(plugin):
            server = reader(plugin)(".claude-plugin", "plugin.json")["mcpServers"]["antechamber"]
            return subprocess.run([server["command"], *server["args"]], env={**env, **server.get("env", {})},
                                  cwd=tempfile.mkdtemp(dir=self.tmp), capture_output=True, text=True, timeout=60,
                                  input=json.dumps(INIT) + "\n").stderr
        with open(init, "w") as f:
            f.write(before + "\nimport sys as _s\n_s.stderr.write('EDIT-ONE\\n')\n")
        edited = self.generate("prerelease-edit")
        self.assertIn("EDIT-ONE", run_server(edited))
        self.assertNotIn("EDIT-ONE", run_server(plugin))
        # a deleted source file, with no other edit: the next generation no longer has it
        probe = os.path.join(self.tmp, "src", "antechamber_launch", "_probe_deleted.py")
        with open(probe, "w") as f:
            f.write("import sys\nsys.stderr.write('PROBE-PRESENT\\n')\n")
        with open(init, "w") as f:
            f.write(before + "\ntry:\n    from . import _probe_deleted\nexcept ImportError:\n    pass\n")
        with_probe = self.generate("prerelease-probe")
        os.remove(probe)
        without = self.generate("prerelease-noprobe")
        self.assertIn("PROBE-PRESENT", run_server(with_probe))
        self.assertNotIn("PROBE-PRESENT", run_server(without))


class PrereleaseFolder(unittest.TestCase):
    def setUp(self):
        self.gen = prerelease()
        self.built = []
        real = self.gen.build

        def fake_build(env_dir, source, offline=False, find_links=None):     # no real build here: only the folder rules are tested
            self.built.append(source)
            os.makedirs(os.path.join(env_dir, "bin"))
            return os.path.join(env_dir, "bin")
        self.gen.build = fake_build
        self.addCleanup(setattr, self.gen, "build", real)

    def test_only_a_new_or_empty_folder_is_written_and_nothing_is_deleted(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        out = os.path.join(tmp, "out")
        self.gen.write(out)
        note = os.path.join(out, "review-note.txt")
        with open(note, "w") as f:
            f.write("keep me")
        with self.assertRaises(SystemExit) as e:
            self.gen.write(out)                         # a regenerate into the same folder is refused
        self.assertIn("not empty", str(e.exception))
        self.assertEqual(len(self.built), 1)            # and nothing was built for it
        with open(note) as f:
            self.assertEqual(f.read(), "keep me")
        os.makedirs(os.path.join(tmp, "empty"))
        self.assertTrue(os.path.isdir(self.gen.write(os.path.join(tmp, "empty"))))

    def test_every_command_runs_the_build_made_once(self):
        tmp = tempfile.mkdtemp(prefix="out dir ")
        self.addCleanup(shutil.rmtree, tmp, True)
        plugin = self.gen.write(os.path.join(tmp, "out"), "/src dir")
        self.assertEqual(self.built, ["/src dir"])
        bin_dir = os.path.join(tmp, "out", "env", "bin")
        for parts in ((".claude-plugin", "plugin.json"), (".mcp.json",), ("mcp_config.json",)):
            with open(os.path.join(plugin, *parts)) as f:
                server = json.load(f)["mcpServers"]["antechamber"]
            self.assertEqual((server["command"], server["args"]), (os.path.join(bin_dir, "antechamber-mcp"), []))
        for parts in (("hooks", "hooks.json"), (".codex-plugin", "plugin.json"), ("hooks.json",)):
            with open(os.path.join(plugin, *parts)) as f:
                raw = json.dumps(json.load(f))
            self.assertEqual(raw.count(json.dumps(shlex.quote(os.path.join(bin_dir, "antechamber-hook")))[1:-1]), 2)
            self.assertNotIn("uvx --", raw)


if __name__ == "__main__":
    unittest.main()
