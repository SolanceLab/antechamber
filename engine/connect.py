# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""`antechamber connect`: one engine per person, one key per app setup.

    antechamber connect <app> [--join CODE] [--engine URL] [--port PORT] [--agent NAME]... [--plugin NAME]
                              [--local|--cloud] [--dry-run]
    antechamber disconnect <app> [--plugin NAME]
    antechamber uninstall [--delete-notes [--yes]]
    antechamber engine code [app]
    antechamber engine status
    antechamber room private <room> on|off
    antechamber rooms
    antechamber store look <path>...
    antechamber store add <kind> <path> [--name N] [--format F]
    antechamber store list
    antechamber store remove <id>

A setup is one app config folder: CLAUDE_CONFIG_DIR for Claude Code, CODEX_HOME for Codex, or the app's default
folder when the variable is unset. connect reads it from the environment; each setup is its own room with its own key,
kept in the keychain as room:<app>:<setup id>. Plugins in one setup share that key. A key kept under the older name
room:<app> is moved to the default setup's name the first time connect sees it.

A join code carries the engine's encrypted (https) address, CODE@https://host, so the second computer types nothing
else. The engine itself listens on this computer only: a code is given out only when the engine has an https address
([service] public_url, set by the tunnel or cloud setup), and a join never sends a code or receives a key over plain
http to another computer.

The first connect on a computer starts the engine: it finds the embedder, writes the engine's settings
(~/.config/antechamber/engine.toml), creates the owner credential, and installs an always-on user service
(launchd on macOS, systemd --user on Linux). Later connects only check the engine is up (restarting the service if
it stopped) and register their own app. Every key goes into the OS keychain (python keyring, service "antechamber");
an owner-only file is used only when asked for with --key-file. Everything runs under one file lock, so two
installs at once end with one engine.

Upgrade from 1.5.0 (an app ran its own private engine each session; HTTP callers used a shared key or channel keys;
Scriptorium's typed Allowed list granted private facts): connect finds the earlier settings file
(~/.config/antechamber/config.toml or plugin.toml) and moves it in place. The first engine it starts carries that
file's stores (and its [embedder] and [recall] tables), so existing notes and shelves keep working; nothing is
siloed or given an owner, so items with no recorded agent stay unowned and are read together. Each channel key
becomes its own room with a new key (private access on only where the old Allowed list named that channel); the
shared key and the channel keys stop working; typed names that name no channel are kept as "from your old list, not
connected" and grant nothing. The earlier file is left as it was. `--dry-run` prints what would change and changes
nothing.

The service manager, keychain, HTTP and prompts are passed in, so the tests never touch the real ones."""
import argparse
import contextlib
import hashlib
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import types
import urllib.error
import urllib.request
import uuid
import webbrowser

from cli_cmd import package_version, run_command
import access
import extensions
import rooms

KEYCHAIN_SERVICE = "antechamber"
DEFAULT_PORT = 8790
PRIVATE_OFF = "It can't see your private facts until you switch it on."
WORDS_ONLY = ("Search will work by words only: it finds the words you use, but can miss a note written in other "
              "words. Add an embedder later to search by meaning (see docs/settings.md).")
OLLAMA = "http://localhost:11434"
HEADER = "# Written by antechamber connect. Hand edits are kept until you run antechamber uninstall."
UNIT = "antechamber.service"
ENGINE_DIR = os.path.dirname(os.path.abspath(__file__))
LABEL = "org.solancelab.antechamber"
SUGGESTED_MODEL = "qwen3-embedding:4b"
# An app's config folder: (environment variable, default folder under home). Antigravity has no variable known
# here, so it always uses its default folder (unchecked against Antigravity's own docs).
SHARED_KEY = rooms.SHARED_KEY
SETUP_FOLDERS = {"claude-code": ("CLAUDE_CONFIG_DIR", ".claude"), "codex": ("CODEX_HOME", ".codex"),
                 "antigravity": (None, os.path.join(".gemini", "antigravity"))}
CODEX_HOOKS = ("Codex runs the plugin's hooks (session claim and auto-recall) only after you trust them: "
               "when Codex asks, trust the Antechamber hooks. Until then, the Antechamber tools still work.")


class AppSetup:
    """One app config folder: `id` (a hash of its resolved path), `default` (it is the app's default folder) and
    `name` (the folder's last part, a label for a second setup's room)."""

    def __init__(self, id, folder, default, name=""):
        self.id, self.folder, self.default, self.name = id, folder, default, name

    def __repr__(self):
        return f"AppSetup({self.id!r}, default={self.default})"


def _setup_hash(text):
    return "setup_" + hashlib.sha256(text.encode()).hexdigest()[:16]


def resolve_setup(app, environ, home):
    """The setup connect runs in for `app`: CLAUDE_CONFIG_DIR / CODEX_HOME when set, else the app's default folder.
    A remote room has no config folder: its one setup is named after the room."""
    var, rel = SETUP_FOLDERS.get(app, (None, None))
    if rel is None:
        return AppSetup(_setup_hash(app), None, True)
    default = os.path.realpath(os.path.join(home, rel))
    given = str((environ or {}).get(var) or "").strip() if var else ""
    folder = os.path.realpath(os.path.expanduser(given)) if given else default
    return AppSetup(_setup_hash(folder), folder, folder == default, os.path.basename(folder.rstrip(os.sep)))


def key_name(app, setup_id):
    """The keychain name of one app setup's credentials."""
    return f"room:{app}:{setup_id}"


def entry_name(app, setup):
    """The setup's line in engine.json's "apps": the app's own name for its default setup, app#setup id otherwise."""
    return app if setup.default else f"{app}#{setup.id}"


class Stop(Exception):
    """A plain reason to stop, said to the person as is."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


class KeychainUnavailable(Stop):
    pass


# ---------------------------------------------------------------- where things live
class Paths:
    def __init__(self, home, environ=None):
        self.home = home
        default_dir = os.path.join(home, ".config", "antechamber")
        env = os.environ if environ is None else environ
        cfg = str(env.get("ANTECHAMBER_CONFIG") or "").strip()
        if cfg:
            self.settings = os.path.abspath(os.path.expanduser(cfg))
            self.config_dir = os.path.dirname(self.settings)
        else:
            self.config_dir = default_dir
            self.settings = os.path.join(self.config_dir, "engine.toml")
        self.default_config_dir = default_dir
        self.default_settings = os.path.join(default_dir, "engine.toml")
        self.is_alternate_dir = os.path.realpath(self.config_dir) != os.path.realpath(default_dir)
        self.rooms = os.path.join(self.config_dir, "rooms.json")
        self.state = os.path.join(self.config_dir, "engine.json")
        self.lock = os.path.join(self.config_dir, "connect.lock")
        self.index = os.path.join(self.config_dir, "engine-index")
        self.logs = os.path.join(self.config_dir, "logs")
        self.extensions = os.path.join(self.config_dir, "extensions")
        self.scriptorium_ext = os.path.join(self.extensions, "scriptorium")
        self.notes = os.path.join(home, ".local", "share", "antechamber", "notes")


# ---------------------------------------------------------------- keys
def _fix_keychain(system):
    if system == "darwin":
        return "Unlock your login keychain (open Keychain Access), then run this again."
    return ("Start and unlock a keyring in your desktop session (GNOME Keyring or KWallet), then run this again "
            "from that session. On a machine with no desktop, you can run it again with --key-file PATH to keep "
            "the keys in a file only you can read instead.")


class Keychain:
    """The OS keychain through python keyring. Every value sits under the service name "antechamber"."""

    def __init__(self, system=None, service=KEYCHAIN_SERVICE):
        self.system = system or sys.platform
        self.service = service
        self.where = "your system keychain"

    def _kr(self):
        try:
            import keyring
        except ImportError:
            raise KeychainUnavailable("The keychain can't be reached: the Python package keyring is not installed. "
                                      "Install it with: python3 -m pip install keyring", 3)
        return keyring

    def _refused(self, e, what="reached"):
        return KeychainUnavailable(f"The keychain can't be {what} ({type(e).__name__}). " + _fix_keychain(self.system), 3)

    def check(self):
        """A read and a write: a keychain that lets this read but refuses writes would strand the first install."""
        kr = self._kr()
        self._mac_keychain_present(kr)
        try:
            backend = kr.get_keyring()
            if getattr(backend, "priority", 1) <= 0 or type(backend).__module__.endswith(".fail"):
                raise RuntimeError("no usable keychain backend")
            kr.get_password(self.service, "check")
            kr.set_password(self.service, "check", "ok")
        except Exception as e:     # keyring raises its own errors, D-Bus errors and RuntimeError here
            raise self._refused(e)
        with contextlib.suppress(Exception):
            kr.delete_password(self.service, "check")

    def _mac_keychain_present(self, kr):
        """macOS only, and only when keyring would use the macOS keychain: asks, without any window, whether this
        user has a default keychain file. A write into a missing keychain makes macOS show its own "Keychain Not
        Found" box, whose Reset To Defaults button can wipe a person's saved passwords; this stops in plain text
        first. A locked but present keychain passes (macOS then asks for the login password, as it should)."""
        if self.system != "darwin":
            return
        with contextlib.suppress(Exception):
            if "macos" not in type(kr.get_keyring()).__module__.lower():
                return                     # a different keyring backend was chosen on purpose
        try:
            r = subprocess.run(["security", "default-keychain", "-d", "user"], capture_output=True, text=True,
                               timeout=10)
            path = r.stdout.strip().strip('"') if r.returncode == 0 else ""
            ok = bool(path) and os.path.exists(path)
        except (OSError, subprocess.SubprocessError):
            ok = False
        if not ok:
            raise KeychainUnavailable("No default keychain was found for this account, so nothing was saved. Log in "
                                      "to this Mac normally, open Keychain Access to check your login keychain, then "
                                      "run this again. Or run it again with --key-file PATH to keep the keys in a "
                                      "file only you can read instead.", 3)

    def get(self, account):
        kr = self._kr()
        try:
            return kr.get_password(self.service, account)
        except Exception as e:
            raise self._refused(e, "read")

    def set(self, account, value):
        kr = self._kr()
        self._mac_keychain_present(kr)          # every write, not only the first check
        try:
            kr.set_password(self.service, account, value)
        except Exception as e:
            raise self._refused(e, "written to")

    def delete(self, account):
        kr = self._kr()
        with contextlib.suppress(Exception):
            kr.delete_password(self.service, account)


class KeyFile:
    """Keys in one file only the owner can read (0600). Used only when asked for with --key-file. The file is marked as
    Antechamber's; an existing file without the mark is never used, so uninstall can never remove someone's data."""

    MARK = "antechamber_key_file"

    def __init__(self, path):
        self.path = os.path.abspath(os.path.expanduser(path))
        self.where = f"the file {self.path}"

    def _read(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            data = None
        if not isinstance(data, dict) or data.get(self.MARK) is not True:
            raise KeychainUnavailable(f"{self.path} already exists and isn't an Antechamber key file, so it was left "
                                      "as it is. Pick a new file name for --key-file.", 3)
        return data

    def _write(self, data):
        data[self.MARK] = True
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def check(self):
        d = os.path.dirname(self.path)
        os.makedirs(d, exist_ok=True)
        if not os.access(d, os.W_OK):
            raise KeychainUnavailable(f"Can't write the key file in {d}.", 3)
        self._read()

    def get(self, account):
        return self._read().get(account)

    def set(self, account, value):
        data = self._read()
        data[account] = value
        try:
            self._write(data)
        except OSError as e:
            raise KeychainUnavailable(f"Can't write the key file {self.path} ({type(e).__name__}).", 3)

    def delete(self, account):
        data = self._read()
        if data.pop(account, None) is not None:
            self._write(data)

    def remove(self):
        """Removes the file only when nothing but Antechamber's mark is left in it."""
        try:
            data = self._read()
        except KeychainUnavailable:
            return
        if set(data) <= {self.MARK}:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.path)


# ---------------------------------------------------------------- HTTP
class _NoUnsafeRedirect(urllib.request.HTTPRedirectHandler):
    """A request carrying a key or a code is never redirected (the Authorization header would follow it to another
    host, or over plain http). Anything else follows a redirect only to an address _safe_address accepts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.has_header("Authorization") or req.data is not None or not _safe_address(newurl):
            return None          # urllib then reports the 3xx itself, so nothing is sent onward
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _loopback(url):
    import urllib.parse
    return urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")


class Http:
    def __init__(self):
        self._open = urllib.request.build_opener(_NoUnsafeRedirect()).open
        # This computer's engine (and Ollama) is reached directly: proxy settings never apply, so a key or a
        # question sent over plain http to 127.0.0.1 can't go to a proxy that lacks a loopback exception.
        self._direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoUnsafeRedirect()).open

    def _call(self, req, timeout):
        opener = self._direct if _loopback(req.full_url) else self._open
        try:
            with opener(req, timeout=timeout) as r:
                raw = r.read()
                try:
                    return r.status, json.loads(raw or b"null")
                except ValueError:
                    return r.status, None
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except (ValueError, OSError):
                return e.code, None
        except (OSError, ValueError):
            return None, None

    def get(self, url, timeout=2, headers=None):
        return self._call(urllib.request.Request(url, headers=headers or {}), timeout)

    def probe(self, url, timeout=2):
        """(status, body, answered) for GET url: answered is True when anything accepted a connection on that port."""
        status, body = self.get(url, timeout=timeout)
        if status is not None:
            return status, body, True
        import socket
        import urllib.parse
        u = urllib.parse.urlsplit(url)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "https" else 80)
        try:
            with socket.create_connection((host, port), timeout=min(timeout, 1)):
                return None, None, True
        except OSError:
            return None, None, False

    def post(self, url, body, timeout=10, headers=None):
        return self._call(urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                                 headers={"Content-Type": "application/json", **(headers or {})}),
                          timeout)


# ---------------------------------------------------------------- the always-on service
def _real_run(cmd, timeout=60):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout).returncode
    except (OSError, subprocess.SubprocessError):
        return 127


JOURNAL_LOCK = ".agents.lock"


@contextlib.contextmanager
def _journal_map_locked(pen_dir):
    """Hold pen/.agents.lock (the same lock Scriptorium takes) across reading, checking and writing .agents.json."""
    lock = os.path.join(pen_dir, JOURNAL_LOCK)
    if os.path.islink(lock):
        raise Stop(f"Could not lock {lock}: lock file must not be a link. Nothing was changed.", 2)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as e:
        raise Stop(f"Could not lock {lock} ({e}). Nothing was changed.", 2) from None
    try:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:
            fcntl = None
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _journal_has_entries(folder):
    """Whether an agent's own journal folder holds anything it wrote (dot files are locks and temps)."""
    if os.path.islink(folder):
        return True
    if not os.path.isdir(folder):
        return False
    for cur, dirs, files in os.walk(folder, followlinks=False):
        if any(os.path.islink(os.path.join(cur, d)) for d in dirs):
            return True
        if any(not f.startswith(".") for f in files):
            return True
    return False


def service_program(paths, executable=None, engine_dir=None, version=None):
    """The (program, env) the installed user service should run."""
    exe = executable or sys.executable
    edir = engine_dir or ENGINE_DIR
    ver = package_version() if version is None else str(version)
    return ([exe, os.path.join(edir, "recall_service.py")],
            {"ANTECHAMBER_CONFIG": paths.settings, "ANTECHAMBER_VERSION": ver})


def service_status(svc, paths, executable=None, engine_dir=None, version=None):
    """Compare the installed service against this package. Returns (status, installed_version):
    - ("rewrite", cur_ver): unreadable service file, missing program/working_dir, missing/invalid version,
      wrong config path (when not newer), or installed version is older than ours.
    - ("newer", cur_ver): installed program exists and its version is newer than ours (never downgrade).
    - ("current", cur_ver): installed program exists and its version equals ours (even if its path differs)."""
    cur = svc.read()
    if cur is None:
        return "rewrite", None
    cur_ver = cur["env"].get("ANTECHAMBER_VERSION")
    if not all(os.path.exists(p) for p in cur["program"]):
        return "rewrite", cur_ver
    if cur["working_dir"] and not os.path.isdir(cur["working_dir"]):
        return "rewrite", cur_ver
    _, want_env = service_program(paths, executable=executable, engine_dir=engine_dir, version=version)
    want_ver = want_env["ANTECHAMBER_VERSION"]
    if not isinstance(cur_ver, str) or not cur_ver.strip():
        return "rewrite", None
    cur_ver = cur_ver.strip()
    try:
        cmp = extensions.compare_versions(cur_ver, want_ver)
    except ValueError:
        return "rewrite", cur_ver
    if cmp < 0:
        return "rewrite", cur_ver
    if cmp > 0:
        return "newer", cur_ver
    if cur["env"].get("ANTECHAMBER_CONFIG") != want_env["ANTECHAMBER_CONFIG"]:
        return "rewrite", cur_ver
    return "current", cur_ver


def service_stale(svc, paths, executable=None, engine_dir=None, version=None):
    """True only when the installed service must be rewritten: unreadable, missing its program, or older than ours.
    A newer or equal-version service whose program exists is left alone (even at a different path)."""
    return service_status(svc, paths, executable=executable, engine_dir=engine_dir, version=version)[0] == "rewrite"


def _health_ok(health):
    """True when /health reports ready (ok) or running and still indexing its shelves."""
    return isinstance(health, dict) and (health.get("ok") is True or health.get("indexing") is True)


class Launchd:
    name = "launchd user agent"

    def __init__(self, paths, run, uid, sleep=None):
        self.paths, self.run, self.uid = paths, run, uid
        self.sleep = sleep or time.sleep
        self.file = os.path.join(paths.home, "Library", "LaunchAgents", LABEL + ".plist")

    def installed(self):
        return os.path.exists(self.file)

    def read(self):
        """{"program": [...], "working_dir": str, "env": dict} from the installed plist, or None."""
        try:
            with open(self.file, "rb") as f:
                doc = plistlib.load(f)
        except (OSError, ValueError, plistlib.InvalidFileException):
            return None
        if not isinstance(doc, dict):
            return None
        prog = doc.get("ProgramArguments")
        if not isinstance(prog, list) or not prog or not all(isinstance(x, str) and x for x in prog):
            return None
        wd = doc.get("WorkingDirectory")
        env = doc.get("EnvironmentVariables")
        return {"program": prog, "working_dir": wd if isinstance(wd, str) else "",
                "env": env if isinstance(env, dict) else {}}

    def install(self, program, env):
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        os.makedirs(self.paths.logs, exist_ok=True)
        log = os.path.join(self.paths.logs, "engine.log")
        wd = os.path.dirname(program[1]) if len(program) > 1 else ENGINE_DIR
        tmp = f"{self.file}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            plistlib.dump({"Label": LABEL, "ProgramArguments": program, "WorkingDirectory": wd,
                           "EnvironmentVariables": env, "RunAtLoad": True, "KeepAlive": True,
                           "StandardOutPath": log, "StandardErrorPath": log}, f)
        os.replace(tmp, self.file)
        self.run(["launchctl", "bootout", f"gui/{self.uid}/{LABEL}"])        # an old copy, if one is loaded
        self._wait_gone()
        if self._bootstrap():
            raise Stop("macOS refused to start the engine's background service (launchctl bootstrap failed).")

    def _wait_gone(self, sleep=None, tries=40, pause=0.25):
        """bootout returns before the old job is fully removed: wait (up to ~10 s) until launchctl no longer knows it."""
        sleep = sleep or self.sleep
        for _ in range(tries):
            if self.run(["launchctl", "print", f"gui/{self.uid}/{LABEL}"]):
                return True
            sleep(pause)
        return False

    def _bootstrap(self):
        """launchctl bootstrap; if refused, wait 1 s and try once more. Non-zero when still refused."""
        cmd = ["launchctl", "bootstrap", f"gui/{self.uid}", self.file]
        if not self.run(cmd):
            return 0
        self.sleep(1)
        return self.run(cmd)

    def restart(self):
        if self.run(["launchctl", "kickstart", "-k", f"gui/{self.uid}/{LABEL}"]):
            self._wait_gone()
            if self._bootstrap():
                raise Stop("macOS refused to restart the engine's background service.")

    def remove(self):
        self.run(["launchctl", "bootout", f"gui/{self.uid}/{LABEL}"])
        self._wait_gone()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.file)


