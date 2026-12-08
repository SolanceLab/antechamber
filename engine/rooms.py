# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The engine's room registry: who may call, as which agent, and who may see private facts.

A room is one app on one computer (or one remote assistant). Each room has its own key; the engine keeps only a
hash of it. An agent is an identity the engine issues: a random id ("agent_" + hex) with a display name. The name is
only a label (two agents may share one); the id is the identity. A badge binds one room key to one agent id, never
to a name: the writer of any write is the badge's agent, never a name sent in the request. One agent may hold
badges in many rooms (one journal from every app it is in). Only the owner gives an existing agent to a room: with
the owner credential, or through a join code whose agents the owner chose when minting it. Private access is a switch per room id (off when a room is created); typed channel names
grant nothing here.

Management (list rooms, switch a room's private access, cancel a room, make a join code, read or clear the old
typed names) needs the owner credential. A room key is never an owner credential.

Stored in one owner-only file (0600): [rooms] path in the settings file, else rooms.json beside it. Every call reads
the file again, so a change made by the owner takes effect on a room's next call. Standard library only."""
import contextlib
import datetime
import hashlib
import hmac
import json
import logging
import os
import secrets
import stat
import tempfile
import threading
import time
import uuid

import config as C

ROOM_KEY_PREFIX = "ak_room_"
APP_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
_LOCK = threading.Lock()
_SEAL_WARNED = set()
SEEN_EVERY = 60            # seconds: last_seen is written at most this often per room
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
CODE_MINUTES = 15
OWNER_PREFIX = "ak_owner_"
PROBES_PER_HOUR = 10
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
    room_id = app = agent = agent_id = None
    name = "owner"

    def __init__(self, registry):
        self._registry = registry

    def spend_sealed_probe(self):
        return False

    def sealed_coin(self, words):
        return None


class ClaimRefused(PermissionError):
    """Another agent already claimed this session in this room (and setup). The refusal is recorded."""


SESSION_MAX = 200
REFUSALS_KEPT = 200


