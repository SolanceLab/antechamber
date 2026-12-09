# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""`antechamber connect`, disconnect, uninstall and engine code, against temp homes. The service manager, keychain,
HTTP and prompts are fakes: nothing here touches launchctl, systemctl, the real keychain or ~/.config."""
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import tomllib
import types
import unittest
import urllib.parse
from unittest import mock
from unittest.mock import patch

import connect
import recall_service
import rooms

DESK = "https://desk.example"           # the desk engine's https address (its tunnel, in a later version)
LOCAL = "http://127.0.0.1:8790"


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def badge(got, name):
    """The badge of the one agent named `name` in an enrol/join result or a keychain entry (badges keyed by id)."""
    agents = got["agents"]
    ids = [a["id"] for a in agents if a["name"] == name] if isinstance(agents, list) else \
        [i for i, n in agents.items() if n == name]
    assert len(ids) == 1, (name, agents)
    return got["badges"][ids[0]]


def kn(app, home):
    """The keychain name of `app`'s default setup on the computer at `home` (the tests run with no setup variables)."""
    return connect.key_name(app, connect.resolve_setup(app, {}, home).id)


def aid(got, name):
    """The id of the one agent named `name` in a keychain entry ({id: name})."""
    ids = [i for i, n in got["agents"].items() if n == name]
    assert len(ids) == 1, (name, got["agents"])
    return ids[0]


class World:
    """One computer's service manager and the engine it runs: started by bootstrap/kickstart/enable/restart."""

    def __init__(self):
        self.running = False
        self.healthy = True             # what the engine's /health says while it runs
        self.indexing = False           # True when shelves are still doing their first index
        self.installs = 0
        self.restarts = 0
        self.cmds = []
        self.lock = threading.Lock()

    def run(self, cmd):
        with self.lock:
            self.cmds.append(cmd)
            if "print" in cmd:
                return 0 if self.running else 1      # launchctl print: the job is gone once it is stopped
            if "bootstrap" in cmd or ("enable" in cmd and "--now" in cmd):
                self.installs += 1
                self.running = True
            elif "kickstart" in cmd or "restart" in cmd:
                self.restarts += 1
                self.running = True
            elif "bootout" in cmd or "disable" in cmd:
                self.running = False
        return 0


class EngineEnded(BaseException):
    """The engine's process was stopped while a request waited on the registry lock."""


class EngineRegistry(rooms.Registry):
    """The registry as the running engine sees it: once its service is stopped the process is gone, so a request
    that was waiting on the registry lock never reads or writes it."""

    def __init__(self, path, world):
        super().__init__(path)
        self.world = world

    def _read(self):
        if not self.world.running:
            raise EngineEnded()
        return super()._read()


class FakeHttp:
    """Engines by base address: {url: (World, Paths)}. A request to a running engine goes through the engine's real
    request handler (recall_service.H: the local-host check, then the route), with that engine's own settings file
    and room registry. Only /health is answered by the World. The engine listens on 127.0.0.1 only: another computer
    reaches it only at its https public_url. Ollama answers as `ollama` says. When the last room key leaves, the
    engine removes its own service from the World (as remove_own_service does on the real computer)."""

    LOCK = threading.Lock()             # the engine's settings are patched in per request: one request at a time

    def __init__(self, engines, ollama=None, embed_dims=4):
        self.engines = engines
        self.ollama = ollama            # None: not running; else the list of model names
        self.embed_dims = embed_dims
        self.requests = []

    def _engine(self, method, url, body, headers):
        u = urllib.parse.urlsplit(url)
        found = self.engines.get(f"{u.scheme}://{u.netloc}")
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
        if u.hostname not in ("127.0.0.1", "localhost") and \
                (settings.get("service") or {}).get("public_url") != f"{u.scheme}://{u.netloc}":
            return None, None            # listening on this computer only: reachable from elsewhere only at public_url
        raw = json.dumps(body).encode() if body is not None else b""
        sent = {}
        h = recall_service.H.__new__(recall_service.H)
        h.path, h.command = u.path + ("?" + u.query if u.query else ""), method
        h.headers = {"Host": u.netloc, "Content-Length": str(len(raw)), **(headers or {})}
        h.rfile = io.BytesIO(raw)
        h._send = lambda code, obj: sent.update(code=code, obj=obj)
        health = lambda hh, qs: hh._send(200, {"ok": world.healthy, "indexing": world.indexing, "config": paths.settings})
        last = lambda: connect.remove_own_service_if_unused(paths.home, run=world.run, system="darwin",
                                                            sleep=lambda s: None)
        with self.LOCK, patch.dict(recall_service.C._d, settings, clear=True), \
                patch.object(rooms, "default", lambda: EngineRegistry(paths.rooms, world)), \
                patch.object(rooms, "_last_room_left", last), \
                patch.dict(recall_service.GET_ROUTES, {"/health": health}):
            self.requests.append((method, url))
            try:
                getattr(h, "do_" + method)()
            except EngineEnded:
                return None, None        # the service was stopped while this request waited: no reply, no change
        return sent.get("code"), sent.get("obj")

    def get(self, url, timeout=2, headers=None):
        if url.startswith(connect.OLLAMA):
            return (200, {"models": [{"name": n} for n in self.ollama]}) if self.ollama is not None else (None, None)
        return self._engine("GET", url, None, headers)

    def post(self, url, body, timeout=10, headers=None):
        if url == connect.OLLAMA + "/api/embed":
            if self.ollama is None or body["model"] not in self.ollama:
                return 404, {"error": "model not found"}
            return 200, {"embeddings": [[0.1] * self.embed_dims]}
        return self._engine("POST", url, body, headers)


class FakeKeychain:
    def __init__(self, unavailable=False, refuse_writes=False):
        self.data = {}
        self.unavailable = unavailable
        self.refuse_writes = refuse_writes
        self.where = "your system keychain"
        self.lock = threading.Lock()

    def check(self):
        if self.unavailable:
            raise connect.KeychainUnavailable("The keychain can't be reached (KeyringLocked). "
                                              + connect._fix_keychain("linux"), 3)

    def get(self, account):
        with self.lock:
            return self.data.get(account)

    def set(self, account, value):
        if self.refuse_writes:
            raise connect.KeychainUnavailable("The keychain can't be written to (KeyringLocked). "
                                              + connect._fix_keychain("darwin"), 3)
        with self.lock:
            self.data[account] = value

    def delete(self, account):
        with self.lock:
            self.data.pop(account, None)