class Systemd:
    name = "systemd user service"

    def __init__(self, paths, run, uid=None):
        self.paths, self.run = paths, run
        self.file = os.path.join(paths.home, ".config", "systemd", "user", UNIT)

    def installed(self):
        return os.path.exists(self.file)

    def read(self):
        """{"program": [...], "working_dir": str, "env": dict} from the installed unit file, or None."""
        try:
            with open(self.file, encoding="utf-8") as f:
                raw = f.read()
        except OSError:
            return None
        prog, wd, env, section = None, "", {}, ""
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith(("#", ";")):
                continue
            if s.startswith("[") and s.endswith("]"):
                section = s
                continue
            if section != "[Service]" or "=" not in s:
                continue
            key, val = s.split("=", 1)
            key, val = key.strip(), val.strip()
            if key == "ExecStart":
                try:
                    prog = shlex.split(val, posix=True)
                except ValueError:
                    return None
            elif key == "WorkingDirectory":
                try:
                    parts = shlex.split(val, posix=True)
                    wd = parts[0] if len(parts) == 1 else val
                except ValueError:
                    wd = val
            elif key == "Environment":
                try:
                    for item in shlex.split(val, posix=True):
                        ek, sep, ev = item.partition("=")
                        if sep:
                            env[ek] = ev
                except ValueError:
                    return None
        if not prog:
            return None
        return {"program": prog, "working_dir": wd, "env": env}

    def install(self, program, env):
        restarting = self.installed()
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        wd = os.path.dirname(program[1]) if len(program) > 1 else ENGINE_DIR
        q = lambda s: '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
        lines = ["[Unit]", "Description=Antechamber engine", "", "[Service]",
                 "ExecStart=" + " ".join(q(p) for p in program), "WorkingDirectory=" + wd]
        lines += [f"Environment={q(f'{k}={v}')}" for k, v in env.items()]
        lines += ["Restart=on-failure", "RestartSec=3", "", "[Install]", "WantedBy=default.target", ""]
        tmp = f"{self.file}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        os.replace(tmp, self.file)
        self.run(["systemctl", "--user", "daemon-reload"])
        if self.run(["systemctl", "--user", "enable", "--now", UNIT]):
            raise Stop("systemd refused to start the engine's background service "
                       "(systemctl --user enable --now antechamber.service failed).")
        if restarting and self.run(["systemctl", "--user", "restart", UNIT]):
            raise Stop("systemd refused to restart the engine's background service.")

    def restart(self):
        if self.run(["systemctl", "--user", "restart", UNIT]):
            raise Stop("systemd refused to restart the engine's background service.")

    def remove(self):
        self.run(["systemctl", "--user", "disable", "--now", UNIT])
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.file)
        self.run(["systemctl", "--user", "daemon-reload"])


def remove_own_service(home=None, run=None, system=None, environ=None):
    """Called inside the engine when its last room key was cancelled from another computer: remove the service files
    first, then stop it (stopping ends this very process, so nothing may come after)."""
    paths = Paths(home or os.path.expanduser("~"), environ=environ)
    run, system = run or _real_run, system or sys.platform
    if system == "darwin":
        svc = Launchd(paths, run, os.getuid() if hasattr(os, "getuid") else None)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(svc.file)
        run(["launchctl", "bootout", f"gui/{svc.uid}/{LABEL}"])
    elif system.startswith("linux"):
        svc = Systemd(paths, run)
        run(["systemctl", "--user", "disable", UNIT])
        with contextlib.suppress(FileNotFoundError):
            os.unlink(svc.file)
        run(["systemctl", "--user", "daemon-reload"])
        run(["systemctl", "--user", "stop", "--no-block", UNIT])


def _registry_locked(rooms_path):
    """The registry's own lock, the one a join code is redeemed under (same order as Registry._edit: thread lock,
    then file lock). Every shutdown re-checks the room count and stops the service inside it, so a join either
    finishes first (and the service stays) or waits and finds the engine gone (its code unused)."""
    return rooms.Registry(rooms_path).locked()


def _close_engine(rooms_path, only_if_empty):
    """Set the engine's "closing" state. Call it under _registry_locked, before deciding to stop: from then on a join,
    register or leave is refused ("this engine is shutting down") and its code stays unused. With `only_if_empty`
    (the last room left) it is set only while the registry still has no room, and False means keep the service.
    Full uninstall passes False: it closes whatever the registry holds."""
    reg = rooms.Registry(rooms_path)
    try:
        data = reg._read()
        if data is None:
            return not only_if_empty
        if not rooms.mark_closing(data, only_if_empty):
            return False
        reg._write(data)
    except (OSError, ValueError):
        if only_if_empty:
            return False
        raise Stop("Could not mark the engine as shutting down. Its service, keys and settings are still in place.", 5)
    return True