def writer(caller, requested=None):
    """The agent a write is recorded under: the caller's badge, always. `requested` (a name in the request) is ignored.
    Returns {"id": the engine-issued agent id (the identity), "name": its display name (a label only)}."""
    if caller is None or not getattr(caller, "agent_id", None):
        raise PermissionError("a write needs a badge")
    return {"id": caller.agent_id, "name": caller.agent}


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

    def is_owner(self, cred):
        data = self._read()
        return bool(data and isinstance(cred, str) and cred
                    and secrets.compare_digest(_hash(cred), data.get("owner_hash") or ""))

    def _owner(self, data, cred):
        if not (isinstance(cred, str) and cred and secrets.compare_digest(_hash(cred), data.get("owner_hash") or "")):
            raise NotOwner("owner credential required")

    # ---- rooms
    def _find(self, data, app, computer_id):
        return next((r for r in data["rooms"].values() if r["app"] == app and r["computer_id"] == computer_id), None)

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
                  bound=()):
        """One room per (app, computer). A new room gets a fresh key and badges, private access off.

        Reconnecting (a second plugin, a reinstall or an upgrade on the same app and computer) keeps the room id,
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
        room = self._find(data, app, computer_id)
        if room is not None and room["kind"] != kind:
            raise ValueError(f"this app and computer already have a {room['kind']} room")
        fresh = room is None
        if fresh:
            label = APP_NAMES.get(app, app)
            room = {"id": "room_" + secrets.token_hex(8), "app": app, "kind": kind,
                    "computer_id": computer_id, "computer_name": computer_name or "",
                    "name": name or ((computer_name or f"{label} via tunnel") if kind == "remote"
                                     else f"{label} · {computer_name or computer_id}"),
                    "created": _iso(self.clock()), "last_seen": None, "private": False}
            data["rooms"][room["id"]] = room
        elif name:
            room["name"] = name
        key = None
        had = {b["agent"] for b in data["badges"].values() if b["room"] == room["id"]}   # before a rotation
        if fresh or rotate:
            key = ROOM_KEY_PREFIX + secrets.token_urlsafe(32)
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

    def enrol(self, cred, app, computer_id, computer_name="", kind="local", name=None, agents=()):
        """Register (or reconnect) this app's room with the owner credential. Returns {room, key, badges};
        on a reconnect `key` is None (the existing key keeps working and is shared by every plugin on the app)."""
        with self._edit() as data:
            self._owner(data, cred)
            return self._register(data, app, computer_id, computer_name, kind, name, agents)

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
                                  None, agents, rotate=True)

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
        return Caller(room, agent, self, agent_id)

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
                "computer_id": room["computer_id"], "computer_name": room["computer_name"],
                "this_computer": room["kind"] == "local" and room["computer_id"] == data.get("computer_id"),
                "engine_location": "local", "tunnel": bool(C.get("remote", "host", "")),
                "created": room["created"], "last_seen": room["last_seen"], "private": bool(room["private"])}

    def _room_agents(self, data, room_id):
        ids = {b["agent"] for b in data["badges"].values() if b["room"] == room_id}
        return sorted(({"id": i, "name": data["agents"][i]["name"], "origin": _origin(data["agents"][i])}
                       for i in ids if i in data["agents"]),
                      key=lambda a: (a["name"].lower(), a["id"]))

    def list_rooms(self, cred):
        """listRooms(): this computer first, then other computers, then remote rooms; most recently seen first. Each
        room lists its agents by name, id and origin ("join": a joining room named it), so two agents with one name
        are told apart."""
        data = self._load()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        rooms = [dict(self._public(data, r), agents=self._room_agents(data, r["id"])) for r in data["rooms"].values()]
        group = lambda r: 0 if r["this_computer"] else 1 if r["kind"] == "local" else 2
        rooms.sort(key=lambda r: (r["last_seen"] or "", r["created"]), reverse=True)
        return sorted(rooms, key=group)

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
            if data["rooms"].pop(room_id, None) is None:
                raise KeyError("no such room")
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
        return {"code": code, "command": f"connect {app.strip()} --join {code}", "expires_at": _iso(expires)}

    def redeem_join_code(self, code, computer_id, computer_name="", kind="local", name=None, agents=(), app=None):
        """One new room for the code's app, private access off. A code never touches an existing room: if this app
        on this computer is already connected, the join is refused (its key, badges and grant stay as they are).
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
            if self._find(data, entry["app"], computer_id) is not None:
                raise JoinRefused("this app on this computer is already connected; use the key it already has")
            data["codes"].remove(entry)
            return self._register(data, entry["app"], computer_id, computer_name, kind, name, agents, owner=False,
                                  bound=entry.get("agents") or ())

    # ---- the read rule's state (access.py reads it once per request): shelf switches, May-read grants, claims
    def owner_caller(self, cred):
        """The owner credential as a reader (access.can_read lets it read everything). NotOwner otherwise."""
        data = self._read()
        if not data:
            raise NotOwner("no owner credential yet")
        self._owner(data, cred)
        return OwnerCaller(self)

    def list_shelves(self, cred, shelves):
        """Every configured shelf with its switch: [{name, siloed, journal}]. `shelves` are the shelf objects (or
        names). A journal shelf (its folder is a pen folder) is always per agent: siloed True, journal True."""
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

    def claim_session(self, caller, session_id, setup_id=None):
        """claimSession: the caller's badge claims a session, keyed (room id, setup id, session id). The first claim
        binds it to the badge's agent; the same agent claiming again changes nothing; another agent's claim is
        refused (ClaimRefused) and recorded. Returns {session, agent, bound} (bound False on a repeat)."""
        if caller is None or not getattr(caller, "agent_id", None) or not getattr(caller, "room_id", None):
            raise PermissionError("a claim needs a badge")
        if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > SESSION_MAX \
                or not session_id.isprintable():
            raise ValueError("session id required")
        if setup_id is not None and (not isinstance(setup_id, str) or len(setup_id) > SESSION_MAX
                                     or not setup_id.isprintable()):
            raise ValueError("invalid setup id")
        session_id, setup_id = session_id.strip(), (setup_id or "").strip()
        refused = None
        with self._edit() as data:
            _open(data)
            room, agent = caller.room_id, caller.agent_id
            if room not in data["rooms"] or not any(b["room"] == room and b["agent"] == agent
                                                    for b in data["badges"].values()):
                raise PermissionError("this badge is no longer valid")
            key = json.dumps([room, setup_id, session_id], separators=(",", ":"))
            claims = data.setdefault("sessions", {})
            got = claims.get(key)
            now = _iso(self.clock())
            if got is None:
                claims[key] = {"room": room, "setup": setup_id, "session": session_id, "agent": agent, "at": now}
                result = {"session": session_id, "agent": agent, "bound": True}
            elif got["agent"] == agent:
                result = {"session": session_id, "agent": agent, "bound": False}
            else:
                refusals = data.setdefault("claim_refusals", [])
                refusals.append({"room": room, "setup": setup_id, "session": session_id, "agent": agent, "at": now})
                del refusals[:-REFUSALS_KEPT]
                refused = ClaimRefused("this session belongs to another agent")
        if refused is not None:
            raise refused
        return result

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
        if getattr(h, "remote_identity", None):
            return h._send(403, {"error": "not a local request"})
        reg = default()
        cred = _bearer(h)
        body = _body(h) if not qs else {}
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
    ("GET", "/antechamber/rooms"): lambda reg, cred, body: {"rooms": reg.list_rooms(cred)},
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
}