class Case(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ANTECHAMBER_CONFIG", None)
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = os.path.join(self.tmp, "desk")
        self.world = World()
        self.paths = connect.Paths(self.home)
        self.http = FakeHttp({LOCAL: (self.world, self.paths), DESK: (self.world, self.paths)},
                             ollama=["qwen3-embedding:4b", "llama3"])
        self.kc = FakeKeychain()
        self.out = []

    def setup(self, home=None, world=None, http=None, kc=None, answers=(), system="darwin", **kw):
        it = iter(answers)
        return connect.Setup(home or self.home, run=(world or self.world).run, http=http or self.http,
                             keychain=kc or self.kc, system=system, ask=lambda prompt: (self.out.append(prompt), next(it))[1],
                             say=self.out.append, sleep=lambda s: None, uid=501,
                             interactive=bool(answers), health_timeout=1, **{"environ": {}, **kw})

    def cli(self, argv, home=None, world=None, http=None, kc=None, system="darwin", environ=None):
        return connect.main(argv, home=home or self.home, run=(world or self.world).run, http=http or self.http,
                            keychain=kc or self.kc, system=system, say=self.out.append, sleep=lambda s: None,
                            uid=501, interactive=False, health_timeout=1, environ=environ or {})

    def stored(self, app, kc=None, home=None):
        kc = kc or self.kc
        raw = kc.get(kn(app, home or (self.home if kc is self.kc else os.path.join(self.tmp, "laptop"))))
        return json.loads(raw) if raw else None

    def reg(self, paths=None):
        return rooms.Registry((paths or self.paths).rooms)

    def text(self):
        return "\n".join(self.out)


class FirstInstall(Case):
    def test_first_install_starts_one_engine_and_registers_the_app(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertEqual(self.world.installs, 1)
        plist = os.path.join(self.home, "Library", "LaunchAgents", connect.LABEL + ".plist")
        self.assertTrue(os.path.exists(plist))
        settings = _read(self.paths.settings)
        self.assertTrue(settings.startswith(connect.HEADER))
        self.assertIn('model = "qwen3-embedding:4b"', settings)
        self.assertIn("dims = 4", settings)
        self.assertTrue(os.path.isdir(self.paths.notes))
        owner = self.kc.get("owner")
        self.assertTrue(self.reg().is_owner(owner))
        got = self.stored("claude-code")
        caller = self.reg().identify(got["key"], badge(got, "claude-code"))
        self.assertEqual((caller.app, caller.agent, caller.private), ("claude-code", "claude-code", False))
        self.assertIn("Started a new engine", self.text())
        self.assertIn("can't see your private facts until you switch it on", self.text())
        for secret in (owner, got["key"]):
            self.assertNotIn(secret, self.text())
            self.assertNotIn(secret, _read(self.paths.state))

    def test_linux_installs_a_systemd_user_service(self):
        self.assertEqual(self.cli(["connect", "codex"], system="linux"), 0)
        unit = os.path.join(self.home, ".config", "systemd", "user", connect.UNIT)
        body = _read(unit)
        self.assertIn("recall_service.py", body)
        self.assertIn(f"ANTECHAMBER_CONFIG={self.paths.settings}", body)
        self.assertIn(["systemctl", "--user", "enable", "--now", connect.UNIT], self.world.cmds)
        self.assertEqual(self.world.installs, 1)

    def test_no_ollama_means_words_only_said_plainly(self):
        self.http.ollama = None
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertNotIn("[embedder]", _read(self.paths.settings))
        self.assertIn("words only", self.text())

    def test_ollama_without_an_embed_model_suggests_one(self):
        self.http.ollama = ["llama3"]
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertIn("ollama pull qwen3-embedding:4b", self.text())
        self.assertNotIn("[embedder]", _read(self.paths.settings))
        self.assertIn("words only", self.text())

    def test_installed_engine_refuses_recall_without_a_room_key(self):
        self.cli(["connect", "claude-code"])
        self.assertIn("require_room_key = true", _read(self.paths.settings))
        self.assertEqual(self.http.get(LOCAL + "/antechamber/recall?q=anything"),
                         (401, {"error": "a room key is required"}))
        self.assertEqual(self.http.get(LOCAL + "/antechamber/recall?q=anything",
                                       headers={"Authorization": "Bearer not-a-key"})[0], 401)
        self.assertEqual(self.http.get(LOCAL + "/antechamber/recall?q=anything",
                                       headers={"Authorization": "Bearer ak_room_wrong"})[0], 401)

    def test_engine_never_healthy_is_not_reported_as_connected(self):
        self.world.healthy = False
        self.assertNotEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertIn("isn't ready yet", self.text())
        self.assertNotIn("Connected", self.text())
        self.assertIsNone(self.kc.get(kn("claude-code", self.home)))
        self.world.healthy = True                     # once it is ready, connect again finishes the job, no reinstall
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertEqual(self.world.installs, 1)
        self.assertIsNotNone(self.stored("claude-code"))

    def test_running_but_unhealthy_engine_is_restarted_then_refused(self):
        self.cli(["connect", "claude-code"])
        self.world.healthy = False
        self.out.clear()
        self.assertNotEqual(self.cli(["connect", "codex"]), 0)
        self.assertIn("isn't healthy; restarting it", self.text())
        self.assertEqual(self.world.restarts, 1)
        self.assertIsNone(self.kc.get(kn("codex", self.home)))
        self.assertNotIn("Connected", self.text())

    def test_wait_for_health_does_not_pass_on_a_not_ok_answer(self):
        self.world.running, self.world.healthy = True, False
        with self.assertRaises(connect.Stop):
            self.setup().wait_for_health(LOCAL)

    def test_service_listens_on_this_computer_only(self):
        with patch.object(recall_service, "ThreadingHTTPServer", lambda addr, h: addr):
            self.assertEqual(recall_service.make_server(8790), ("127.0.0.1", 8790))

    def test_cloud_is_not_available_yet_and_changes_nothing(self):
        self.assertEqual(self.cli(["connect", "claude-code", "--cloud"]), 2)
        self.assertIn("isn't available yet", self.text())
        self.assertEqual(self.world.installs, 0)
        self.assertFalse(os.path.exists(self.paths.settings))
        self.assertIsNone(self.kc.get("owner"))


class SameEngine(Case):
    def test_second_app_joins_the_same_engine(self):
        self.cli(["connect", "claude-code"])
        owner = self.kc.get("owner")
        self.assertEqual(self.cli(["connect", "codex"]), 0)
        self.assertEqual(self.world.installs, 1)
        self.assertEqual(self.kc.get("owner"), owner)
        listed = self.reg().list_rooms(owner)
        self.assertEqual(sorted(r["app"] for r in listed), ["claude-code", "codex"])
        self.assertNotEqual(self.stored("claude-code")["key"], self.stored("codex")["key"])

    def test_parallel_installs_end_with_one_engine(self):
        results = {}

        def go(app):
            results[app] = self.setup().connect(app)

        threads = [threading.Thread(target=go, args=(a,), daemon=True)
                   for a in ("claude-code", "codex", "antigravity")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(results, {"claude-code": 0, "codex": 0, "antigravity": 0})
        self.assertEqual(self.world.installs, 1)
        owner = self.kc.get("owner")
        self.assertEqual(len(self.reg().list_rooms(owner)), 3)
        for app in ("claude-code", "codex", "antigravity"):
            self.assertIsNotNone(self.reg().identify(self.stored(app)["key"]))

    def test_dead_engine_is_restarted_not_duplicated(self):
        self.cli(["connect", "claude-code"])
        owner = self.kc.get("owner")
        self.world.running = False
        self.assertEqual(self.cli(["connect", "codex"]), 0)
        self.assertEqual((self.world.installs, self.world.restarts), (1, 1))
        self.assertTrue(any("kickstart" in c for c in self.world.cmds))
        self.assertEqual(self.kc.get("owner"), owner)
        self.assertTrue(self.reg().is_owner(owner))
        self.assertIn("restarting it", self.text())

    def test_key_is_reused_by_a_second_plugin_on_the_same_app(self):
        self.cli(["connect", "claude-code", "--plugin", "antechamber"])
        first = self.kc.get(kn("claude-code", self.home))
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium"]), 0)
        self.assertEqual(self.kc.get(kn("claude-code", self.home)), first)
        self.assertEqual(len(self.reg().list_rooms(self.kc.get("owner"))), 1)
        self.assertIn("uses the same one", self.text())
        state = json.loads(_read(self.paths.state))
        self.assertEqual(state["apps"]["claude-code"]["plugins"], ["antechamber", "scriptorium"])

    def test_running_engine_without_owner_credential_is_not_duplicated(self):
        self.world.running = True             # someone else's engine answers here; this computer has no credential
        self.assertEqual(self.cli(["connect", "claude-code"]), 4)
        self.assertEqual(self.world.installs, 0)
        self.assertIn("join code", self.text())

    def test_remote_room_by_name(self):
        self.cli(["connect", "claude-code"])
        self.assertEqual(self.cli(["connect", "Phone via tunnel"]), 0)
        rooms_ = {r["app"]: r for r in self.reg().list_rooms(self.kc.get("owner"))}
        room = rooms_["remote:phone-via-tunnel"]
        self.assertEqual((room["kind"], room["name"], room["private"]), ("remote", "Phone via tunnel", False))


    def test_owner_reuses_an_agent_by_flag_and_its_id_is_one_across_apps(self):
        self.cli(["connect", "claude-code", "--agent", "Ivo"])
        ivo = aid(self.stored("claude-code"), "Ivo")
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Ivo", "--new-agent", "scout"]), 0)
        got = self.stored("codex")
        self.assertEqual(self.reg().identify(got["key"], badge(got, "Ivo")).agent_id, ivo)
        self.assertNotEqual(aid(got, "scout"), ivo)
        self.assertEqual(self.cli(["connect", "antigravity", "--new-agent", "Ivo"]), 0)   # a second Ivo, by choice
        self.assertNotEqual(aid(self.stored("antigravity"), "Ivo"), ivo)
        listed = {r["app"]: r["agents"] for r in self.reg().list_rooms(self.kc.get("owner"))}
        self.assertIn({"id": ivo, "name": "Ivo", "origin": "owner"}, listed["codex"])
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--agent", "scout"]), 0)
        self.assertEqual(aid(self.stored("claude-code"), "scout"), aid(got, "scout"))  # badge added, key kept
        second = aid(self.stored("antigravity"), "Ivo")
        self.out.clear()       # codex already holds one Ivo in its keychain record: the bare name is still refused
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Ivo"]), 2)
        self.assertIn(ivo, self.text())
        self.assertIn(second, self.text())
        self.assertEqual(self.cli(["connect", "codex", "--agent", ivo]), 0)   # by id it reconnects

    def test_upgraded_record_keyed_by_name_still_refuses_an_ambiguous_name(self):
        self.cli(["connect", "codex", "--agent", "Ivo"])
        got = self.stored("codex")
        ivo = aid(got, "Ivo")
        old = {"key": got["key"], "badges": {"Ivo": badge(got, "Ivo")}, "room": got["room"],
               "engine": got["engine"]}                      # a keychain record from before engine-issued ids
        self.kc.set(kn("codex", self.home), json.dumps(old))
        self.assertEqual(self.cli(["connect", "antigravity", "--new-agent", "Ivo"]), 0)
        second = aid(self.stored("antigravity"), "Ivo")
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Ivo"]), 2)
        self.assertIn(ivo, self.text())
        self.assertIn(second, self.text())

    def test_bare_connect_never_shares_an_existing_agent_of_the_apps_name(self):
        self.cli(["connect", "claude-code", "--agent", "codex", "--new-agent", "antigravity"])
        theirs = aid(self.stored("claude-code"), "codex")
        self.assertEqual(self.cli(["connect", "codex"]), 0)                       # bare: a new agent, not theirs
        self.assertNotEqual(aid(self.stored("codex"), "codex"), theirs)
        self.assertEqual(self.setup(answers=[""]).connect("antigravity"), 0)      # Enter at the picker: new too
        self.assertNotEqual(aid(self.stored("antigravity"), "antigravity"), aid(self.stored("claude-code"),
                                                                                  "antigravity"))
        before = dict(self.stored("codex")["agents"])
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium"]), 0)   # second plugin: no new agent
        self.assertEqual(self.stored("codex")["agents"], before)

    def test_owner_picks_existing_or_new_agents_when_asked(self):
        self.cli(["connect", "claude-code", "--agent", "Ivo"])
        ivo = aid(self.stored("claude-code"), "Ivo")
        s = self.setup(answers=["1, scout"])
        self.assertEqual(s.connect("codex"), 0)
        self.assertIn(f"Ivo  ({ivo}, in 1 app)", self.text())
        got = self.stored("codex")
        self.assertEqual(aid(got, "Ivo"), ivo)
        self.assertNotEqual(aid(got, "scout"), ivo)
        self.assertEqual(self.setup(answers=[""]).connect("antigravity"), 0)   # Enter: one agent named after the app
        self.assertEqual(set(self.stored("antigravity")["agents"].values()), {"antigravity"})


class Keychain(Case):
    def test_keychain_unavailable_stops_with_reason_and_changes_nothing(self):
        kc = FakeKeychain(unavailable=True)
        self.assertEqual(self.cli(["connect", "claude-code"], kc=kc, system="linux"), 3)
        self.assertIn("keyring", self.text())
        self.assertIn("--key-file", self.text())
        self.assertEqual(self.world.installs, 0)
        self.assertFalse(os.path.exists(self.paths.settings))
        self.assertFalse(os.path.exists(self.paths.rooms))

    def test_keychain_write_refused_on_first_install_leaves_nothing_half_set(self):
        kc = FakeKeychain(refuse_writes=True)
        self.assertEqual(self.cli(["connect", "claude-code"], kc=kc), 3)
        self.assertIn("can't be written to", self.text())
        self.assertNotIn("Traceback", self.text())
        self.assertEqual(self.world.installs, 0)
        self.assertFalse(os.path.exists(self.paths.rooms))
        self.assertFalse(os.path.exists(self.paths.state))
        kc.refuse_writes = False                       # a retry with a working keychain sets up one engine cleanly
        self.assertEqual(self.cli(["connect", "claude-code"], kc=kc), 0)
        self.assertEqual(self.world.installs, 1)
        self.assertTrue(self.reg().is_owner(kc.get("owner")))

    def test_engine_without_its_owner_credential_stops_plainly(self):
        self.cli(["connect", "claude-code"])
        self.kc.data.pop("owner")
        self.world.running = False
        self.assertEqual(self.cli(["connect", "codex"]), 4)
        self.assertIn("owner credential is missing", self.text())
        self.assertEqual((self.world.installs, self.world.restarts), (1, 0))

    def test_real_keychain_check_tries_a_write(self):
        class Locked:
            priority = 5

        def refuse(*a):
            raise RuntimeError("locked")
        fake = types.SimpleNamespace(get_keyring=lambda: Locked(), get_password=lambda *a: None,
                                     set_password=refuse, delete_password=lambda *a: None)
        with patch.dict("sys.modules", {"keyring": fake}):
            with self.assertRaises(connect.KeychainUnavailable):
                connect.Keychain("darwin").check()
            with self.assertRaises(connect.KeychainUnavailable):
                connect.Keychain("darwin").set("owner", "x")

    def test_key_file_never_takes_over_an_existing_file(self):
        path = os.path.join(self.tmp, "mine.json")
        _write(path, json.dumps({"my": "data"}))
        self.assertEqual(self.cli(["connect", "claude-code", "--key-file", path], system="linux"), 3)
        self.assertIn("isn't an Antechamber key file", self.text())
        self.assertEqual(json.loads(_read(path)), {"my": "data"})
        self.assertEqual(self.world.installs, 0)

    def test_uninstall_removes_only_its_own_key_file(self):
        path = os.path.join(self.tmp, "keys.json")
        self.assertEqual(self.cli(["connect", "claude-code", "--key-file", path], system="linux"), 0)
        self.assertEqual(self.cli(["uninstall"], system="linux"), 0)
        self.assertFalse(os.path.exists(path))
        kf = connect.KeyFile(path)                      # a file that also holds something else keeps that
        kf.set("owner", "x")
        data = json.loads(_read(path))
        data["other"] = "kept"
        _write(path, json.dumps(data))
        kf.delete("owner")
        kf.remove()
        self.assertEqual(json.loads(_read(path))["other"], "kept")

    def test_real_keychain_without_keyring_package_stops_with_install_line(self):
        with patch.dict("sys.modules", {"keyring": None}):
            with self.assertRaises(connect.KeychainUnavailable) as e:
                connect.Keychain("linux").check()
        self.assertIn("pip install keyring", str(e.exception))

    def test_key_file_only_when_asked_and_owner_only(self):
        path = os.path.join(self.tmp, "keys", "antechamber.json")
        self.assertEqual(connect.main(["connect", "claude-code", "--key-file", path], home=self.home,
                                      run=self.world.run, http=self.http, keychain=FakeKeychain(unavailable=True),
                                      system="linux", say=self.out.append, sleep=lambda s: None, uid=501,
                                      interactive=False, health_timeout=1), 0)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        data = json.loads(_read(path))
        self.assertTrue(self.reg().is_owner(data["owner"]))
        self.assertIn(path, self.text())
        # later commands find the file through the state, with no flag
        self.assertEqual(self.cli(["connect", "codex"], system="linux"), 0)
        self.assertIn(kn("codex", self.home), json.loads(_read(path)))


class Join(Case):
    def other_computer(self):
        home = os.path.join(self.tmp, "laptop")
        world = World()
        http = FakeHttp({DESK: (self.world, self.paths), LOCAL: (world, connect.Paths(home))}, ollama=None)
        return home, world, http, FakeKeychain()

    def give_https_address(self):
        """What the tunnel setup will do: the engine gets an https address and accepts that host name."""
        _write(self.paths.settings, _read(self.paths.settings) +
               f'\n[service]\npublic_url = "{DESK}"\nallowed_hosts = ["desk.example"]\n'
               if "[service]" not in _read(self.paths.settings) else
               _read(self.paths.settings).replace("[service]\n", f'[service]\npublic_url = "{DESK}"\n'
                                                  'allowed_hosts = ["desk.example"]\n', 1))

    def code(self, app="codex"):
        if "public_url" not in _read(self.paths.settings):
            self.give_https_address()
        self.out.clear()
        self.assertEqual(self.cli(["engine", "code", app]), 0)
        return re.search(r"Join code for .*: (\S+)", self.text()).group(1)

    def test_join_code_registers_only_that_app_and_starts_no_engine(self):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        self.assertEqual(http.get(DESK + "/health"), (None, None))       # the engine listens on this computer only
        code = self.code("codex")
        self.assertTrue(code.endswith("@" + DESK), code)                  # the code carries the engine's https address
        self.assertIn(connect.run_command(["connect", "codex", "--join", code]), self.text())
        self.assertNotIn("--engine", self.text())
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 0)
        self.assertEqual(world.installs, 0)
        self.assertEqual(world.cmds, [])
        self.assertFalse(os.path.exists(connect.Paths(home).settings))
        got = self.stored("codex", kc)
        caller = self.reg().identify(got["key"], badge(got, "codex"))
        self.assertEqual((caller.app, caller.private), ("codex", False))
        self.assertEqual(json.loads(_read(connect.Paths(home).state))["role"], "joined")
        self.assertEqual(got["engine"], DESK)
        self.assertIn("can't see your private facts until you switch it on", self.text())
        self.assertEqual(len(self.reg().list_rooms(self.kc.get("owner"))), 2)
        self.assertEqual(http.get(DESK + "/antechamber/rooms/me", headers={"Authorization": f"Bearer {got['key']}"})[0],
                         200)                                              # its key works from the laptop

    def test_code_with_agents_gives_the_joining_app_the_owners_agent(self):
        self.cli(["connect", "claude-code", "--agent", "Ivo"])
        here = self.stored("claude-code")
        ivo = self.reg().identify(here["key"], badge(here, "Ivo")).agent_id
        if "public_url" not in _read(self.paths.settings):
            self.give_https_address()
        self.out.clear()
        self.assertEqual(self.cli(["engine", "code", "codex", "--agents", "Ivo"]), 0)
        self.assertIn(f"Ivo ({ivo})", self.text())
        code = re.search(r"Join code for .*: (\S+)", self.text()).group(1)
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--agent", "Ivo", "--new-agent", "scout"],
                                  home=home, world=world, http=http, kc=kc), 0)
        got = self.stored("codex", kc)
        self.assertEqual(self.reg().identify(got["key"], badge(got, "Ivo")).agent_id, ivo)
        self.assertEqual(aid(got, "Ivo"), ivo)
        self.assertNotEqual(aid(got, "scout"), ivo)
        self.assertEqual(self.cli(["engine", "code", "codex", "--agents", "Nobody"]), 2)
        self.assertIn("no agent is named Nobody", self.text())

    def test_join_with_new_agent_keeps_both_ivos(self):
        self.cli(["connect", "claude-code", "--agent", "Ivo"])
        ivo = aid(self.stored("claude-code"), "Ivo")
        if "public_url" not in _read(self.paths.settings):
            self.give_https_address()
        self.out.clear()
        self.assertEqual(self.cli(["engine", "code", "codex", "--agents", "Ivo"]), 0)
        code = re.search(r"Join code for .*: (\S+)", self.text()).group(1)
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--new-agent", "Ivo"],
                                  home=home, world=world, http=http, kc=kc), 0)
        got = self.stored("codex", kc)
        ivos = [i for i, n in got["agents"].items() if n == "Ivo"]
        self.assertEqual(len(ivos), 2)
        self.assertIn(ivo, ivos)
        self.assertEqual(set(got["badges"]) >= set(ivos), True)

    def test_join_without_the_owner_choosing_ivo_makes_a_new_ivo(self):
        self.cli(["connect", "claude-code", "--agent", "Ivo"])
        here = self.stored("claude-code")
        ivo = self.reg().identify(here["key"], badge(here, "Ivo")).agent_id
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--agent", ivo],
                                  home=home, world=world, http=http, kc=kc), 6)     # an id alone is refused
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--agent", "Ivo"],
                                  home=home, world=world, http=http, kc=kc), 0)
        got = self.stored("codex", kc)
        self.assertNotIn(ivo, got["agents"])
        self.assertNotEqual(self.reg().identify(got["key"], badge(got, "Ivo")).agent_id, ivo)

    def test_engine_refuses_hosts_it_does_not_know(self):
        self.cli(["connect", "claude-code"])
        self.give_https_address()
        self.assertEqual(self.http.get(DESK + "/health")[0], 200)
        self.assertEqual(self.http.get(DESK + "/health", headers={"Host": "evil.example"})[0], 403)

    def test_join_refused_for_wrong_reused_or_mismatched_code(self):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        join = lambda app, code: self.cli(["connect", app, "--join", code], home=home, world=world, http=http, kc=kc)
        self.code("codex")
        self.assertEqual(join("codex", "AAAA-BBBB-CCCC@" + DESK), 6)
        code = self.code("codex")
        self.assertEqual(join("antigravity", code), 6)       # a code is for one app; refusing it leaves it usable
        self.assertIn("this code is for Codex", self.text())
        self.assertEqual(join("codex", code), 0)
        kc.data.clear()
        self.assertEqual(join("codex", code), 6)              # single use
        self.assertIsNone(kc.get(kn("codex", home)))
        self.assertEqual(world.installs, 0)

    def test_join_with_no_engine_at_the_address_never_starts_one(self):
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", "AAAA-BBBB-CCCC@" + DESK],
                                  home=home, world=world, http=http, kc=kc), 5)
        self.assertIn("never starts a new engine", self.text())
        self.assertEqual(world.installs, 0)

    def test_code_without_an_address_is_refused_plainly(self):
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", "AAAA-BBBB-CCCC"], home=home, world=world, http=http,
                                  kc=kc), 5)
        self.assertIn("no engine address", self.text())
        self.assertEqual(world.cmds, [])

    def joined_laptop(self, app="codex"):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", app, "--join", self.code(app)], home=home, world=world, http=http,
                                  kc=kc), 0)
        return home, world, http, kc

    def test_disconnect_on_a_joined_computer_cancels_its_key_in_the_engine(self):
        home, world, http, kc = self.joined_laptop()
        key = self.stored("codex", kc)["key"]
        self.assertEqual(self.cli(["disconnect", "codex"], home=home, world=world, http=http, kc=kc), 0)
        self.assertIsNone(self.reg().identify(key))
        self.assertIsNone(kc.get(kn("codex", home)))
        self.assertEqual([r["app"] for r in self.reg().list_rooms(self.kc.get("owner"))], ["claude-code"])
        self.assertIn("Cancelled Codex's key in the engine", self.text())
        self.assertNotIn("role", json.loads(_read(connect.Paths(home).state)))

    def test_disconnect_on_a_joined_computer_keeps_the_key_while_the_engine_is_down(self):
        home, world, http, kc = self.joined_laptop()
        key = self.stored("codex", kc)["key"]
        self.world.running = False
        self.assertEqual(self.cli(["disconnect", "codex"], home=home, world=world, http=http, kc=kc), 5)
        self.assertIsNotNone(kc.get(kn("codex", home)))
        self.assertIn("could not be cancelled", self.text())
        self.world.running = True
        self.assertEqual(self.cli(["disconnect", "codex"], home=home, world=world, http=http, kc=kc), 0)
        self.assertIsNone(self.reg().identify(key))

    def test_owner_cancel_then_a_fresh_code_reconnects_the_joined_app(self):
        home, world, http, kc = self.joined_laptop()
        old = self.stored("codex", kc)
        self.reg().cancel_room_key(self.kc.get("owner"), old["room"])
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex"], home=home, world=world, http=http, kc=kc), 4)
        self.assertIn("was disconnected", self.text())
        self.assertIsNone(kc.get(kn("codex", home)))
        kc.set(kn("codex", home), json.dumps(old))                 # even with the stale key still held, a code reconnects
        code = self.code("codex")
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 0)
        new = self.stored("codex", kc)
        self.assertNotEqual(new["key"], old["key"])
        self.assertIsNotNone(self.reg().identify(new["key"]))
        self.assertIn("was cancelled on the engine", self.text())

    def test_valid_key_is_kept_and_the_code_left_unused(self):
        home, world, http, kc = self.joined_laptop()
        key = self.stored("codex", kc)["key"]
        code = self.code("codex")
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 0)
        self.assertEqual(self.stored("codex", kc)["key"], key)
        self.assertIn("the code was not used", self.text())

    def test_no_engine_no_credential_offers_start_or_join(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        s = self.setup(home=home, world=world, http=http, kc=kc, answers=["2", code])
        self.assertEqual(s.connect("codex"), 0)
        prompt = self.text()
        self.assertIn("Start a new engine here", prompt)
        self.assertIn("Join an engine you already run", prompt)
        self.assertEqual(world.installs, 0)
        self.assertIsNotNone(self.stored("codex", kc))

    def test_interactive_start_asks_local_or_cloud(self):
        s = self.setup(answers=["1", "local", ""])          # "": the first app's private question, answered no
        self.assertEqual(s.connect("claude-code"), 0)
        self.assertIn("local or cloud", self.text())
        self.assertEqual(self.world.installs, 1)

    def test_no_code_without_an_https_address(self):
        self.cli(["connect", "claude-code"])
        self.assertEqual(self.cli(["engine", "code", "codex"]), 5)
        self.assertIn("encrypted (https) address", self.text())
        self.assertIsNone(re.search(r"Join code for", self.text()))
        self.assertNotIn("public_url", _read(self.paths.settings))

    def test_join_refuses_plain_http_to_another_computer(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex").split("@")[0]
        home, world, http, kc = self.other_computer()
        for ticket in (f"{code}@http://desk.example", f"{code}@http://192.168.1.9:8790"):
            self.assertEqual(self.cli(["connect", "codex", "--join", ticket], home=home, world=world, http=http,
                                      kc=kc), 5)
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--engine", "http://desk.example"],
                                  home=home, world=world, http=http, kc=kc), 5)
        self.assertIn("plain text", self.text())
        self.assertFalse(any(m == "POST" for m, _ in http.requests))      # the code never left this computer
        self.assertIsNone(kc.get(kn("codex", home)))

    def test_join_to_an_unhealthy_engine_fails_and_keeps_the_code(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        self.world.healthy = False
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 5)
        self.assertIn("isn't ready", self.text())
        self.assertIsNone(kc.get(kn("codex", home)))
        self.world.healthy = True
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 0)

    def test_reusing_a_joined_key_fails_when_the_engine_is_down_or_unhealthy(self):
        home, world, http, kc = self.joined_laptop()
        self.world.running = False
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium"], home=home, world=world, http=http,
                                  kc=kc), 5)
        self.assertIn("isn't answering", self.text())
        self.world.running, self.world.healthy = True, False
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium"], home=home, world=world, http=http,
                                  kc=kc), 5)
        self.assertIn("isn't ready", self.text())
        self.assertNotIn("scriptorium", json.loads(_read(connect.Paths(home).state))["apps"]["codex"]["plugins"])
        self.world.healthy = True
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium"], home=home, world=world, http=http,
                                  kc=kc), 0)

    def test_disconnecting_the_last_joined_room_removes_the_host_service(self):
        home, world, http, kc = self.joined_laptop()
        plist = os.path.join(self.home, "Library", "LaunchAgents", connect.LABEL + ".plist")
        self.assertEqual(self.cli(["disconnect", "claude-code"]), 0)             # the host app goes first
        self.assertTrue(os.path.exists(plist))                                     # the laptop room still holds a key
        self.assertTrue(self.world.running)
        self.assertEqual(self.cli(["disconnect", "codex"], home=home, world=world, http=http, kc=kc), 0)
        self.assertEqual(self.reg().list_rooms(self.kc.get("owner")), [])
        self.assertFalse(os.path.exists(plist))
        self.assertFalse(self.world.running)
        self.assertIn("last key", self.text())

    def test_failed_revocation_keeps_the_local_key(self):
        home, world, http, kc = self.joined_laptop()
        key = self.stored("codex", kc)["key"]
        with patch.object(rooms.Registry, "_write", side_effect=OSError("disk full")):
            self.assertEqual(http.post(DESK + "/antechamber/rooms/leave", {},
                                       headers={"Authorization": f"Bearer {key}"})[0], 503)
            self.assertEqual(self.cli(["disconnect", "codex"], home=home, world=world, http=http, kc=kc), 5)
        self.assertEqual(self.stored("codex", kc)["key"], key)
        self.assertIsNotNone(self.reg().identify(key))
        self.assertIn("could not be cancelled", self.text())
        self.assertEqual(self.cli(["disconnect", "codex"], home=home, world=world, http=http, kc=kc), 0)
        self.assertIsNone(self.reg().identify(key))

    def test_a_join_in_the_gap_after_the_host_disconnects_its_last_app_keeps_the_engine(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        cancel, joined = rooms.Registry.cancel_room_key, []

        def cancel_then_join(reg, *a, **kw):
            got = cancel(reg, *a, **kw)                   # zero rooms left, registry lock released
            joined.append(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc))
            return got

        with patch.object(rooms.Registry, "cancel_room_key", cancel_then_join):
            self.assertEqual(self.cli(["disconnect", "claude-code"]), 0)
        self.assertEqual(joined, [0])
        plist = os.path.join(self.home, "Library", "LaunchAgents", connect.LABEL + ".plist")
        self.assertTrue(os.path.exists(plist))
        self.assertTrue(self.world.running)
        got = self.stored("codex", kc)
        self.assertEqual(http.get(DESK + "/antechamber/rooms/me", headers={"Authorization": f"Bearer {got['key']}"})[0],
                         200)
        self.assertIn("keeps running", self.text())

    def test_a_join_waiting_while_the_host_stops_the_engine_finds_it_gone_and_its_code_unused(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        run, joined = self.world.run, []

        def run_with_a_join_waiting(cmd):
            if "bootout" in cmd:                            # the host is stopping the engine, registry lock held
                joiner = threading.Thread(target=lambda: joined.append(self.cli(
                    ["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc)), daemon=True)
                joiner.start()
                for _ in range(100):
                    if ("POST", DESK + "/antechamber/rooms/join") in http.requests:
                        break
                    time.sleep(0.02)
                joiner.join(0.3)
                self.assertTrue(joiner.is_alive())          # the join waits for the stop
                self.joiner = joiner
            return run(cmd)

        self.assertEqual(self.cli(["disconnect", "claude-code"], world=type("W", (), {"run": staticmethod(
            run_with_a_join_waiting)})), 0)
        self.joiner.join(5)
        self.assertEqual(joined, [6])
        self.assertIn("refused the code (no answer)", self.text())
        self.assertFalse(self.world.running)
        self.assertIsNone(kc.get(kn("codex", home)))
        data = self.reg()._read()
        self.assertEqual(data["rooms"], {})
        self.assertEqual(len(data["codes"]), 1)                # the code was not spent

    def test_uninstall_holds_the_registry_lock_while_it_stops_the_engine(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        run, joined, seen = self.world.run, [], []

        def run_with_a_join_waiting(cmd):
            if "bootout" in cmd:
                joiner = threading.Thread(target=lambda: joined.append(self.cli(
                    ["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc)), daemon=True)
                joiner.start()
                for _ in range(100):
                    if ("POST", DESK + "/antechamber/rooms/join") in http.requests:
                        break
                    time.sleep(0.02)
                joiner.join(0.3)
                seen.append(joiner.is_alive())
                self.joiner = joiner
            return run(cmd)

        self.assertEqual(self.cli(["uninstall"], world=type("W", (), {"run": staticmethod(
            run_with_a_join_waiting)})), 0)
        self.joiner.join(5)
        self.assertEqual((seen, joined), ([True], [6]))
        self.assertIsNone(kc.get(kn("codex", home)))
        self.assertTrue(os.path.exists(self.paths.lock))         # kept: a command waiting on it holds this file
        self.assertTrue(self.world.running is False)
        self.assertIsNone(rooms.Registry(self.paths.rooms)._read())     # no room was added; the registry went with it

    def test_a_join_holding_the_registry_lock_when_uninstall_starts_finishes_then_uninstall_removes_all(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        holding, go, joined = threading.Event(), threading.Event(), []
        write = rooms.Registry._write

        def write_while_uninstall_waits(reg, data):
            if threading.current_thread() is joiner and not holding.is_set():
                holding.set()                               # the join is inside the registry lock, not yet written
                self.assertTrue(go.wait(5))
            return write(reg, data)

        joiner = threading.Thread(target=lambda: joined.append(self.cli(
            ["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc)), daemon=True)
        result = []
        with patch.object(rooms.Registry, "_write", write_while_uninstall_waits):
            joiner.start()
            self.assertTrue(holding.wait(5))
            remover = threading.Thread(target=lambda: result.append(self.cli(["uninstall"])), daemon=True)
            remover.start()
            remover.join(0.3)
            self.assertTrue(remover.is_alive())             # uninstall waits for the registry lock the join holds
            go.set()
            joiner.join(5)
            remover.join(5)
        self.assertEqual((joined, result), ([0], [0]))     # the join finished first; uninstall still removed everything
        self.assertFalse(self.world.running)
        self.assertFalse(os.path.exists(self.paths.settings))
        self.assertIsNone(self.reg()._read())
        self.assertIsNone(self.kc.get(kn("claude-code", self.home)))
        self.assertIsNone(self.kc.get("owner"))
        self.assertNotIn("Another app joined", self.text())

    def test_a_join_arriving_after_closing_is_set_is_refused_and_its_code_stays_unused(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        with connect._registry_locked(self.paths.rooms):
            self.assertTrue(connect._close_engine(self.paths.rooms, only_if_empty=False))
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 6)
        self.assertIn("is shutting down", self.text())
        self.assertIsNone(kc.get(kn("codex", home)))
        data = self.reg()._read()
        self.assertEqual(len(data["codes"]), 1)            # the code was not spent
        self.assertEqual(len(data["rooms"]), 1)
        owner = self.kc.get("owner")
        with self.assertRaises(rooms.ShuttingDown):
            self.reg().enrol(owner, "codex", "c9", "laptop")
        with self.assertRaises(rooms.ShuttingDown):
            self.reg().leave(self.stored("claude-code")["key"])
        self.assertEqual(len(self.reg()._read()["rooms"]), 1)   # leave refused: the room and its key stay
        self.assertEqual(self.cli(["connect", "codex"]), 0)     # a healthy host can reopen a stale close
        self.assertNotIn("closing", self.reg()._read())
        self.assertEqual(self.world.restarts, 0)
        self.assertEqual(len(self.reg()._read()["rooms"]), 2)

    def test_reopen_failure_is_reported_without_a_traceback(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        with connect._registry_locked(self.paths.rooms):
            self.assertTrue(connect._close_engine(self.paths.rooms, only_if_empty=False))
        self.out.clear()
        with patch.object(rooms.Registry, "reopen", side_effect=OSError("write failed")):
            self.assertEqual(self.cli(["connect", "codex"]), 5)
        self.assertIn("Could not reopen the engine's room registry", self.text())
        self.assertNotIn("Traceback", self.text())
        self.assertIsNone(self.stored("codex"))

    def test_uninstall_sets_closing_so_a_waiting_join_is_refused_with_its_code_unused(self):
        self.cli(["connect", "claude-code"])
        owner = self.kc.get("owner")
        code = self.reg().make_join_code(owner, "codex")["code"]
        run, refused, snapshots = self.world.run, [], []
        attempting = threading.Event()

        def redeem():
            attempting.set()
            try:
                EngineRegistry(self.paths.rooms, self.world).redeem_join_code(code, "laptop")
            except EngineEnded:
                refused.append(True)

        joiner = threading.Thread(target=redeem, daemon=True)

        def run_then_join(cmd):
            if "bootout" in cmd:                            # closing is set; the service is being stopped
                joiner.start()
                self.assertTrue(attempting.wait(5))
                joiner.join(0.3)
                self.assertTrue(joiner.is_alive())
                result = run(cmd)
                snapshots.append(self.reg()._read())
                return result
            return run(cmd)

        self.assertEqual(self.cli(["uninstall"], world=type("W", (), {"run": staticmethod(run_then_join)})), 0)
        joiner.join(5)
        self.assertFalse(joiner.is_alive())
        self.assertEqual(refused, [True])
        snapshot, = snapshots
        self.assertTrue(snapshot["closing"])
        self.assertEqual(len(snapshot["codes"]), 1)       # the code was not spent
        self.assertEqual(len(snapshot["rooms"]), 1)

    def test_a_long_remote_name_keeps_its_whole_name_in_the_id(self):
        base = "Phone via tunnel " + "x" * 70
        a, kind, name_a = connect.parse_app(base + " one")
        b, _, name_b = connect.parse_app(base + " two")
        self.assertEqual(kind, "remote")
        self.assertNotEqual(a, b)
        self.assertLessEqual(len(a), len("remote:") + 60)
        self.assertEqual(connect.parse_app(base + " one")[0], a)
        self.assertEqual(connect.parse_app("Phone via tunnel")[0], "remote:phone-via-tunnel")

    def test_named_remote_room_code_prints_the_full_name_and_redeems(self):
        self.cli(["connect", "claude-code"])
        name = "Phone via tunnel " + "x" * 70 + " one"
        ticket = self.code(name)
        self.assertIn(connect.run_command(["connect", name, "--join", ticket]), self.text())
        self.assertNotIn("connect remote:", self.text())
        home, world, http, kc = self.other_computer()
        wrong = "WRONG@" + ticket.split("@", 1)[1]
        self.assertEqual(self.cli(["connect", name, "--join", wrong], home=home, world=world, http=http, kc=kc), 6)
        self.assertIn(connect.run_command(["engine", "code", name]), self.out[-1])
        self.assertEqual(connect.main(["connect", name, "--join", ticket], home=home, run=world.run,
                                      http=http, keychain=kc, system="darwin", say=self.out.append,
                                      sleep=lambda s: None, uid=501, interactive=False, health_timeout=1), 0)
        self.assertIsNotNone(self.stored(connect.parse_app(name)[0], kc))
        other_name = name + " two"
        self.assertEqual(self.cli(["connect", other_name], home=home, world=world, http=http, kc=kc), 4)
        self.assertIn(connect.run_command(["engine", "code", other_name]), self.out[-1])

    def test_engine_code_needs_the_owner_credential(self):
        self.assertEqual(self.cli(["engine", "code"]), 4)
        self.assertIn("owner credential", self.text())


class Setups(Case):
    """A room is (app, computer, setup): CODEX_HOME / CLAUDE_CONFIG_DIR pick the setup."""
    other_computer, give_https_address, code = Join.other_computer, Join.give_https_address, Join.code

    def work(self):
        return {"CODEX_HOME": os.path.join(self.tmp, "codex-work")}

    def held(self, app, env, kc=None, home=None):
        home = home or self.home
        raw = (kc or self.kc).get(connect.key_name(app, connect.resolve_setup(app, env, home).id))
        return json.loads(raw) if raw else None

    def test_setup_comes_from_the_environment_or_the_default_folder(self):
        default = connect.resolve_setup("codex", {}, self.home)
        self.assertTrue(default.default)
        self.assertEqual(connect.resolve_setup("codex", {"CODEX_HOME": os.path.join(self.home, ".codex")},
                                               self.home).id, default.id)
        work = connect.resolve_setup("codex", self.work(), self.home)
        self.assertFalse(work.default)
        self.assertNotEqual(work.id, default.id)
        self.assertEqual(connect.resolve_setup("claude-code", {"CODEX_HOME": "/elsewhere"}, self.home).id,
                         connect.resolve_setup("claude-code", {}, self.home).id)   # each app reads its own variable
        self.assertNotEqual(connect.resolve_setup("claude-code", {"CLAUDE_CONFIG_DIR": "/elsewhere"}, self.home).id,
                            connect.resolve_setup("claude-code", {}, self.home).id)

    def test_two_setups_of_one_app_get_two_rooms_and_two_keys(self):
        self.assertEqual(self.cli(["connect", "codex", "--agent", "A"]), 0)
        self.assertEqual(self.cli(["connect", "codex", "--agent", "B"], environ=self.work()), 0)
        a, b = self.held("codex", {}), self.held("codex", self.work())
        self.assertNotEqual(a["key"], b["key"])
        self.assertNotEqual(a["room"], b["room"])
        listed = self.reg().list_rooms(self.kc.get("owner"))
        self.assertEqual(sorted(r["app"] for r in listed), ["codex", "codex"])
        self.assertEqual(len({r["setup"] for r in listed}), 2)
        self.assertEqual({r["computer_id"] for r in listed}, {json.loads(_read(self.paths.state))["computer_id"]})
        self.assertIn("codex-work", {r["id"]: r for r in listed}[b["room"]]["name"])
        reg = self.reg()
        self.assertIsNone(reg.identify(a["key"], badge(b, "B")))      # A's key with B's badge: refused
        self.assertIsNone(reg.identify(b["key"], badge(a, "A")))
        self.assertEqual(reg.identify(a["key"], badge(a, "A")).agent, "A")
        self.reg().set_room_private(self.kc.get("owner"), a["room"], True)   # the switch and cancel stay per room
        self.assertFalse(reg.identify(b["key"]).private)
        self.reg().cancel_room_key(self.kc.get("owner"), b["room"])
        self.assertIsNone(reg.identify(b["key"]))
        self.assertTrue(reg.identify(a["key"]).private)

    def test_two_plugins_in_one_setup_share_one_key(self):
        self.cli(["connect", "codex", "--plugin", "antechamber"], environ=self.work())
        first = self.held("codex", self.work())
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium"], environ=self.work()), 0)
        self.assertEqual(self.held("codex", self.work()), first)
        self.assertIsNone(self.held("codex", {}))
        self.assertEqual(len(self.reg().list_rooms(self.kc.get("owner"))), 1)
        entry = json.loads(_read(self.paths.state))["apps"]
        self.assertEqual([e["plugins"] for e in entry.values()], [["antechamber", "scriptorium"]])
        self.assertEqual(self.cli(["disconnect", "codex", "--plugin", "antechamber"], environ=self.work()), 0)
        self.assertEqual(self.held("codex", self.work()), first)           # scriptorium still uses it
        self.assertEqual(self.cli(["disconnect", "codex", "--plugin", "scriptorium"], environ=self.work()), 0)
        self.assertIsNone(self.held("codex", self.work()))

    def test_the_call_record_names_the_badge_accepted_and_holds_no_secret(self):
        self.cli(["connect", "codex", "--agent", "A", "--agent", "B"])
        got, owner = self.held("codex", {}), self.kc.get("owner")
        reg = self.reg()
        reg.identify(got["key"], badge(got, "B"))
        reg.identify(got["key"], badge(got, "A"), lenient=True)
        reg.identify(got["key"], "ak_badge_unknown", lenient=True)          # accepted with no agent
        self.assertIsNone(reg.identify(got["key"], "ak_badge_unknown"))     # refused: not recorded
        calls = reg.list_calls(owner)
        room = reg.list_rooms(owner)[0]
        self.assertEqual([c["agent"] for c in calls[:3]], [None, aid(got, "A"), aid(got, "B")])
        self.assertTrue(all(c["room"] == got["room"] and c["setup"] == room["setup"] for c in calls))
        self.assertTrue(all(set(c) == {"room", "setup", "agent", "at"} for c in calls))
        raw = _read(reg.calls_path)
        for secret in (got["key"], owner, *got["badges"].values()):
            self.assertNotIn(secret, raw)
        self.assertEqual(stat.S_IMODE(os.stat(reg.calls_path).st_mode), 0o600)
        with self.assertRaises(rooms.NotOwner):
            reg.list_calls(got["key"])
        status, body = self.http.get(LOCAL + "/antechamber/rooms/calls", headers={"Authorization": f"Bearer {owner}"})
        self.assertEqual((status, body["calls"][0]["agent"]), (200, None))
        self.assertEqual(self.http.get(LOCAL + "/antechamber/rooms/calls",
                                       headers={"Authorization": f"Bearer {got['key']}"})[0], 403)

    def test_an_existing_room_and_key_migrate_as_the_default_setup(self):
        self.cli(["connect", "codex", "--agent", "A"])
        got, owner = self.held("codex", {}), self.kc.get("owner")
        default = connect.resolve_setup("codex", {}, self.home).id
        # what a computer looked like before setups: no setup on the room, the key under room:codex, the old state
        data = json.loads(_read(self.paths.rooms))
        for r in data["rooms"].values():
            r.pop("setup"), r.pop("default_setup")
        _write(self.paths.rooms, json.dumps(data))
        self.kc.delete(connect.key_name("codex", default))
        self.kc.set("room:codex", json.dumps(got))
        state = json.loads(_read(self.paths.state))
        state["apps"] = {"codex": {"room": got["room"], "plugins": ["antechamber"]}}
        _write(self.paths.state, json.dumps(state))
        self.assertEqual(self.reg().identify(got["key"], badge(got, "A")).agent, "A")   # still works before
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium"]), 0)
        self.assertIsNone(self.kc.get("room:codex"))
        self.assertEqual(self.held("codex", {}), got)                    # same key, now under the setup's name
        listed = self.reg().list_rooms(owner)
        self.assertEqual([(r["id"], r["setup"]) for r in listed], [(got["room"], default)])
        self.assertEqual(self.reg().identify(got["key"], badge(got, "A")).agent, "A")
        self.assertEqual(json.loads(_read(self.paths.state))["apps"]["codex"]["plugins"],
                         ["antechamber", "scriptorium"])
        self.assertEqual(self.cli(["connect", "codex"], environ=self.work()), 0)      # another setup: a new room
        self.assertEqual(len(self.reg().list_rooms(owner)), 2)

    def test_the_shared_key_warning_shows_only_for_two_or_more_agents(self):
        self.cli(["connect", "claude-code"])
        self.assertNotIn(connect.SHARED_KEY, self.text())
        self.cli(["connect", "codex", "--agent", "A"])
        self.assertNotIn(connect.SHARED_KEY, self.text())
        self.cli(["connect", "codex", "--plugin", "scriptorium", "--agent", "B"])    # a second agent on one key
        self.assertEqual(self.text().count(connect.SHARED_KEY), 1)
        self.cli(["connect", "antigravity", "--agent", "C", "--agent", "D"])
        self.assertEqual(self.text().count(connect.SHARED_KEY), 2)
        self.assertIn("they can speak as each other", connect.SHARED_KEY)
        marked = {r["app"]: r["shared_key"] for r in self.reg().list_rooms(self.kc.get("owner"))}
        self.assertEqual(marked, {"claude-code": False, "codex": True, "antigravity": True})

    def test_the_first_app_is_asked_once_about_private_facts(self):
        self.assertEqual(self.setup(answers=["1", "local", "yes"]).connect("claude-code"), 0)
        self.assertEqual(sum("May it see your private facts" in o for o in self.out), 1)
        self.assertTrue(self.reg().identify(self.stored("claude-code")["key"]).private)
        self.out.clear()
        self.assertEqual(self.setup(answers=["", "unused"]).connect("codex"), 0)    # only the agent picker asks
        self.assertFalse(any("May it see your private facts" in o for o in self.out))
        self.assertFalse(self.reg().identify(self.stored("codex")["key"]).private)
        home, world, http, kc = self.other_computer()                               # joined rooms start barred
        self.assertEqual(self.cli(["connect", "codex", "--join", self.code("antigravity")], home=home, world=world,
                                  http=http, kc=kc), 6)          # a code is for one app
        self.assertEqual(self.cli(["connect", "antigravity", "--join", self.code("antigravity")], home=home,
                                  world=world, http=http, kc=kc), 0)
        self.assertFalse(self.reg().identify(self.stored("antigravity", kc)["key"]).private)
        self.assertFalse(any("May it see your private facts" in o for o in self.out))

    def test_without_a_prompt_the_first_app_stays_barred_and_is_told_the_line(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        room = self.stored("claude-code")["room"]
        self.assertFalse(self.reg().identify(self.stored("claude-code")["key"]).private)
        self.assertIn(f"antechamber room private {room} on", self.text())
        self.assertEqual(self.cli(["room", "private", room, "on"]), 0)
        self.assertTrue(self.reg().identify(self.stored("claude-code")["key"]).private)
        self.assertEqual(self.cli(["room", "private", "Claude Code · " + json.loads(_read(self.paths.state))[
            "computer_name"], "off"]), 0)                                         # by its name too
        self.assertFalse(self.reg().identify(self.stored("claude-code")["key"]).private)
        self.assertEqual(self.cli(["room", "private", "room_missing", "on"]), 2)
        self.cli(["connect", "codex"])
        self.assertNotIn(f"room private {self.stored('codex')['room']}", self.text())   # asked once: first app only
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["room", "private", room, "on"], home=home, world=world, http=http, kc=kc), 4)

    def test_join_sets_kind_and_computer_id_itself(self):
        self.cli(["connect", "claude-code"])
        self.give_https_address()
        host = json.loads(_read(self.paths.rooms))["computer_id"]
        owner = self.kc.get("owner")
        code = self.reg().make_join_code(owner, "codex")["code"]
        status, body = self.http.post(DESK + "/antechamber/rooms/join", {
            "code": code, "app": "codex", "computer_id": host, "kind": "remote", "computer_name": "Laptop"})
        self.assertEqual(status, 200)
        self.assertEqual(body["room"]["kind"], "local")
        self.assertNotEqual(body["room"]["computer_id"], host)
        self.assertFalse(body["room"]["this_computer"])
        # the laptop's second app (another setup of codex) joins with the key it holds: same computer, new room
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world,
                                  http=http, kc=kc), 0)
        self.assertEqual(self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world,
                                  http=http, kc=kc, environ=self.work()), 0)
        first, second = self.held("codex", {}, kc, home), self.held("codex", self.work(), kc, home)
        by_id = {r["id"]: r for r in self.reg().list_rooms(owner)}
        self.assertNotEqual(first["room"], second["room"])
        self.assertEqual(by_id[first["room"]]["computer_id"], by_id[second["room"]]["computer_id"])
        self.assertNotIn(by_id[first["room"]]["computer_id"], (host, body["room"]["computer_id"]))
        self.assertEqual(self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world,
                                  http=http, kc=kc), 0)                       # its key is valid: code unused
        self.assertIn("the code was not used", self.text())

    def test_uninstall_on_a_joined_computer_leaves_first_and_removes_every_setup_key(self):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc)
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc,
                 environ=self.work())
        keys = [self.held("codex", {}, kc, home)["key"], self.held("codex", self.work(), kc, home)["key"]]
        self.world.running = False                                  # the engine is down: nothing is removed
        self.assertEqual(self.cli(["uninstall"], home=home, world=world, http=http, kc=kc), 5)
        self.assertIn("could not leave it", self.text())
        self.assertEqual(len([n for n in kc.data if n.startswith("room:")]), 2)
        self.world.running = True
        self.out.clear()
        self.assertEqual(self.cli(["uninstall"], home=home, world=world, http=http, kc=kc), 0)
        self.assertEqual(self.text().count(f"Left the engine at {DESK}"), 2)
        for key in keys:
            self.assertIsNone(self.reg().identify(key))
        self.assertEqual([r["app"] for r in self.reg().list_rooms(self.kc.get("owner"))], ["claude-code"])
        self.assertEqual(kc.data, {})
        self.assertTrue(self.world.running)                         # the host keeps its own room and service

    def test_a_joined_room_from_before_setups_is_bound_in_the_engine(self):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc)
        default = connect.resolve_setup("codex", {}, home).id
        got = self.held("codex", {}, kc, home)
        data = json.loads(_read(self.paths.rooms))                  # the engine as it was before setups
        data["rooms"][got["room"]].pop("setup"), data["rooms"][got["room"]].pop("default_setup")
        _write(self.paths.rooms, json.dumps(data))
        kc.delete(connect.key_name("codex", default))
        kc.set("room:codex", json.dumps(got))
        self.assertEqual(self.cli(["connect", "codex", "--plugin", "scriptorium"], home=home, world=world,
                                  http=http, kc=kc), 0)
        self.assertEqual(self.held("codex", {}, kc, home), got)
        owner = self.kc.get("owner")
        room = {r["id"]: r for r in self.reg().list_rooms(owner)}[got["room"]]
        self.assertEqual(room["setup"], default)
        self.reg().identify(got["key"])
        self.assertEqual(self.reg().list_calls(owner)[0]["setup"], default)

    def test_a_cancelled_key_never_splits_a_computer_across_two_ids(self):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc)
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc,
                 environ=self.work())
        owner = self.kc.get("owner")
        first, second = self.held("codex", {}, kc, home), self.held("codex", self.work(), kc, home)
        self.reg().cancel_room_key(owner, first["room"])          # the first key held here is now refused
        third = {"CODEX_HOME": os.path.join(self.tmp, "codex-third")}
        self.assertEqual(self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world,
                                  http=http, kc=kc, environ=third), 0)
        by_id = {r["id"]: r for r in self.reg().list_rooms(owner)}
        self.assertEqual(by_id[self.held("codex", third, kc, home)["room"]]["computer_id"],
                         by_id[second["room"]]["computer_id"])

    def test_only_the_run_that_makes_the_owner_credential_asks_about_private_facts(self):
        ASK = "May it see your private facts"
        self.assertEqual(self.setup(answers=["1", "local", "no"]).connect("claude-code"), 0)
        self.assertEqual(sum(ASK in o for o in self.out), 1)
        first = self.stored("claude-code")["room"]
        self.assertFalse(self.reg().identify(self.stored("claude-code")["key"]).private)
        before = {k: v for k, v in json.loads(_read(self.paths.rooms)).items() if k not in ("rooms", "badges")}
        self.out.clear()
        owner = self.kc.get("owner")
        self.assertEqual(self.setup(answers=["", "yes", "yes"]).connect("codex"), 0)      # a later app
        self.reg().cancel_room_key(owner, self.stored("codex")["room"])                # a cancel
        self.assertEqual(self.setup(answers=["yes", "yes"]).connect("claude-code"), 0)  # a reconnect
        self.assertEqual(self.setup(answers=["yes", "yes"]).connect("claude-code", plugin="scriptorium"), 0)
        self.assertFalse(any(ASK in o for o in self.out))
        self.assertFalse(self.reg().identify(self.stored("claude-code")["key"]).private)
        self.assertEqual(self.stored("claude-code")["room"], first)
        after = {k: v for k, v in json.loads(_read(self.paths.rooms)).items() if k not in ("rooms", "badges")}
        self.assertNotIn("first_private_asked", after)
        self.assertEqual(set(after) - set(before), set())                  # nothing recorded about the question

    def test_a_later_room_cancelled_never_affects_the_first_question(self):
        self.assertEqual(self.setup(answers=["1", "local", "yes"]).connect("claude-code"), 0)
        self.assertEqual(self.setup(answers=["", "yes"]).connect("codex"), 0)
        self.reg().cancel_room_key(self.kc.get("owner"), self.stored("codex")["room"])
        self.assertTrue(self.reg().identify(self.stored("claude-code")["key"]).private)

    def test_a_reconnect_keeps_private_access_on_and_says_so(self):
        self.assertEqual(self.setup(answers=["1", "local", "yes"]).connect("claude-code"), 0)
        room = self.stored("claude-code")["room"]
        self.out.clear()
        self.assertEqual(self.setup(answers=["no", "no"]).connect("claude-code", plugin="scriptorium"), 0)
        self.assertTrue(self.reg().identify(self.stored("claude-code")["key"]).private)
        self.assertIn("It can see your private facts", self.text())
        self.assertIn(f"antechamber room private {room} off", self.text())
        self.assertNotIn("can't see your private facts", self.text())
        self.cli(["room", "private", room, "off"])
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertIn("can't see your private facts until you switch it on", self.text())

    def test_a_lost_key_replaced_keeps_private_access_on_and_says_so(self):
        self.assertEqual(self.setup(answers=["1", "local", "yes"]).connect("claude-code"), 0)
        room = self.stored("claude-code")["room"]
        self.kc.delete(kn("claude-code", self.home))                   # the key was lost from the keychain
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0)
        self.assertEqual(self.stored("claude-code")["room"], room)
        self.assertTrue(self.reg().identify(self.stored("claude-code")["key"]).private)
        self.assertIn(f"It can see your private facts. To switch that off: {connect.run_command(['room', 'private', room, 'off'])}",
                      self.text())
        self.assertNotIn("can't see your private facts", self.text())

    def test_a_joined_reconnect_reports_the_private_switch_as_it_is(self):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc)
        room = self.stored("codex", kc)["room"]
        for on in (False, True):
            self.cli(["room", "private", room, "on" if on else "off"])
            for args in (["connect", "codex"], ["connect", "codex", "--join", self.code("codex")]):
                self.out.clear()
                self.assertEqual(self.cli(args, home=home, world=world, http=http, kc=kc), 0)
                if on:
                    self.assertIn(f"It can see your private facts. To switch that off: "
                                  f"{connect.run_command(['room', 'private', room, 'off'])}", self.text())
                    self.assertNotIn("can't see your private facts", self.text())
                else:
                    self.assertIn(f"{connect.PRIVATE_OFF} To switch it on: "
                                  f"{connect.run_command(['room', 'private', room, 'on'])}", self.text())

    def test_the_already_connected_join_shows_the_shared_key_warning(self):
        self.cli(["connect", "claude-code"])
        self.cli(["connect", "antigravity", "--new-agent", "A", "--new-agent", "B"])
        if "public_url" not in _read(self.paths.settings):
            self.give_https_address()
        self.assertEqual(self.cli(["engine", "code", "codex", "--agents", "A", "--agents", "B"]), 0)
        code = re.search(r"Join code for .*: (\S+)", self.text()).group(1)
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 0)
        self.assertGreaterEqual(len(self.stored("codex", kc)["agents"]), 2)
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world,
                                  http=http, kc=kc), 0)
        self.assertIn("the code was not used", self.text())
        self.assertIn(connect.SHARED_KEY, self.text())

    def test_full_uninstall_leaves_no_call_history(self):
        self.cli(["connect", "claude-code"])
        reg = self.reg()
        reg.identify(self.stored("claude-code")["key"])
        self.assertTrue(os.path.exists(reg.calls_path))
        self.assertEqual(self.cli(["uninstall"]), 0)
        self.assertFalse(os.path.exists(reg.calls_path))

    def test_a_room_key_binds_its_room_only_to_a_real_unused_setup_id(self):
        self.cli(["connect", "claude-code"])
        home, world, http, kc = self.other_computer()
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc)
        self.cli(["connect", "codex", "--join", self.code("codex")], home=home, world=world, http=http, kc=kc,
                 environ=self.work())
        default = connect.resolve_setup("codex", {}, home).id
        work = connect.resolve_setup("codex", self.work(), home).id
        first, second = self.held("codex", {}, kc, home), self.held("codex", self.work(), kc, home)
        data = json.loads(_read(self.paths.rooms))                  # the first room is from before setups
        data["rooms"][first["room"]].pop("setup"), data["rooms"][first["room"]].pop("default_setup")
        _write(self.paths.rooms, json.dumps(data))
        auth = {"Authorization": f"Bearer {first['key']}"}
        for bad in (first["key"], "setup_" + "x" * 16, "setup_" + "a" * 17, "anything printable", work):
            status, _ = self.http.post(LOCAL + "/antechamber/rooms/setup", {"setup": bad}, headers=auth)
            self.assertEqual(status, 400, bad)                     # a secret, not a hash, or another room's setup
        owner = self.kc.get("owner")
        with self.assertRaises(ValueError):
            self.reg().adopt_setup(owner, first["room"], work)
        room = {r["id"]: r for r in self.reg().list_rooms(owner)}[first["room"]]
        self.assertEqual(room["setup"], "")
        self.reg().identify(first["key"])
        self.assertNotIn(first["key"], _read(self.reg().calls_path))
        status, _ = self.http.post(LOCAL + "/antechamber/rooms/setup", {"setup": default}, headers=auth)
        self.assertEqual(status, 200)
        room = {r["id"]: r for r in self.reg().list_rooms(owner)}[first["room"]]
        self.assertEqual(room["setup"], default)
        self.assertNotEqual(second["room"], first["room"])

    def test_a_call_waits_for_the_trim_and_every_kept_record_can_be_paged(self):
        self.cli(["connect", "codex"])
        got, owner = self.held("codex", {}), self.kc.get("owner")
        reg = self.reg()
        with reg._calls_locked():                                   # a trim in progress: the append waits for it
            t = threading.Thread(target=reg.identify, args=(got["key"],))
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive())
            self.assertEqual(reg._calls(), [])
        t.join()
        self.assertEqual(len(reg._calls()), 1)
        for _ in range(249):
            reg.identify(got["key"])
        auth = {"Authorization": f"Bearer {owner}"}
        status, page = self.http.get(LOCAL + "/antechamber/rooms/calls", headers=auth)
        self.assertEqual((status, len(page["calls"]), page["total"], page["more"]), (200, 200, 250, True))
        status, rest = self.http.get(LOCAL + "/antechamber/rooms/calls?offset=200&limit=100", headers=auth)
        self.assertEqual((status, len(rest["calls"]), rest["more"]), (200, 50, False))
        self.assertEqual(page["calls"] + rest["calls"], reg._calls()[::-1])