def remove_own_service_if_unused(home=None, run=None, system=None, sleep=time.sleep, hold=30.0, environ=None):
    """Attempt to remove the service if no rooms remain, returning False if the process survives."""
    # Hold the connect and registry locks until the stop ends this process. If it survives the hold,
    # clear the closing flag before unlocking.
    paths = Paths(home or os.path.expanduser("~"), environ=environ)
    try:
        os.makedirs(paths.config_dir, mode=0o700, exist_ok=True)
        fd = os.open(paths.lock, os.O_WRONLY | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:
            pass
        try:
            with _registry_locked(paths.rooms):
                if not _close_engine(paths.rooms, only_if_empty=True):
                    return False
                deadline = time.monotonic() + hold

                def bounded_run(cmd):
                    remaining = deadline - time.monotonic()
                    return _real_run(cmd, timeout=remaining) if remaining > 0 else 127

                try:
                    remove_own_service(paths.home, run=run or bounded_run, system=system, environ=environ)
                    sleep(max(0, deadline - time.monotonic()))
                finally:
                    reg = rooms.Registry(paths.rooms)
                    data = reg._read()
                    if data is not None and data.pop("closing", None):
                        reg._write(data)
                return False  # the engine process is still alive
        except (OSError, ValueError):
            return False
    finally:
        os.close(fd)


def remove_own_service_later(delay=1.0):
    """remove_own_service_if_unused after the reply has gone out."""
    import threading
    threading.Timer(delay, remove_own_service_if_unused).start()


def _safe_address(url):
    """https, or plain http only to this computer (127.0.0.1 / localhost / ::1)."""
    import urllib.parse
    u = urllib.parse.urlsplit(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1"))


# ---------------------------------------------------------------- the setup itself
def _toml(s):
    return json.dumps(str(s))


def app_label(app):
    return rooms.APP_NAMES.get(app, app)


def parse_app(app):
    """(app id, kind, room name): the three apps are local rooms; anything else names a remote room."""
    raw = str(app or "").strip()
    if raw in rooms.APP_NAMES:
        return raw, "local", None
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    if len(slug) > 60:                  # the id comes from the whole name: long names differing late stay apart
        slug = slug[:51].strip("-") + "-" + hashlib.sha256(slug.encode()).hexdigest()[:8]
    if not slug:
        raise Stop("Name the app to connect: claude-code, codex, antigravity, or a name for a remote room "
                   '(for example "Phone via tunnel").')
    return "remote:" + slug, "remote", raw[:80]


def cli_app(app, room_name=None):
    """The app as typed on the command line: a remote room by its own name (shell-quoted), never its internal
    remote: id, which connect would read as a new name."""
    return shlex.quote(room_name) if room_name else app


# ---------------------------------------------------------------- the 1.5.0 upgrade
CARRIED = ("embedder", "recall")                    # tables carried as they are, beside the stores
NOT_CARRIED = ("shelves", "service", "remote", "postgres")   # service-only settings: set them in engine.toml by hand
NO_PRIVATE_ENGINE = "Apps no longer start a private engine of their own: each one forwards to this engine."
LEGACY_FILES = ("config.toml", "plugin.toml")       # the service's settings first, then the plugin's
OLD_SERVICE = ("An older Antechamber service (1.5.0 or before) is running at {url}. Stop it, then run connect again: "
               "connect moves its settings into the one engine. Nothing was changed.")
_BARE = re.compile(r"[A-Za-z0-9_-]+")
RETIRED_KEYS = ("The shared key and the channel keys no longer work: each app and each former channel now uses its "
                "own room key.")


class Legacy:
    """An earlier install's settings: the files read, their stores ({kind: [tables]}), the tables carried, the
    channel names of its channel keys, whether it had [mcp] settings, the typed Allowed names, the sections not
    carried."""

    def __init__(self):
        self.files, self.adapters, self.tables, self.channels = [], {}, {}, []
        self.mcp, self.allowed, self.skipped, self.port = False, [], [], None

    def store_ids(self):
        return [f"{kind}:{t.get('id') or kind}" for kind, tables in self.adapters.items() for t in tables]


def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    return json.dumps(str(v), ensure_ascii=False)     # dates and times: kept as text


def _toml_key(k):
    return k if _BARE.fullmatch(str(k)) else json.dumps(str(k), ensure_ascii=False)


def _old_port(v):
    """A 1.5.0 [service] port as the engine can use it, or None."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 65535 else None


def _validate_port(port):
    """Validate --port: None or an integer from 1 to 65535."""
    if port is None:
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise Stop(f"Port must be a number from 1 to 65535 (got {port}). Nothing was changed.", 2)
    return port


def _toml_table(header, table):
    return [header] + [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in table.items()] + [""]


def find_legacy(paths):
    """The earlier install's settings in paths.config_dir, or None. A file that cannot be read is skipped."""
    legacy, ids, raw_channels, port_seen = Legacy(), set(), [], False
    for name in LEGACY_FILES:
        path = os.path.join(paths.config_dir, name)
        try:
            with open(path, "rb") as f:
                cfg = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        adapters = cfg.get("adapters") if isinstance(cfg.get("adapters"), dict) else {}
        mcp = cfg.get("mcp") if isinstance(cfg.get("mcp"), dict) else {}
        if not adapters and not mcp:
            continue
        legacy.files.append(path)
        for kind, tables in adapters.items():
            kind = "chatnotes" if kind == "memories" else kind       # the old spelling of the same store
            for t in tables if isinstance(tables, list) else ():
                sid = (t.get("id") if isinstance(t, dict) else None) or kind
                if isinstance(t, dict) and sid not in ids:            # the first file's store of an id wins
                    ids.add(sid)
                    legacy.adapters.setdefault(kind, []).append(dict(t))
        for key in CARRIED:
            if isinstance(cfg.get(key), dict) and key not in legacy.tables:
                legacy.tables[key] = dict(cfg[key])
        if mcp:
            legacy.mcp = True
            chans = mcp.get("channel_keys") if isinstance(mcp.get("channel_keys"), dict) else {}
            raw_channels.extend(chans.values())
        service = cfg.get("service") if isinstance(cfg.get("service"), dict) else {}
        if "port" in service and not port_seen:                      # the first file's port wins
            port_seen, port = True, _old_port(service["port"])
            if port is None:
                legacy.skipped.append(f"[service] port = {_toml_value(service['port'])} (not a port number; the engine "
                                      f"uses {DEFAULT_PORT})")
            elif port != DEFAULT_PORT:
                legacy.port = port                                    # carried: the engine listens where 1.5.0 did
        for key in NOT_CARRIED:
            table = cfg.get(key) if isinstance(cfg.get(key), dict) else {}
            extra = {k for k, v in table.items() if k != "port"
                     and not (k == "extensions" and v == ["mcp_http:register"])}    # what the engine sets anyway
            if extra and f"[{key}]" not in legacy.skipped:
                legacy.skipped.append(f"[{key}]")
    if not legacy.files:
        return None
    legacy.channels = rooms.dedupe_channels(raw_channels)
    notebooks = []
    for t in legacy.adapters.get("user_info", ()):
        folder = os.path.expanduser(str(t.get("folder") or ""))
        if folder:
            folder = folder if os.path.isabs(folder) else os.path.join(paths.config_dir, folder)
            notebooks.append(types.SimpleNamespace(notebook_path=os.path.join(folder, "you.json")))
    legacy.allowed = [str(n).strip() for n in rooms.old_allowed_names(notebooks) if str(n).strip()]
    return legacy


def _channel_app(name):
    """(app id, room name) of a former channel: always a remote room, even when it shares a local app's name. A name
    with no ASCII letters or digits gets a short hash of the name as its id."""
    name = str(name).strip()
    if not re.search(r"[A-Za-z0-9]", name):
        return "remote:channel-" + hashlib.sha256(name.casefold().encode()).hexdigest()[:10], name[:80]
    app, kind, room_name = parse_app(name)
    if kind != "remote":
        app, room_name = parse_app(f"{name} channel")[0], name
    return app, room_name


class Setup:
    def __init__(self, home, run=None, http=None, keychain=None, system=None, ask=None, say=print,
                 sleep=time.sleep, uid=None, interactive=None, health_timeout=60.0, key_file=None, environ=None,
                 open_url=None):
        self.environ = os.environ if environ is None else environ
        self.paths = Paths(home, environ=self.environ)
        self.system = system or sys.platform
        self.http = http or Http()
        self.say = say
        self.ask = ask or input
        self.sleep = sleep
        self.open_url = open_url or webbrowser.open
        self.interactive = sys.stdin.isatty() if interactive is None else interactive
        self.health_timeout = health_timeout
        run = run or _real_run
        uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
        if self.system == "darwin":
            self.service = Launchd(self.paths, run, uid, sleep=sleep)
        elif self.system.startswith("linux"):
            self.service = Systemd(self.paths, run, uid)
        else:
            self.service = None
        state = self._state()
        key_file = key_file or state.get("key_file")
        self.key_file = os.path.abspath(os.path.expanduser(key_file)) if key_file else None
        self.keys = KeyFile(self.key_file) if self.key_file else (keychain or Keychain(self.system))

    # ---- local state (no secrets): this computer's id, the engine's address, the apps connected here
    def _state(self):
        try:
            with open(self.paths.state, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def _save(self, state):
        os.makedirs(self.paths.config_dir, mode=0o700, exist_ok=True)
        tmp = self.paths.state + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1, sort_keys=True)
        os.replace(tmp, self.paths.state)

    def _computer(self, state):
        if not state.get("computer_id"):
            state["computer_id"] = uuid.uuid4().hex
            state["computer_name"] = (platform.node() or "this computer").split(".")[0]
        return state["computer_id"], state.get("computer_name", "")

    @contextlib.contextmanager
    def _locked(self):
        """One connect, disconnect or uninstall at a time on this computer (other processes and threads alike)."""
        created_dirs = []
        cur = os.path.abspath(self.paths.config_dir)
        while cur and not os.path.exists(cur):
            created_dirs.append(cur)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        os.makedirs(self.paths.config_dir, mode=0o700, exist_ok=True)
        fd = os.open(self.paths.lock, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:
            pass
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            if failed and created_dirs:
                with contextlib.suppress(OSError):
                    if os.listdir(self.paths.config_dir) == [os.path.basename(self.paths.lock)]:
                        os.unlink(self.paths.lock)
                for d in created_dirs:
                    try:
                        os.rmdir(d)
                    except OSError:
                        break
            os.close(fd)

    # ---- the engine
    def local_url(self, state=None):
        return f"http://127.0.0.1:{int((state or {}).get('port') or DEFAULT_PORT)}"

    def answers(self, url):
        """The engine's /health as a dict when an Antechamber engine answers at url, else None."""
        status, body = self.http.get(url + "/health")
        return body if status == 200 and isinstance(body, dict) and ("ok" in body or "indexing" in body) else None

    def _probe_health(self, url):
        """(health, answered, status) for url + '/health': health is the Antechamber /health dict when an Antechamber
        engine answered, else None; answered is True whenever anything answered on that port (Antechamber or not);
        status is the HTTP status code or None."""
        if hasattr(self.http, "probe"):
            status, body, answered = self.http.probe(url + "/health")
        else:
            status, body = self.http.get(url + "/health")
            answered = status is not None
        health = body if status == 200 and isinstance(body, dict) and ("ok" in body or "indexing" in body) else None
        return health, answered, status

    def _is_other_engine(self, health):
        """True when `health` is an Antechamber engine running from a different settings file than ours."""
        if not isinstance(health, dict):
            return False
        cfg = health.get("config")
        if not isinstance(cfg, str) or not cfg or cfg == "MISSING":
            return False
        return os.path.realpath(os.path.expanduser(cfg)) != os.path.realpath(self.paths.settings)

    def _existing_port(self, state):
        if state.get("port"):
            return int(state["port"])
        try:
            with open(self.paths.settings, "rb") as f:
                p = (tomllib.load(f).get("service") or {}).get("port")
            if _old_port(p) is not None:
                return p
        except (OSError, tomllib.TOMLDecodeError):
            pass
        return DEFAULT_PORT

    def _service_other_config(self):
        """The settings path (or service file) of an installed background service belonging to another engine,
        or None."""
        if not (self.service and self.service.installed()):
            return None
        cur = self.service.read()
        if cur is None:
            return self.service.file if self.paths.is_alternate_dir else None
        cfg = cur["env"].get("ANTECHAMBER_CONFIG")
        if not isinstance(cfg, str) or not cfg.strip():
            return self.paths.default_settings if self.paths.is_alternate_dir else None
        cfg = cfg.strip()
        if os.path.realpath(os.path.expanduser(cfg)) != os.path.realpath(self.paths.settings):
            return cfg
        return None

    def _service_matches_paths(self):
        if not (self.service and self.service.installed()):
            return False
        if not self.paths.is_alternate_dir:
            return True
        return self._service_other_config() is None

    def _check_fresh_engine_conflict(self, owner=None, have_owner=False):
        """Stop (exit 4) before writing anything if starting a fresh engine in an alternate config folder would
        overwrite an existing background service or owner credential under this user account."""
        if not self.paths.is_alternate_dir:
            return
        other_cfg = self._service_other_config()
        if other_cfg:
            raise Stop(f"Another Antechamber engine is already installed as this account's {self.service.name} "
                       f"({other_cfg}). Starting a second engine under the same user account would overwrite "
                       "that service. Use a separate OS user account or uninstall the existing engine first. "
                       "Nothing was changed.", 4)
        if have_owner and owner:
            raise Stop(f"An owner credential is already saved in {self.keys.where}. Starting a fresh engine here "
                       "would overwrite it. Use a separate OS user account or uninstall the existing engine first. "
                       "Nothing was changed.", 4)

    def wait_for_health(self, url):
        """Returns once /health says ok or indexing; anything else after the timeout stops connect (nothing is registered)."""
        tries = max(1, int(self.health_timeout / 0.5))
        last = None
        for _ in range(tries):
            last = self.answers(url)
            if _health_ok(last):
                return True
            self.sleep(0.5)
        log = os.path.join(self.paths.logs, "engine.log")
        if last is not None:
            raise Stop("The engine is running but isn't ready yet (it may still be reading your notes for the first "
                       f"time). Run connect again in a few minutes. If it keeps saying this, look at its log: {log}.")
        raise Stop(f"The engine did not start. Its log is at {log}.")

    def _make_healthy(self, state, url, health):
        """The engine on this computer, answering and usable: register immediately if ok or indexing, restart once
        if dead or unhealthy."""
        if _health_ok(health):
            return
        if health is None:
            return self._restart(state, "isn't answering")
        try:
            return self.wait_for_health(url)
        except Stop:
            return self._restart(state, "isn't healthy")

    def _engine_here(self, state):
        return state.get("role") == "host" or os.path.exists(self.paths.rooms) or self._service_matches_paths()

    def _program(self):
        return service_program(self.paths)

    def _service_stale(self):
        return bool(self.service and service_stale(self.service, self.paths))

    def _service_status(self):
        if not self.service:
            return "none", None
        return service_status(self.service, self.paths)

    def _note_older_plugin(self, installed_version):
        if not getattr(self, "_noted_older", False):
            self._noted_older = True
            self.say(f"The installed engine ({installed_version}) is newer than this plugin ({package_version()}); "
                     "leaving the engine as it is.")

    def _need_service(self):
        if self.service is None:
            raise Stop(f"This computer's system ({self.system}) isn't supported yet: the engine runs on macOS and Linux.")
        return self.service

    def find_embedder(self):
        """The first Ollama model that answers a test embed, as {model, dims}; None means words only."""
        status, tags = self.http.get(OLLAMA + "/api/tags")
        if status != 200 or not isinstance(tags, dict):
            self.say("Ollama isn't running on this computer, so no embedder was found.")
            self.say(WORDS_ONLY)
            return None
        for attempt in range(3):
            names = [m.get("name") or m.get("model") for m in tags.get("models") or [] if isinstance(m, dict)]
            names = [n for n in names if isinstance(n, str) and n]
            looks = [n for n in names if "embed" in n.lower() or n.lower().startswith(("bge", "all-minilm"))]
            looks.sort(key=lambda n: (not n.startswith("qwen3-embedding"), n))
            for model in looks:
                st, out = self.http.post(OLLAMA + "/api/embed", {"model": model, "input": "test"}, timeout=120)
                vec = (out or {}).get("embeddings", [[]])[0] if st == 200 and isinstance(out, dict) else None
                if isinstance(vec, list) and vec:
                    self.say(f"Found the embedder {model} in Ollama: search will work by meaning as well as by words.")
                    return {"model": model, "dims": len(vec)}
            self.say(f"Ollama is running but has no model for search by meaning. The suggested one is "
                     f"{SUGGESTED_MODEL}; to add it, run: ollama pull {SUGGESTED_MODEL}")
            if not self.interactive or attempt == 2:
                break
            if self.ask("Run that in another window, then press Enter to check again, or type skip: ").strip().lower() == "skip":
                break
            status, tags = self.http.get(OLLAMA + "/api/tags")
            if status != 200 or not isinstance(tags, dict):
                break
        self.say(WORDS_ONLY)
        return None

    def _write_settings(self, port, embedder, legacy=None):
        lines = [HEADER, "", "[service]", f"port = {port}", 'extensions = ["mcp_http:register"]',
                 "require_room_key = true", "",
                 "[rooms]", f"path = {_toml(self.paths.rooms)}", "", "[index]", f"dir = {_toml(self.paths.index)}", ""]
        tables = legacy.tables if legacy else {}
        if "embedder" in tables:
            lines += _toml_table("[embedder]", tables["embedder"])
        elif embedder:
            lines += ["[embedder]", 'backend = "ollama"', f"url = {_toml(OLLAMA)}", f"model = {_toml(embedder['model'])}",
                      f"dims = {int(embedder['dims'])}", ""]
        if "recall" in tables:
            lines += _toml_table("[recall]", tables["recall"])
        ids = set()
        for kind, insts in (legacy.adapters if legacy else {}).items():      # the earlier stores, as they were
            for inst in insts:
                ids.add(inst.get("id") or kind)
                lines += _toml_table(f"[[adapters.{_toml_key(kind)}]]", inst)
        if "notes" not in ids:
            lines += ["[[adapters.notes]]", 'id = "notes"', 'name = "My notes"', f"folder = {_toml(self.paths.notes)}", ""]
        os.makedirs(self.paths.notes, exist_ok=True)
        tmp = self.paths.settings + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        os.replace(tmp, self.paths.settings)

    def _start_new_engine(self, state, legacy=None, port=None, port_given=False):
        service = self._need_service()
        if legacy and "embedder" in legacy.tables:
            embedder = None
            self.say("Kept the embedder from your earlier settings.")
        else:
            embedder = self.find_embedder()
        port = int(port or state.get("port") or (legacy.port if legacy else None) or DEFAULT_PORT)
        self._write_settings(port, embedder, legacy)
        cid, cname = self._computer(state)
        owner = rooms.Registry(self.paths.rooms).create_owner(computer_id=cid, computer_name=cname)
        try:
            self.keys.set("owner", owner)        # the only copy: without it nothing is set up (no service, no state)
        except BaseException:
            for p in (self.paths.rooms, self.paths.rooms + ".lock"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(p)
            raise
        state.update({"role": "host", "port": port, "engine": self.local_url({"port": port})})
        if self.key_file:
            state["key_file"] = self.key_file
        self._save(state)
        service.install(*self._program())
        self.wait_for_health(state["engine"])
        self.say(f"Started a new engine on this computer. It runs in the background as a {service.name} and "
                 "starts again when you log in.")
        self.say(f"Settings: {self.paths.settings}. Notes folder: {self.paths.notes}.")
        if legacy:
            self.say(f"Moved your earlier settings into the engine ({', '.join(legacy.files)}, left as they were): "
                     f"stores {', '.join(legacy.store_ids()) or 'none'}.")
            if legacy.port and not port_given:
                self.say(f"Kept the port from your earlier settings: {legacy.port}.")
            if legacy.skipped:
                self.say("Not moved (service-only settings; add them to the engine's settings by hand if you need "
                         "them): " + ", ".join(legacy.skipped) + ".")
        return owner

    def _restart(self, state, why="isn't answering"):
        service = self._need_service()
        self.say(f"The engine on this computer {why}; restarting it.")
        if not os.path.exists(self.paths.settings):
            raise Stop(f"The engine's settings file is missing ({self.paths.settings}). Run {run_command(['uninstall'])}, "
                       "then connect again; your notes are kept.")
        if service.installed() and not self._service_stale():
            service.restart()
        else:
            service.install(*self._program())
        self.wait_for_health(state.get("engine") or self.local_url(state))
        self.say("The engine is running again.")

    def _check_port_conflict(self, state, here, legacy, port, owner=None, have_owner=False):
        """Validate --port against an existing engine and stop (exit 4) before writing anything if something other
        than this engine already answers on the chosen port. Returns (chosen_port, url, health)."""
        if here:
            current_port = self._existing_port(state)
            if port is not None and port != current_port:
                raise Stop(f"This engine is already set up on port {current_port}, not {port}. "
                           "An existing engine keeps its port. Nothing was changed.", 2)
            url = state.get("engine") or self.local_url({"port": current_port})
            health, answered, status = self._probe_health(url)
            if (status == 200 and health is None) or self._is_other_engine(health):
                raise Stop(f"Port {current_port} is already in use by something other than this engine ({url}). "
                           f"Stop what is listening on port {current_port}, then run connect again. "
                           "Nothing was changed.", 4)
            return current_port, url, health
        chosen_port = port or int(state.get("port") or (legacy.port if legacy else None) or DEFAULT_PORT)
        url = self.local_url({"port": chosen_port})
        if legacy:
            # 1.5.0 upgrade guard: any Antechamber /health on the legacy or default port stops connect whatever
            # --port is and whatever config path that service reports (a 1.5.0 service reports config.toml).
            for p in dict.fromkeys(p for p in (legacy.port, DEFAULT_PORT) if p):
                if p == chosen_port:
                    break
                old = self.local_url({"port": p})
                if self.answers(old) is not None:
                    raise Stop(OLD_SERVICE.format(url=old), 4)
        health, answered, status = self._probe_health(url)
        if legacy:
            if health is not None and (chosen_port in (legacy.port, DEFAULT_PORT) or not self._is_other_engine(health)):
                raise Stop(OLD_SERVICE.format(url=url), 4)
            if chosen_port == legacy.port and DEFAULT_PORT != chosen_port:
                old = self.local_url({"port": DEFAULT_PORT})
                if self.answers(old) is not None:
                    raise Stop(OLD_SERVICE.format(url=old), 4)
        if answered:
            if health is None:
                raise Stop(f"Port {chosen_port} is already in use (something else answered at {url}). "
                           "Pick a free port with --port PORT, or stop what is listening there, then run "
                           "connect again. Nothing was changed.", 4)
            if self._is_other_engine(health):
                raise Stop(f"Port {chosen_port} is already in use by another Antechamber engine ({url}). "
                           "Pick a free port with --port PORT, or stop it first, then run connect again. "
                           "Nothing was changed.", 4)
            if have_owner and not owner:
                raise Stop(f"An Antechamber engine is already running at {url} (port {chosen_port}), but this "
                           "computer doesn't hold its owner credential, so it can't add a key here. Get a join "
                           f"code from the computer that set it up ({run_command(['engine', 'code'])}), then "
                           "run connect again with --join and the code. Nothing was changed.", 4)
        return chosen_port, url, health

    # ---- connect
    def connect(self, app, join=None, engine=None, agents=(), plugin=None, where=None, new_agents=(), dry_run=False,
                extension_dir=None, port=None):
        """`agents`: existing agents to reuse, by id or name (a name no agent has makes a new one); `new_agents`:
        names for new agents. Neither given: the owner picks when asked, else one agent named after the app.
        `dry_run`: say what the upgrade from an earlier install would change, and change nothing."""
        if dry_run:
            return self.dry_run(app, port=port)
        self._first_install = False
        self._noted_older = False
        done = self._connect(app, join, engine, agents, plugin, where, new_agents, extension_dir, port=port)
        if done == 0 and parse_app(app)[0] == "codex":
            self.say(CODEX_HOOKS)
        if done == 0 and self._first_install:
            self.say(f"To add your own notes or chat folders, start with: {run_command('store look <path>')}")
        return done

    def _connect(self, app, join, engine, agents, plugin, where, new_agents, extension_dir=None, port=None):
        original = app
        app, kind, room_name = parse_app(app)
        port = _validate_port(port)
        if port is not None and join:
            raise Stop("--port is only used when starting a new local engine, not with --join. Nothing was changed.", 2)
        setup = self.setup_of(app)
        raw_app = original.strip() if room_name else app
        chosen = [a.strip() for a in agents if a and a.strip()] + \
                 [{"new": a.strip()} for a in new_agents if a and a.strip()]
        self._agents_given = bool(chosen)
        self._owner_made = False      # F5: set only by the run that creates the owner credential
        agents = chosen or [{"default": app.split(":")[-1]}]   # never another room's agent of that name
        plugin = plugin or "antechamber"
        if extension_dir is not None:
            if plugin != extensions.SCRIPTORIUM_PLUGIN:
                raise Stop("--extension-dir is only used with --plugin scriptorium. Nothing was changed.", 2)
            if join:
                raise Stop("The Scriptorium add-on must be installed on the engine's computer, not with --join. "
                           "Nothing was changed.", 2)
            try:
                extensions.check_install(extension_dir, self.paths.scriptorium_ext)
            except ValueError as e:
                raise Stop(f"{e} Nothing was changed.", 2) from None
        if not join:
            pre_state = self._state()
            if pre_state.get("role") == "joined":
                if port is not None:
                    raise Stop("This computer joined an engine on another computer, so --port does not apply here. "
                               "Nothing was changed.", 2)
            else:
                pre_here = self._engine_here(pre_state)
                if pre_here and port is not None:
                    current_port = self._existing_port(pre_state)
                    if port != current_port:
                        raise Stop(f"This engine is already set up on port {current_port}, not {port}. "
                                   "An existing engine keeps its port. Nothing was changed.", 2)
        self.keys.check()
        with self._locked():
            state = self._state()
            if join:
                return self._join(state, app, setup, room_name, join, engine, agents, plugin, raw_app)
            if state.get("role") == "joined":
                if port is not None:
                    raise Stop("This computer joined an engine on another computer, so --port does not apply here. "
                               "Nothing was changed.", 2)
                if extension_dir is not None:
                    raise Stop("This computer joined an engine on another computer. Install the Scriptorium add-on "
                               "on the engine's computer, not here. Nothing was changed.", 2)
                if not self._stored(app, setup, raw=True):
                    raise Stop(f"This computer joined an engine on another computer. To add {app_label(app)}, run "
                               f"{run_command(['engine', 'code', raw_app])} on that computer, then connect again here with --join "
                               "and the code.", 4)
                return self._reuse(state, app, setup, plugin, raw_app)
            if extension_dir is not None:
                try:
                    extensions.check_install(extension_dir, self.paths.scriptorium_ext)
                    cur_cfg = tomllib.loads(self._read_settings_text()) if os.path.exists(self.paths.settings) else None
                    extensions.find_scriptorium_root(self.paths, self.environ, cur_cfg)
                except ValueError as e:
                    raise Stop(f"{e} Nothing was changed.", 2) from None
            owner = self.keys.get("owner")
            here = self._engine_here(state)
            legacy = find_legacy(self.paths)
            channels = self._channel_rooms(legacy) if legacy else []   # checked before anything is started or written
            chosen_port, url, health = self._check_port_conflict(state, here, legacy, port,
                                                                 owner=owner, have_owner=True)
            if not here:
                self._check_fresh_engine_conflict(owner=owner, have_owner=True)
            if here and not owner:
                raise Stop(f"The engine on this computer is set up, but its owner credential is missing from "
                           f"{self.keys.where}, so no app can be added. Run {run_command(['uninstall'])} (your notes are "
                           "kept), then connect again.", 4)
            if here and self.service and self.service.installed():
                svc_state, installed_ver = self._service_status()
                if svc_state == "rewrite":
                    self._restart(state, "needs to update its background service")
                    health = self.answers(url)
                elif svc_state == "newer":
                    self._note_older_plugin(installed_ver)
            if not _health_ok(health):
                if here:
                    self._make_healthy(state, url, health)
                elif health is not None:
                    raise Stop(f"An Antechamber engine is already running at {url}, but this computer doesn't hold "
                               "its owner credential, so it can't add a key here. Get a join code from the computer "
                               f"that set it up ({run_command(['engine', 'code'])}), then run connect again with --join and the "
                               "code.", 4)
                else:
                    if not owner and self.interactive and where is None:
                        pick = self._ask_choice(
                            "No engine is running on this computer.\n"
                            "  1  Start a new engine here (pick this for your first computer)\n"
                            "  2  Join an engine you already run on another computer, with a code from it\n"
                            "Type 1 or 2: ", {"1", "2"})
                        if pick == "2":
                            code = self.ask(f"Join code (the whole code from {run_command(['engine', 'code'])}): ").strip()
                            return self._join(state, app, setup, room_name, code, engine, agents, plugin, raw_app)
                    if where is None:
                        where = self._ask_choice("Run the engine on this computer (local) or in the cloud? "
                                                 "Type local or cloud: ", {"local", "cloud"}) if self.interactive else "local"
                    if where == "cloud":
                        raise Stop("The cloud engine isn't available yet in this version. Run connect again and "
                                   "pick local.", 2)
                    owner = self._start_new_engine(state, legacy, port=chosen_port, port_given=(port is not None))
                    self._owner_made = True
                    self._first_install = True
                    state = self._state()
                    health = self.answers(state["engine"])
            if here:
                try:
                    rooms.Registry(self.paths.rooms).reopen(owner)
                except (OSError, ValueError):
                    raise Stop("Could not reopen the engine's room registry. Check that it is readable and "
                               "writable, then run connect again.", 5) from None
            if legacy:
                self._migrate_rooms(owner, state, legacy, channels)
                state = self._state()
            if extension_dir is not None:
                self._install_scriptorium(state, app, setup, extension_dir)
                health = self.answers(state.get("engine") or self.local_url(state))
            res = self._register(state, app, setup, kind, room_name, agents, plugin, owner)
            if res == 0 and health and health.get("indexing") is True and health.get("ok") is not True:
                self.say("The engine is still indexing your notes in the background; search will fill in as it finishes.")
            return res

    def _scriptorium_answers(self, url, stored=None):
        """True when POST /mcp/scriptorium is mounted and answering on the engine (200 with result, or 401 when no
        valid room key is sent yet; 404 means the add-on is not loaded)."""
        headers = {"Authorization": f"Bearer {stored['key']}"} if stored and stored.get("key") else {}
        status, body = self.http.post(
            url + "/mcp/scriptorium",
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            timeout=10,
            headers=headers,
        )
        if stored and stored.get("key"):
            return (status == 200 and isinstance(body, dict) and "result" in body) or status == 401
        return status in (200, 401)

    def _install_scriptorium(self, state, app, setup, extension_dir):
        """Copy the validated Scriptorium add-on into extensions/scriptorium/, update engine.toml, restart the engine,
        and verify /mcp/scriptorium answers."""
        raw_text = self._read_settings_text()
        cur_cfg = tomllib.loads(raw_text)
        ext_mcp = os.path.join(self.paths.scriptorium_ext, "mcp")
        try:
            root_info = extensions.find_scriptorium_root(self.paths, self.environ, cur_cfg)
            new_text, toml_changed = extensions.update_engine_toml(
                raw_text, ext_mcp, root_info, config_dir=self.paths.config_dir
            )
            plan = extensions.install_bundle(extension_dir, self.paths.scriptorium_ext)
        except (OSError, ValueError) as e:
            raise Stop(f"{e} Nothing was changed.", 2) from None
        os.makedirs(root_info["root"], exist_ok=True)
        if toml_changed:
            self._write_settings_text(new_text)
        url = state.get("engine") or self.local_url(state)
        stored = self._stored(app, setup)
        need_restart = plan["action"] in ("install", "update") or toml_changed or not self._scriptorium_answers(url, stored)
        if need_restart:
            service = self._need_service()
            if service.installed() and not self._service_stale():
                service.restart()
            else:
                service.install(*self._program())
            self.wait_for_health(url)
        if not self._scriptorium_answers(url, stored):
            log = os.path.join(self.paths.logs, "engine.log")
            raise Stop(f"The engine restarted, but /mcp/scriptorium did not answer. Check the engine log at {log}.", 5)
        if plan["action"] == "install":
            self.say(f"Installed the Scriptorium add-on ({plan['version']}) into {self.paths.scriptorium_ext}.")
        elif plan["action"] == "update":
            self.say(f"Updated the Scriptorium add-on from {plan['previous']} to {plan['version']}.")
        else:
            self.say(f"Scriptorium add-on ({plan['version']}) is already up to date.")
        if root_info["write"]:
            if root_info["source"] == "default":
                self.say(f"Scriptorium folder: {root_info['root']}.")
            else:
                self.say(f"Kept Scriptorium folder from {root_info['source']}: {root_info['root']}.")

    def _channel_rooms(self, legacy):
        """(app id, room name, setup id) for each former channel, deduplicated by casefold.
        Two distinct names that map to the same base id each get a short hash of their name appended."""
        names = rooms.dedupe_channels(legacy.channels)
        mapped = [(name, *_channel_app(name)) for name in names]
        counts = {}
        for _, app, _ in mapped:
            counts[app] = counts.get(app, 0) + 1
        out, used = [], set()
        for name, app, room_name in mapped:
            if counts[app] > 1 or app in used:
                app = rooms._distinct_app(app, name, used)
            used.add(app)
            out.append((app, room_name, self.setup_of(app).id))
        return out

    def _migrate_rooms(self, owner, state, legacy, channels):
        """Once per engine: each channel key becomes a room with its own new key, kept in the keychain like a remote
        room connect made; private access only where the old Allowed list named the channel.
        Order: store every migrated room's key first, then register rooms, then mark migrated last. A keychain
        failure leaves nothing registered or marked, so re-running connect retries cleanly."""
        reg = rooms.Registry(self.paths.rooms)
        if reg.legacy_migrated():
            return
        cid, cname = self._computer(state)
        try:
            plan = reg.plan_legacy(owner, cid, channels)
        except ValueError as e:
            raise Stop(f"Could not move the old channels into rooms: {e}. Nothing more was changed.", 2) from None
        if plan is None:
            return
        engine = state.get("engine") or self.local_url(state)
        stored_accounts, registered = [], False
        try:
            for item in plan:
                if item["key"] is not None:
                    acct = key_name(item["app"], item["setup"])
                    self.keys.set(acct, json.dumps(
                        {"key": item["key"], "badges": {}, "agents": {}, "room": item["room_id"], "engine": engine}))
                    stored_accounts.append(acct)
            spec = [(item["app"], item["channel"], item["setup"], item["room_id"], item["key"]) for item in plan]
            try:
                got = reg.migrate_legacy(owner, cid, cname, spec, legacy.allowed, mark=False)
            except ValueError as e:
                raise Stop(f"Could not move the old channels into rooms: {e}. Nothing more was changed.", 2) from None
            if got is None:
                return
            registered = True
            for made in got["rooms"]:
                room, app = made["room"], made["room"]["app"]
                setup = AppSetup(made["setup"], None, True)
                if made["key"]:
                    self._remember(state, app, setup, room["id"], "antechamber")
            reg.mark_legacy_migrated(owner)
        except BaseException:
            if not registered:
                for acct in stored_accounts:
                    with contextlib.suppress(Exception):
                        self.keys.delete(acct)
            raise
        for made in got["rooms"]:
            room, app = made["room"], made["room"]["app"]
            setup = AppSetup(made["setup"], None, True)
            if made["key"]:
                self.say(f"The channel {made['channel']} is now the room {room['name']} ({room['id']}); its new key is "
                         f"in {self.keys.where} under {key_name(app, setup.id)}. "
                         + ("Your old Allowed list named it, so " if room["private"] else "")
                         + self._private_line(room["id"], room["private"]).replace("It can see", "it can see", 1))
            else:
                self.say(f"The channel {made['channel']} already has a room ({room['id']}); it keeps its key and switch.")
        if got["old_names"]:
            self.say("From your old list, not connected (they grant nothing): " + ", ".join(got["old_names"]) + ".")
        if legacy.mcp:
            self.say(RETIRED_KEYS)
        self.say(NO_PRIVATE_ENGINE)

    def dry_run(self, app, port=None):
        """What connect would move from an earlier install, said plainly. Reads files only (except when --port is
        given, which also checks that the port is free): no keychain, no service changes, and nothing written."""
        parse_app(app)
        port = _validate_port(port)
        state = self._state()
        here = self._engine_here(state)
        legacy = find_legacy(self.paths)
        if port is not None:
            if state.get("role") == "joined":
                raise Stop("This computer joined an engine on another computer, so --port does not apply here. "
                           "Nothing was changed.", 2)
            self._check_port_conflict(state, here, legacy, port)
        self.say("Dry run: nothing was changed.")
        if not legacy:
            self.say("No earlier Antechamber settings (1.5.0 or before) were found on this computer, so there is "
                     "nothing to move.")
            if port is not None and not here:
                self.say(f"It would listen on port {port}.")
            return 0
        self.say(f"Found earlier settings: {', '.join(legacy.files)}. They would be left as they are.")
        if here:
            self.say("The engine is already set up here, so its stores stay as they are.")
        else:
            self.say("The new engine would carry these stores: " + (", ".join(legacy.store_ids()) or "none") + ".")
            self.say("It would keep the embedder from those settings." if "embedder" in legacy.tables
                     else "It would look for an embedder in Ollama.")
            if port is not None:
                self.say(f"It would listen on port {port}.")
            elif legacy.port:
                self.say(f"It would keep the port from those settings: {legacy.port}.")
            if legacy.skipped:
                self.say("Not moved (service-only settings): " + ", ".join(legacy.skipped) + ".")
        done = None
        try:
            done = rooms.Registry(self.paths.rooms).legacy_migrated()
        except (OSError, ValueError):
            done = None
        if done:
            self.say(f"The old channels were already moved into rooms ({done}).")
            return 0
        allowed = {n.casefold() for n in legacy.allowed}
        channel_rooms = self._channel_rooms(legacy)
        for app_id, name, _ in channel_rooms:
            self.say(f"The channel {name} would become its own room with a new key; "
                     + ("it would see your private facts (your old Allowed list names it)." if name.casefold() in allowed
                        else "it would not see your private facts.")
                     + f" [{app_id}]")
        channels = {name.casefold() for _, name, _ in channel_rooms}
        old = sorted({n for n in legacy.allowed if n.casefold() not in channels})
        if old:
            self.say("From your old list, not connected (they would grant nothing): " + ", ".join(old) + ".")
        if legacy.mcp:
            self.say(RETIRED_KEYS.replace("no longer work", "would stop working").replace("now uses", "would use"))
        self.say("Run the same command without --dry-run to do it.")
        return 0

    def setup_of(self, app):
        """The app setup this connect, disconnect or join runs in (from the environment)."""
        return resolve_setup(app, self.environ, self.paths.home)

    def _say_shared(self, stored):
        """The plain warning when one setup's key carries two or more agents."""
        if len((stored or {}).get("agents") or {}) >= 2:
            self.say(SHARED_KEY)

    def _ask_choice(self, prompt, options):
        for _ in range(3):
            got = self.ask(prompt).strip().lower()
            if got in options:
                return got
        raise Stop("No choice made; nothing was changed.")

    def _remember(self, state, app, setup, room_id, plugin):
        entry = state.setdefault("apps", {}).setdefault(entry_name(app, setup), {"room": room_id, "plugins": []})
        entry.update({"room": room_id, "app": app, "setup": setup.id, "key": key_name(app, setup.id)})
        if plugin not in entry["plugins"]:
            entry["plugins"].append(plugin)
        if self.key_file:
            state["key_file"] = self.key_file
        self._save(state)

    def _stored(self, app, setup, raw=False):
        """This setup's credentials from the keychain. The default setup takes over a key kept under the older name
        room:<app> (moved, then the old name is removed)."""
        name = key_name(app, setup.id)
        value = self.keys.get(name)
        if not value and setup.default:
            old = self.keys.get(f"room:{app}")
            if old:
                self.keys.set(name, old)
                self.keys.delete(f"room:{app}")
                value = old
        if raw:
            return value
        try:
            data = json.loads(value) if value else None
        except ValueError:
            return None
        return data if isinstance(data, dict) and data.get("key") else None

    @staticmethod
    def _private_line(room_id, on):
        """The room's actual private switch, with the command that flips it."""
        if on:
            return f"It can see your private facts. To switch that off: {run_command(['room', 'private', room_id, 'off'])}"
        return f"{PRIVATE_OFF} To switch it on: {run_command(['room', 'private', room_id, 'on'])}"

    def _say_private_now(self, stored):
        """A reconnect reports the switch as the engine has it (an engine too old to say is left unmentioned)."""
        me = getattr(self, "_me", None) or {}
        if "private" in me:
            self.say(self._private_line(me.get("room") or stored.get("room"), bool(me["private"])))

    def _key_status(self, stored):
        """"valid", "refused" (the engine no longer knows this key: it was cancelled) or "unknown" (no answer)."""
        url = (stored.get("engine") or "").rstrip("/")
        if not url:
            return "unknown"
        status, body = self.http.get(url + "/antechamber/rooms/me",
                                     headers={"Authorization": f"Bearer {stored['key']}"})
        self._me = body if status == 200 and isinstance(body, dict) else {}
        return "valid" if status == 200 else "refused" if status == 401 else "unknown"

    def _healthy_elsewhere(self, url, joining=False):
        """An engine on another computer, answering and ok; else stop (nothing is registered or remembered)."""
        health = self.answers(url)
        if health is None:
            raise Stop(f"No engine answers at {url}. " + ("Joining never starts a new engine: check the address and "
                       "that the engine's computer is on, then try again." if joining else "Check that the engine's "
                       "computer is on, then run connect again; nothing was changed."), 5)
        if not _health_ok(health):
            raise Stop(f"The engine at {url} answers but isn't ready (it may still be reading notes, or its settings "
                       "need fixing on its own computer). Nothing was changed; try again in a few minutes.", 5)

    def _disconnected(self, app, raw_app):
        return Stop(f"{app_label(app)} was disconnected from the engine, so its key no longer works. Get a new code "
                    f"with {run_command(['engine', 'code', raw_app])} on the engine's computer, then run connect again here with "
                    "--join and the code.", 4)

    def _reuse(self, state, app, setup, plugin, typed):
        stored = self._stored(app, setup)
        if not stored:
            raise self._disconnected(app, typed)
        status = self._key_status(stored)
        if status == "refused":
            self.keys.delete(key_name(app, setup.id))
            raise self._disconnected(app, typed)
        if status == "unknown":
            raise Stop(f"The engine at {stored.get('engine')} isn't answering. It runs on another computer, so connect "
                       "won't start one here. Check that the engine's computer is on, then run connect again; "
                       "nothing was changed.", 5)
        self._healthy_elsewhere((stored.get("engine") or "").rstrip("/"))
        self._bind_setup(stored, setup)
        self._remember(state, app, setup, stored.get("room"), plugin)
        self.say(f"{app_label(app)} already has its key on this computer; this plugin uses the same one.")
        self._say_private_now(stored)
        self._say_shared(stored)
        return 0

    def _bind_setup(self, stored, setup):
        """A joined room from before setups is bound in the engine to the setup it runs in (the owner's computer does
        this through adopt_setup). An engine too old to know the route keeps the room as it is."""
        if not setup.default:
            return
        url = (stored.get("engine") or "").rstrip("/")
        self.http.post(url + "/antechamber/rooms/setup", {"setup": setup.id, "default_setup": True},
                       headers={"Authorization": f"Bearer {stored['key']}"})

    def _register(self, state, app, setup, kind, room_name, agents, plugin, owner):
        reg = rooms.Registry(self.paths.rooms)
        cid, cname = self._computer(state)
        where = {"setup": setup.id, "default_setup": setup.default, "setup_name": setup.name}
        stored = self._stored(app, setup)
        if stored and reg.identify(stored["key"]) is not None:
            held = stored.get("agents") or {}
            # ids only: a bare name always goes to the engine, which reaches owner-origin agents only and refuses
            # a name several of them share
            # (a record from before engine-issued ids keys its badges by name, and a name may itself start with
            # "agent_": only the ids the engine issued, kept under "agents", count)
            known = set(held)
            # no agents named: the room keeps the ones it has (a second plugin on the same app adds none)
            missing = [a for a in agents if isinstance(a, dict) or a not in known] \
                if getattr(self, "_agents_given", True) else []
            if missing:
                try:      # badges only for agents this room doesn't carry yet; the key stays
                    got = reg.enrol(owner, app, cid, cname, kind=kind, agents=missing, **where)
                except ValueError as e:
                    raise Stop(f"{e}. Nothing was changed.", 2) from None
                if got["room"]["id"] == stored["room"] and got["badges"]:
                    stored.setdefault("badges", {}).update(got["badges"])
                    stored.setdefault("agents", {}).update(_agent_ids(got["agents"]))
                    self.keys.set(key_name(app, setup.id), json.dumps(stored))
            if setup.default:      # a room from before setups is this app's default setup
                with contextlib.suppress(ValueError):      # another room has it already: this one stays as it is
                    reg.adopt_setup(owner, stored["room"], setup.id, True)
            self._remember(state, app, setup, stored["room"], plugin)
            room = reg.find_room(owner, stored["room"])      # its private switch is never changed here
            self.say(f"{app_label(app)} already has its key on this computer; this plugin uses the same one. "
                     + self._private_line(room["id"], room.get("private")))
            self._say_shared(stored)
            return 0
        if not getattr(self, "_agents_given", True) and self.interactive:
            agents = self._pick_agents(reg, owner, app, agents)
        try:
            got = reg.enrol(owner, app, cid, cname, kind=kind, name=room_name, agents=agents, **where)
            if got["key"] is None:   # the room is here but its key was lost from the keychain: a new key replaces it
                got = reg.rotate_room_key(owner, got["room"]["id"], agents)
        except ValueError as e:
            raise Stop(f"{e}. Nothing was changed.", 2) from None
        stored = {"key": got["key"], "badges": got["badges"], "agents": _agent_ids(got["agents"]),
                  "room": got["room"]["id"], "engine": state.get("engine") or self.local_url(state)}
        self.keys.set(key_name(app, setup.id), json.dumps(stored))
        self._remember(state, app, setup, got["room"]["id"], plugin)
        room = got["room"]
        said = f"Connected {room['name']}. Its key is saved in {self.keys.where}. "
        if not self._ask_private(reg, owner, room, said):
            # a new room starts off; a room whose lost key was replaced keeps its switch, reported as it is
            self.say(said + (self._private_line(room["id"], True) if room.get("private") else PRIVATE_OFF))
        self._say_shared(stored)
        return 0

    def _ask_private(self, reg, owner, room, said):
        """F5: asked exactly once, in the connect run that created the owner credential, for the room that run
        created (no unless the owner says yes). Returns False for any other run (nothing is said then)."""
        if not getattr(self, "_owner_made", False):
            return False
        self._owner_made = False
        allowed = self.interactive and self.ask(
            f"{room['name']} is the first app on this engine. May it see your private facts? "
            "Type yes or no (no if unsure): ").strip().lower() in ("yes", "y")
        if allowed:
            reg.set_room_private(owner, room["id"], True)
            self.say(f"{said}{room['name']} can see your private facts. To switch that off: "
                     f"{run_command(['room', 'private', room['id'], 'off'])}")
        else:
            self.say(f"{said}{PRIVATE_OFF} To switch it on: {run_command(['room', 'private', room['id'], 'on'])}")
        return True

    def _pick_agents(self, reg, owner, app, default):
        """The owner picks which agents this app carries: existing ones (one journal across every app they are in)
        or new ones. Asked only when the engine already has agents and none were named on the command line."""
        existing = reg.list_agents(owner)
        if not existing:
            return default
        lines = [f"Agents on this engine (an agent keeps one journal in every app it is in):"]
        for n, a in enumerate(existing, 1):
            where = f"in {len(a['rooms'])} app{'s' if len(a['rooms']) != 1 else ''}" if a["rooms"] else "in no app now"
            came = {rooms.JOIN: ", made by a joining room",
                    rooms.UNKNOWN: ", origin unknown: reach it by id"}.get(a.get("origin"), "")
            lines.append(f"  {n}  {a['name']}  ({a['id']}, {where}{came})")
        lines.append(f"Which agents should {app_label(app)} carry? Type numbers for existing agents and names for new "
                     f"ones, separated by commas, or press Enter for a new agent named "
                     f"{next(iter(default[0].values())) if isinstance(default[0], dict) else default[0]}: ")
        prompt = "\n".join(lines)
        for _ in range(3):
            got = [t.strip() for t in self.ask(prompt).split(",") if t.strip()]
            if not got:
                return default
            picked = []
            for t in got:
                if t.isdigit():
                    if not 1 <= int(t) <= len(existing):
                        picked = None
                        break
                    picked.append(existing[int(t) - 1]["id"])
                else:
                    picked.append({"new": t})
            if picked:
                return picked
            self.say(f"Pick numbers from 1 to {len(existing)}, or type a new name.")
        raise Stop("No choice made; nothing was changed.")

    def _join(self, state, app, setup, room_name, code, engine, agents, plugin, raw_app):
        code, _, address = str(code or "").strip().partition("@")
        code, address = code.strip(), address.strip()
        if not code:
            raise Stop("No join code given; nothing was changed.")
        if address and "://" not in address:
            address = "https://" + address
        url = (engine or address or (state.get("engine") if state.get("role") else "") or "").rstrip("/")
        if not url:
            raise Stop(f"This code has no engine address. Use the whole code printed by {run_command(['engine', 'code'])} "
                       "(it ends with @ and the engine's address); nothing was changed.", 5)
        if not _safe_address(url):
            raise Stop(f"{url} isn't an encrypted (https) address, so the code and the key would cross the network "
                       f"in plain text. Use the https address from {run_command(['engine', 'code'])}; nothing was changed.", 5)
        stored = self._stored(app, setup)
        if stored:
            status = self._key_status(stored)
            if status == "valid":
                self._healthy_elsewhere((stored.get("engine") or "").rstrip("/"))
                self._bind_setup(stored, setup)
                self._remember(state, app, setup, stored.get("room"), plugin)
                self.say(f"{app_label(app)} is already connected on this computer; the code was not used.")
                self._say_private_now(stored)
                self._say_shared(stored)
                return 0
            if status == "unknown":
                raise Stop(f"{app_label(app)} already holds a key here, but its engine ({stored.get('engine')}) isn't "
                           "answering, so the code was not used. Check that the engine's computer is on, then try "
                           "again.", 5)
            self.say(f"The key {app_label(app)} held here was cancelled on the engine; using the code to connect again.")
            self.keys.delete(key_name(app, setup.id))
        self._healthy_elsewhere(url, joining=True)
        _, cname = self._computer(state)
        # the engine sets the room's kind and computer id itself; a key this computer already holds for that engine
        # lets it put the new room on the same computer
        status, body = self.http.post(url + "/antechamber/rooms/join", {
            "code": code, "app": app, "computer_name": cname, "name": room_name, "agents": list(agents),
            "setup": setup.id, "default_setup": setup.default, "setup_name": setup.name,
            "computer_key": self._held_keys(state, url)})
        if status != 200 or not isinstance(body, dict) or not body.get("key"):
            reason = (body or {}).get("error") if isinstance(body, dict) else None
            if reason == rooms.SHUTTING_DOWN:
                raise Stop(f"The engine at {url} is shutting down, so it can't take a new app. The code was not used "
                           "and nothing was changed here.", 6)
            raise Stop(f"The engine refused the code ({reason or 'no answer'}). Nothing was changed. Get a new code "
                       f"with {run_command(['engine', 'code', raw_app])} on the engine's computer.", 6)
        stored = {"key": body["key"], "badges": body.get("badges") or {}, "agents": _agent_ids(body.get("agents")),
                  "room": body["room"]["id"], "engine": url}
        self.keys.set(key_name(app, setup.id), json.dumps(stored))
        if state.get("role") != "host":
            state.update({"role": "joined", "engine": url})
        self._remember(state, app, setup, body["room"]["id"], plugin)
        self.say(f"Joined the engine at {url} as {body['room']['name']}. Its key is saved in {self.keys.where}. "
                 f"{PRIVATE_OFF}")
        self._say_shared(stored)
        return 0

    def _key_names(self, state):
        """Every keychain name this computer may hold a room key under: each setup connect recorded, the older
        room:<app> names, and each app's default setup."""
        names = []
        for name, entry in (state.get("apps") or {}).items():
            app = (entry or {}).get("app") or name.split("#")[0]
            names += [(entry or {}).get("key") or "", f"room:{app}",
                      key_name(app, resolve_setup(app, {}, self.paths.home).id)]
        for app in rooms.APP_NAMES:
            names += [f"room:{app}", key_name(app, resolve_setup(app, {}, self.paths.home).id),
                      key_name(app, self.setup_of(app).id)]
        return list(dict.fromkeys(n for n in names if n))

    def _held(self, name):
        try:
            data = json.loads(self.keys.get(name) or "null")
        except ValueError:
            return None
        return data if isinstance(data, dict) and data.get("key") else None

    def _held_keys(self, state, url):
        """Every room key this computer holds for the engine at `url` (the engine uses the first one still valid,
        so a cancelled one never splits this computer's setups across two computer ids)."""
        keys = []
        for name in self._key_names(state):
            got = self._held(name)
            if got and (got.get("engine") or "").rstrip("/") == url.rstrip("/") and got["key"] not in keys:
                keys.append(got["key"])
        return keys

    # ---- engine code
    def owner_read(self, query=None, store=None, item_id=None):
        """As the owner: search (or open one item of) the engine on this computer, siloed and private items
        included, through its local /mcp with the owner credential. Prints the answer; returns 0."""
        if item_id and not store:
            raise Stop("Name the store with --store to open an item.", 2)
        if not item_id and not (query or "").strip():
            raise Stop("Give a question to search for, or --open ID with --store.", 2)
        owner = self.keys.get("owner")
        if not owner:
            raise Stop("This computer doesn't hold the engine's owner credential. Run this on the computer where "
                       "the engine was first set up.", 4)
        if item_id:
            tool, arguments = "open_item", {"store": store, "id": item_id}
        elif store:
            tool, arguments = "search_store", {"store": store, "query": query}
        else:
            tool, arguments = "recall", {"query": query}
        status, body = self.http.post(self.local_url(self._state()) + "/mcp",
                                      {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": tool, "arguments": arguments}},
                                      headers={"Authorization": f"Bearer {owner}"})
        try:
            text = body["result"]["content"][0]["text"] if status == 200 else None
        except (KeyError, IndexError, TypeError):
            text = None
        if text is None:
            raise Stop(f"The engine on this computer didn't answer. Check it is running ({run_command(['connect'])} sets it "
                       "up), then try again.", 5)
        self.say(text)
        return 0

    def engine_code(self, app="claude-code", agents=()):
        """A join code for `app` on another computer. `agents` are existing agents (ids or names) the owner gives the
        joining room; any other agent that room names becomes a new agent."""
        agents = [a.strip() for part in agents for a in str(part).split(",") if a.strip()]
        original = app
        app, _, room_name = parse_app(app)
        raw_app = original.strip() if room_name else app
        self.keys.check()
        owner = self.keys.get("owner")
        if not owner or not os.path.exists(self.paths.rooms):
            raise Stop("This computer doesn't hold the engine's owner credential. Run this on the computer where "
                       "the engine was first set up.", 4)
        with self._locked():
            state = self._state()
            url = self.local_url(state)
            health = self.answers(url)
            if not (self.service and self.service.installed()) or health is None:
                raise Stop(f"The engine isn't running on this computer. Run {run_command(['connect', raw_app])} here first, then "
                           "ask for a code again.", 5)
            address = self._public_url()
            reg = rooms.Registry(self.paths.rooms)
            try:
                got = reg.make_join_code(owner, app, agents)
            except ValueError as e:
                raise Stop(f"{e}. No code was made.", 2) from None
            carried = [a for a in reg.list_agents(owner) if a["id"] in agents
                       or (a["name"] in agents and a["origin"] == rooms.OWNER)] if agents else []
        ticket = f"{got['code']}@{address}"
        self.say(f"Join code for {room_name or app_label(app)}: {ticket}")
        self.say("It works once, for 15 minutes; a new code cancels this one.")
        if carried:
            self.say("The new room carries " + ", ".join(f"{a['name']} ({a['id']})" for a in carried) +
                     ". Any other agent it names starts new, with its own journal.")
        self.say(f"On the other computer, run: {run_command(['connect', raw_app, '--join', ticket])}")
        self.say("The new room can't see your private facts until you switch it on.")
        return 0

    def _say_embedding(self, health):
        emb = health.get("embedding") if isinstance(health, dict) else None
        if not isinstance(emb, dict):
            return
        if emb.get("ok") is False:
            bad = emb.get("failed_shelves") or []
            nw = [n for n in (emb.get("no_words_shelves") or []) if n in bad]
            words = [n for n in bad if n not in nw]
            mixed = bool(bad) and len(bad) < int(emb.get("shelves") or 0)
            tail = ""
            if nw:
                tail += f" Search by meaning is unavailable on these shelves: {', '.join(nw)}."
            if words and (mixed or nw):
                tail += f" These shelves use words only: {', '.join(words)}."
            elif not mixed and not nw:
                tail = " Search is using words only."
            self.say(f"Search by meaning: not working ({emb.get('error') or 'embedding failed'})." + tail)
            if emb.get("failed"):
                self.say(f"Search by meaning: {emb['failed']} of {emb.get('total')} items on other shelves could not be embedded.")
        elif emb.get("failed"):
            self.say(f"Search by meaning: {emb['failed']} of {emb.get('total')} items could not be embedded.")

    def engine_status(self):
        """Show whether the engine is running, its port and its indexing state."""
        state = self._state()
        if state.get("role") == "joined":
            url = (state.get("engine") or "").rstrip("/")
            health = self.answers(url) if url else None
            if health is None:
                self.say(f"Joined engine at {url or '(unknown)'} is not answering (indexing: unknown).")
                return 1
            if health.get("ok") is True:
                self.say(f"Joined engine at {url} is running (ready, indexing: done).")
                self._say_embedding(health)
                return 0
            if health.get("indexing") is True:
                self.say(f"Joined engine at {url} is running (indexing: in progress).")
                return 0
            self.say(f"Joined engine at {url} is running (not ready, indexing: idle).")
            return 1
        port = int(state.get("port") or DEFAULT_PORT)
        url = self.local_url(state)
        installed = bool(self.service and self.service.installed())
        health = self.answers(url)
        if health is None:
            if not self._engine_here(state):
                self.say(f"Engine is not set up on this computer (default port {port}, indexing: not started). "
                         f"Run {run_command(['connect', 'claude-code'])} (or codex, antigravity) to start it.")
            else:
                svc_note = f"{self.service.name} installed" if installed else "no background service installed"
                self.say(f"Engine is not running on port {port} ({svc_note}, indexing: stopped). "
                         f"Run {run_command(['connect', 'claude-code'])} (or codex, antigravity) to restart it.")
            return 1
        if health.get("ok") is True:
            self.say(f"Engine is running on port {port} (ready, indexing: done).")
            ok = True
        elif health.get("indexing") is True:
            self.say(f"Engine is running on port {port} (indexing: in progress).")
            ok = True
        else:
            self.say(f"Engine is running on port {port} (not ready, indexing: idle).")
            ok = False
        if health.get("config"):
            self.say(f"Settings: {health['config']}")
        self._say_embedding(health)
        return 0 if ok else 1

    # ---- owner store commands
    def _need_owner(self):
        """Verify this computer holds the valid local owner credential matching rooms.json."""
        owner = self.keys.get("owner")
        if not owner or not os.path.exists(self.paths.rooms):
            raise Stop("This computer doesn't hold the engine's owner credential. Run this on the computer where "
                       "the engine was first set up.", 4)
        reg = rooms.Registry(self.paths.rooms)
        try:
            ok = reg.is_owner(owner)
        except (OSError, ValueError) as e:
            raise Stop(f"Could not read the engine's room registry: {e}. Nothing was changed.", 5) from None
        if not ok:
            raise Stop("The engine refused this computer's owner credential.", 4)
        return owner

    def _read_settings_text(self):
        if not os.path.exists(self.paths.settings):
            raise Stop(f"The engine's settings file is missing ({self.paths.settings}). "
                       f"Run {run_command(['connect', 'claude-code'])} first.", 4)
        try:
            with open(self.paths.settings, encoding="utf-8") as f:
                text = f.read()
            tomllib.loads(text)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            raise Stop(f"Could not read {self.paths.settings} ({e}). Fix it first; nothing was changed.", 2) from None
        return text

    def _write_settings_text(self, text):
        try:
            mode = stat.S_IMODE(os.stat(self.paths.settings).st_mode)
        except OSError:
            mode = 0o600
        tmp = f"{self.paths.settings}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(tmp, mode)
            os.replace(tmp, self.paths.settings)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def _reload_or_restart(self, owner, state, has_stores=True):
        """Reload the running local engine after editing engine.toml, or restart the installed service if reload
        is unavailable or the engine isn't answering."""
        url = self.local_url(state)
        status, body = self.http.post(url + "/antechamber/stores/reload", {}, timeout=120,
                                      headers={"Authorization": f"Bearer {owner}"})
        if status == 200 and isinstance(body, dict) and body.get("ok"):
            return "reloaded"
        if status == 403:
            raise Stop("The engine refused this computer's owner credential.", 4)
        if status == 500:
            why = (body or {}).get("error") if isinstance(body, dict) else "reload failed"
            raise Stop(f"Settings were updated in {self.paths.settings}, but the engine could not load them: {why}", 5)
        if self.service and self.service.installed():
            if self._service_stale():
                self.service.install(*self._program())
            else:
                self.service.restart()
            if has_stores:
                self.wait_for_health(url)
            return "restarted"
        return "saved"

    def store_look(self, paths):
        """As the owner (read-only): inspect folders or files to see what store kind each looks like."""
        import setup_stores
        import stores as stores_mod

        self._need_owner()
        if not paths:
            raise Stop("Give at least one folder or file path to inspect.", 2)
        if len(paths) > setup_stores.MAX_PATHS:
            raise Stop(f"Too many paths ({len(paths)}); give at most {setup_stores.MAX_PATHS} at once.", 2)
        for raw in paths:
            expanded = stores_mod.expand_path(raw, self.paths.home)
            info = setup_stores._look(expanded or raw, home=self.paths.home)
            for line in stores_mod.format_look(info):
                self.say(line)
        return 0

    def store_add(self, kind, path, name=None, fmt=None):
        """As the owner: validate a store through setup_stores' path policy, write it into engine.toml, and reload
        or restart the engine so it is searchable right away."""
        import setup_stores
        import stores as stores_mod

        owner = self._need_owner()
        if fmt and kind != "chats":
            raise Stop("--format is only used with kind chats. Nothing was changed.", 2)
        with self._locked():
            raw_text = self._read_settings_text()
            expanded = stores_mod.expand_path(path, self.paths.home)
            checked, err = setup_stores._check(
                [{"kind": kind, "path": expanded, "name": (name or "").strip(), "format": fmt or "claude"}],
                home=self.paths.home,
            )
            if err:
                clean_err = err[len("store 1: "):] if err.startswith("store 1: ") else err
                raise Stop(f"{clean_err}. Nothing was changed.", 2)
            store = checked[0]
            vault_note = ""
            if store["kind"] == "vault":
                resolved, vault_note = setup_stores._vaults_or_notes([store], config_dir=self.paths.config_dir)
                store = resolved[0]
            store["name"] = (name or "").strip()
            try:
                new_text, added, dup = stores_mod.add_store_to_toml(raw_text, self.paths.config_dir, store)
            except ValueError as e:
                raise Stop(f"Could not add that store: {e}. Nothing was changed.", 2) from None
            if dup is not None:
                self.say(f"Already configured as {dup['id']} ({dup['kind']} at {dup['location']}).")
                return 0
            self._write_settings_text(new_text)
            outcome = self._reload_or_restart(owner, self._state(), has_stores=True)
        self.say(f"Added {added['id']} ({added['kind']} at {added['path']}).")
        if vault_note:
            self.say(vault_note.strip())
        if outcome == "reloaded":
            self.say("Reloaded the engine; this store is searchable now.")
        elif outcome == "restarted":
            self.say("Restarted the engine; this store is searchable now.")
        else:
            self.say(f"Saved to {self.paths.settings}. Start the engine with "
                     f"{run_command(['connect', 'claude-code'])} to search it.")
        return 0

    def store_list(self):
        """As the owner: list every store configured in engine.toml."""
        import stores as stores_mod

        self._need_owner()
        raw_text = self._read_settings_text()
        items = stores_mod.list_stores(tomllib.loads(raw_text), self.paths.config_dir)
        if not items:
            self.say("No stores are configured.")
            self.say(f"Look at a folder first: {run_command('store look <path>')}")
            return 0
        for line in stores_mod.format_list(items):
            self.say(line)
        return 0

    def store_remove(self, store_id):
        """As the owner: remove a store from engine.toml by id and reload or restart the engine."""
        import stores as stores_mod

        owner = self._need_owner()
        with self._locked():
            raw_text = self._read_settings_text()
            new_text, status = stores_mod.remove_store_from_toml(raw_text, self.paths.config_dir, store_id)
            if status == "missing":
                raise Stop(f"No store has id {store_id!r}. Run {run_command(['store', 'list'])} to see your stores. "
                           "Nothing was changed.", 2)
            if status == "custom":
                raise Stop(f"Store {store_id!r} is written in a custom format in {self.paths.settings}; remove it by "
                           "hand. Nothing was changed.", 2)
            self._write_settings_text(new_text)
            has_stores = bool(stores_mod.list_stores(tomllib.loads(new_text), self.paths.config_dir))
            outcome = self._reload_or_restart(owner, self._state(), has_stores=has_stores)
        self.say(f"Removed store {store_id} from {self.paths.settings}. Your files on disk were not touched.")
        if outcome == "reloaded":
            self.say("Reloaded the engine.")
        elif outcome == "restarted":
            self.say("Restarted the engine.")
        return 0

    def room_private(self, ref, on):
        """As the owner: switch one room's private access (by its id or its exact name)."""
        owner = self.keys.get("owner")
        if not owner or not os.path.exists(self.paths.rooms):
            raise Stop("This computer doesn't hold the engine's owner credential. Run this on the computer where "
                       "the engine was first set up.", 4)
        reg = rooms.Registry(self.paths.rooms)
        try:
            room = reg.set_room_private(owner, reg.find_room(owner, ref)["id"], on)
        except KeyError:
            raise Stop(f"No room is named {ref}. Nothing was changed.", 2) from None
        except ValueError as e:
            raise Stop(f"{e}. Nothing was changed.", 2) from None
        self.say(f"{room['name']} ({room['id']}) " + ("can now see your private facts." if on
                                                       else "can't see your private facts now."))
        return 0

    def bind_journal(self, folder_path, agent_ref):
        """As the owner: bind an existing journal folder (`.../pen/<folder>`) to an agent in this engine.
        Replaces a recorded agent id that no longer exists in the engine (for example after uninstall and reconnect);
        refuses a folder that still belongs to another live agent."""
        owner = self.keys.get("owner")
        if not owner or not os.path.exists(self.paths.rooms):
            raise Stop("This computer doesn't hold the engine's owner credential. Run this on the computer where "
                       "the engine was first set up.", 4)
        reg = rooms.Registry(self.paths.rooms)
        try:
            agents = reg.list_agents(owner)
        except rooms.NotOwner:
            raise Stop("The engine refused this computer's owner credential.", 4) from None
        except (OSError, ValueError) as e:
            raise Stop(f"Could not read the engine's room registry: {e}. Nothing was changed.", 5) from None
        ref = str(agent_ref or "").strip()
        by_id = {a["id"]: a for a in agents}
        if ref in by_id:
            target = by_id[ref]
        else:
            same = [a for a in agents if a["name"] == ref and a["origin"] == rooms.OWNER]
            if len(same) > 1:
                raise Stop(f"More than one agent is named {ref}: pick one by id ("
                           + ", ".join(a["id"] for a in same) + "). Nothing was changed.", 2)
            if not same:
                raise Stop(f"No agent is named {ref}. Nothing was changed.", 2)
            target = same[0]
        full = os.path.abspath(os.path.expanduser(str(folder_path or "").strip())).rstrip(os.sep)
        pen_dir, folder = os.path.dirname(full), os.path.basename(full)
        if not folder or os.path.basename(pen_dir).casefold() != access.JOURNAL_DIR:
            raise Stop(f"Give a journal folder inside a folder named {access.JOURNAL_DIR} "
                       f"(for example .../{access.JOURNAL_DIR}/name). Nothing was changed.", 2)
        try:
            pst = os.lstat(pen_dir)
            fst = os.lstat(full)
        except OSError:
            raise Stop(f"Journal folder not found: {full}. Nothing was changed.", 2) from None
        if not stat.S_ISDIR(pst.st_mode) or not stat.S_ISDIR(fst.st_mode):
            raise Stop(f"Journal folder must be a real folder (not a link): {full}. Nothing was changed.", 2)
        map_path = os.path.join(pen_dir, access.JOURNAL_MAP)
        with _journal_map_locked(pen_dir):
            doc = {"agents": {}}
            try:
                fd = os.open(map_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                with os.fdopen(fd, encoding="utf-8") as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict) or not isinstance(loaded.get("agents"), dict):
                    raise ValueError("invalid journal map")
                doc = loaded
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                raise Stop(f"Could not read {map_path}. Fix or inspect it first; nothing was changed.", 2) from None
            mapping = dict(doc["agents"])
            holders = [aid for aid, f in mapping.items() if f == folder]
            if holders == [target["id"]]:
                self.say(f"The journal folder {folder} is already bound to {target['name']} ({target['id']}).")
                return 0
            live_other = [aid for aid in holders if aid in by_id and aid != target["id"]]
            if live_other:
                who = ", ".join(f"{by_id[a]['name']} ({a})" for a in live_other)
                raise Stop(f"The journal folder {folder} already belongs to another agent: {who}. Nothing was changed.", 2)
            existing_for_target = mapping.get(target["id"])
            if isinstance(existing_for_target, str) and existing_for_target and existing_for_target != folder:
                if existing_for_target != target["id"]:
                    raise Stop(f"{target['name']} ({target['id']}) already has the journal folder {existing_for_target}. "
                               "Nothing was changed.", 2)
                if _journal_has_entries(os.path.join(pen_dir, existing_for_target)):
                    raise Stop(f"{target['name']} ({target['id']}) already has entries in its journal folder "
                               f"{existing_for_target}. Nothing was changed.", 2)
            replaced = [aid for aid in holders if aid != target["id"]]
            for aid in replaced:
                mapping.pop(aid, None)
            mapping[target["id"]] = folder
            doc["agents"] = mapping
            tmp = f"{map_path}.{os.getpid()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(doc, f, indent=1, sort_keys=True)
                os.chmod(tmp, 0o600)
                os.replace(tmp, map_path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
        if replaced:
            self.say(f"Bound the journal folder {folder} to {target['name']} ({target['id']}), replacing the old "
                     f"agent id ({', '.join(replaced)}).")
        else:
            self.say(f"Bound the journal folder {folder} to {target['name']} ({target['id']}).")
        return 0

    def open_rooms(self):
        """Ask the local engine for a 5-minute single-use sign-in token and open the Rooms page in a browser.
        The token goes in the URL fragment only and is never printed."""
        owner = self.keys.get("owner")
        if not owner or not os.path.exists(self.paths.rooms):
            raise Stop("This computer doesn't hold the engine's owner credential. Run this on the computer where "
                       "the engine was first set up.", 4)
        url = self.local_url(self._state())
        status, body = self.http.post(url + "/antechamber/rooms/page/token", {},
                                      headers={"Authorization": f"Bearer {owner}"})
        if status == 403:
            raise Stop("The engine refused this computer's owner credential.", 4)
        token = body.get("token") if status == 200 and isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise Stop(f"The engine on this computer didn't answer. Check it is running ({run_command(['connect'])} sets it "
                       "up), then try again.", 5)
        page_url = f"{url}/antechamber/rooms/page"
        opened = self.open_url(f"{page_url}#t={token}")
        if opened is False:
            raise Stop(f"Couldn't open a browser automatically. Run {run_command(['rooms'])} in a desktop session.", 1)
        self.say(f"Opened the Rooms page ({page_url}).")
        return 0

    def _public_url(self):
        """The engine's https address for other computers ([service] public_url). Codes and keys never cross the
        network in plain text, so without one there is no code."""
        try:
            with open(self.paths.settings, "rb") as f:
                url = str((tomllib.load(f).get("service") or {}).get("public_url") or "").strip().rstrip("/")
        except (OSError, tomllib.TOMLDecodeError):
            url = ""
        if not url.lower().startswith("https://") or len(url) <= len("https://"):
            raise Stop("Other computers can join only over an encrypted (https) address, and this engine doesn't "
                       "have one yet: it listens on this computer only. The tunnel that gives it one comes in a later "
                       "version. Nothing was changed.", 5)
        return url

    # ---- disconnect and uninstall
    @staticmethod
    def _uses_scriptorium(state):
        return any(
            extensions.SCRIPTORIUM_PLUGIN in (e.get("plugins") or ())
            for e in (state.get("apps") or {}).values()
            if isinstance(e, dict)
        )

    def _remove_scriptorium_addon(self, state, restart=True):
        """Remove Scriptorium's engine.toml lines and add-on copy once no app on this computer uses it."""
        if state.get("role") == "joined":
            return
        toml_changed = False
        if os.path.exists(self.paths.settings):
            try:
                raw_text = self._read_settings_text()
                ext_mcp = os.path.join(self.paths.scriptorium_ext, "mcp")
                new_text, toml_changed = extensions.remove_from_engine_toml(
                    raw_text, ext_mcp, config_dir=self.paths.config_dir
                )
                if toml_changed:
                    self._write_settings_text(new_text)
            except (Stop, OSError, ValueError, tomllib.TOMLDecodeError):
                pass
        removed_copy = False
        if os.path.lexists(self.paths.scriptorium_ext):
            if os.path.islink(self.paths.scriptorium_ext):
                with contextlib.suppress(OSError):
                    os.unlink(self.paths.scriptorium_ext)
            else:
                shutil.rmtree(self.paths.scriptorium_ext, ignore_errors=True)
            removed_copy = True
        if (toml_changed or removed_copy) and restart and self.service and self.service.installed():
            url = state.get("engine") or self.local_url(state)
            if self.answers(url) is not None:
                if self._service_stale():
                    self.service.install(*self._program())
                else:
                    self.service.restart()
                with contextlib.suppress(Stop):
                    self.wait_for_health(url)

    def disconnect(self, app, plugin=None):
        app, _, _ = parse_app(app)
        setup = self.setup_of(app)
        with self._locked():
            state = self._state()
            had_scriptorium = self._uses_scriptorium(state)
            entry = (state.get("apps") or {}).get(entry_name(app, setup))
            if plugin and entry:
                if plugin in entry["plugins"]:
                    entry["plugins"].remove(plugin)
                    if entry["plugins"]:
                        self._save(state)
                        if had_scriptorium and not self._uses_scriptorium(state):
                            self._remove_scriptorium_addon(state, restart=True)
                        self.say(f"Removed {plugin}. {app_label(app)} keeps its key: "
                                 f"{', '.join(entry['plugins'])} still uses it.")
                        return 0
                elif entry["plugins"]:
                    self.say(f"{plugin} isn't registered for {app_label(app)}; {app_label(app)} keeps its key: "
                             f"{', '.join(entry['plugins'])} still uses it.")
                    return 0
            stored = self._stored(app, setup)
            if not stored and not entry:
                self.say(f"{app_label(app)} isn't connected on this computer; nothing to do.")
                return 0
            room_id = (stored or {}).get("room") or (entry or {}).get("room")
            owner = self.keys.get("owner")
            rooms_left = None
            if owner and os.path.exists(self.paths.rooms):
                reg = rooms.Registry(self.paths.rooms)
                try:
                    rooms_left = reg.cancel_room_key(owner, room_id)["rooms_left"]
                except KeyError:
                    rooms_left = len(reg.list_rooms(owner))
                self.say(f"Cancelled {app_label(app)}'s key in the engine.")
            elif stored and stored.get("engine"):
                url = stored["engine"].rstrip("/")
                status, reply = self.http.post(url + "/antechamber/rooms/leave", {},
                                           headers={"Authorization": f"Bearer {stored['key']}"})
                if status == 200:
                    self.say(f"Cancelled {app_label(app)}'s key in the engine at {url}.")
                    if isinstance(reply, dict) and reply.get("rooms_left") == 0:
                        self.say("That was the engine's last key, so the engine's computer stops and removes its "
                                 "background service.")
                elif status == 401:
                    self.say(f"{app_label(app)}'s key was already cancelled on the engine.")
                else:
                    why = ("didn't answer" if status is None else "is shutting down"
                           if isinstance(reply, dict) and reply.get("error") == rooms.SHUTTING_DOWN
                           else "couldn't save the change")
                    raise Stop(f"The engine at {url} {why}, so {app_label(app)}'s key could not be cancelled "
                               "there; it is kept on this computer. Run disconnect again when the engine's computer "
                               "is on, or cancel it on the engine's Rooms page.", 5)
            else:
                self.say(f"Removed {app_label(app)} from this computer. No key for it was stored here.")
            self.keys.delete(key_name(app, setup.id))
            (state.get("apps") or {}).pop(entry_name(app, setup), None)
            if state.get("role") == "joined" and not state.get("apps"):
                state.pop("role", None)            # nothing joined is left: a later connect offers start or join again
                state.pop("engine", None)
            self._save(state)
            if had_scriptorium and not self._uses_scriptorium(state):
                self._remove_scriptorium_addon(state, restart=(rooms_left != 0))
            if rooms_left == 0 and self.service and self.service.installed():
                with _registry_locked(self.paths.rooms):      # a join redeemed since the cancel keeps the engine
                    stop = _close_engine(self.paths.rooms, only_if_empty=True)
                    if stop:
                        self.service.remove()
                if stop:
                    self.say("That was the engine's last key, so its background service was stopped and removed. "
                             f"Your notes are still in {self.paths.notes}; run {run_command(['uninstall'])} to remove the "
                             "settings too.")
                else:
                    self.say("Another app joined the engine meanwhile, so its background service keeps running.")
            return 0

    def _leave_all(self, names):
        """Each room key held here for an engine on another computer is cancelled there first (leave). If one can't
        be, uninstall stops before removing anything, so no key is left working on an engine nobody can reach."""
        for name in names:
            got = self._held(name)
            url = (got or {}).get("engine") or ""
            if not got or not url or _loopback(url):
                continue
            url = url.rstrip("/")
            status, reply = self.http.post(url + "/antechamber/rooms/leave", {},
                                           headers={"Authorization": f"Bearer {got['key']}"})
            if not _leave_ok(status):
                why = ("didn't answer" if status is None else "is shutting down"
                       if isinstance(reply, dict) and reply.get("error") == rooms.SHUTTING_DOWN
                       else "couldn't save the change")
                raise Stop(f"The engine at {url} {why}, so this computer could not leave it. Nothing was removed here. "
                           "Run uninstall again when the engine's computer is on.", 5)
            self.say(f"Left the engine at {url}." if status == 200 else
                     f"A key held here was already cancelled on the engine at {url}.")

    def uninstall(self, delete_notes=False, yes=False):
        if delete_notes and not yes and not self.interactive:
            raise Stop(f"Deleting notes needs a confirmation: run {run_command(['uninstall', '--delete-notes', '--yes'])}.")
        if delete_notes and not yes:
            if self.ask(f"This deletes every note in {self.paths.notes} for good. Type delete to go on: ").strip() != "delete":
                raise Stop("Not confirmed; nothing was changed.")
        with self._locked():
            state = self._state()
            names = self._key_names(state)
            self._leave_all(names)          # a joined computer tells the engine first; nothing is removed if it can't
            removed = []
            # "closing" is set under the lock a join is redeemed under, whatever the registry holds (the owner asked
            # to remove everything): a join that finished first is removed with the rest; one waiting or arriving
            # later is refused and its code stays unused.
            with _registry_locked(self.paths.rooms):
                _close_engine(self.paths.rooms, only_if_empty=False)
                if self.service and self.service.installed():
                    self.service.remove()
                    removed.append("the background service")
                reg = rooms.Registry(self.paths.rooms)
                migrated = None
                with contextlib.suppress(OSError, ValueError):
                    migrated = reg.legacy_migrated()
                if migrated and not os.path.exists(reg.legacy_migrated_path):
                    with contextlib.suppress(OSError):
                        reg._write_legacy_mark(migrated)
                for path in (self.paths.rooms, reg.seal_secret_path, reg.calls_path):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(path)
            for name in names:
                self.keys.delete(name)
            self.keys.delete("owner")
            removed.append("the keys")
            if isinstance(self.keys, KeyFile):
                self.keys.remove()
            scriptorium_root = None
            with contextlib.suppress(OSError, tomllib.TOMLDecodeError):
                if os.path.exists(self.paths.settings):
                    with open(self.paths.settings, "rb") as f:
                        scr = tomllib.load(f).get("scriptorium")
                    if isinstance(scr, dict) and isinstance(scr.get("root"), str) and scr["root"].strip():
                        scriptorium_root = scr["root"].strip()
            for p in (self.paths.settings, self.paths.state):     # lock files stay: see below
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(p)
            had_ext = os.path.exists(self.paths.extensions)
            for d in (self.paths.index, self.paths.logs, self.paths.extensions):
                shutil.rmtree(d, ignore_errors=True)
            if had_ext:
                removed.append("the add-on copies")
            removed.append("the engine's settings")
            self.say("Removed " + ", ".join(removed[:-1]) + " and " + removed[-1] + ".")
            self.say("Reset: rooms, agents, shelf switches and May-read grants (reconnecting makes fresh agent ids "
                     "and starts shelves shared).")
            scr_kept = f" and your Scriptorium notes and journals in {scriptorium_root}" if scriptorium_root else ""
            if delete_notes:
                shutil.rmtree(self.paths.notes, ignore_errors=True)
                self.say(f"Deleted the notes in {self.paths.notes}. Kept: your journals{scr_kept}.")
            elif os.path.isdir(self.paths.notes):
                self.say(f"Kept: your notes in {self.paths.notes}, your journals{scr_kept}. To delete the notes too, run: "
                         f"{run_command(['uninstall', '--delete-notes'])}")
            else:
                self.say(f"Kept: your notes and your journals{scr_kept}.")
        # connect.lock and rooms.json.lock are kept: a command already waiting on one holds that very file, and a
        # new file in its place would let the next command run beside it. They are empty.
        return 0


def _leave_ok(status):
    return status in (200, 401)          # 401: the engine no longer knows the key (already cancelled)


def _agent_ids(agents):
    """{id: name} for the agents a room was given, as kept beside its badges (keyed by agent id) in the keychain.
    Keyed by id: two agents may share a display name."""
    return {a["id"]: a["name"] for a in agents or () if isinstance(a, dict) and a.get("name") and a.get("id")}


# ---------------------------------------------------------------- command line
def parser():
    p = argparse.ArgumentParser(prog="antechamber", description="Set up and connect apps to your Antechamber engine.")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("connect", help="connect an app to your engine (starts the engine the first time)")
    c.add_argument("app", help="claude-code, codex, antigravity, or a name for a remote room")
    c.add_argument("--join", metavar="CODE", help="join an existing engine with a code from `antechamber engine code`")
    c.add_argument("--engine", metavar="URL", help="the engine's address, for --join")
    c.add_argument("--port", type=int, metavar="PORT",
                   help="local port for a new engine (1-65535; default 8790)")
    c.add_argument("--agent", action="append", default=[], metavar="ID_OR_NAME",
                   help="an existing agent this app carries, by id or name (a name reaches only agents you made, never one "
                        "a joining room made; a name no such agent has makes a new one)")
    c.add_argument("--new-agent", action="append", default=[], metavar="NAME",
                   help="a new agent on this app, with its own id and journal")
    c.add_argument("--plugin", help="the plugin calling connect (default antechamber)")
    c.add_argument("--extension-dir", metavar="DIR",
                   help="folder holding a plugin's engine add-on bundle (used with --plugin scriptorium)")
    w = c.add_mutually_exclusive_group()
    w.add_argument("--local", dest="where", action="store_const", const="local", help="start the engine on this computer")
    w.add_argument("--cloud", dest="where", action="store_const", const="cloud", help="run the engine in the cloud")
    c.add_argument("--key-file", metavar="PATH", help="keep keys in a file only you can read, instead of the keychain")
    c.add_argument("--dry-run", action="store_true",
                   help="say what moving an earlier install (1.5.0 or before) would change, and change nothing")
    d = sub.add_parser("disconnect", help="remove an app's key (when its last plugin is removed)")
    d.add_argument("app")
    d.add_argument("--plugin", help="the plugin being removed; the key stays while another plugin on the app uses it")
    u = sub.add_parser("uninstall", help="remove the engine's service, keys and settings (notes are kept)")
    u.add_argument("--delete-notes", action="store_true", help="also delete your notes")
    u.add_argument("--yes", action="store_true", help="confirm --delete-notes without being asked")
    r = sub.add_parser("read", help="as the owner: search your engine, siloed and private items included")
    r.add_argument("query", nargs="?", help="what to look for")
    r.add_argument("--store", help="search only this store (or, with --open, the item's store)")
    r.add_argument("--open", dest="open_id", metavar="ID", help="open one item in full")
    r.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    rm = sub.add_parser("room", help="owner tasks for one room")
    rsub = rm.add_subparsers(dest="rcmd", required=True)
    rp = rsub.add_parser("private", help="switch whether a room may see your private facts")
    rp.add_argument("room", help="the room's id or its exact name")
    rp.add_argument("switch", choices=("on", "off"))
    rp.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    rmp = sub.add_parser("rooms", help="open the Rooms page in your browser")
    rmp.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    jr = sub.add_parser("journal", help="owner tasks for agent journal folders")
    jsub = jr.add_subparsers(dest="jcmd", required=True)
    jb = jsub.add_parser("bind", help="bind an existing pen/<folder> journal to an agent (replaces an old deleted agent id)")
    jb.add_argument("folder", help="path to the journal folder inside pen/ (for example ~/notes/pen/tamsin)")
    jb.add_argument("agent", help="the agent's id or owner-origin name")
    jb.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    st = sub.add_parser("store", help="owner tasks for your searchable stores")
    ssub = st.add_subparsers(dest="scmd", required=True)
    sl = ssub.add_parser("look", help="inspect folders or files (read-only) to see what store kind they are")
    sl.add_argument("paths", nargs="+", metavar="PATH", help="folder or file paths to inspect")
    sl.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    sa = ssub.add_parser("add", help="add a store to engine.toml and reload the engine")
    sa.add_argument("kind", choices=("notes", "chats", "chatnotes", "memories", "vault"),
                    help="store kind: notes, chats, chatnotes (alias memories), or vault")
    sa.add_argument("path", help="path to the folder (or chat export file)")
    sa.add_argument("--name", help="short display name shown in search results")
    sa.add_argument("--format", choices=("claude", "chatgpt"),
                    help="chat export format (for kind chats; default claude)")
    sa.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    sli = ssub.add_parser("list", help="list the stores configured in engine.toml")
    sli.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    sr = ssub.add_parser("remove", help="remove a store from engine.toml by id and reload the engine")
    sr.add_argument("id", help="the store id (see `antechamber store list`)")
    sr.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    e = sub.add_parser("engine", help="engine tasks")
    esub = e.add_subparsers(dest="ecmd", required=True)
    code = esub.add_parser("code", help="print a one-time join code for another computer")
    code.add_argument("app", nargs="?", default="claude-code")
    code.add_argument("--agents", action="append", default=[], metavar="IDS_OR_NAMES",
                      help="existing agents (comma-separated ids or names) the joining app carries")
    est = esub.add_parser("status", help="show whether the engine is running, its port and indexing state")
    est.add_argument("--key-file", metavar="PATH", help="the key file, when keys are kept in a file")
    return p


def main(argv=None, **deps):
    args = parser().parse_args(argv)
    home = deps.pop("home", None) or os.path.expanduser("~")
    try:
        s = Setup(home, key_file=getattr(args, "key_file", None), **deps)
        if args.cmd == "connect":
            return s.connect(args.app, join=args.join, engine=args.engine, agents=args.agent,
                             new_agents=args.new_agent, plugin=args.plugin,
                             where=args.where, dry_run=args.dry_run, extension_dir=args.extension_dir,
                             port=args.port)
        if args.cmd == "disconnect":
            return s.disconnect(args.app, plugin=args.plugin)
        if args.cmd == "uninstall":
            return s.uninstall(delete_notes=args.delete_notes, yes=args.yes)
        if args.cmd == "read":
            return s.owner_read(args.query, store=args.store, item_id=args.open_id)
        if args.cmd == "room":
            return s.room_private(args.room, args.switch == "on")
        if args.cmd == "rooms":
            return s.open_rooms()
        if args.cmd == "journal":
            return s.bind_journal(args.folder, args.agent)
        if args.cmd == "store":
            if args.scmd == "look":
                return s.store_look(args.paths)
            if args.scmd == "add":
                return s.store_add(args.kind, args.path, name=args.name, fmt=args.format)
            if args.scmd == "list":
                return s.store_list()
            return s.store_remove(args.id)
        if args.ecmd == "status":
            return s.engine_status()
        return s.engine_code(args.app, agents=args.agents)
    except Stop as e:
        (deps.get("say") or print)(str(e))
        return e.code
    except rooms.ShuttingDown as e:
        (deps.get("say") or print)(str(e))
        return 5
    except (EOFError, KeyboardInterrupt):
        (deps.get("say") or print)("Stopped; nothing more was changed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