def _claim(h):
    """POST /antechamber/rooms/claim {"session": id, "setup": id?}: the badge in X-Antechamber-Badge claims a session.
    The bearer is the badge's room key, or the owner credential. 401 for a bad key or badge, 409 when another agent
    already holds the session (recorded). Local requests only."""
    if getattr(h, "remote_identity", None):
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
    except ClaimRefused as e:
        return h._send(409, {"error": str(e)})
    except ShuttingDown:
        return h._send(503, {"error": SHUTTING_DOWN})
    except PermissionError:
        return h._send(401, {"error": "unauthorized"})
    except (KeyError, ValueError) as e:
        return h._send(400, {"error": str(e).strip("'")[:200]})


def _join(h):
    """POST /antechamber/rooms/join: a join code (not the owner credential) registers one new room. Local requests
    only, like every route but /mcp."""
    if getattr(h, "remote_identity", None):
        return h._send(403, {"error": "not a local request"})
    body = _body(h)
    if body is None:
        return h._send(400, {"error": "bad request"})
    agents = body.get("agents") or []
    if not isinstance(agents, list) or len(agents) > 20 or not all(
            isinstance(a, str) or (isinstance(a, dict) and len(a) == 1
                                   and isinstance(a.get("new", a.get("default")), str)) for a in agents):
        return h._send(400, {"error": "agents must be a list of names, {\"new\": name} or {\"default\": name}"})
    try:
        got = default().redeem_join_code(body.get("code"), str(body.get("computer_id") or ""),
                                         str(body.get("computer_name") or ""), str(body.get("kind") or "local"),
                                         body.get("name") or None, agents, app=body.get("app") or None)
    except NotOwner:
        return h._send(403, {"error": "this engine has no owner yet"})
    except ShuttingDown:
        return h._send(503, {"error": SHUTTING_DOWN})
    except JoinRefused as e:
        return h._send(403, {"error": str(e)})
    except (KeyError, ValueError) as e:
        return h._send(400, {"error": str(e).strip("'")[:200]})
    return h._send(200, got)


def _me(h, *qs):
    """GET /antechamber/rooms/me: 200 with the room's id when the room key is valid, else 401. Lets an app tell a
    cancelled key from an engine that is down."""
    if getattr(h, "remote_identity", None):
        return h._send(403, {"error": "not a local request"})
    try:
        caller = default().identify(_bearer(h))
    except (OSError, ValueError):
        caller = None
    if caller is None:
        return h._send(401, {"error": "unauthorized"})
    return h._send(200, {"room": caller.room_id, "app": caller.app})


def _last_room_left():
    """The last room key was cancelled by its own app (disconnect on another computer): this engine's service on
    this computer is stopped and removed, as disconnect does when the last key goes from here."""
    import connect
    connect.remove_own_service_later()


def _leave(h):
    """POST /antechamber/rooms/leave: a room key cancels its own room (never another one). 401 only when the key is
    not valid; 503 when the change could not be saved (the key then still works)."""
    if getattr(h, "remote_identity", None):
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
    service.add_post("/antechamber/rooms/claim", _claim)