class Removal(Case):
    def test_disconnect_keeps_key_while_another_plugin_uses_it(self):
        self.cli(["connect", "claude-code", "--plugin", "antechamber"])
        self.cli(["connect", "claude-code", "--plugin", "scriptorium"])
        key = self.stored("claude-code")["key"]
        self.assertEqual(self.cli(["disconnect", "claude-code", "--plugin", "scriptorium"]), 0)
        self.assertEqual(self.stored("claude-code")["key"], key)
        self.assertIsNotNone(self.reg().identify(key))
        self.assertIn("keeps its key", self.text())

    def test_disconnect_last_plugin_revokes_key_and_last_key_removes_service(self):
        self.cli(["connect", "claude-code"])
        self.cli(["connect", "codex"])
        plist = os.path.join(self.home, "Library", "LaunchAgents", connect.LABEL + ".plist")
        cc, cx = self.stored("claude-code")["key"], self.stored("codex")["key"]
        self.assertEqual(self.cli(["disconnect", "claude-code", "--plugin", "antechamber"]), 0)
        self.assertIsNone(self.reg().identify(cc))
        self.assertIsNone(self.kc.get(kn("claude-code", self.home)))
        self.assertTrue(os.path.exists(plist))                 # codex still holds a key
        self.assertIsNotNone(self.reg().identify(cx))
        self.assertEqual(self.cli(["disconnect", "codex"]), 0)
        self.assertFalse(os.path.exists(plist))
        self.assertTrue(any("bootout" in c for c in self.world.cmds))
        self.assertFalse(self.world.running)
        self.assertIn("last key", self.text())

    def test_reconnect_after_disconnect_starts_without_private_access(self):
        self.cli(["connect", "claude-code"])
        self.cli(["connect", "codex"])
        owner = self.kc.get("owner")
        rid = self.stored("codex")["room"]
        self.reg().set_room_private(owner, rid, True)
        self.cli(["disconnect", "codex"])
        self.cli(["connect", "codex"])
        new = self.stored("codex")
        self.assertNotEqual(new["room"], rid)
        self.assertFalse(self.reg().identify(new["key"]).private)

    def test_cancel_then_reconnect_rebinds_same_agent_and_keeps_notes_and_journal_readable(self):
        import adapters
        import antechamber_recall as recall
        import mcp_http

        # 1. Connect claude-code on this setup with owner agent Tamsin
        self.assertEqual(self.cli(["connect", "claude-code", "--agent", "Tamsin"]), 0)
        owner = self.kc.get("owner")
        old = self.stored("claude-code")
        tamsin_id = aid(old, "Tamsin")
        old_key, old_badge = old["key"], old["badges"][tamsin_id]
        setup_id = connect.resolve_setup("claude-code", {}, self.home).id

        # 2. Set up real notes (shared + siloed session) and Tamsin's journal under pen/tamsin/
        notes_dir = os.path.join(self.tmp, "vault-notes")
        pen_dir = os.path.join(self.tmp, "pen")
        os.makedirs(notes_dir, exist_ok=True)
        os.makedirs(os.path.join(pen_dir, "tamsin"), exist_ok=True)
        os.makedirs(os.path.join(pen_dir, "other"), exist_ok=True)
        reg = self.reg()
        # Claim a live session with Tamsin's first badge before writing & indexing the session note
        old_caller = reg.identify(old_key, old_badge)
        reg.claim_session(old_caller, "sess-tamsin", setup_id, held=lambda sid: False)
        _write(os.path.join(notes_dir, "shared.md"),
               "Tamsin shared note: the silver astrolabe sits on the cedar bench.\n")
        _write(os.path.join(notes_dir, "tamsin-session.md"),
               f"---\nsession: sess-tamsin\nroom: {old['room']}\nsetup: {setup_id}\n---\n\n"
               "Tamsin session note: the cobalt astrolabe blueprint was revised today.\n")
        _write(os.path.join(pen_dir, "tamsin", "2026-12-08.md"),
               "Tamsin journal: the amber lantern burned late by the harbour window.\n")
        _write(os.path.join(pen_dir, "other", "2026-12-08.md"),
               "Other journal: the crimson compass stays locked away.\n")
        other_room = reg.enrol(owner, "codex", "other-pc", "Other Mac", agents=["Other"])
        other_id = next(a["id"] for a in other_room["agents"] if a["name"] == "Other")
        _write(os.path.join(pen_dir, ".agents.json"),
               json.dumps({"agents": {tamsin_id: "tamsin", other_id: "other"}}))

        cfg = {
            "_config_dir": self.tmp,
            "index": {"dir": os.path.join(self.tmp, "idx")},
            "adapters": {
                "notes": [
                    {"id": "notes", "folder": notes_dir},
                    {"id": "journal", "folder": pen_dir},
                ]
            },
        }

        def mcp_call(key, tool, badge_val=None, **arguments):
            raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": tool, "arguments": arguments}}).encode()
            headers = {"Authorization": f"Bearer {key}", "Content-Length": str(len(raw))}
            if badge_val:
                headers["X-Antechamber-Badge"] = badge_val
            out = []
            h = types.SimpleNamespace(remote_identity=None, rfile=io.BytesIO(raw), headers=headers,
                                      _send=lambda code, obj: out.append((code, obj)))
            mcp_http.route_mcp(h)
            return out[0]

        with patch.dict(recall.SHELVES, clear=True), \
                patch.dict(recall.KINDS), \
                patch.object(recall, "PUBLIC_SHELVES", []), \
                patch.dict(mcp_http.C._d, {"adapters": cfg["adapters"], "mcp": {}, "remote": {},
                                           "rooms": {"path": self.paths.rooms}}), \
                patch.object(rooms, "default", lambda: self.reg()), \
                patch.object(rooms.Registry, "_sealed_coin", return_value=3):
            self.assertEqual(adapters.check_config(cfg), [])
            recall.load_configured(specs=[], cfg=cfg)
            refreshed = adapters.refresh_all(recall.PUBLIC_SHELVES)
            self.assertTrue(all("error" not in r for r in refreshed.values()), refreshed)

            # Before cancel: Tamsin reads shared note, siloed session note, and Tamsin's journal
            code, resp = mcp_call(old_key, "search_store", old_badge, store="notes", query="silver astrolabe")
            self.assertEqual(code, 200)
            self.assertIn("silver astrolabe", resp["result"]["content"][0]["text"])
            code, resp = mcp_call(old_key, "search_store", old_badge, store="journal", query="amber lantern")
            self.assertEqual(code, 200)
            self.assertIn("amber lantern", resp["result"]["content"][0]["text"])

            # 3. Owner cancels the room's key
            reg.cancel_room_key(owner, old["room"])
            self.assertIsNone(reg.identify(old_key))
            self.assertIsNone(reg.identify(old_key, old_badge))
            self.assertEqual(mcp_call(old_key, "search_store", old_badge, store="notes", query="silver astrolabe")[0], 401)
            self.assertEqual(mcp_call(old_key, "search_store", old_badge, store="journal", query="amber lantern")[0], 401)

            # 4. Interactive connect on the same setup offers Tamsin by name and re-binds the SAME agent id
            self.out.clear()

            def pick_tamsin(prompt):
                self.out.append(prompt)
                found = re.search(
                    r"^\s*(\d+)\s+Tamsin\s+\(" + re.escape(tamsin_id) + r", in no app now\)", prompt, re.M
                )
                self.assertIsNotNone(found, prompt)
                return found.group(1)

            s = connect.Setup(self.home, run=self.world.run, http=self.http, keychain=self.kc,
                              system="darwin", ask=pick_tamsin, say=self.out.append, sleep=lambda sec: None,
                              uid=501, interactive=True, health_timeout=1, environ={})
            self.assertEqual(s.connect("claude-code"), 0)
            prompt_out = self.text()
            self.assertIn(f"Tamsin  ({tamsin_id}, in no app now)", prompt_out)
            reconnected = self.stored("claude-code")
            self.assertNotEqual(reconnected["room"], old["room"])
            self.assertNotEqual(reconnected["key"], old_key)
            self.assertEqual(aid(reconnected, "Tamsin"), tamsin_id)
            new_key, new_badge = reconnected["key"], reconnected["badges"][tamsin_id]
            self.assertNotEqual(new_badge, old_badge)
            caller = reg.identify(new_key, new_badge)
            self.assertEqual((caller.agent_id, caller.agent, caller.private), (tamsin_id, "Tamsin", False))

            # 5. Old key & old badge stay refused; new key + new badge reads notes (shared & siloed) and journal
            self.assertEqual(mcp_call(old_key, "recall", old_badge, query="silver astrolabe")[0], 401)
            self.assertEqual(mcp_call(old_key, "recall", None, query="silver astrolabe")[0], 401)
            self.assertEqual(mcp_call(new_key, "recall", old_badge, query="amber lantern")[0], 401)

            code, resp = mcp_call(new_key, "search_store", new_badge, store="notes", query="silver astrolabe")
            self.assertEqual(code, 200)
            self.assertIn("silver astrolabe", resp["result"]["content"][0]["text"])

            # Even when the notes shelf is siloed, Tamsin's claimed session note stays readable
            reg.set_shelf_siloed(owner, "notes", True, recall.SHELVES.values())
            code, resp = mcp_call(new_key, "search_store", new_badge, store="notes", query="cobalt astrolabe")
            self.assertEqual(code, 200)
            self.assertIn("cobalt astrolabe", resp["result"]["content"][0]["text"])

            code, resp = mcp_call(new_key, "search_store", new_badge, store="journal", query="amber lantern")
            self.assertEqual(code, 200)
            journal_hit = resp["result"]["content"][0]["text"]
            self.assertIn("amber lantern", journal_hit)
            # Open the journal item in full too, and verify another agent's journal stays blocked
            m = re.search(r"\| id: ([^\]]+)\]", journal_hit)
            self.assertIsNotNone(m, journal_hit)
            code, resp = mcp_call(new_key, "open_item", new_badge, store="journal", id=m.group(1))
            self.assertEqual(code, 200)
            self.assertIn("amber lantern", resp["result"]["content"][0]["text"])
            code, resp = mcp_call(new_key, "search_store", new_badge, store="journal", query="crimson compass")
            self.assertEqual(code, 200)
            self.assertTrue(resp["result"]["content"][0]["text"].startswith("No matches for:"))
            self.assertNotIn("stays locked away", resp["result"]["content"][0]["text"])

            # Non-interactive reconnect by --agent Tamsin after a second cancel also re-binds the SAME agent id
            reg.cancel_room_key(owner, reconnected["room"])
            self.assertEqual(self.cli(["connect", "claude-code", "--agent", "Tamsin"]), 0)
            again = self.stored("claude-code")
            self.assertEqual(aid(again, "Tamsin"), tamsin_id)
            self.assertEqual(mcp_call(new_key, "recall", new_badge, query="amber lantern")[0], 401)
            code, resp = mcp_call(again["key"], "search_store", again["badges"][tamsin_id],
                                  store="journal", query="amber lantern")
            self.assertEqual(code, 200)
            self.assertIn("amber lantern", resp["result"]["content"][0]["text"])

    def test_uninstall_keeps_notes_and_says_where(self):
        self.cli(["connect", "claude-code"])
        note = os.path.join(self.paths.notes, "a.md")
        _write(note, "keep me")
        self.assertEqual(self.cli(["uninstall"]), 0)
        self.assertTrue(os.path.exists(note))
        text = self.text()
        self.assertIn(self.paths.notes, text)
        self.assertIn("--delete-notes", text)
        self.assertIn("Reset:", text)
        for word in ("agents", "shelf switches", "grants"):
            self.assertIn(word, text)
        for word in ("notes", "journals"):
            self.assertIn(word, text)
        for p in (self.paths.settings, self.paths.rooms, self.paths.state,
                  os.path.join(self.home, "Library", "LaunchAgents", connect.LABEL + ".plist")):
            self.assertFalse(os.path.exists(p), p)
        self.assertEqual(self.kc.data, {})
        self.assertFalse(self.world.running)

    def test_delete_notes_needs_confirmation_then_removes_them(self):
        self.cli(["connect", "claude-code"])
        note = os.path.join(self.paths.notes, "a.md")
        _write(note, "x")
        self.assertEqual(self.cli(["uninstall", "--delete-notes"]), 1)
        self.assertTrue(os.path.exists(note))
        self.assertTrue(os.path.exists(self.paths.settings))   # refused before anything was removed
        self.assertEqual(self.cli(["uninstall", "--delete-notes", "--yes"]), 0)
        self.assertFalse(os.path.exists(self.paths.notes))

    def test_interactive_delete_notes_asks_to_type_delete(self):
        self.cli(["connect", "claude-code"])
        self.assertEqual(connect.main(["uninstall", "--delete-notes"], home=self.home, run=self.world.run,
                                      http=self.http, keychain=self.kc, system="darwin", ask=lambda p: "no",
                                      say=self.out.append, interactive=True), 1)
        self.assertTrue(os.path.isdir(self.paths.notes))
        self.assertEqual(connect.main(["uninstall", "--delete-notes"], home=self.home, run=self.world.run,
                                      http=self.http, keychain=self.kc, system="darwin", ask=lambda p: "delete",
                                      say=self.out.append, interactive=True), 0)
        self.assertFalse(os.path.exists(self.paths.notes))


