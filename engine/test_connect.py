# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""`antechamber connect`, disconnect, uninstall and engine code, against temp homes. The service manager, keychain,
HTTP and prompts are fakes: nothing here touches launchctl, systemctl, the real keychain or ~/.config."""
import io
import json
import os
import re
import stat
import tempfile
import threading
import time
import tomllib
import types
import unittest
import urllib.parse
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
        self.installs = 0
        self.restarts = 0
        self.cmds = []
        self.lock = threading.Lock()

    def run(self, cmd):
        with self.lock:
            self.cmds.append(cmd)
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
        health = lambda hh, qs: hh._send(200, {"ok": world.healthy, "config": paths.settings})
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
                             interactive=bool(answers), health_timeout=1, **kw)

    def cli(self, argv, home=None, world=None, http=None, kc=None, system="darwin"):
        return connect.main(argv, home=home or self.home, run=(world or self.world).run, http=http or self.http,
                            keychain=kc or self.kc, system=system, say=self.out.append, sleep=lambda s: None,
                            uid=501, interactive=False, health_timeout=1)

    def stored(self, app, kc=None):
        raw = (kc or self.kc).get(f"room:{app}")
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
        self.assertIsNone(self.kc.get("room:claude-code"))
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
        self.assertIsNone(self.kc.get("room:codex"))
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
        first = self.kc.get("room:claude-code")
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium"]), 0)
        self.assertEqual(self.kc.get("room:claude-code"), first)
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
        self.cli(["connect", "claude-code", "--agent", "Luca"])
        luca = aid(self.stored("claude-code"), "Luca")
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Luca", "--new-agent", "scout"]), 0)
        got = self.stored("codex")
        self.assertEqual(self.reg().identify(got["key"], badge(got, "Luca")).agent_id, luca)
        self.assertNotEqual(aid(got, "scout"), luca)
        self.assertEqual(self.cli(["connect", "antigravity", "--new-agent", "Luca"]), 0)   # a second Luca, by choice
        self.assertNotEqual(aid(self.stored("antigravity"), "Luca"), luca)
        listed = {r["app"]: r["agents"] for r in self.reg().list_rooms(self.kc.get("owner"))}
        self.assertIn({"id": luca, "name": "Luca", "origin": "owner"}, listed["codex"])
        self.assertEqual(self.cli(["connect", "claude-code", "--plugin", "scriptorium", "--agent", "scout"]), 0)
        self.assertEqual(aid(self.stored("claude-code"), "scout"), aid(got, "scout"))  # badge added, key kept
        second = aid(self.stored("antigravity"), "Luca")
        self.out.clear()       # codex already holds one Luca in its keychain record: the bare name is still refused
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Luca"]), 2)
        self.assertIn(luca, self.text())
        self.assertIn(second, self.text())
        self.assertEqual(self.cli(["connect", "codex", "--agent", luca]), 0)   # by id it reconnects

    def test_upgraded_record_keyed_by_name_still_refuses_an_ambiguous_name(self):
        self.cli(["connect", "codex", "--agent", "Luca"])
        got = self.stored("codex")
        luca = aid(got, "Luca")
        old = {"key": got["key"], "badges": {"Luca": badge(got, "Luca")}, "room": got["room"],
               "engine": got["engine"]}                      # a keychain record from before engine-issued ids
        self.kc.set("room:codex", json.dumps(old))
        self.assertEqual(self.cli(["connect", "antigravity", "--new-agent", "Luca"]), 0)
        second = aid(self.stored("antigravity"), "Luca")
        self.out.clear()
        self.assertEqual(self.cli(["connect", "codex", "--agent", "Luca"]), 2)
        self.assertIn(luca, self.text())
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
        self.cli(["connect", "claude-code", "--agent", "Luca"])
        luca = aid(self.stored("claude-code"), "Luca")
        s = self.setup(answers=["1, scout"])
        self.assertEqual(s.connect("codex"), 0)
        self.assertIn(f"Luca  ({luca}, in 1 app)", self.text())
        got = self.stored("codex")
        self.assertEqual(aid(got, "Luca"), luca)
        self.assertNotEqual(aid(got, "scout"), luca)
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
        self.assertIn("room:codex", json.loads(_read(path)))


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
        self.assertIn(f"antechamber connect codex --join {code}", self.text())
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
        self.cli(["connect", "claude-code", "--agent", "Luca"])
        here = self.stored("claude-code")
        luca = self.reg().identify(here["key"], badge(here, "Luca")).agent_id
        if "public_url" not in _read(self.paths.settings):
            self.give_https_address()
        self.out.clear()
        self.assertEqual(self.cli(["engine", "code", "codex", "--agents", "Luca"]), 0)
        self.assertIn(f"Luca ({luca})", self.text())
        code = re.search(r"Join code for .*: (\S+)", self.text()).group(1)
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--agent", "Luca", "--new-agent", "scout"],
                                  home=home, world=world, http=http, kc=kc), 0)
        got = self.stored("codex", kc)
        self.assertEqual(self.reg().identify(got["key"], badge(got, "Luca")).agent_id, luca)
        self.assertEqual(aid(got, "Luca"), luca)
        self.assertNotEqual(aid(got, "scout"), luca)
        self.assertEqual(self.cli(["engine", "code", "codex", "--agents", "Nobody"]), 2)
        self.assertIn("no agent is named Nobody", self.text())

    def test_join_with_new_agent_keeps_both_lucas(self):
        self.cli(["connect", "claude-code", "--agent", "Luca"])
        luca = aid(self.stored("claude-code"), "Luca")
        if "public_url" not in _read(self.paths.settings):
            self.give_https_address()
        self.out.clear()
        self.assertEqual(self.cli(["engine", "code", "codex", "--agents", "Luca"]), 0)
        code = re.search(r"Join code for .*: (\S+)", self.text()).group(1)
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--new-agent", "Luca"],
                                  home=home, world=world, http=http, kc=kc), 0)
        got = self.stored("codex", kc)
        lucas = [i for i, n in got["agents"].items() if n == "Luca"]
        self.assertEqual(len(lucas), 2)
        self.assertIn(luca, lucas)
        self.assertEqual(set(got["badges"]) >= set(lucas), True)

    def test_join_without_the_owner_choosing_luca_makes_a_new_luca(self):
        self.cli(["connect", "claude-code", "--agent", "Luca"])
        here = self.stored("claude-code")
        luca = self.reg().identify(here["key"], badge(here, "Luca")).agent_id
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--agent", luca],
                                  home=home, world=world, http=http, kc=kc), 6)     # an id alone is refused
        self.assertEqual(self.cli(["connect", "codex", "--join", code, "--agent", "Luca"],
                                  home=home, world=world, http=http, kc=kc), 0)
        got = self.stored("codex", kc)
        self.assertNotIn(luca, got["agents"])
        self.assertNotEqual(self.reg().identify(got["key"], badge(got, "Luca")).agent_id, luca)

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
        self.assertIsNone(kc.get("room:codex"))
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
        self.assertIsNone(kc.get("room:codex"))
        self.assertEqual([r["app"] for r in self.reg().list_rooms(self.kc.get("owner"))], ["claude-code"])
        self.assertIn("Cancelled Codex's key in the engine", self.text())
        self.assertNotIn("role", json.loads(_read(connect.Paths(home).state)))

    def test_disconnect_on_a_joined_computer_keeps_the_key_while_the_engine_is_down(self):
        home, world, http, kc = self.joined_laptop()
        key = self.stored("codex", kc)["key"]
        self.world.running = False
        self.assertEqual(self.cli(["disconnect", "codex"], home=home, world=world, http=http, kc=kc), 5)
        self.assertIsNotNone(kc.get("room:codex"))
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
        self.assertIsNone(kc.get("room:codex"))
        kc.set("room:codex", json.dumps(old))                 # even with the stale key still held, a code reconnects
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
        s = self.setup(answers=["1", "local"])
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
        self.assertIsNone(kc.get("room:codex"))

    def test_join_to_an_unhealthy_engine_fails_and_keeps_the_code(self):
        self.cli(["connect", "claude-code"])
        code = self.code("codex")
        home, world, http, kc = self.other_computer()
        self.world.healthy = False
        self.assertEqual(self.cli(["connect", "codex", "--join", code], home=home, world=world, http=http, kc=kc), 5)
        self.assertIn("isn't ready", self.text())
        self.assertIsNone(kc.get("room:codex"))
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
        self.assertIsNone(kc.get("room:codex"))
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
        self.assertIsNone(kc.get("room:codex"))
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
        self.assertIsNone(self.kc.get("room:claude-code"))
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
        self.assertIsNone(kc.get("room:codex"))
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
                EngineRegistry(self.paths.rooms, self.world).redeem_join_code(code, "c2", "laptop")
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
        self.assertIn(f"antechamber connect '{name}' --join {ticket}", self.text())
        self.assertNotIn("connect remote:", self.text())
        home, world, http, kc = self.other_computer()
        wrong = "WRONG@" + ticket.split("@", 1)[1]
        self.assertEqual(self.cli(["connect", name, "--join", wrong], home=home, world=world, http=http, kc=kc), 6)
        self.assertIn(f"antechamber engine code '{name}'", self.out[-1])
        self.assertEqual(connect.main(["connect", name, "--join", ticket], home=home, run=world.run,
                                      http=http, keychain=kc, system="darwin", say=self.out.append,
                                      sleep=lambda s: None, uid=501, interactive=False, health_timeout=1), 0)
        self.assertIsNotNone(self.stored(connect.parse_app(name)[0], kc))
        other_name = name + " two"
        self.assertEqual(self.cli(["connect", other_name], home=home, world=world, http=http, kc=kc), 4)
        self.assertIn(f"antechamber engine code '{other_name}'", self.out[-1])

    def test_engine_code_needs_the_owner_credential(self):
        self.assertEqual(self.cli(["engine", "code"]), 4)
        self.assertIn("owner credential", self.text())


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
        self.assertIsNone(self.kc.get("room:claude-code"))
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

    def test_uninstall_keeps_notes_and_says_where(self):
        self.cli(["connect", "claude-code"])
        note = os.path.join(self.paths.notes, "a.md")
        _write(note, "keep me")
        self.assertEqual(self.cli(["uninstall"]), 0)
        self.assertTrue(os.path.exists(note))
        self.assertIn(self.paths.notes, self.text())
        self.assertIn("--delete-notes", self.text())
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
            joined.append(self.reg().redeem_join_code(code, "c2", "laptop"))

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


if __name__ == "__main__":
    unittest.main()
