# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The engine's room registry: who may call, as which agent, and who may see private facts.

A room is one app setup on one computer (or one remote assistant): (app, computer, setup). A setup is one app config
folder (CLAUDE_CONFIG_DIR, CODEX_HOME, or the app's default folder); its id is a hash of that folder's path, made by
connect on the computer. Two setups of one app on one computer are two rooms with two keys; a room from before setups
existed is that app's default setup. Each room has its own key; the engine keeps only a
hash of it. An agent is an identity the engine issues: a random id ("agent_" + hex) with a display name. The name is
only a label (two agents may share one); the id is the identity. A badge binds one room key to one agent id, never
to a name: the writer of any write is the badge's agent, never a name sent in the request. One agent may hold
badges in many rooms (one journal from every app it is in). Only the owner gives an existing agent to a room: with
the owner credential, or through a join code whose agents the owner chose when minting it. Private access is a switch per room id (off when a room is created); typed channel names
grant nothing here.

Management (list rooms, switch a room's private access, cancel a room, make a join code, read or clear the old
typed names) needs the owner credential. A room key is never an owner credential.

Stored in one owner-only file (0600): [rooms] path in the settings file, else rooms.json beside it. Every call reads
the file again, so a change made by the owner takes effect on a room's next call. Every accepted call is recorded as
(room id, setup id, the accepted badge's agent id, time), never a secret, in rooms.json.calls.jsonl; the owner lists it.
Standard library only."""
import contextlib
import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import threading
import time
import uuid

from cli_cmd import run_command
import config as C
import remote_access

ROOM_KEY_PREFIX = "ak_room_"
APP_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
_LOCK = threading.Lock()
_SEAL_WARNED = set()
SHARED_KEY = ("These agents share this app's key, so they can speak as each other. To keep them apart, give each its "
              "own app setup.")
SEEN_EVERY = 60            # seconds: last_seen is written at most this often per room
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
CODE_MINUTES = 15
OWNER_PREFIX = "ak_owner_"
PROBES_PER_HOUR = 10
_CALLS_LOCK = threading.Lock()
CALLS_KEPT = 1000          # call records kept (the file is trimmed to this many when it grows past twice as many)
log = logging.getLogger("antechamber.rooms")


class NotOwner(PermissionError):
    """The credential is not the owner credential (a room key, a badge, nothing, or a wrong value)."""


class JoinRefused(ValueError):
    """The join code is unknown, already used, replaced by a newer code, or expired."""


SHUTTING_DOWN = "this engine is shutting down"


class ShuttingDown(RuntimeError):
    """The engine is closing (a shutdown set "closing" under the registry lock): no room may join, register or
    leave, and a join code is not spent."""


def _open(data):
    if data.get("closing"):
        raise ShuttingDown(SHUTTING_DOWN)


def mark_closing(data, only_if_empty=False):
    """Set the engine's "closing" state on registry data read under the registry lock. With `only_if_empty` (the
    last room left) it is set only while the registry still has no room. Returns True when it was set."""
    if only_if_empty and data.get("rooms"):
        return False
    data["closing"] = True
    return True


class Caller:
    """A verified room calling the engine: its room record (as stored) and the agent its badge names, if any.
    `agent_id` is the identity; `agent` is its display name (a label only)."""

    def __init__(self, room, agent=None, registry=None, agent_id=None):
        self.room_id = room["id"]
        self.setup_id = room.get("setup") or ""
        self.app = room["app"]
        self.name = room["name"]
        self.private = bool(room["private"])
        self.agent = agent
        self.agent_id = agent_id
        self._registry = registry

    def spend_sealed_probe(self):
        return (not self.private and self._registry is not None
                and self._registry._spend_sealed_probe(self.room_id))

    def sealed_coin(self, words):
        if not self.private and self._registry is not None:
            return self._registry._sealed_coin(self.room_id, words)
        return None

    def __repr__(self):
        return f"Caller({self.room_id!r}, agent={self.agent_id!r} {self.agent!r})"


class OwnerCaller:
    """The owner credential reading (dashboard or command line): every item, private ones included; never a
    sealed marker. Only Registry.owner_caller(cred) makes one."""
    is_owner = True
    private = True
    room_id = setup_id = app = agent = agent_id = None
    name = "owner"

    def __init__(self, registry):
        self._registry = registry

    def spend_sealed_probe(self):
        return False

    def sealed_coin(self, words):
        return None


class ClaimRefused(PermissionError):
    """Another agent already claimed this session in this room (and setup). The refusal is recorded."""


class SessionHeld(ClaimRefused):
    """A badge tried to claim a session id an indexed shelf already holds. Refused and recorded (owner-only log),
    but the badge is told what an unused id would tell it (`outcome`), so the claim cannot probe whether a private
    session exists."""

    def __init__(self, outcome):
        super().__init__("claim refused")
        self.outcome = outcome


SESSION_MAX = 200
REFUSALS_KEPT = 200
OWNER_SCOPE = ""        # the room field of an owner's session assignment: no room, so it binds imported copies only


def _session_arg(session_id):
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > SESSION_MAX \
            or not session_id.isprintable():
        raise ValueError("session id required")
    return session_id.strip()


class ShelfCheckFailed(Exception):
    """The shelves could not be checked for a session id just now; the claim is refused this time only."""


def _held(held, session_id):
    """Whether a shelf already holds the session id. A check that fails refuses this claim (fail closed) without
    recording anything, so a retry once the index answers again decides afresh."""
    try:
        return bool(held(session_id))
    except Exception as e:
        raise ShelfCheckFailed("the shelves could not be checked just now; try the claim again") from e


def shelves_hold_session(session_id):
    """True when any configured shelf's local index holds this session id (as a conversation or in metadata)."""
    import antechamber_recall
    for shelf in list(antechamber_recall.SHELVES.values()):
        check = getattr(getattr(shelf, "index", None), "holds_session", None)
        if callable(check) and check(session_id):
            return True
    return False


def writer(caller, requested=None):
    """The agent a write is recorded under: the caller's badge, always. `requested` (a name in the request) is ignored.
    Returns {"id": the engine-issued agent id (the identity), "name": its display name (a label only)}."""
    if caller is None or not getattr(caller, "agent_id", None):
        raise PermissionError("a write needs a badge")
    return {"id": caller.agent_id, "name": caller.agent}


def new_room_id():
    return "room_" + secrets.token_hex(8)


def new_room_key():
    return ROOM_KEY_PREFIX + secrets.token_urlsafe(32)


def dedupe_channels(items, key=None):
    """Deduplicate legacy channel items by stripped casefold name (first wins).
    Used by find_legacy, dry-run and migrate_legacy so all three agree on the exact channel list."""
    out, seen = [], set()
    for item in items or ():
        raw = key(item) if key is not None else item
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        folded = name.casefold()
        if not folded or folded in seen:
            continue
        seen.add(folded)
        out.append(name if key is None else item)
    return out


def _distinct_app(app, name, used):
    """Append a short hash of `name` when `app` collides with another channel's id."""
    h = hashlib.sha256(name.casefold().encode()).hexdigest()[:8]
    cand = f"{app}-{h}"
    n = 2
    while cand in used:
        cand = f"{app}-{h}-{n}"
        n += 1
    return cand


def _hash(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat(timespec="seconds")


def _agent_name(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("agent name required")
    return name.strip()


OWNER, JOIN = "owner", "join"     # an agent's origin: made by the owner, or by a joining room naming it
UNKNOWN = "unknown"               # recorded before origins existed: it may have come from a join, so it is not owner


def _new_agent(data, name, now, origin=OWNER):
    agent = {"id": "agent_" + secrets.token_hex(8), "name": _agent_name(name), "created": _iso(now),
             "origin": origin}
    data.setdefault("agents", {})[agent["id"]] = agent
    return agent


def _origin(agent):
    return agent.get("origin") or UNKNOWN


def _owner_named(data, name):
    """The owner-origin agents with this display name. A name never reaches an agent a joining room made: that one
    is reached only by its id, with the owner credential (or after the owner promotes it)."""
    return [a for a in data.get("agents", {}).values() if a["name"] == name and _origin(a) == OWNER]


def _pick_by_name(data, name):
    """The one owner-origin agent with this name, or None when there is none. Several: refused with their ids."""
    same = _owner_named(data, name)
    if len(same) > 1:
        raise ValueError(f"more than one agent is named {name}: pick one by id ("
                         + ", ".join(a["id"] for a in same) + ")")
    return same[0] if same else None


def _migrate(data, now):
    """Badges from before engine-issued agent ids name their agent by name. Each distinct name gets one agent record
    (so the same name already bound in the owner's rooms stays one agent) and its badges are bound to that id.
    Those bindings were the owner's, so the agents are owner-origin. An agent recorded before origins existed may
    have been made by a joining room, so it is marked unknown: its name reaches it only after the owner promotes it
    by id. Returns the names migrated (empty when nothing changed)."""
    agents = data.setdefault("agents", {})
    data.setdefault("badges", {})
    for a in agents.values():
        a.setdefault("origin", UNKNOWN)
    by_name, migrated = {}, []
    for b in data["badges"].values():
        if b.get("agent") in agents:
            continue
        name = str(b.get("agent") or "").strip() or "agent"
        if name not in by_name:
            by_name[name] = _new_agent(data, name, now)["id"]
            migrated.append(name)
        b["agent"] = by_name[name]
    if migrated:
        log.info("Gave %d agent(s) bound by name an engine-issued id: %s",
                 len(migrated), ", ".join(f"{n} -> {by_name[n]}" for n in migrated))
    return migrated


def _needs_migration(data):
    agents = data.get("agents")
    return not isinstance(agents, dict) or any(b.get("agent") not in agents for b in (data.get("badges") or {}).values()) \
        or any("origin" not in a for a in agents.values())


def default_path():
    return C.get("rooms", "path", "") or os.path.join(C.DIR, "rooms.json")


class Registry:
    def __init__(self, path=None, clock=time.time):
        self.path = path or default_path()
        self.clock = clock

    # ---- storage: read on every call, write atomically, owner-only
    def _read(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            raise ValueError("invalid room registry")
        return data

    def _load(self):
        """The registry outside the lock, with any name-bound badges migrated (and saved) first, so agent ids are
        the same on every read."""
        data = self._read()
        if data is not None and _needs_migration(data):
            with self.locked():
                data = self._read()
                if data is not None and _needs_migration(data):
                    _migrate(data, self.clock())
                    self._write(data)
        return data

    def _write(self, data):
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    @contextlib.contextmanager
    def locked(self):
        """Serialize registry changes across threads and processes."""
        with _LOCK:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            lock_fd = os.open(self.path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                except ImportError:
                    pass
                yield
            finally:
                os.close(lock_fd)

    def _read_required(self):
        """Under the lock: the registry, migrated in place (the caller writes it back)."""
        data = self._read()
        if data is None:
            raise NotOwner("no owner credential yet")
        if _needs_migration(data):
            _migrate(data, self.clock())
        return data

    @contextlib.contextmanager
    def _edit(self):
        with self.locked():
            data = self._read_required()
            yield data
            self._write(data)

    @property
    def seal_secret_path(self):
        return self.path + ".seal-secret"

    def _seal_secret(self):
        """Read or atomically create the engine-only secret under the registry lock."""
        path = self.seal_secret_path
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            secret = secrets.token_bytes(32)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)))
            try:
                with os.fdopen(fd, "wb") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(secret)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
            return secret
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise OSError("invalid sealed marker secret permissions")
            secret = f.read(33)
        if len(secret) != 32:
            raise ValueError("invalid sealed marker secret")
        return secret

    def _spend_sealed_probe(self, room_id):
        """Reserve one probe before the search reads any shelves."""
        limit = C.get("rooms", "sealed_probes_per_hour", PROBES_PER_HOUR)
        if type(limit) is not int or limit < 0:
            limit = PROBES_PER_HOUR
        if limit == 0:
            return False
        with contextlib.suppress(OSError, ValueError):
            with self.locked():
                data = self._read_required()
                room = data["rooms"].get(room_id)
                if room is None or room["private"] or data.get("closing"):
                    return False
                now = self.clock()
                recent = [t for t in room.get("sealed_probes", ()) if t > now - 3600]
                if len(recent) >= limit:
                    return False
                room["sealed_probes"] = [*recent, now]
                self._write(data)
                return True
        return False

    def _sealed_coin(self, room_id, words):
        """Return the stable quartile for the room and its normalized query words."""
        with contextlib.suppress(OSError, ValueError):
            with self.locked():
                data = self._read_required()
                room = data["rooms"].get(room_id)
                if room is None or room["private"] or data.get("closing"):
                    return None
                message = json.dumps([room_id, sorted(words)], separators=(",", ":")).encode()
                try:
                    secret = self._seal_secret()
                except (OSError, ValueError):
                    if self.path not in _SEAL_WARNED:
                        log.warning("Sealed markers are disabled: the engine could not read a valid secret.")
                        _SEAL_WARNED.add(self.path)
                    return None
                _SEAL_WARNED.discard(self.path)
                return hmac.digest(secret, message, "sha256")[0] >> 6
        return None

    def exists(self):
        return os.path.exists(self.path)

    # ---- the owner credential (the enrolment credential)
    def create_owner(self, computer_id=None, computer_name=""):
        """Make the registry and its owner credential. Returns the credential once; only its hash is kept."""
        cred = OWNER_PREFIX + secrets.token_urlsafe(32)
        with _LOCK:
            if self._read() is not None:
                raise FileExistsError("this engine already has an owner credential")
            self._write({"version": 1, "owner_hash": _hash(cred), "computer_id": computer_id or uuid.uuid4().hex,
                         "computer_name": computer_name, "rooms": {}, "badges": {}, "agents": {}, "codes": [],
                         "legacy_names": [], "legacy_read": False})
        return cred

    def owner_hash(self):
        data = self._read()
        return (data.get("owner_hash") or "") if data else ""

    def _owner_ok(self, data, cred):
        want = (data or {}).get("owner_hash") or ""
        if not want:
            return False
        if isinstance(cred, str):
            return bool(cred) and secrets.compare_digest(_hash(cred), want)
        import rooms_ui
        if isinstance(cred, rooms_ui.PageSession):
            return bool(cred.owner_hash) and secrets.compare_digest(cred.owner_hash, want)
        return False

    def is_owner(self, cred):
        return self._owner_ok(self._read(), cred)

    def _owner(self, data, cred):
        if not self._owner_ok(data, cred):
            raise NotOwner("owner credential required")

    # ---- rooms
    def _find(self, data, app, computer_id, setup=None, default_setup=True):
        """The room of (app, computer, setup), or None. A room from before setups (no setup recorded) is the app's
        default setup: it is found for the default setup's id, and for no setup id at all."""
        same = [r for r in data["rooms"].values() if r["app"] == app and r["computer_id"] == computer_id]
        if setup:
            hit = next((r for r in same if r.get("setup") == setup), None)
            if hit is None and default_setup:
                hit = next((r for r in same if not r.get("setup")), None)
            return hit
        return next((r for r in same if not r.get("setup") or r.get("default_setup")), None)

    def _resolve(self, data, spec, owner, prefer=(), keep=()):
        """The agent record one agent spec names, creating it when it is new.

        {"default": name} is an app's default agent: the room's own agent of that name (in `prefer`), else a new one;
        it never reaches another room's agent. A join-origin (or unknown-origin) agent is matched only when its
        binding stays as it is (in `keep`: nothing new is issued); reissuing its badge (a rotation) needs its exact
        id, so an implicit default is refused.
        With the owner credential (`owner` True): an existing agent id (any origin); {"new": name} for a new agent; or
        a name, which reaches only owner-origin agents (never one a joining room made): the one with that name, a
        new one when none has it, and several with it refused with their ids (even when the room holds one of them).
        Without it (a join code's room): every name is a new join-origin agent, even one an agent already has; an
        existing agent's id is refused."""
        agents = data.setdefault("agents", {})
        now = self.clock()
        origin = OWNER if owner else JOIN
        if isinstance(spec, dict) and "default" in spec:
            # the app's default agent: this room's own agent of that name, never another room's; else a new one
            name = _agent_name(spec.get("default"))
            mine = [agents[i] for i in prefer if i in agents and agents[i]["name"] == name] if owner else []
            if len(mine) == 1:
                if _origin(mine[0]) == OWNER or mine[0]["id"] in keep:
                    return mine[0]
                raise ValueError(f"the agent {name} in this room was made by a joining room: name it by its id "
                                 f"({mine[0]['id']}) to give it a new badge")
            return _new_agent(data, name, now, origin)
        if isinstance(spec, dict):
            return _new_agent(data, spec.get("new"), now, origin)
        name = _agent_name(spec)
        if not owner:
            if name in agents:
                raise JoinRefused("only the owner can give an existing agent to a new room: ask for a code that "
                                  "carries it")
            return _new_agent(data, name, now, JOIN)
        if name in agents:
            return agents[name]
        return _pick_by_name(data, name) or _new_agent(data, name, now, OWNER)

    def _register(self, data, app, computer_id, computer_name, kind, name, agents, rotate=False, owner=True,
                  bound=(), setup=None, default_setup=True, setup_name=None, room_id=None, key=None):
        """One room per (app, computer, setup). A new room gets a fresh key and badges, private access off.

        Reconnecting (a second plugin, a reinstall or an upgrade in the same setup) keeps the room id,
        its grant and its key: `key` comes back None and the plugin reuses the key it already holds; badges are made
        only for agents that have none. `rotate=True` (the owner's explicit act) mints a new key and new badges for
        the agents named; the old key and every one of its badges stop working.

        `agents` are agent specs (see _resolve; `owner` says whether existing agents may be named). `bound` are
        agent ids already chosen by the owner (a join code's agents). `badges` in the result is keyed by agent id
        (display names need not be unique), `agents` lists {id, name} for every badge made."""
        _open(data)
        if kind not in ("local", "remote"):
            raise ValueError("kind must be local or remote")
        if not app or not computer_id:
            raise ValueError("app and computer id are required")
        setup = _setup_id(setup)
        room = self._find(data, app, computer_id, setup, default_setup)
        if room is not None and room["kind"] != kind:
            raise ValueError(f"this app and computer already have a {room['kind']} room")
        fresh = room is None
        pre_key = key
        if fresh:
            if room_id is not None and room_id in data["rooms"]:
                raise ValueError("room id already in use")
            label = APP_NAMES.get(app, app)
            where = computer_name or computer_id
            if setup and not default_setup and setup_name:
                where = f"{where} · {str(setup_name).strip()[:40]}"
            room = {"id": room_id or new_room_id(), "app": app, "kind": kind,
                    "computer_id": computer_id, "computer_name": computer_name or "",
                    "name": name or ((computer_name or f"{label} via tunnel") if kind == "remote"
                                     else f"{label} · {where}"),
                    "created": _iso(self.clock()), "last_seen": None, "private": False}
            if not owner:
                room["joined"] = True
            data["room_seq"] = room["seq"] = int(data.get("room_seq") or 0) + 1     # creation order
            data["rooms"][room["id"]] = room
        elif name:
            room["name"] = name
        if setup and not room.get("setup"):        # new, or a room from before setups: it is this setup now
            room["setup"], room["default_setup"] = setup, bool(default_setup)
        key = None
        had = {b["agent"] for b in data["badges"].values() if b["room"] == room["id"]}   # before a rotation
        if fresh or rotate:
            key = pre_key if (fresh and pre_key) else new_room_key()
            room["key_hash"] = _hash(key)
            # every badge of the old key goes with it, named in `agents` or not
            data["badges"] = {h: b for h, b in data["badges"].items() if b["room"] != room["id"]}
        held = {b["agent"] for b in data["badges"].values() if b["room"] == room["id"]}
        chosen = [data["agents"][i] for i in bound if i in data.get("agents", {})]
        taken = {a["name"] for a in chosen} | {a["id"] for a in chosen}
        for spec in agents:
            if not owner and isinstance(spec, str) and spec.strip() in taken:
                continue                       # the owner already chose this agent for the code ({"new": ..} is kept)
            if not owner and isinstance(spec, dict) and "default" in spec and chosen \
                    and _agent_name(spec.get("default")) in taken:
                continue                       # an implicit default the code already carries: no second identity
            chosen.append(self._resolve(data, spec, owner, prefer=had, keep=held))
        badges, made, done = {}, [], set()
        for agent in chosen:
            if agent["id"] in done:
                continue
            done.add(agent["id"])
            if fresh or rotate or agent["id"] not in held:
                badges[agent["id"]] = self._badge(data, room["id"], agent["id"])
                made.append({"id": agent["id"], "name": agent["name"]})
        return {"room": self._public(data, room), "key": key, "badges": badges, "agents": made}

    def _badge(self, data, room_id, agent_id):
        if agent_id not in data.get("agents", {}):
            raise ValueError("no such agent")
        for h, b in list(data["badges"].items()):        # one badge per (room, agent): a new one replaces the old
            if b["room"] == room_id and b["agent"] == agent_id:
                del data["badges"][h]
        badge = "ak_badge_" + secrets.token_urlsafe(24)
        data["badges"][_hash(badge)] = {"room": room_id, "agent": agent_id}
        return badge

    def enrol(self, cred, app, computer_id, computer_name="", kind="local", name=None, agents=(), setup=None,
              default_setup=True, setup_name=None):
        """Register (or reconnect) this app setup's room with the owner credential. Returns {room, key, badges};
        on a reconnect `key` is None (the existing key keeps working and is shared by every plugin in the setup).
        `setup` is the setup id (None: the app's default setup); `default_setup` says whether it is the app's default
        folder (a room from before setups becomes that setup); `setup_name` labels a new room of another setup."""
        with self._edit() as data:
            self._owner(data, cred)
            return self._register(data, app, computer_id, computer_name, kind, name, agents, setup=setup,
                                  default_setup=default_setup, setup_name=setup_name)

    def adopt_setup(self, cred, room_id, setup, default_setup=True):
        """A room from before setups becomes the setup connect runs in (its key, badges and grant stay). A room that
        already has a setup is left as it is."""
        setup = _setup_id(setup)
        with self._edit() as data:
            self._owner(data, cred)
            room = data["rooms"].get(room_id)
            if room is not None and setup and not room.get("setup"):
                _check_setup_free(data, room, setup)
                room["setup"], room["default_setup"] = setup, bool(default_setup)

    def adopt_own_setup(self, room_key, setup, default_setup=True):
        """A room key binds its own room from before setups to the setup it runs in (a joined computer's upgrade;
        the owner's computer uses adopt_setup). A room that already has a setup is left as it is. Returns the room
        id, or None when the key is not valid."""
        setup = _setup_id(setup)
        if not isinstance(room_key, str) or not room_key:
            return None
        h = _hash(room_key)
        with self._edit() as data:
            _open(data)
            room = next((r for r in data["rooms"].values() if secrets.compare_digest(r.get("key_hash", ""), h)), None)
            if room is None:
                return None
            if setup and not room.get("setup"):
                _check_setup_free(data, room, setup)
                room["setup"], room["default_setup"] = setup, bool(default_setup)
            return room["id"]

    def find_room(self, cred, ref):
        """The owner names a room by its id or its exact display name; one room, else KeyError (or ValueError when
        several rooms have that name)."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        ref = str(ref or "").strip()
        if ref in data["rooms"]:
            return self._public(data, data["rooms"][ref])
        same = [r for r in data["rooms"].values() if r["name"] == ref]
        if len(same) > 1:
            raise ValueError(f"more than one room is named {ref}: use its id ("
                             + ", ".join(r["id"] for r in same) + ")")
        if not same:
            raise KeyError("no such room")
        return self._public(data, same[0])

    def rotate_room_key(self, cred, room_id, agents=()):
        """A new key (and new badges for `agents`) for an existing room: the old key and all its badges stop working
        at once, including badges of agents not named in `agents`.
        The room id and its grant stay."""
        with self._edit() as data:
            self._owner(data, cred)
            room = data["rooms"].get(room_id)
            if room is None:
                raise KeyError("no such room")
            return self._register(data, room["app"], room["computer_id"], room["computer_name"], room["kind"],
                                  None, agents, rotate=True, setup=room.get("setup"),
                                  default_setup=room.get("default_setup", True))

    def add_badge(self, cred, room_id, agent):
        """The owner gives one agent (an id, a name, or {"new": name}; see _resolve) a badge in a room."""
        with self._edit() as data:
            self._owner(data, cred)
            _open(data)
            if room_id not in data["rooms"]:
                raise KeyError("no such room")
            held = {b["agent"] for b in data["badges"].values() if b["room"] == room_id}
            return self._badge(data, room_id, self._resolve(data, agent, owner=True, prefer=held)["id"])

    def list_agents(self, cred):
        """Every agent this engine has issued: [{id, name, origin, created, rooms: [room ids]}], oldest first.
        `origin` is "owner" (the owner made it), "join" (a joining room named it) or "unknown" (recorded before origins
        existed; promote it by id to reach it by name). Owner only."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        out = []
        for a in sorted(data.get("agents", {}).values(), key=lambda a: (a["created"], a["id"])):
            held = sorted({b["room"] for b in data["badges"].values() if b["agent"] == a["id"]})
            out.append({"id": a["id"], "name": a["name"], "origin": _origin(a), "created": a["created"],
                        "rooms": held})
        return out

    def promote_agent(self, cred, agent_id):
        """The owner makes a join-origin (or unknown-origin) agent an owner agent, by its exact id: from then on its name reaches it like
        any agent the owner made. Returns {id, name, origin}."""
        if not isinstance(agent_id, str) or not agent_id:
            raise ValueError("agent id required")
        with self._edit() as data:
            self._owner(data, cred)
            agent = data.get("agents", {}).get(agent_id)
            if agent is None:
                raise KeyError("no such agent")
            agent["origin"] = OWNER
            return {"id": agent["id"], "name": agent["name"], "origin": OWNER}

    def identify(self, room_key, badge=None, lenient=False):
        """The Caller for a room key (and its badge), or None. A badge from another room refuses the call.
        `lenient` (auto-recall): a missing, unknown, revoked, other-room or ambiguous badge (several in one header)
        gives the room's Caller with no agent (shared shelves only) instead of refusing."""
        if not isinstance(room_key, str) or not room_key:
            return None
        data = self._load()
        if not data:
            return None
        h = _hash(room_key)
        room = next((r for r in data["rooms"].values() if secrets.compare_digest(r.get("key_hash", ""), h)), None)
        if room is None:
            return None
        agent = agent_id = None
        if badge:
            b = None if (lenient and len(str(badge).replace(",", " ").split()) != 1) \
                else data["badges"].get(_hash(str(badge).strip() if lenient else badge))
            if b is None or b["room"] != room["id"] or b["agent"] not in data["agents"]:
                if not lenient:
                    return None
            else:
                agent_id, agent = b["agent"], data["agents"][b["agent"]]["name"]
        now = self.clock()
        if room["last_seen"] is None or now - _parse(room["last_seen"]) >= SEEN_EVERY:
            self._seen(room["id"], now)
        self._record_call(room, agent_id, now)
        return Caller(room, agent, self, agent_id)

    # ---- the call record: (room id, setup id, accepted badge's agent id, time); never a key, badge or request
    @property
    def calls_path(self):
        return self.path + ".calls.jsonl"

    @contextlib.contextmanager
    def _calls_locked(self):
        """Appends and the trim share one lock (its own file, not the registry's), so a call appended while the
        file is trimmed is never lost."""
        with _CALLS_LOCK:
            lock_fd = os.open(self.calls_path + ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(lock_fd, fcntl.LOCK_EX)
                except ImportError:
                    pass
                yield
            finally:
                os.close(lock_fd)

    def _record_call(self, room, agent_id, now):
        line = json.dumps({"room": room["id"], "setup": room.get("setup") or "", "agent": agent_id,
                           "at": _iso(now)}, separators=(",", ":"), sort_keys=True) + "\n"
        with contextlib.suppress(OSError), self._calls_locked():
            fd = os.open(self.calls_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode())
                size = os.fstat(fd).st_size
            finally:
                os.close(fd)
            if size > 2 * CALLS_KEPT * len(line):
                kept = self._calls()[-CALLS_KEPT:]
                tmp = f"{self.calls_path}.{os.getpid()}.{threading.get_ident()}.tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.writelines(json.dumps(c, separators=(",", ":"), sort_keys=True) + "\n" for c in kept)
                os.replace(tmp, self.calls_path)

    def _calls(self):
        out = []
        try:
            with open(self.calls_path, encoding="utf-8") as f:
                for raw in f:
                    with contextlib.suppress(ValueError):
                        c = json.loads(raw)
                        if isinstance(c, dict) and set(c) == {"room", "setup", "agent", "at"}:
                            out.append(c)
        except FileNotFoundError:
            pass
        return out

    def list_calls(self, cred, room_id=None, limit=200, offset=0):
        """The owner's view of accepted calls, newest first: [{room, setup, agent, at}] (agent None: no badge).
        `offset` skips that many of the newest, so every kept record can be paged through."""
        return self.page_calls(cred, room_id, limit, offset)["calls"]

    def page_calls(self, cred, room_id=None, limit=200, offset=0):
        """One page of list_calls: {calls, total, more} (total: records kept for that filter)."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        calls = [c for c in self._calls() if room_id is None or c["room"] == room_id][::-1]
        limit = limit if type(limit) is int and limit > 0 else 200
        offset = offset if type(offset) is int and offset > 0 else 0
        page = calls[offset:offset + limit]
        return {"calls": page, "total": len(calls), "more": offset + len(page) < len(calls)}

    def leave(self, room_key):
        """A room cancels its own key (its app was removed from that computer): the room, key and badges go, as with
        cancelRoomKey. Returns (room id, rooms left), or None when the key is not (or no longer) valid. A failed write
        raises OSError: the key is then still valid and must not be reported as cancelled."""
        if not isinstance(room_key, str) or not room_key:
            return None
        h = _hash(room_key)
        with self._edit() as data:
            _open(data)
            room = next((r for r in data["rooms"].values() if secrets.compare_digest(r.get("key_hash", ""), h)), None)
            if room is None:
                return None
            del data["rooms"][room["id"]]
            data["badges"] = {k: b for k, b in data["badges"].items() if b["room"] != room["id"]}
            return room["id"], len(data["rooms"])

    def reopen(self, cred):
        """The owner sets this engine up again on its own computer (connect after a shutdown): "closing" is cleared."""
        with self.locked():
            data = self._read()
            if data is None:
                raise NotOwner("no owner credential yet")
            self._owner(data, cred)
            migrated = _needs_migration(data) and _migrate(data, self.clock())
            if data.pop("closing", None) or migrated:
                self._write(data)

    def _seen(self, room_id, now):
        with contextlib.suppress(NotOwner, OSError, ValueError):
            with self._edit() as data:
                if room_id in data["rooms"]:
                    data["rooms"][room_id]["last_seen"] = _iso(now)

    def _public(self, data, room):
        """The host contract for one room (listRooms); never the key hash."""
        return {"id": room["id"], "name": room["name"], "app": room["app"], "kind": room["kind"],
                "setup": room.get("setup") or "",
                "computer_id": room["computer_id"], "computer_name": room["computer_name"],
                "this_computer": room["kind"] == "local" and room["computer_id"] == data.get("computer_id"),
                "engine_location": "local", "tunnel": bool(C.get("remote", "host", "")),
                "created": room["created"], "last_seen": room["last_seen"], "private": bool(room["private"])}

    def _room_agents(self, data, room_id):
        ids = {b["agent"] for b in data["badges"].values() if b["room"] == room_id}
        return sorted(({"id": i, "name": data["agents"][i]["name"], "origin": _origin(data["agents"][i])}
                       for i in ids if i in data["agents"]),
                      key=lambda a: (a["name"].lower(), a["id"]))

    def engine_info(self, cred):
        """Engine location, host computer name, tunnel flag and supported apps, for the Rooms page."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        return {"location": "local", "computer_name": data.get("computer_name") or "",
                "tunnel": bool(C.get("remote", "host", "") or C.get("service", "public_url", "")),
                "apps": [{"slug": k, "name": v} for k, v in APP_NAMES.items()]}

    def _reconnect_command(self, room):
        """The pinned command to reconnect `room` after cancelling its key; remote rooms use their display name."""
        raw = str(room.get("app") or "").strip()
        arg = str(room.get("name") or raw).strip() if (room.get("kind") == "remote" or raw.startswith("remote:")) else raw
        return run_command(["connect", arg])

    def list_rooms(self, cred):
        """listRooms(): this computer first, then other computers, then remote rooms; oldest connection first
        (ties by room id). Each room lists its agents by name, id and origin ("join": a joining room named it), so
        two agents with one name are told apart, `shared_key` marks a room whose one key carries two or more
        agents, and `reconnect_command` carries the pinned CLI command to reconnect it after cancelling."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        rooms = []
        for r in data["rooms"].values():
            agents = self._room_agents(data, r["id"])
            # two or more agents on one key: each can speak as the others (SHARED_KEY says it to the person)
            rooms.append(dict(self._public(data, r), agents=agents, shared_key=len(agents) >= 2,
                              reconnect_command=self._reconnect_command(r)))
        group = lambda r: 0 if r["this_computer"] else 1 if r["kind"] == "local" else 2
        return sorted(rooms, key=lambda r: (group(r), r["created"] or "", r["id"]))

    def set_room_private(self, cred, room_id, on):
        """setRoomPrivate(id, on): the Allowed rooms switch, by room id."""
        with self._edit() as data:
            self._owner(data, cred)
            if room_id not in data["rooms"]:
                raise KeyError("no such room")
            data["rooms"][room_id]["private"] = bool(on)
            return self._public(data, data["rooms"][room_id])

    def cancel_room_key(self, cred, room_id):
        """cancelRoomKey(id): the room, its key and its badges are gone for good; notes it wrote are not touched."""
        with self._edit() as data:
            self._owner(data, cred)
            if room_id not in data["rooms"]:
                raise KeyError("no such room")
            data["rooms"].pop(room_id)
            data["badges"] = {h: b for h, b in data["badges"].items() if b["room"] != room_id}
            return {"cancelled": room_id, "rooms_left": len(data["rooms"])}

    # ---- join codes: 15 minutes, single use, a new code voids any unused older one
    def make_join_code(self, cred, app, agents=()):
        """makeJoinCode(app, agents) -> {code, command, expires_at}. `agents` are existing agents (ids, or
        names that name exactly one owner-origin agent) the owner gives the joining room; redemption binds exactly
        those. A join-origin agent is reached only by its id."""
        if not isinstance(app, str) or not app.strip():
            raise ValueError("app required")
        if isinstance(agents, str) or not all(isinstance(a, str) for a in agents):
            raise ValueError("agents must be a list of agent ids or names")
        code = "-".join("".join(secrets.choice(_CODE_ALPHABET) for _ in range(4)) for _ in range(3))
        with self._edit() as data:
            self._owner(data, cred)
            ids = []
            for spec in agents:
                name = _agent_name(spec)
                found = data["agents"].get(name) or _pick_by_name(data, name)
                if found is None:
                    raise ValueError(f"no agent is named {name}")
                if found["id"] not in ids:
                    ids.append(found["id"])
            expires = self.clock() + CODE_MINUTES * 60
            data["codes"] = [{"hash": _hash(code), "app": app.strip(), "expires": expires, "agents": ids}]
        return {"code": code, "command": run_command(["connect", app.strip(), "--join", code]),
                "expires_at": _iso(expires)}

    def redeem_join_code(self, code, computer_name="", name=None, agents=(), app=None, setup=None,
                         default_setup=True, setup_name=None, computer_key=None):
        """One new room for the code's app, private access off. The engine sets the room's kind (from the code's app)
        and its computer id, never the caller: a joining computer gets a new engine-issued id, or, when it shows a
        valid room key it already holds (`computer_key`), that room's computer id. A code never touches an existing
        room: if this app setup on that computer is already connected, the join is refused (its key, badges and
        grant stay as they are).
        The room gets badges for exactly the agents the owner put in the code; every other name in `agents` becomes
        a NEW agent with its own id (a name never reaches an existing agent without the owner).
        `app`, when given, must be the code's app; a mismatch is refused and the code stays usable."""
        norm = str(code or "").strip().upper()
        with self._edit() as data:
            _open(data)                          # before the code is looked at: it stays unused
            entry = next((c for c in data["codes"] if secrets.compare_digest(c["hash"], _hash(norm))), None)
            if entry is None or self.clock() >= entry["expires"]:
                raise JoinRefused("this code is not valid: it was used, replaced or has expired")
            if app is not None and app != entry["app"]:
                raise JoinRefused(f"this code is for {APP_NAMES.get(entry['app'], entry['app'])}, "
                                  f"not {APP_NAMES.get(app, app)}")
            kind = "local" if entry["app"] in APP_NAMES else "remote"
            known = None
            held = [computer_key] if isinstance(computer_key, str) else \
                list(computer_key)[:50] if isinstance(computer_key, (list, tuple)) else []
            for k in held:       # the first key still valid: a cancelled one is passed over
                if not isinstance(k, str) or not k:
                    continue
                h = _hash(k)
                known = next((r for r in data["rooms"].values()
                              if secrets.compare_digest(r.get("key_hash", ""), h)), None)
                if known is not None:
                    break
            computer_id = known["computer_id"] if known else "computer_" + secrets.token_hex(8)
            if known and self._find(data, entry["app"], computer_id, _setup_id(setup), default_setup) is not None:
                raise JoinRefused("this app on this computer is already connected; use the key it already has")
            data["codes"].remove(entry)
            return self._register(data, entry["app"], computer_id, computer_name, kind, name, agents, owner=False,
                                  bound=entry.get("agents") or (), setup=setup, default_setup=default_setup,
                                  setup_name=setup_name)

    # ---- the read rule's state (access.py reads it once per request): shelf switches, May-read grants, claims
    def owner_caller(self, cred):
        """The owner credential as a reader (access.can_read lets it read everything). NotOwner otherwise."""
        data = self._read()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        return OwnerCaller(self)

    def list_shelves(self, cred, shelves):
        """Every configured shelf with its switch: [{name, label, about, siloed, journal}]. `shelves` are the shelf
        objects (or names). label and about are the shelf's optional plain words (None when it has none). A journal shelf (its folder is a pen folder) is always per agent: siloed True, journal True."""
        import access
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        stored = data.get("shelves") or {}
        out = []
        for s in shelves:
            name = getattr(s, "name", s)
            journal = access.is_journal_shelf(s)
            out.append({"name": name, "journal": journal,
                        "label": getattr(s, "label", None), "about": getattr(s, "about", None),
                        "siloed": journal or (stored.get(name) or {}).get("siloed") is True})
        return out

    def set_shelf_siloed(self, cred, name, on, shelves=None):
        """The owner's switch for one shelf: siloed (split per agent by session claims) or shared (read by every
        agent). Takes effect on the next read. `shelves`, when given, are the configured shelves: an unknown name is
        refused, and so is a journal shelf (always per agent; it can never be shared)."""
        import access
        if not isinstance(name, str) or not name.strip():
            raise ValueError("shelf name required")
        name = name.strip()
        found = None
        if shelves is not None:
            found = next((s for s in shelves if getattr(s, "name", s) == name), None)
            if found is None:
                raise KeyError("no such shelf")
            if access.is_journal_shelf(found):
                raise ValueError("a journal is always per agent; it cannot be changed")
        with self._edit() as data:
            self._owner(data, cred)
            data.setdefault("shelves", {})[name] = {"siloed": bool(on)}
        if on and found is not None and getattr(found, "export_path", None):
            from adapters.memories import export_files
            self.remember_siloed({name: [os.path.realpath(p) for p in export_files(found.export_path)]})
        return {"name": name, "siloed": bool(on), "journal": False}

    # ---- silo memory: which siloed shelf each export file belonged to, kept beside the registry (never in an
    # index folder, so no rebuild clears it). A chat note drawn from a file whose remembered siloed shelf is no
    # longer loaded is stamped unresolved, so it fails closed for everyone but the owner.
    @property
    def silo_memory_path(self):
        return self.path + ".silo-memory.json"

    def silo_memory(self):
        """({real path of an export file: [siloed shelf ids it belonged to]}, lost). Lost when the file exists but
        cannot be read: then no file can be trusted to have never been siloed."""
        try:
            fd = os.open(self.silo_memory_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, encoding="utf-8") as f:
                kept = json.load(f)
        except FileNotFoundError:
            return {}, False
        except (OSError, ValueError):
            return {}, True
        if not isinstance(kept, dict) or not all(
                isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) for x in v)
                for k, v in kept.items()):
            return {}, True
        return kept, False

    def _write_silo_memory(self, memory):
        path = self.silo_memory_path
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(memory, f, indent=1, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    @property
    def silo_forgotten_path(self):
        return self.path + ".silo-forgotten.json"

    def silo_stamp(self):
        """A stamp of the silo memory and the owner's forgets: it changes whenever either is written, so an index
        and its reader re-check every note on the next refresh."""
        out = []
        for path in (self.silo_memory_path, self.silo_forgotten_path):
            try:
                st = os.stat(path, follow_symlinks=False)
                out.append(f"{st.st_ino}:{st.st_size}:{st.st_mtime_ns}")
            except FileNotFoundError:
                out.append("-")
            except OSError:
                out.append("?")
        return "|".join(out)

    def forgotten_map(self):
        """{shelf id the owner made the engine forget: [real paths that shelf has held since the forget]}. An
        index's kept stamp naming a forgotten id is dropped at its next refresh unless that shelf holds the file
        now or has held it since the forget; the forget never lapses for stamps from before it."""
        try:
            fd = os.open(self.silo_forgotten_path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, encoding="utf-8") as f:
                kept = json.load(f)
        except (OSError, ValueError):
            return {}
        if isinstance(kept, list):                       # the older form: ids only, nothing held since
            return {x: [] for x in kept if isinstance(x, str)}
        if not isinstance(kept, dict):
            return {}
        return {k: [f for f in v if isinstance(f, str)] for k, v in kept.items()
                if isinstance(k, str) and isinstance(v, list)}

    def forgotten_shelves(self):
        """The shelf ids the owner made the engine forget."""
        return set(self.forgotten_map())

    def _write_forgotten(self, forgotten):
        path = self.silo_forgotten_path
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({k: sorted(set(v)) for k, v in forgotten.items()}, f, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def held_since_forget(self, files_by_shelf):
        """Record, per file, that a forgotten shelf id holds these files now ({shelf id: [real paths]}), so their
        stamps outlive a later removal; files the shelf held before the forget stay forgotten. Returns the map."""
        forgotten = self.forgotten_map()
        if not any(f not in forgotten[sid] for sid, files in files_by_shelf.items() if sid in forgotten
                   for f in files):
            return forgotten
        with self.locked():
            forgotten = self.forgotten_map()
            changed = False
            for sid, files in files_by_shelf.items():
                if sid not in forgotten:
                    continue
                for f in files:
                    if f not in forgotten[sid]:
                        forgotten[sid].append(f)
                        changed = True
            if changed:
                self._write_forgotten(forgotten)
        return forgotten

    def remember_files(self, shelf_id, files):
        """Called with the exact files a chat shelf is about to index: when it is siloed now, record them in the
        silo memory first. Raises OSError when they cannot be recorded, so they are not indexed unrecorded."""
        if not files or shelf_id not in self.siloed_shelves():
            return
        self.remember_siloed({shelf_id: [os.path.realpath(p) for p in files]})

    def remember_files_of(self, shelf_id, export_path):
        """Called when a chat shelf loads: when it is siloed now, record its export files in the silo memory,
        whether or not any chat notes are configured yet."""
        if not export_path or shelf_id not in self.siloed_shelves():
            return
        from adapters.memories import export_files
        self.remember_files(shelf_id, export_files(export_path))

    def remember_siloed(self, files_by_shelf):
        """Add {siloed shelf id: [real paths of its export files]} to the silo memory. Only ever adds. Raises
        OSError when files are given and the memory cannot be read or written."""
        self.held_since_forget(files_by_shelf)
        if not any(files_by_shelf.values()):
            return
        with self.locked():
            memory, lost = self.silo_memory()
            if lost:
                raise OSError("the silo memory cannot be read")   # left as it is, so every note stays withheld
            changed = False
            for sid, files in files_by_shelf.items():
                for f in files:
                    ids = memory.setdefault(f, [])
                    if sid not in ids:
                        ids.append(sid)
                        changed = True
            if changed:
                self._write_silo_memory(memory)

    def siloed_shelves(self):
        """The shelf ids switched to siloed now (no credential: the engine's own read)."""
        data = self._read()
        shelves = (data or {}).get("shelves")
        return {n for n, s in shelves.items() if isinstance(s, dict) and s.get("siloed") is True} \
            if isinstance(shelves, dict) else set()

    def forget_silo_memory(self, cred, shelf=None):
        """The owner clears the silo memory: for one shelf id, or all of it (shelf None). Notes drawn from those
        files are read by their current shelves again after the next refresh."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        if shelf is not None and (not isinstance(shelf, str) or not shelf.strip()):
            raise ValueError("shelf name required")
        with self.locked():
            memory, _ = self.silo_memory()
            if shelf is None:
                gone = {x for ids in memory.values() for x in ids}
                memory = {}
            else:
                gone = {shelf.strip()}
                memory = {f: [x for x in ids if x != shelf.strip()] for f, ids in memory.items()}
                memory = {f: ids for f, ids in memory.items() if ids}
            self._write_silo_memory(memory)
            if gone:                 # every index drops these ids from its kept stamps on its next refresh
                forgotten = self.forgotten_map()
                forgotten.update({sid: [] for sid in gone})      # a new forget covers everything held before it
                self._write_forgotten(forgotten)
        return {"forgotten": shelf if shelf is not None else "all"}

    def list_grants(self, cred):
        """May-read grants, one way: [{reader, of}] (reader may read the siloed items of `of`)."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        return [{"reader": g["reader"], "of": g["of"]} for g in data.get("grants") or ()]

    def set_grant(self, cred, reader, of, on):
        """The owner lets agent `reader` read agent `of`'s items on every siloed shelf (on), or takes it back
        (off). One way only; never journals. Takes effect on the next read. Both are agent ids."""
        with self._edit() as data:
            self._owner(data, cred)
            agents = data.get("agents") or {}
            if reader not in agents or of not in agents:
                raise KeyError("no such agent")
            if reader == of:
                raise ValueError("an agent already reads its own items")
            grants = [g for g in data.get("grants") or () if not (g["reader"] == reader and g["of"] == of)]
            if on:
                grants.append({"reader": reader, "of": of, "created": _iso(self.clock())})
            data["grants"] = grants
        return {"reader": reader, "of": of, "on": bool(on)}

    def badge_caller(self, cred, badge):
        """With the owner credential: the Caller a badge stands for (its room and agent), or None."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        b = data["badges"].get(_hash(badge)) if isinstance(badge, str) and badge else None
        if b is None or b["room"] not in data["rooms"] or b["agent"] not in data["agents"]:
            return None
        return Caller(data["rooms"][b["room"]], data["agents"][b["agent"]]["name"], self, b["agent"])

    def claim_session(self, caller, session_id, setup_id=None, held=None):
        """claimSession: the caller's badge claims a new live session, keyed (room id, setup id, session id). The first
        claim binds it to the badge's agent; the same agent claiming again changes nothing. Refused (ClaimRefused,
        recorded): another agent's claim; a claim from another room of a session already claimed there (one session,
        one room, never ambiguous); and any new binding (another setup included) of a session id an indexed shelf
        already holds or the owner assigned (giving it to an agent is the owner's act, assign_session). A held-id
        claim is kept in `held_claims`, binds nothing, and from then on answers every badge exactly as a real claim
        would (repeat, another agent, another room); conflicts with existing claims are checked before the shelf, so
        indexing never changes them. The held case raises SessionHeld, whose `outcome` is what the badge is told,
        so the claim route cannot probe what a shelf holds. Held-id claims are never reused on trust: every claim
        of that id asks the shelves again, and drops them when no shelf holds the id now. A shelf lookup that fails
        raises ShelfCheckFailed and records nothing. A binding records `since`, taken after the shelf check: the read
        rule gives the badge only copies indexed at or after it. `held(session_id)` says whether a shelf
        holds it (default: the configured shelves' indexes). Returns {session, agent, bound} (bound False on a
        repeat)."""
        if caller is None or not getattr(caller, "agent_id", None) or not getattr(caller, "room_id", None):
            raise PermissionError("a claim needs a badge")
        session_id = _session_arg(session_id)
        if setup_id is not None and (not isinstance(setup_id, str) or len(setup_id) > SESSION_MAX
                                     or not setup_id.isprintable()):
            raise ValueError("invalid setup id")
        setup_id = (setup_id or "").strip()
        held = held if held is not None else shelves_hold_session
        refused = None
        with self._edit() as data:
            _open(data)
            room, agent = caller.room_id, caller.agent_id
            if room not in data["rooms"] or not any(b["room"] == room and b["agent"] == agent
                                                    for b in data["badges"].values()):
                raise PermissionError("this badge is no longer valid")
            key = json.dumps([room, setup_id, session_id], separators=(",", ":"))
            claims = data.setdefault("sessions", {})
            kept = data.setdefault("held_claims", {})     # held-id claims: answered like real ones, bind nothing
            if not isinstance(kept.get(key, {}), dict):
                kept.pop(key, None)
            assigned = any(isinstance(c, dict) and c.get("session") == session_id and c.get("room") == OWNER_SCOPE
                           for c in claims.values())
            shelf_holds = None
            stale = [k for k, c in kept.items() if isinstance(c, dict) and c.get("session") == session_id]
            if stale and not assigned:
                # a held claim is never reused on trust (an earlier round may have stored it for a lookup that
                # failed): the shelves are asked again, and if none holds the id now, those held claims go
                shelf_holds = _held(held, session_id)
                if not shelf_holds:
                    for k in stale:
                        kept.pop(k, None)
            now = _iso(self.clock())
            # A badge sees live claims and held-id claims alike, so every answer (repeat, another agent, another
            # room) is what a real claim would give. Owner assignments are not live claims: they count as held.
            live = {k: c for k, c in list(claims.items()) + list(kept.items())
                    if isinstance(c, dict) and c.get("session") == session_id and c.get("room") != OWNER_SCOPE}
            got = live.get(key)
            others = [c for k, c in live.items() if k != key]
            decoy = None
            if got is not None and got.get("agent") == agent:
                result = {"session": session_id, "agent": agent, "bound": False}
                if key in kept:
                    decoy = result
                    refused = "this session is already on a shelf; only the owner can assign it"
            elif got is not None:
                refused = "this session belongs to another agent"
            elif any(c.get("agent") != agent or c.get("room") != room for c in others):
                refused = "this session belongs to another agent" if any(c.get("agent") != agent for c in others) \
                    else "this session is already claimed in another room"
            elif assigned or (shelf_holds if shelf_holds is not None else _held(held, session_id)):
                # every new binding: an id a shelf holds (or the owner assigned) is the owner's to give
                refused = "this session is already on a shelf; only the owner can assign it"
                kept[key] = {"room": room, "setup": setup_id, "session": session_id, "agent": agent, "at": now}
                decoy = {"session": session_id, "agent": agent, "bound": True}
            else:
                # `since` is taken after the shelf check: a copy a shelf indexed before it (one that raced past the
                # check) is older than the claim, and the read rule never gives it to this badge (access rule c)
                claims[key] = {"room": room, "setup": setup_id, "session": session_id, "agent": agent, "at": now,
                               "since": self.clock()}
                result = {"session": session_id, "agent": agent, "bound": True}
            if refused is not None:
                refusals = data.setdefault("claim_refusals", [])
                refusals.append({"room": room, "setup": setup_id, "session": session_id, "agent": agent, "at": now,
                                 "reason": refused})
                del refusals[:-REFUSALS_KEPT]
        if decoy is not None:
            raise SessionHeld(decoy)
        if refused is not None:
            raise ClaimRefused(refused)
        return result

    def assign_session(self, cred, session_id, agent_id):
        """assignSession (owner only): give an existing session (an imported, unmarked copy on a siloed shelf) to
        one agent. Stored as an unscoped claim, so it binds imported copies, never another room's live records.
        Replaces the owner's earlier assignment of the same id; refused (ValueError) when a badge already bound the
        session to another agent. Recorded. Returns {session, agent, assigned: True}."""
        session_id = _session_arg(session_id)
        if not isinstance(agent_id, str) or not agent_id:
            raise KeyError("no such agent")
        with self._edit() as data:
            _open(data)
            self._owner(data, cred)
            if agent_id not in (data.get("agents") or {}):
                raise KeyError("no such agent")
            claims = data.setdefault("sessions", {})
            key = json.dumps([OWNER_SCOPE, "", session_id], separators=(",", ":"))
            if any(k != key and isinstance(c, dict) and c.get("session") == session_id
                   and c.get("agent") != agent_id for k, c in claims.items()):
                raise ValueError("this session is already bound to another agent")
            now = _iso(self.clock())
            claims[key] = {"room": OWNER_SCOPE, "setup": "", "session": session_id, "agent": agent_id, "at": now,
                           "by": "owner"}
            log = data.setdefault("session_assignments", [])
            log.append({"session": session_id, "agent": agent_id, "at": now})
            del log[:-REFUSALS_KEPT]
        return {"session": session_id, "agent": agent_id, "assigned": True}

    def list_session_assignments(self, cred):
        """The owner's session assignments, oldest first: [{session, agent, at}]."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        return list(data.get("session_assignments") or ())

    def list_claim_refusals(self, cred):
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        return list(data.get("claim_refusals") or ())

    # ---- old typed names (allowed_channels): shown once, grant nothing, clearable
    def legacy_names(self, cred, read_old=None):
        """The typed names from the old Allowed list. `read_old()` is asked for them the first time only."""
        with self._edit() as data:
            self._owner(data, cred)
            if not data.get("legacy_read"):
                names = list(read_old()) if read_old else []
                data["legacy_names"] = sorted({str(n).strip() for n in names if str(n).strip()})
                data["legacy_read"] = True
            return list(data["legacy_names"])

    def clear_legacy_names(self, cred):
        with self._edit() as data:
            self._owner(data, cred)
            data["legacy_names"], data["legacy_read"] = [], True

    # ---- the 1.5.0 upgrade: channels become rooms, once per computer (kept outside rooms.json so uninstall+reconnect never replays it)
    @property
    def legacy_migrated_path(self):
        return self.path + ".legacy-migrated"

    def _read_legacy_mark(self):
        try:
            fd = os.open(self.legacy_migrated_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return None
        if isinstance(raw, dict):
            raw = raw.get("migrated")
        return raw if isinstance(raw, str) and raw.strip() else None

    def _write_legacy_mark(self, when):
        path = self.legacy_migrated_path
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"migrated": when}, f, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def legacy_migrated(self):
        """When the 1.5.0 channels were moved into rooms (an ISO time), or None. Reads only."""
        return self._read_legacy_mark() or ((self._read() or {}).get("legacy_migrated") or None)

    def plan_legacy(self, cred, computer_id, channels):
        """Read-only plan for moving 1.5.0 channels into rooms: returns None if already migrated, else a list of
        {"app", "channel", "setup", "room_id", "key"} dicts. A channel whose room already exists gets key=None;
        every new room gets a pre-minted room_id and key so connect can store every key in the keychain before
        registering any room."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        if self._read_legacy_mark() or data.get("legacy_migrated"):
            return None
        entries = dedupe_channels(channels, key=lambda c: c[1])
        counts = {}
        for entry in entries:
            counts[entry[0]] = counts.get(entry[0], 0) + 1
        plan, used_rids, used_apps = [], set(data.get("rooms", ())), set()
        for entry in entries:
            app, name, setup = entry[0], str(entry[1]).strip(), entry[2]
            if counts[app] > 1 or app in used_apps:
                app = _distinct_app(app, name, used_apps)
            used_apps.add(app)
            existing = self._find(data, app, computer_id, _setup_id(setup), True)
            if existing is not None:
                plan.append({"app": app, "channel": name, "setup": setup, "room_id": existing["id"], "key": None})
            else:
                rid = new_room_id()
                while rid in used_rids:
                    rid = new_room_id()
                used_rids.add(rid)
                plan.append({"app": app, "channel": name, "setup": setup, "room_id": rid, "key": new_room_key()})
        return plan

    def mark_legacy_migrated(self, cred):
        """Mark the 1.5.0 channel upgrade finished. Called last, after every key is stored and every room registered."""
        with self._edit() as data:
            self._owner(data, cred)
            when = self._read_legacy_mark() or data.get("legacy_migrated") or _iso(self.clock())
            data["legacy_migrated"] = when
            self._write_legacy_mark(when)
            return when

    def migrate_legacy(self, cred, computer_id, computer_name, channels, allowed_names, mark=True):
        """Move a 1.5.0 install's channels into rooms, once. `channels` are (app, name, setup id) or
        (app, name, setup id, room_id, key) from plan_legacy: one remote room per channel, made with a new key and
        no badge. A room's private switch is on only when the old Allowed list (`allowed_names`, typed names, matched
        without case or outer spaces) named its channel. Typed names that name no channel are kept as the old names
        (shown once, grant nothing). A channel whose room already exists keeps its key and its switch. When `mark` is
        False, `legacy_migrated` is left unset until mark_legacy_migrated() is called. Returns
        {"rooms": [{"room", "key", "channel", "setup"}], "old_names": [...]}, or None when already migrated."""
        with self._edit() as data:
            self._owner(data, cred)
            if self._read_legacy_mark() or data.get("legacy_migrated"):
                return None
            allowed = {str(n).strip().casefold() for n in allowed_names or () if str(n).strip()}
            entries = dedupe_channels(channels, key=lambda c: c[1])
            counts = {}
            for entry in entries:
                counts[entry[0]] = counts.get(entry[0], 0) + 1
            made, matched, used_apps = [], set(), set()
            for entry in entries:
                app, name, setup = entry[0], str(entry[1]).strip(), entry[2]
                pre_rid = entry[3] if len(entry) >= 5 else None
                pre_key = entry[4] if len(entry) >= 5 else None
                if counts[app] > 1 or app in used_apps:
                    app = _distinct_app(app, name, used_apps)
                used_apps.add(app)
                folded = name.casefold()
                got = self._register(data, app, computer_id, computer_name, "remote", name, (),
                                     setup=setup, default_setup=True, room_id=pre_rid, key=pre_key)
                room = data["rooms"][got["room"]["id"]]
                if folded in allowed:
                    matched.add(folded)
                if got["key"] is not None:            # a new room: its switch comes from the old Allowed list
                    room["private"] = folded in allowed
                made.append({"room": self._public(data, room), "key": got["key"], "channel": name,
                             "setup": setup})
            old = {str(n).strip() for n in data.get("legacy_names") or ()} if data.get("legacy_read") else set()
            old |= {str(n).strip() for n in allowed_names or () if str(n).strip()}
            data["legacy_names"] = sorted(n for n in old if n.casefold() not in matched)
            data["legacy_read"] = True
            if mark:
                when = _iso(self.clock())
                data["legacy_migrated"] = when
                self._write_legacy_mark(when)
            return {"rooms": made, "old_names": list(data["legacy_names"])}


_SETUP_RE = re.compile(r"setup_[0-9a-f]{16}")


def _setup_id(setup):
    """A setup id as connect makes it ("setup_" and 16 hex digits of a hash), or None. Anything else is refused."""
    if setup is None or setup == "":
        return None
    if not isinstance(setup, str) or not _SETUP_RE.fullmatch(setup):
        raise ValueError("invalid setup id")
    return setup


def _check_setup_free(data, room, setup):
    """A room from before setups may take a setup only when no other room of its app and computer has it."""
    if any(r is not room and r["app"] == room["app"] and r["computer_id"] == room["computer_id"]
           and r.get("setup") == setup for r in data["rooms"].values()):
        raise ValueError("another room already has this setup")


def _joined(room):
    """A room a join code made (its computer id was made by the engine at the join)."""
    return bool(room.get("joined")) or str(room.get("computer_id", "")).startswith("computer_")


def _parse(iso):
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0.0


def old_allowed_names(shelves):
    """allowed_channels from every User info notebook: what legacy_names() shows once."""
    from adapters.user_info import read_notebook
    names = []
    for shelf in shelves:
        path = getattr(shelf, "notebook_path", None)
        if path:
            with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                names += read_notebook(path).get("allowed_channels") or []
    return names


def bearer_token(header):
    """The credential in an Authorization header. The scheme is case-insensitive (RFC 9110), so "bearer x" and
    "BEARER x" are read the same as "Bearer x"; anything else gives ""."""
    parts = str(header or "").strip().split(None, 1)
    return parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""


def default():
    return Registry()


# ---- local management routes (the dashboard's host calls). The service answers only local requests, and the
# remote door reaches POST /mcp only (remote_access.admit), so these are never reachable through the tunnel.
def _bearer(h):
    return bearer_token((getattr(h, "headers", None) or {}).get("Authorization") or "")


def _body(h):
    try:
        size = int(h.headers.get("Content-Length") or 0)
        if size < 0 or size > 100_000:
            return None
        body = json.loads(h.rfile.read(size) or b"{}")
        return body if isinstance(body, dict) else None
    except (ValueError, json.JSONDecodeError):
        return None


def _managed(fn):
    def route(h, *qs):
        if remote_access.is_remote_request(h):
            return h._send(403, {"error": "not a local request"})
        reg = default()
        cred = _bearer(h)
        if not cred:
            import rooms_ui
            cred = rooms_ui.session_owner(h, reg)
        body = _body(h) if not qs else {k: v[0] for k, v in (qs[0] or {}).items() if v}
        if body is None:
            return h._send(400, {"error": "bad request"})
        try:
            if not reg.is_owner(cred):
                raise NotOwner("owner credential required")
            return h._send(200, fn(reg, cred, body))
        except NotOwner:
            return h._send(403, {"error": "owner credential required"})
        except (KeyError, ValueError) as e:
            return h._send(400, {"error": str(e).strip("'")[:200]})
    return route


def _count(value, default):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def _legacy(reg, cred, body):
    import antechamber_recall
    return {"names": reg.legacy_names(cred, lambda: old_allowed_names(antechamber_recall.SHELVES.values()))}


def _clear_legacy(reg, cred, body):
    reg.clear_legacy_names(cred)
    return {"names": []}


def _configured_shelves():
    import antechamber_recall
    return list(antechamber_recall.SHELVES.values())


def _set_siloed(reg, cred, body):
    if not isinstance(body.get("on"), bool):
        raise ValueError("on must be true or false")
    return reg.set_shelf_siloed(cred, body.get("name"), body["on"], _configured_shelves())


def _set_grant(reg, cred, body):
    if not isinstance(body.get("on"), bool):
        raise ValueError("on must be true or false")
    return reg.set_grant(cred, body.get("reader"), body.get("of"), body["on"])


ROUTES = {
    ("GET", "/antechamber/rooms"): lambda reg, cred, body: {"rooms": reg.list_rooms(cred),
                                                            "engine": reg.engine_info(cred)},
    ("POST", "/antechamber/rooms/private"): lambda reg, cred, body: reg.set_room_private(cred, body.get("id"), body.get("on") is True),
    ("POST", "/antechamber/rooms/cancel"): lambda reg, cred, body: reg.cancel_room_key(cred, body.get("id")),
    ("POST", "/antechamber/rooms/code"): lambda reg, cred, body: reg.make_join_code(cred, body.get("app"),
                                                                                    body.get("agents") or ()),
    ("GET", "/antechamber/rooms/agents"): lambda reg, cred, body: {"agents": reg.list_agents(cred)},
    ("POST", "/antechamber/rooms/agents/promote"): lambda reg, cred, body: reg.promote_agent(cred, body.get("id")),
    ("GET", "/antechamber/rooms/old-names"): _legacy,
    ("POST", "/antechamber/rooms/old-names/clear"): _clear_legacy,
    ("GET", "/antechamber/rooms/shelves"): lambda reg, cred, body: {"shelves": reg.list_shelves(cred,
                                                                                            _configured_shelves())},
    ("POST", "/antechamber/rooms/shelves/siloed"): _set_siloed,
    ("POST", "/antechamber/rooms/shelves/forget"): lambda reg, cred, body: reg.forget_silo_memory(cred,
                                                                                               body.get("name")),
    ("GET", "/antechamber/rooms/grants"): lambda reg, cred, body: {"grants": reg.list_grants(cred)},
    ("POST", "/antechamber/rooms/grants"): _set_grant,
    ("GET", "/antechamber/rooms/claims/refused"): lambda reg, cred, body: {"refused": reg.list_claim_refusals(cred)},
    ("POST", "/antechamber/rooms/sessions/assign"): lambda reg, cred, body: reg.assign_session(
        cred, body.get("session"), body.get("agent")),
    ("GET", "/antechamber/rooms/sessions/assigned"): lambda reg, cred, body: {
        "assigned": reg.list_session_assignments(cred)},
    ("GET", "/antechamber/rooms/calls"): lambda reg, cred, body: reg.page_calls(
        cred, body.get("room") or None, _count(body.get("limit"), 200), _count(body.get("offset"), 0)),
}


def _claim(h):
    """POST /antechamber/rooms/claim {"session": id, "setup": id?}: the badge in X-Antechamber-Badge claims a session.
    The bearer is the badge's room key, or the owner credential. 401 for a bad key or badge, 409 (a plain "claim
    refused") when another agent or room already holds the session. A session a shelf already holds is refused too,
    but answered as an unused id would be. Every refusal and its reason go to the owner's log only. Local requests
    only."""
    if remote_access.is_remote_request(h):
        return h._send(403, {"error": "not a local request"})
    body = _body(h)
    if body is None:
        return h._send(400, {"error": "bad request"})
    reg, cred = default(), _bearer(h)
    badge = (getattr(h, "headers", None) or {}).get("X-Antechamber-Badge") or ""
    try:
        caller = reg.badge_caller(cred, badge) if reg.is_owner(cred) else reg.identify(cred, badge)
    except (OSError, ValueError, NotOwner):
        caller = None
    if caller is None or not badge or not caller.agent_id:
        return h._send(401, {"error": "unauthorized"})
    try:
        return h._send(200, reg.claim_session(caller, body.get("session"), body.get("setup")))
    except SessionHeld as e:            # answered as an unused id would be: the reason is in the owner's log only
        return h._send(200, e.outcome)
    except ClaimRefused:
        return h._send(409, {"error": "claim refused"})
    except ShelfCheckFailed:            # retryable; nothing was recorded
        return h._send(503, {"error": "try again"})
    except ShuttingDown:
        return h._send(503, {"error": SHUTTING_DOWN})
    except PermissionError:
        return h._send(401, {"error": "unauthorized"})
    except (KeyError, ValueError) as e:
        return h._send(400, {"error": str(e).strip("'")[:200]})


def _join(h):
    """POST /antechamber/rooms/join: a join code (not the owner credential) registers one new room. Local requests
    only, like every route but /mcp. The body's kind and computer_id are never read: the engine sets them."""
    if remote_access.is_remote_request(h):
        return h._send(403, {"error": "not a local request"})
    body = _body(h)
    if body is None:
        return h._send(400, {"error": "bad request"})
    agents = body.get("agents") or []
    if not isinstance(agents, list) or len(agents) > 20 or not all(
            isinstance(a, str) or (isinstance(a, dict) and len(a) == 1
                                   and isinstance(a.get("new", a.get("default")), str)) for a in agents):
        return h._send(400, {"error": "agents must be a list of names, {\"new\": name} or {\"default\": name}"})
    setup = body.get("setup")
    if setup is not None and not isinstance(setup, str):
        return h._send(400, {"error": "invalid setup id"})
    try:
        got = default().redeem_join_code(body.get("code"), str(body.get("computer_name") or ""),
                                         body.get("name") or None, agents, app=body.get("app") or None,
                                         setup=setup or None, default_setup=body.get("default_setup") is not False,
                                         setup_name=str(body.get("setup_name") or "") or None,
                                         computer_key=body.get("computer_key") or None)
    except NotOwner:
        return h._send(403, {"error": "this engine has no owner yet"})
    except ShuttingDown:
        return h._send(503, {"error": SHUTTING_DOWN})
    except JoinRefused as e:
        return h._send(403, {"error": str(e)})
    except (KeyError, ValueError) as e:
        return h._send(400, {"error": str(e).strip("'")[:200]})
    return h._send(200, got)


def _own_setup(h):
    """POST /antechamber/rooms/setup {"setup": id, "default_setup": bool}: a room key binds its own room from
    before setups to its setup (a joined computer's upgrade). 401 for a bad key. Local requests only."""
    if remote_access.is_remote_request(h):
        return h._send(403, {"error": "not a local request"})
    body = _body(h)
    if body is None or not isinstance(body.get("setup"), str):
        return h._send(400, {"error": "bad request"})
    try:
        got = default().adopt_own_setup(_bearer(h), body["setup"], body.get("default_setup") is not False)
    except ShuttingDown:
        return h._send(503, {"error": SHUTTING_DOWN})
    except (KeyError, ValueError) as e:
        return h._send(400, {"error": str(e).strip("'")[:200]})
    if got is None:
        return h._send(401, {"error": "unauthorized"})
    return h._send(200, {"room": got})


def _me(h, *qs):
    """GET /antechamber/rooms/me: 200 with the room's id, app and private switch when the room key is valid, else
    401. Lets an app tell a cancelled key from an engine that is down, and say whether the room sees private facts."""
    if remote_access.is_remote_request(h):
        return h._send(403, {"error": "not a local request"})
    try:
        caller = default().identify(_bearer(h))
    except (OSError, ValueError):
        caller = None
    if caller is None:
        return h._send(401, {"error": "unauthorized"})
    return h._send(200, {"room": caller.room_id, "app": caller.app, "private": caller.private})


def _last_room_left():
    """The last room key was cancelled by its own app (disconnect on another computer): this engine's service on
    this computer is stopped and removed, as disconnect does when the last key goes from here."""
    import connect
    connect.remove_own_service_later()


def _leave(h):
    """POST /antechamber/rooms/leave: a room key cancels its own room (never another one). 401 only when the key is
    not valid; 503 when the change could not be saved (the key then still works)."""
    if remote_access.is_remote_request(h):
        return h._send(403, {"error": "not a local request"})
    try:
        gone = default().leave(_bearer(h))
    except NotOwner:
        gone = None
    except ShuttingDown:
        return h._send(503, {"error": SHUTTING_DOWN})
    except (OSError, ValueError):
        return h._send(503, {"error": "the engine could not save the change; the key was not cancelled"})
    if gone is None:
        return h._send(401, {"error": "unauthorized"})
    room_id, left = gone
    h._send(200, {"cancelled": room_id, "rooms_left": left})
    if left == 0:
        _last_room_left()


def register(service):
    for (method, path), fn in ROUTES.items():
        (service.add_get if method == "GET" else service.add_post)(path, _managed(fn))
    service.add_post("/antechamber/rooms/join", _join)
    service.add_get("/antechamber/rooms/me", _me)
    service.add_post("/antechamber/rooms/leave", _leave)
    service.add_post("/antechamber/rooms/setup", _own_setup)
    service.add_post("/antechamber/rooms/claim", _claim)
    import rooms_ui
    rooms_ui.register(service)