class LastRoomShutdown(Case):
    def test_a_room_registered_after_the_last_one_left_keeps_the_service(self):
        self.cli(["connect", "claude-code"])
        plist = os.path.join(self.home, "Library", "LaunchAgents", connect.LABEL + ".plist")
        removed = lambda: connect.remove_own_service_if_unused(self.home, run=self.world.run, system="darwin",
                                                               sleep=lambda s: None)
        self.assertFalse(removed())                             # a key remains: nothing is stopped
        self.assertTrue(os.path.exists(plist))
        self.assertTrue(self.world.running)
        self.cli(["disconnect", "claude-code"])                 # last key: removed here
        self.assertFalse(os.path.exists(plist))
        self.cli(["connect", "codex"])                          # a new room: the service comes back
        self.assertTrue(removed() is False and os.path.exists(plist) and self.world.running)

    def test_the_check_waits_for_a_connect_in_progress(self):
        self.cli(["connect", "claude-code"])
        owner = self.kc.get("owner")
        self.reg().cancel_room_key(owner, self.stored("claude-code")["room"])     # zero rooms left
        result = []
        setup = self.setup()
        with setup._locked():
            t = threading.Thread(target=lambda: result.append(connect.remove_own_service_if_unused(
                self.home, run=self.world.run, system="darwin", sleep=lambda s: None)), daemon=True)
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive())                       # blocked on connect's lock
            self.reg().enrol(owner, "codex", "c1", "desk")      # a room registered meanwhile
        t.join(5)
        self.assertEqual(result, [False])
        self.assertTrue(self.world.running)

    def test_a_join_waits_for_shutdown_and_can_join_if_the_engine_survives(self):
        self.cli(["connect", "claude-code"])
        owner = self.kc.get("owner")
        code = self.reg().make_join_code(owner, "codex")["code"]
        self.reg().cancel_room_key(owner, self.stored("claude-code")["room"])     # zero rooms left
        holding, release, joined = threading.Event(), threading.Event(), []

        def hold(seconds):
            holding.set()
            self.assertTrue(release.wait(5))

        def redeem():
            joined.append(self.reg().redeem_join_code(code, "laptop"))

        stopper = threading.Thread(target=lambda: connect.remove_own_service_if_unused(
            self.home, run=lambda cmd: 127, system="darwin", sleep=hold), daemon=True)
        stopper.start()
        self.assertTrue(holding.wait(5))
        self.assertTrue(self.reg()._read()["closing"])
        joiner = threading.Thread(target=redeem, daemon=True)
        joiner.start()
        joiner.join(0.3)
        self.assertTrue(joiner.is_alive())      # the join waits: no key is handed out by an engine going away
        release.set()
        stopper.join(5)
        joiner.join(5)
        self.assertFalse(stopper.is_alive() or joiner.is_alive())
        self.assertEqual(len(joined), 1)
        self.assertNotIn("closing", self.reg()._read())
        self.assertEqual(self.reg()._read()["codes"], [])
        self.assertEqual(self.cli(["connect", "antigravity"]), 0)


class Redirects(unittest.TestCase):
    """The real HTTP client never carries a key or code through a redirect."""

    def serve(self, handler):
        import http.server
        srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def test_credentials_are_not_sent_on_a_redirect(self):
        import http.server
        seen = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
            do_POST = do_GET

            def log_message(self, *a):
                pass

        target = self.serve(Target)

        class Bounce(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", target + "/stolen")
                self.end_headers()
            do_POST = do_GET

            def log_message(self, *a):
                pass

        bounce = self.serve(Bounce)
        http_ = connect.Http()
        status, _ = http_.get(bounce + "/antechamber/rooms/me", headers={"Authorization": "Bearer ak_room_x"})
        self.assertEqual(status, 302)
        status, _ = http_.post(bounce + "/antechamber/rooms/join", {"code": "ABC"})
        self.assertEqual(status, 302)
        self.assertEqual(seen, [])

    def test_redirect_rules(self):
        import urllib.request
        h = connect._NoUnsafeRedirect()
        with_key = urllib.request.Request("https://desk.example/x", headers={"Authorization": "Bearer k"})
        self.assertIsNone(h.redirect_request(with_key, None, 302, "", {}, "https://desk.example/y"))
        plain = urllib.request.Request("https://desk.example/x")
        self.assertIsNone(h.redirect_request(plain, None, 302, "", {}, "http://other.example/y"))
        self.assertIsNotNone(h.redirect_request(plain, None, 302, "", {}, "https://desk.example/y"))



class MacKeychainMissingStopsInText(unittest.TestCase):
    """A missing login keychain on macOS stops before any write, so macOS never shows its Reset To Defaults box."""

    mac_kr = mock.Mock(get_keyring=lambda: type("Keyring", (), {"__module__": "keyring.backends.macOS"})())

    def _run(self, default_out, rc, exists=True):
        def fake_run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, rc, default_out, "")
        with mock.patch.object(connect.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(connect.os.path, "exists", return_value=exists):
            connect.Keychain(system="darwin")._mac_keychain_present(self.mac_kr)

    def test_missing_default_keychain_stops(self):
        with self.assertRaises(connect.KeychainUnavailable):
            self._run("", 0)

    def test_failed_security_call_stops(self):
        with self.assertRaises(connect.KeychainUnavailable):
            self._run('    "/Users/x/Library/Keychains/login.keychain-db"\n', 50)

    def test_other_keyring_backend_is_not_checked(self):
        other = mock.Mock(get_keyring=lambda: type("Keyring", (), {"__module__": "keyrings.alt.file"})())
        with mock.patch.object(connect.subprocess, "run") as run:
            connect.Keychain(system="darwin")._mac_keychain_present(other)
        run.assert_not_called()

    def test_set_stops_before_writing(self):
        kc = connect.Keychain(system="darwin")
        fake_kr = mock.Mock()
        with mock.patch.object(kc, "_kr", return_value=fake_kr), \
                mock.patch.object(kc, "_mac_keychain_present", side_effect=connect.KeychainUnavailable("x", 3)):
            with self.assertRaises(connect.KeychainUnavailable):
                kc.set("room:x", "v")
        fake_kr.set_password.assert_not_called()

    def test_keychain_file_gone_stops(self):
        with self.assertRaises(connect.KeychainUnavailable):
            self._run('    "/Users/x/Library/Keychains/login.keychain-db"\n', 0, exists=False)

    def test_present_keychain_passes(self):
        self._run('    "/Users/x/Library/Keychains/login.keychain-db"\n', 0)

    def test_check_stops_before_any_keyring_write(self):
        kc = connect.Keychain(system="darwin")
        fake_kr = mock.Mock()
        with mock.patch.object(kc, "_kr", return_value=fake_kr), \
                mock.patch.object(kc, "_mac_keychain_present", side_effect=connect.KeychainUnavailable("x", 3)):
            with self.assertRaises(connect.KeychainUnavailable):
                kc.check()
        fake_kr.set_password.assert_not_called()


class ServiceRewriteAndIndexing(Case):
    def test_missing_program_and_changed_version_rewrite_service_unchanged_does_not(self):
        # First install writes the current service file
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        svc = connect.Launchd(self.paths, self.world.run, 501)
        self.assertEqual(self.world.installs, 1)
        self.assertEqual(self.world.restarts, 0)
        def read_bytes(path):
            with open(path, "rb") as f:
                return f.read()

        before_plist = read_bytes(svc.file)

        # Unchanged service + running engine: neither rewrites nor restarts
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex"]), 0, self.text())
        self.assertEqual((self.world.installs, self.world.restarts), (1, 0))
        self.assertEqual(read_bytes(svc.file), before_plist)

        # Unchanged service + dead engine: restarts via kickstart without rewriting
        self.world.running = False
        self.assertEqual(self.cli(["connect", "antigravity"]), 0, self.text())
        self.assertEqual((self.world.installs, self.world.restarts), (1, 1))
        self.assertEqual(read_bytes(svc.file), before_plist)

        # Missing program (simulates uv cache clean) + dead engine: rewrites service file and restarts
        svc.install(["/nonexistent/uvx-cache/python", "/nonexistent/uvx-cache/recall_service.py"],
                    {"ANTECHAMBER_CONFIG": self.paths.settings, "ANTECHAMBER_VERSION": connect.package_version()})
        self.world.running = False
        installs_before = self.world.installs
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertEqual(self.world.installs, installs_before + 1)
        cur = svc.read()
        self.assertEqual(cur["program"], connect.service_program(self.paths)[0])
        self.assertEqual(cur["env"]["ANTECHAMBER_VERSION"], connect.package_version())

        # Changed version (even while engine is running): rewrites service file and restarts
        prog, env = connect.service_program(self.paths, version="0.0.1")
        svc.install(prog, env)
        self.world.running = True
        installs_before = self.world.installs
        self.assertEqual(self.cli(["connect", "codex"]), 0, self.text())
        self.assertEqual(self.world.installs, installs_before + 1)
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_VERSION"], connect.package_version())

    def test_linux_systemd_service_rewrites_on_changed_version_and_does_not_when_unchanged(self):
        self.assertEqual(self.cli(["connect", "claude-code"], system="linux"), 0, self.text())
        svc = connect.Systemd(self.paths, self.world.run)
        self.assertEqual((self.world.installs, self.world.restarts), (1, 0))
        before_unit = _read(svc.file)

        # Unchanged: no rewrite, no restart
        self.assertEqual(self.cli(["connect", "codex"], system="linux"), 0, self.text())
        self.assertEqual((self.world.installs, self.world.restarts), (1, 0))
        self.assertEqual(_read(svc.file), before_unit)

        # Changed version: rewrites and restarts systemd service
        prog, env = connect.service_program(self.paths, version="0.0.1")
        svc.install(prog, env)
        installs_before, restarts_before = self.world.installs, self.world.restarts
        self.assertEqual(self.cli(["connect", "codex"], system="linux"), 0, self.text())
        self.assertEqual(self.world.installs, installs_before + 1)
        self.assertEqual(self.world.restarts, restarts_before + 1)
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_VERSION"], connect.package_version())

    def test_connect_never_restarts_an_indexing_engine_and_registers_immediately(self):
        # First connect while engine answers indexing=True, ok=False: registers immediately, no restart
        self.world.healthy = False
        self.world.indexing = True
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertEqual((self.world.installs, self.world.restarts), (1, 0))
        self.assertIsNotNone(self.stored("claude-code"))
        self.assertIn("indexing", self.text().lower())

        # Second connect on the still-indexing engine: registers immediately, never restarts
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex"]), 0, self.text())
        self.assertEqual((self.world.installs, self.world.restarts), (1, 0))
        self.assertIsNotNone(self.stored("codex"))
        self.assertNotIn("restarting", self.text().lower())

    def test_never_downgrades_newer_or_equal_different_path_and_rewrites_older_or_missing(self):
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        svc = connect.Launchd(self.paths, self.world.run, 501)

        def read_bytes(path):
            with open(path, "rb") as f:
                return f.read()

        # Newer installed version (9.9.9) with existing program files: left alone, logs once that this plugin is older
        prog_new, env_new = connect.service_program(self.paths, version="9.9.9")
        svc.install(prog_new, env_new)
        newer_plist = read_bytes(svc.file)
        installs_before = self.world.installs
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex"]), 0, self.text())
        self.assertEqual(self.world.installs, installs_before)
        self.assertEqual(read_bytes(svc.file), newer_plist)
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_VERSION"], "9.9.9")
        self.assertEqual(self.text().count("newer than this plugin"), 1)

        # Equal version at a DIFFERENT existing path: left alone, no rewrite, no older-plugin note
        other_dir = os.path.join(self.tmp, "other-uvx-env")
        os.makedirs(other_dir)
        other_py = os.path.join(other_dir, "python")
        other_srv = os.path.join(other_dir, "recall_service.py")
        _write(other_py, "")
        _write(other_srv, "")
        prog_eq, env_eq = connect.service_program(self.paths, executable=other_py, engine_dir=other_dir,
                                                  version=connect.package_version())
        svc.install(prog_eq, env_eq)
        eq_plist = read_bytes(svc.file)
        installs_before = self.world.installs
        self.out.clear()
        self.assertEqual(self.cli(["connect", "antigravity"]), 0, self.text())
        self.assertEqual(self.world.installs, installs_before)
        self.assertEqual(read_bytes(svc.file), eq_plist)
        self.assertEqual(svc.read()["program"], prog_eq)
        self.assertNotIn("newer than this plugin", self.text())

        # Missing program (even with newer version 9.9.9): rewrites
        svc.install(["/nonexistent/uvx-new/python", "/nonexistent/uvx-new/recall_service.py"],
                    {"ANTECHAMBER_CONFIG": self.paths.settings, "ANTECHAMBER_VERSION": "9.9.9"})
        installs_before = self.world.installs
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertEqual(self.world.installs, installs_before + 1)
        self.assertEqual(svc.read()["program"], connect.service_program(self.paths)[0])
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_VERSION"], connect.package_version())

        # Linux systemd: newer version is also left alone and noted once
        lin_home = os.path.join(self.tmp, "lin")
        lin_paths = connect.Paths(lin_home)
        lin_world = World()
        lin_http = FakeHttp({LOCAL: (lin_world, lin_paths)}, ollama=["qwen3-embedding:4b"])
        lin_kc = FakeKeychain()
        self.assertEqual(self.cli(["connect", "claude-code"], home=lin_home, world=lin_world, http=lin_http,
                                  kc=lin_kc, system="linux"), 0, self.text())
        lin_svc = connect.Systemd(lin_paths, lin_world.run)
        lin_svc.install(*connect.service_program(lin_paths, version="9.9.9"))
        before_unit = _read(lin_svc.file)
        installs_before = lin_world.installs
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex"], home=lin_home, world=lin_world, http=lin_http,
                                  kc=lin_kc, system="linux"), 0, self.text())
        self.assertEqual(lin_world.installs, installs_before)
        self.assertEqual(_read(lin_svc.file), before_unit)
        self.assertEqual(self.text().count("newer than this plugin"), 1)


class JournalBind(Case):
    def test_uninstall_then_reconnect_rebinds_orphaned_journal_and_protects_live_agents(self):
        import access

        # 1. Connect Tamsin and create pen/tamsin bound to Tamsin's first agent id
        self.assertEqual(self.cli(["connect", "claude-code", "--agent", "Tamsin"]), 0, self.text())
        old_tamsin_id = aid(self.stored("claude-code"), "Tamsin")
        pen_dir = os.path.join(self.tmp, "pen")
        tamsin_dir = os.path.join(pen_dir, "tamsin")
        other_dir = os.path.join(pen_dir, "other")
        free_dir = os.path.join(pen_dir, "free")
        for d in (tamsin_dir, other_dir, free_dir):
            os.makedirs(d, exist_ok=True)
        _write(os.path.join(tamsin_dir, "2026-12-08.md"), "Tamsin's journal entry.")
        _write(os.path.join(pen_dir, ".agents.json"), json.dumps({"agents": {old_tamsin_id: "tamsin"}}))

        # 2. Uninstall deletes rooms.json; reconnect creates a brand-new agent id for Tamsin
        self.assertEqual(self.cli(["uninstall"]), 0, self.text())
        self.assertEqual(self.cli(["connect", "claude-code", "--agent", "Tamsin"]), 0, self.text())
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Other"]), 0, self.text())
        tamsin_stored = self.stored("claude-code")
        other_stored = self.stored("codex")
        new_tamsin_id = aid(tamsin_stored, "Tamsin")
        other_id = aid(other_stored, "Other")
        self.assertNotEqual(new_tamsin_id, old_tamsin_id)

        shelf = types.SimpleNamespace(name="journal", root=pen_dir)
        item = {"id": "tamsin/2026-12-08.md#1", "metadata": {}}
        reg = self.reg()
        tamsin_caller = reg.identify(tamsin_stored["key"], tamsin_stored["badges"][new_tamsin_id])
        other_caller = reg.identify(other_stored["key"], other_stored["badges"][other_id])

        # Before binding: orphaned journal is unreadable by the new Tamsin
        self.assertFalse(access.can_read(tamsin_caller, item, shelf))

        # 3. Owner command binds the orphaned pen/tamsin folder to the new Tamsin
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", tamsin_dir, "Tamsin"]), 0, self.text())
        self.assertIn(new_tamsin_id, self.text())
        self.assertIn(old_tamsin_id, self.text())
        saved = json.loads(_read(os.path.join(pen_dir, ".agents.json")))
        self.assertEqual(saved["agents"], {new_tamsin_id: "tamsin"})

        # After binding: Tamsin reads pen/tamsin, Other cannot
        self.assertTrue(access.can_read(tamsin_caller, item, shelf))
        self.assertFalse(access.can_read(other_caller, item, shelf))

        # Idempotent when already bound to Tamsin
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", tamsin_dir, new_tamsin_id]), 0, self.text())
        self.assertIn("already bound", self.text())

        # Refuses to take over a folder that belongs to a DIFFERENT LIVE agent
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", tamsin_dir, "Other"]), 2, self.text())
        self.assertIn("already belongs to another agent", self.text())

        # Binds an unbound folder to Other
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", other_dir, "Other"]), 0, self.text())
        saved = json.loads(_read(os.path.join(pen_dir, ".agents.json")))
        self.assertEqual(saved["agents"], {new_tamsin_id: "tamsin", other_id: "other"})

        # Refuses if target agent already has a different folder
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", free_dir, "Other"]), 2, self.text())
        self.assertIn("already has the journal folder", self.text())

        # Refuses without the owner credential
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", free_dir, "Tamsin"], kc=FakeKeychain()), 4, self.text())

    def test_rebind_succeeds_after_read_only_default_and_refuses_when_default_has_entries(self):
        import access

        # 1. Initial install: Tamsin writes to pen/tamsin
        self.assertEqual(self.cli(["connect", "claude-code", "--agent", "Tamsin"]), 0, self.text())
        old_tamsin_id = aid(self.stored("claude-code"), "Tamsin")
        pen_dir = os.path.join(self.tmp, "pen")
        tamsin_dir = os.path.join(pen_dir, "tamsin")
        os.makedirs(tamsin_dir, exist_ok=True)
        _write(os.path.join(tamsin_dir, "2026-12-08.md"), "Tamsin's earlier journal entry.")
        _write(os.path.join(pen_dir, ".agents.json"), json.dumps({"agents": {old_tamsin_id: "tamsin"}}))

        # 2. Uninstall, then reconnect -> new Tamsin agent id
        self.assertEqual(self.cli(["uninstall"]), 0, self.text())
        self.assertEqual(self.cli(["connect", "claude-code", "--agent", "Tamsin"]), 0, self.text())
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Scout"]), 0, self.text())
        tamsin_stored = self.stored("claude-code")
        scout_stored = self.stored("codex")
        new_tamsin_id = aid(tamsin_stored, "Tamsin")
        scout_id = aid(scout_stored, "Scout")

        # 3. Simulate one journal read by the new Tamsin: Scriptorium records its own default folder with no entries
        _write(os.path.join(pen_dir, ".agents.json"),
               json.dumps({"agents": {old_tamsin_id: "tamsin", new_tamsin_id: new_tamsin_id}}))

        # Rebind succeeds even though new_tamsin_id already recorded its empty default folder
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", tamsin_dir, "Tamsin"]), 0, self.text())
        saved = json.loads(_read(os.path.join(pen_dir, ".agents.json")))
        self.assertEqual(saved["agents"], {new_tamsin_id: "tamsin"})
        shelf = types.SimpleNamespace(name="journal", root=pen_dir)
        item = {"id": "tamsin/2026-12-08.md#1", "metadata": {}}
        tamsin_caller = self.reg().identify(tamsin_stored["key"], tamsin_stored["badges"][new_tamsin_id])
        self.assertTrue(access.can_read(tamsin_caller, item, shelf))

        # An empty default folder on disk (with only dotfiles) also allows binding
        scout_old = os.path.join(pen_dir, "scout-old")
        scout_default = os.path.join(pen_dir, scout_id)
        os.makedirs(scout_old, exist_ok=True)
        os.makedirs(scout_default, exist_ok=True)
        _write(os.path.join(scout_default, ".lock"), "")
        _write(os.path.join(pen_dir, ".agents.json"),
               json.dumps({"agents": {new_tamsin_id: "tamsin", scout_id: scout_id}}))
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", scout_old, "Scout"]), 0, self.text())
        saved = json.loads(_read(os.path.join(pen_dir, ".agents.json")))
        self.assertEqual(saved["agents"][scout_id], "scout-old")

        # 4. A default folder that DOES hold entries still refuses
        self.assertEqual(self.cli(["connect", "antigravity", "--agent", "Scribe"]), 0, self.text())
        scribe_id = aid(self.stored("antigravity"), "Scribe")
        scribe_default = os.path.join(pen_dir, scribe_id)
        scribe_old = os.path.join(pen_dir, "scribe-old")
        os.makedirs(scribe_default, exist_ok=True)
        os.makedirs(scribe_old, exist_ok=True)
        _write(os.path.join(scribe_default, "2026-12-08.md"), "Already wrote an entry here.")
        _write(os.path.join(pen_dir, ".agents.json"),
               json.dumps({"agents": {new_tamsin_id: "tamsin", scout_id: "scout-old", scribe_id: scribe_id}}))
        self.out.clear()
        self.assertEqual(self.cli(["journal", "bind", scribe_old, "Scribe"]), 2, self.text())
        self.assertIn("already has entries", self.text())
        saved = json.loads(_read(os.path.join(pen_dir, ".agents.json")))
        self.assertEqual(saved["agents"][scribe_id], scribe_id)

    def test_journal_bind_takes_agents_lock(self):
        import fcntl

        self.assertEqual(self.cli(["connect", "claude-code", "--agent", "Tamsin"]), 0, self.text())
        tamsin_id = aid(self.stored("claude-code"), "Tamsin")
        pen_dir = os.path.join(self.tmp, "pen")
        tamsin_dir = os.path.join(pen_dir, "tamsin")
        os.makedirs(tamsin_dir, exist_ok=True)
        lock_path = os.path.join(pen_dir, connect.JOURNAL_LOCK)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        result = []
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            t = threading.Thread(
                target=lambda: result.append(self.cli(["journal", "bind", tamsin_dir, "Tamsin"])),
                daemon=True,
            )
            t.start()
            t.join(0.25)
            self.assertTrue(t.is_alive(), "journal bind did not wait for pen/.agents.lock")
            self.assertFalse(os.path.exists(os.path.join(pen_dir, ".agents.json")))
            fcntl.flock(fd, fcntl.LOCK_UN)
            t.join(5)
            self.assertFalse(t.is_alive())
        finally:
            os.close(fd)
        self.assertEqual(result, [0])
        saved = json.loads(_read(os.path.join(pen_dir, ".agents.json")))
        self.assertEqual(saved["agents"], {tamsin_id: "tamsin"})


class ConfigEnvAndPort(Case):
    """ANTECHAMBER_CONFIG chooses the engine's config folder; --port chooses a new engine's port and refuses busy ports."""

    def test_paths_uses_antechamber_config_folder_and_unset_is_unchanged(self):
        default_dir = os.path.join(self.home, ".config", "antechamber")
        for env in ({}, {"ANTECHAMBER_CONFIG": ""}, {"ANTECHAMBER_CONFIG": "   "}):
            p = connect.Paths(self.home, environ=env)
            self.assertEqual(p.config_dir, default_dir)
            self.assertEqual(p.settings, os.path.join(default_dir, "engine.toml"))
            self.assertEqual(p.rooms, os.path.join(default_dir, "rooms.json"))
            self.assertEqual(p.state, os.path.join(default_dir, "engine.json"))
            self.assertEqual(p.lock, os.path.join(default_dir, "connect.lock"))
            self.assertEqual(p.index, os.path.join(default_dir, "engine-index"))
            self.assertEqual(p.logs, os.path.join(default_dir, "logs"))
            self.assertEqual(p.extensions, os.path.join(default_dir, "extensions"))
            self.assertEqual(p.scriptorium_ext, os.path.join(default_dir, "extensions", "scriptorium"))

        alt_dir = os.path.join(self.tmp, "second-engine")
        alt_cfg = os.path.join(alt_dir, "custom.toml")
        p = connect.Paths(self.home, environ={"ANTECHAMBER_CONFIG": alt_cfg})
        self.assertEqual(p.config_dir, alt_dir)
        self.assertEqual(p.settings, alt_cfg)
        self.assertEqual(p.rooms, os.path.join(alt_dir, "rooms.json"))
        self.assertEqual(p.state, os.path.join(alt_dir, "engine.json"))
        self.assertEqual(p.lock, os.path.join(alt_dir, "connect.lock"))
        self.assertEqual(p.index, os.path.join(alt_dir, "engine-index"))
        self.assertEqual(p.logs, os.path.join(alt_dir, "logs"))
        self.assertEqual(p.extensions, os.path.join(alt_dir, "extensions"))
        self.assertEqual(p.scriptorium_ext, os.path.join(alt_dir, "extensions", "scriptorium"))

        # Also works from os.environ when environ is not explicitly passed
        with patch.dict(os.environ, {"ANTECHAMBER_CONFIG": alt_cfg}):
            p_env = connect.Paths(self.home)
            self.assertEqual(p_env.config_dir, alt_dir)
            self.assertEqual(p_env.settings, alt_cfg)

    def test_antechamber_config_isolates_legacy_and_leaves_default_folder_untouched(self):
        # Put a 1.5.0 config.toml in the default ~/.config/antechamber folder
        os.makedirs(self.paths.config_dir, exist_ok=True)
        default_legacy = os.path.join(self.paths.config_dir, "config.toml")
        default_notes = os.path.join(self.tmp, "default-notes")
        os.makedirs(default_notes, exist_ok=True)
        default_body = f'[mcp]\nkey = "old"\n\n[[adapters.notes]]\nid = "default-n"\nfolder = {json.dumps(default_notes)}\n'
        _write(default_legacy, default_body)

        # With ANTECHAMBER_CONFIG pointing at an empty second folder, --dry-run must NOT find default config.toml
        alt_dir = os.path.join(self.tmp, "second")
        alt_cfg = os.path.join(alt_dir, "engine.toml")
        env = {"ANTECHAMBER_CONFIG": alt_cfg}
        self.assertIsNone(connect.find_legacy(connect.Paths(self.home, environ=env)))
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"], environ=env), 0, self.text())
        self.assertIn("nothing to move", self.text())
        self.assertNotIn("default-n", self.text())
        self.assertFalse(os.path.exists(alt_dir))

        # Put a separate 1.5.0 config.toml in the second folder: find_legacy & dry-run see ONLY that one
        os.makedirs(alt_dir, exist_ok=True)
        alt_notes = os.path.join(self.tmp, "alt-notes")
        os.makedirs(alt_notes, exist_ok=True)
        alt_legacy = os.path.join(alt_dir, "config.toml")
        _write(alt_legacy, f'[mcp]\nkey = "old2"\n\n[[adapters.notes]]\nid = "alt-n"\nfolder = {json.dumps(alt_notes)}\n')
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"], environ=env), 0, self.text())
        self.assertIn("notes:alt-n", self.text())
        self.assertNotIn("default-n", self.text())
        self.assertEqual(os.listdir(self.paths.config_dir), ["config.toml"])
        self.assertEqual(_read(default_legacy), default_body)

        # With ANTECHAMBER_CONFIG unset, default folder's legacy IS still found as before
        self.out.clear()
        self.assertEqual(self.cli(["connect", "claude-code", "--dry-run"], environ={}), 0, self.text())
        self.assertIn("notes:default-n", self.text())
        self.assertNotIn("alt-n", self.text())

    def test_port_flag_used_for_fresh_engine_beside_existing_one(self):
        # Start engine 1 in the default folder on port 8790
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        default_before = {n: _read(os.path.join(self.paths.config_dir, n))
                          for n in ("engine.toml", "engine.json", "rooms.json")}
        plist1_path = connect.Launchd(self.paths, self.world.run, 501).file
        with open(plist1_path, "rb") as f:
            plist1_before = f.read()

        # Start engine 2 under a separate user home/keychain on port 8791 beside running engine 1
        alt_home = os.path.join(self.tmp, "second-user")
        alt_dir = os.path.join(self.tmp, "second")
        alt_cfg = os.path.join(alt_dir, "engine.toml")
        env = {"ANTECHAMBER_CONFIG": alt_cfg}
        alt_paths = connect.Paths(alt_home, environ=env)
        alt_world = World()
        alt_kc = FakeKeychain()
        alt_url = "http://127.0.0.1:8791"
        http = FakeHttp({LOCAL: (self.world, self.paths), alt_url: (alt_world, alt_paths)}, ollama=None)

        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], home=alt_home, world=alt_world,
                      http=http, kc=alt_kc, environ=env)
        self.assertEqual(rc, 0, self.text())
        self.assertEqual(alt_world.installs, 1)
        with open(alt_paths.settings, "rb") as f:
            cfg = tomllib.load(f)
        self.assertEqual(cfg["service"]["port"], 8791)
        self.assertEqual(cfg["rooms"]["path"], alt_paths.rooms)
        self.assertEqual(cfg["index"]["dir"], alt_paths.index)
        alt_state = json.loads(_read(alt_paths.state))
        self.assertEqual(alt_state["port"], 8791)
        self.assertEqual(alt_state["engine"], alt_url)
        self.assertEqual(self.stored("claude-code", kc=alt_kc, home=alt_home)["engine"], alt_url)
        # Service file in alt_home passes ANTECHAMBER_CONFIG=alt_paths.settings
        svc = connect.Launchd(alt_paths, alt_world.run, 501)
        self.assertEqual(svc.read()["env"]["ANTECHAMBER_CONFIG"], alt_paths.settings)
        # Engine 1's plist and default folder files were not modified
        with open(plist1_path, "rb") as f:
            self.assertEqual(f.read(), plist1_before)
        for n, body in default_before.items():
            self.assertEqual(_read(os.path.join(self.paths.config_dir, n)), body)

    def test_second_engine_under_same_account_refused_and_preserves_first_engine(self):
        # Start engine 1 in the default folder on port 8790
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        owner1 = self.kc.get("owner")
        app1 = self.stored("claude-code")
        default_before = {n: _read(os.path.join(self.paths.config_dir, n))
                          for n in ("engine.toml", "engine.json", "rooms.json")}
        plist1_path = connect.Launchd(self.paths, self.world.run, 501).file
        with open(plist1_path, "rb") as f:
            plist1_before = f.read()
        cmds_before = list(self.world.cmds)

        # 1. Shared home, keychain, and World with a free port (8791): refused before anything is written
        alt_dir = os.path.join(self.tmp, "second-same-account")
        alt_cfg = os.path.join(alt_dir, "engine.toml")
        env = {"ANTECHAMBER_CONFIG": alt_cfg}
        alt_paths = connect.Paths(self.home, environ=env)
        alt_url = "http://127.0.0.1:8791"
        http = FakeHttp({LOCAL: (self.world, self.paths), alt_url: (self.world, alt_paths)}, ollama=None)
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], world=self.world, http=http, kc=self.kc, environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir))
        self.assertEqual(self.kc.get("owner"), owner1)
        self.assertTrue(self.reg().is_owner(owner1))
        self.assertEqual(self.stored("claude-code"), app1)
        self.assertEqual(self.world.installs, 1)
        self.assertTrue(self.world.running)
        self.assertEqual(self.world.cmds, cmds_before)
        with open(plist1_path, "rb") as f:
            self.assertEqual(f.read(), plist1_before)
        for n, body in default_before.items():
            self.assertEqual(_read(os.path.join(self.paths.config_dir, n)), body)

        # 2. Installed service pointing to another config refuses even with an empty keychain
        alt_dir2 = os.path.join(self.tmp, "second-service-only")
        env2 = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir2, "engine.toml")}
        fresh_kc = FakeKeychain()
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], world=self.world, http=http,
                      kc=fresh_kc, environ=env2)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir2))
        self.assertEqual(fresh_kc.data, {})
        self.assertEqual(self.world.installs, 1)
        with open(plist1_path, "rb") as f:
            self.assertEqual(f.read(), plist1_before)

        # 3. Existing owner credential refuses even when no service file is installed under that home
        other_home = os.path.join(self.tmp, "other-home-shared-kc")
        alt_dir3 = os.path.join(self.tmp, "second-owner-only")
        env3 = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir3, "engine.toml")}
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], home=other_home, world=self.world,
                      http=http, kc=self.kc, environ=env3)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir3))
        self.assertEqual(self.kc.get("owner"), owner1)
        self.assertEqual(self.world.installs, 1)

        # 4. Linux systemd: installed service for another config also refuses and preserves engine 1
        lin_home = os.path.join(self.tmp, "lin-same")
        lin_paths = connect.Paths(lin_home)
        lin_world = World()
        lin_kc = FakeKeychain()
        lin_alt_dir = os.path.join(self.tmp, "lin-second")
        lin_env = {"ANTECHAMBER_CONFIG": os.path.join(lin_alt_dir, "engine.toml")}
        lin_alt_paths = connect.Paths(lin_home, environ=lin_env)
        lin_http = FakeHttp({LOCAL: (lin_world, lin_paths), alt_url: (lin_world, lin_alt_paths)}, ollama=None)
        self.assertEqual(self.cli(["connect", "claude-code"], home=lin_home, world=lin_world,
                                  http=lin_http, kc=lin_kc, system="linux"), 0, self.text())
        lin_owner = lin_kc.get("owner")
        lin_unit_path = connect.Systemd(lin_paths, lin_world.run).file
        lin_unit_before = _read(lin_unit_path)
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], home=lin_home, world=lin_world,
                      http=lin_http, kc=lin_kc, system="linux", environ=lin_env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(lin_alt_dir))
        self.assertEqual(lin_kc.get("owner"), lin_owner)
        self.assertEqual(_read(lin_unit_path), lin_unit_before)
        self.assertEqual(lin_world.installs, 1)

    def test_busy_foreign_port_stops_with_exit_4_and_writes_nothing(self):
        class ForeignHttp:
            def __init__(self, responses):
                self.responses = responses

            def get(self, url, timeout=2, headers=None):
                return self.responses.get(url, (None, None))

            def post(self, url, body, timeout=10, headers=None):
                return None, None

        # 1. Non-Antechamber service answering on default port 8790 (404, non-Antechamber 200 JSON, non-JSON 200)
        for label, resp in (("404", (404, None)), ("other-json", (200, {"status": "up"})), ("html", (200, None))):
            with self.subTest(foreign=label):
                alt_dir = os.path.join(self.tmp, f"foreign-{label}")
                env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
                world = World()
                kc = FakeKeychain()
                self.out.clear()
                rc = self.cli(["connect", "claude-code"], world=world,
                              http=ForeignHttp({LOCAL + "/health": resp}), kc=kc, environ=env)
                self.assertEqual(rc, 4, self.text())
                self.assertIn("8790", self.text())
                self.assertIn("Nothing was changed.", self.text())
                self.assertEqual(world.installs, 0)
                self.assertFalse(os.path.exists(alt_dir))
                self.assertEqual(kc.data, {})

        # 2. Non-Antechamber service answering on an explicit --port 8795
        alt_dir = os.path.join(self.tmp, "foreign-explicit")
        env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
        world = World()
        kc = FakeKeychain()
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8795"], world=world,
                      http=ForeignHttp({"http://127.0.0.1:8795/health": (200, {"hello": "world"})}),
                      kc=kc, environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("8795", self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertEqual(world.installs, 0)
        self.assertFalse(os.path.exists(alt_dir))
        self.assertEqual(kc.data, {})

        # 3. Another Antechamber engine (engine 1) answering on 8790 stops a fresh second engine even with shared keychain
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        alt_dir2 = os.path.join(self.tmp, "second-blocked")
        env2 = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir2, "engine.toml")}
        alt_world = World()
        self.out.clear()
        rc = self.cli(["connect", "claude-code"], world=alt_world, http=self.http, kc=self.kc, environ=env2)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("8790", self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertEqual(alt_world.installs, 0)
        self.assertFalse(os.path.exists(alt_dir2))

    def test_existing_engine_keeps_port_and_refuses_differing_port_flag(self):
        url = "http://127.0.0.1:8791"
        http = FakeHttp({url: (self.world, self.paths)}, ollama=None)
        self.assertEqual(self.cli(["connect", "claude-code", "--port", "8791"], http=http), 0, self.text())
        before_settings = _read(self.paths.settings)
        before_state = _read(self.paths.state)

        # Different --port stops with a plain message and changes nothing
        self.out.clear()
        rc = self.cli(["connect", "codex", "--port", "8792"], http=http)
        self.assertNotEqual(rc, 0)
        self.assertIn("8791", self.text())
        self.assertIn("8792", self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertEqual(_read(self.paths.settings), before_settings)
        self.assertEqual(_read(self.paths.state), before_state)
        self.assertIsNone(self.stored("codex"))

        # Matching --port (or omitting --port) succeeds and keeps port 8791
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex", "--port", "8791"], http=http), 0, self.text())
        self.assertEqual(self.stored("codex")["engine"], url)
        self.assertEqual(self.cli(["connect", "antigravity"], http=http), 0, self.text())
        self.assertEqual(self.stored("antigravity")["engine"], url)

    def test_invalid_port_and_port_with_join_refused_without_writing(self):
        for bad in ("0", "65536", "-5"):
            alt_dir = os.path.join(self.tmp, f"bad-port-{bad}")
            env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
            self.out.clear()
            rc = self.cli(["connect", "claude-code", "--port", bad], environ=env)
            self.assertEqual(rc, 2, self.text())
            self.assertIn("Nothing was changed.", self.text())
            self.assertFalse(os.path.exists(alt_dir))

        alt_dir = os.path.join(self.tmp, "join-port")
        env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--join", "CODE@https://desk.example", "--port", "8791"], environ=env)
        self.assertEqual(rc, 2, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir))

    def test_existing_install_restarts_when_stuck_and_stops_only_on_clearly_foreign(self):
        # Start an existing install with ANTECHAMBER_CONFIG unset
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        restarts_before = self.world.restarts

        class StuckHttp:
            """Simulates a stuck process before restart, then delegates to the real FakeHttp once restarted."""
            def __init__(self, inner, world, stuck_probe):
                self.inner = inner
                self.world = world
                self.stuck_probe = stuck_probe
                self.start_restarts = world.restarts

            def probe(self, url, timeout=2):
                if self.world.restarts == self.start_restarts:
                    return self.stuck_probe
                st, body = self.inner.get(url, timeout=timeout)
                return st, body, st is not None

            def get(self, url, timeout=2, headers=None):
                if self.world.restarts == self.start_restarts:
                    return self.stuck_probe[0], self.stuck_probe[1]
                return self.inner.get(url, timeout=timeout, headers=headers)

            def post(self, url, body, timeout=10, headers=None):
                return self.inner.post(url, body, timeout=timeout, headers=headers)

        # 1. Stuck engine returning 500 HTML: connect restarts it instead of stopping as foreign
        self.out.clear()
        http_500 = StuckHttp(self.http, self.world, (500, None, True))
        rc = self.cli(["connect", "codex"], http=http_500)
        self.assertEqual(rc, 0, self.text())
        self.assertEqual(self.world.restarts, restarts_before + 1)
        self.assertIn("restarting it", self.text())
        self.assertIsNotNone(self.stored("codex"))

        # 2. Stuck engine accepting TCP socket with HTTP timeout (probe returns (None, None, True)): restarts
        restarts_before = self.world.restarts
        self.out.clear()
        http_sock = StuckHttp(self.http, self.world, (None, None, True))
        rc = self.cli(["connect", "antigravity"], http=http_sock)
        self.assertEqual(rc, 0, self.text())
        self.assertEqual(self.world.restarts, restarts_before + 1)
        self.assertIn("restarting it", self.text())
        self.assertIsNotNone(self.stored("antigravity"))

        # 3. Clearly foreign non-Antechamber 200 (JSON or HTML) stops with exit 4 and does not restart
        restarts_before = self.world.restarts
        for label, resp in (("json-200", (200, {"status": "up"}, True)), ("html-200", (200, None, True))):
            with self.subTest(foreign=label):
                self.out.clear()
                rc = self.cli(["connect", "codex"], http=StuckHttp(self.http, self.world, resp))
                self.assertEqual(rc, 4, self.text())
                self.assertIn("something other than this engine", self.text())
                self.assertIn("Nothing was changed.", self.text())
                self.assertEqual(self.world.restarts, restarts_before)

        # 4. Another Antechamber engine reporting a different config path stops with exit 4 and does not restart
        other_cfg = os.path.join(self.tmp, "other-engine", "engine.toml")
        self.out.clear()
        rc = self.cli(["connect", "codex"],
                      http=StuckHttp(self.http, self.world, (200, {"ok": True, "config": other_cfg}, True)))
        self.assertEqual(rc, 4, self.text())
        self.assertIn("something other than this engine", self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertEqual(self.world.restarts, restarts_before)

    def test_legacy_150_guard_fires_with_config_toml_health_and_port_flag(self):
        class OldServiceHttp:
            def __init__(self, responses):
                self.responses = responses

            def get(self, url, timeout=2, headers=None):
                return self.responses.get(url, (None, None))

            def post(self, url, body, timeout=10, headers=None):
                return None, None

        os.makedirs(self.paths.config_dir, exist_ok=True)
        old_cfg = os.path.join(self.paths.config_dir, "config.toml")
        old_notes = os.path.join(self.tmp, "old-150-notes")
        os.makedirs(old_notes, exist_ok=True)
        _write(old_cfg, f'[mcp]\nkey = "old"\n\n[[adapters.notes]]\nid = "n"\nfolder = {json.dumps(old_notes)}\n')

        # 1.5.0 service reports its own config.toml path in /health on default port 8790
        old_http = OldServiceHttp({LOCAL + "/health": (200, {"ok": True, "config": old_cfg})})

        # 1. Unset env, default port: must raise OLD_SERVICE (not "Pick a free port")
        self.out.clear()
        rc = self.cli(["connect", "claude-code"], http=old_http)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("An older Antechamber service (1.5.0 or before) is running at " + LOCAL, self.text())
        self.assertNotIn("Pick a free port", self.text())
        self.assertFalse(os.path.exists(self.paths.rooms))
        self.assertEqual(self.world.installs, 0)

        # 2. Unset env, explicit free --port 8791: must STILL raise OLD_SERVICE for the 1.5.0 service on 8790
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], http=old_http)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("An older Antechamber service (1.5.0 or before) is running at " + LOCAL, self.text())
        self.assertFalse(os.path.exists(self.paths.rooms))
        self.assertEqual(self.world.installs, 0)

        # 3. Custom legacy port 9123 reporting config.toml, even with explicit free --port 8791: raises OLD_SERVICE
        _write(old_cfg, f'[service]\nport = 9123\n\n[mcp]\nkey = "old"\n\n[[adapters.notes]]\nid = "n"\nfolder = {json.dumps(old_notes)}\n')
        old_9123 = "http://127.0.0.1:9123"
        old_http_9123 = OldServiceHttp({old_9123 + "/health": (200, {"ok": True, "config": old_cfg})})
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], http=old_http_9123)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("An older Antechamber service (1.5.0 or before) is running at " + old_9123, self.text())
        self.assertFalse(os.path.exists(self.paths.rooms))
        self.assertEqual(self.world.installs, 0)

        # 4. Alternate ANTECHAMBER_CONFIG folder containing its own config.toml: guard fires there too
        alt_dir = os.path.join(self.tmp, "alt-legacy")
        os.makedirs(alt_dir, exist_ok=True)
        alt_old = os.path.join(alt_dir, "config.toml")
        _write(alt_old, f'[service]\nport = 9124\n\n[mcp]\nkey = "old"\n\n[[adapters.notes]]\nid = "n"\nfolder = {json.dumps(old_notes)}\n')
        alt_env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
        old_9124 = "http://127.0.0.1:9124"
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8792"],
                      http=OldServiceHttp({old_9124 + "/health": (200, {"ok": True, "config": alt_old})}),
                      environ=alt_env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("An older Antechamber service (1.5.0 or before) is running at " + old_9124, self.text())
        self.assertFalse(os.path.exists(os.path.join(alt_dir, "rooms.json")))

    def test_unset_env_overwrites_stale_owner_when_no_engine_here(self):
        # Stale owner in keychain with no rooms.json, no engine.json, no service: v2.0.0 starts fresh and overwrites it
        self.kc.set("owner", "ak_owner_stale_leftover")
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.assertEqual(self.world.installs, 1)
        new_owner = self.kc.get("owner")
        self.assertNotEqual(new_owner, "ak_owner_stale_leftover")
        self.assertTrue(self.reg().is_owner(new_owner))
        self.assertIsNotNone(self.stored("claude-code"))

    def test_unset_env_proceeds_when_same_config_engine_answers_with_owner(self):
        # Engine is running with our own config and owner credential, but not `here` (e.g. rooms.json/state/plist missing)
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        owner = self.kc.get("owner")
        plist = connect.Launchd(self.paths, self.world.run, 501).file
        os.unlink(plist)
        os.unlink(self.paths.state)
        os.unlink(self.paths.rooms)
        self.assertTrue(self.world.running)

        s = self.setup()
        self.assertFalse(s._engine_here(s._state()))
        # _check_port_conflict must NOT raise Stop or claim "another Antechamber engine"
        chosen_port, url, health = s._check_port_conflict({}, False, None, None, owner=owner, have_owner=True)
        self.assertEqual((chosen_port, url), (connect.DEFAULT_PORT, LOCAL))
        self.assertTrue(health["ok"])

        # connect proceeds straight to _register (as v2.0.0 did), never stopping with "another Antechamber engine"
        called = []
        with patch.object(connect.Setup, "_register", lambda self, *a, **kw: (called.append(a), 0)[1]):
            self.out.clear()
            rc = self.cli(["connect", "codex"])
        self.assertEqual(rc, 0, self.text())
        self.assertEqual(len(called), 1)
        self.assertNotIn("another Antechamber engine", self.text())

    def test_in_lock_stop_removes_newly_created_folder_and_lock(self):
        # Brand-new nested ANTECHAMBER_CONFIG folder that does not exist yet
        parent_dir = os.path.join(self.tmp, "brand-new-parent")
        alt_dir = os.path.join(parent_dir, "child-engine")
        alt_cfg = os.path.join(alt_dir, "engine.toml")
        env = {"ANTECHAMBER_CONFIG": alt_cfg}

        # Pre-existing owner credential stops inside _locked(): folder and connect.lock must be removed
        kc = FakeKeychain()
        kc.set("owner", "ak_owner_existing")
        world = World()
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], world=world, kc=kc, environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir))
        self.assertFalse(os.path.exists(parent_dir))

        # Busy port checked inside _locked(): folder and connect.lock must also be removed
        class BusyHttp:
            def get(self, url, timeout=2, headers=None):
                return (200, {"status": "foreign"}) if url.endswith(":8795/health") else (None, None)

            def post(self, url, body, timeout=10, headers=None):
                return None, None

        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8795"], world=world, http=BusyHttp(),
                      kc=FakeKeychain(), environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir))
        self.assertFalse(os.path.exists(parent_dir))

        # If the folder already existed before connect, an in-lock stop keeps the existing folder
        os.makedirs(alt_dir, exist_ok=True)
        marker = os.path.join(alt_dir, "keep.txt")
        _write(marker, "keep")
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8795"], world=world, http=BusyHttp(),
                      kc=FakeKeychain(), environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertTrue(os.path.isdir(alt_dir))
        self.assertEqual(_read(marker), "keep")

    def test_http_probe_socket_fallback_and_connect_handling(self):
        # Exercise Http.probe's raw-socket fallback without real network
        http = connect.Http()
        with patch.object(connect.Http, "get", return_value=(None, None)), \
                patch("socket.create_connection") as mock_conn:
            mock_conn.return_value.__enter__.return_value = object()
            self.assertEqual(http.probe("http://127.0.0.1:8790/health", timeout=2), (None, None, True))
            mock_conn.assert_called_once_with(("127.0.0.1", 8790), timeout=1)

        with patch.object(connect.Http, "get", return_value=(None, None)), \
                patch("socket.create_connection", side_effect=ConnectionRefusedError) as mock_conn:
            self.assertEqual(http.probe("http://127.0.0.1:8790/health", timeout=0.5), (None, None, False))
            mock_conn.assert_called_once_with(("127.0.0.1", 8790), timeout=0.5)

        # End-to-end: a fresh install hitting a raw-socket-only listener (probe returns (None, None, True)) stops with 4
        class RawSocketHttp:
            def probe(self, url, timeout=2):
                return (None, None, True) if url == LOCAL + "/health" else (None, None, False)

            def get(self, url, timeout=2, headers=None):
                return None, None

            def post(self, url, body, timeout=10, headers=None):
                return None, None

        alt_dir = os.path.join(self.tmp, "raw-sock-fresh")
        env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
        world = World()
        kc = FakeKeychain()
        self.out.clear()
        rc = self.cli(["connect", "claude-code"], world=world, http=RawSocketHttp(), kc=kc, environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("8790", self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertEqual(world.installs, 0)
        self.assertFalse(os.path.exists(alt_dir))

    def test_service_without_antechamber_config_does_not_match_alternate_dir(self):
        # Install a service plist with no ANTECHAMBER_CONFIG env var
        svc = connect.Launchd(self.paths, self.world.run, 501)
        svc.install(connect.service_program(self.paths)[0], {"ANTECHAMBER_VERSION": connect.package_version()})
        with open(svc.file, "rb") as f:
            plist_before = f.read()

        # Under default config (env unset): counts as ours (v2.0.0 behavior)
        self.assertTrue(self.setup()._engine_here({}))

        # Under an alternate ANTECHAMBER_CONFIG: must NOT count as ours, and connect stops without touching it
        alt_dir = os.path.join(self.tmp, "alt-no-env-plist")
        env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
        alt_setup = self.setup(environ=env)
        self.assertFalse(alt_setup._engine_here({}))
        self.assertIsNotNone(alt_setup._service_other_config())
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--port", "8791"], environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir))
        with open(svc.file, "rb") as f:
            self.assertEqual(f.read(), plist_before)

    def test_connect_probes_health_only_once(self):
        # Second connect on a running engine should probe /health only once (not pre-lock + in-lock)
        self.assertEqual(self.cli(["connect", "claude-code"]), 0, self.text())
        self.http.requests.clear()
        self.assertEqual(self.cli(["connect", "codex"]), 0, self.text())
        health_calls = [r for r in self.http.requests if r == ("GET", LOCAL + "/health")]
        self.assertEqual(len(health_calls), 1)

    def test_dry_run_with_port_reports_port_checks_busy_and_refuses_differing_port(self):
        # 1. Free --port with no legacy says "It would listen on port N" and writes nothing
        alt_dir = os.path.join(self.tmp, "dry-port-free")
        env = {"ANTECHAMBER_CONFIG": os.path.join(alt_dir, "engine.toml")}
        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--dry-run", "--port", "8791"], environ=env)
        self.assertEqual(rc, 0, self.text())
        self.assertIn("It would listen on port 8791.", self.text())
        self.assertFalse(os.path.exists(alt_dir))

        # 2. Busy --port is refused by dry run just like a real run
        class BusyHttp:
            def get(self, url, timeout=2, headers=None):
                return (200, {"hello": "world"}) if url == "http://127.0.0.1:8795/health" else (None, None)

            def post(self, url, body, timeout=10, headers=None):
                return None, None

        self.out.clear()
        rc = self.cli(["connect", "claude-code", "--dry-run", "--port", "8795"], http=BusyHttp(), environ=env)
        self.assertEqual(rc, 4, self.text())
        self.assertIn("8795", self.text())
        self.assertIn("Nothing was changed.", self.text())
        self.assertFalse(os.path.exists(alt_dir))

        # 3. Existing engine on 8791 refuses a dry run with differing --port 8792
        url = "http://127.0.0.1:8791"
        http = FakeHttp({url: (self.world, self.paths)}, ollama=None)
        self.assertEqual(self.cli(["connect", "claude-code", "--port", "8791"], http=http), 0, self.text())
        self.out.clear()
        rc = self.cli(["connect", "codex", "--dry-run", "--port", "8792"], http=http)
        self.assertEqual(rc, 2, self.text())
        self.assertIn("8791", self.text())
        self.assertIn("8792", self.text())
        self.assertIn("Nothing was changed.", self.text())


class LaunchdRestartRace(unittest.TestCase):
    """bootout returns before the old job is gone: bootstrap waits until `launchctl print` fails."""

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.paths = connect.Paths(self.tmp)
        self.cmds, self.naps = [], []
        self.print_ok_polls = 0           # `print` keeps succeeding for this many polls
        self.bootstrap_fails = 0          # `bootstrap` is refused this many times

    def run_cmd(self, cmd):
        self.cmds.append(cmd)
        if "print" in cmd:
            if self.print_ok_polls > 0:
                self.print_ok_polls -= 1
                return 0
            return 113
        if "bootstrap" in cmd and self.bootstrap_fails > 0:
            self.bootstrap_fails -= 1
            return 5
        return 0

    def svc(self):
        return connect.Launchd(self.paths, self.run_cmd, 501, sleep=self.naps.append)

    def names(self):
        return [c[1] for c in self.cmds]

    def test_bootstrap_only_after_the_old_job_is_gone(self):
        self.print_ok_polls = 3
        self.svc().install(["python3", "/x/engine.py"], {})
        names = self.names()
        self.assertEqual(names, ["bootout", "print", "print", "print", "print", "bootstrap"])
        self.assertEqual(self.naps, [0.25] * 3)

    def test_one_refused_bootstrap_is_retried_after_a_second(self):
        self.bootstrap_fails = 1
        self.svc().install(["python3", "/x/engine.py"], {})
        self.assertEqual(self.names().count("bootstrap"), 2)
        self.assertIn(1, self.naps)

    def test_still_refused_raises_the_existing_stop(self):
        self.bootstrap_fails = 5
        with self.assertRaises(connect.Stop) as cm:
            self.svc().install(["python3", "/x/engine.py"], {})
        self.assertIn("launchctl bootstrap failed", str(cm.exception))
        self.assertEqual(self.names().count("bootstrap"), 2)

    def test_restart_fallback_waits_too(self):
        real = self.run_cmd
        def run(cmd):
            if "kickstart" in cmd:
                self.cmds.append(cmd)
                return 113
            return real(cmd)
        self.print_ok_polls = 2
        connect.Launchd(self.paths, run, 501, sleep=self.naps.append).restart()
        self.assertEqual(self.names(), ["kickstart", "print", "print", "print", "bootstrap"])

    def test_status_line_says_when_vectors_are_not_made(self):
        said = []
        fake = types.SimpleNamespace(say=said.append)
        connect.Setup._say_embedding(fake, {"ok": True, "embedding": {"ok": False, "error": "model returns 32 numbers"}})
        connect.Setup._say_embedding(fake, {"ok": True, "embedding": {"ok": True, "failed": 2, "total": 9}})
        connect.Setup._say_embedding(fake, {"ok": True})
        self.assertEqual(len(said), 2)
        self.assertIn("not working (model returns 32 numbers)", said[0])
        self.assertIn("2 of 9", said[1])

    def test_status_line_names_only_failed_shelves_when_others_work(self):
        said = []
        fake = types.SimpleNamespace(say=said.append)
        connect.Setup._say_embedding(fake, {"embedding": {"ok": False, "error": "down", "failed_shelves": ["notes"],
                                                          "shelves": 2}})
        self.assertIn("notes", said[0])
        self.assertNotIn("Search is using words only", said[0])
        said.clear()
        connect.Setup._say_embedding(fake, {"embedding": {"ok": False, "error": "down", "failed_shelves": ["a", "b"],
                                                          "shelves": 2}})
        self.assertIn("Search is using words only", said[0])

    def test_status_line_does_not_promise_words_for_a_meaning_only_shelf(self):
        said = []
        fake = types.SimpleNamespace(say=said.append)
        connect.Setup._say_embedding(fake, {"embedding": {"ok": False, "error": "size", "failed_shelves": ["papers"],
                                                          "no_words_shelves": ["papers"], "shelves": 2}})
        self.assertIn("unavailable on these shelves: papers", said[0])
        self.assertNotIn("words only", said[0])


if __name__ == "__main__":
    unittest.main()
