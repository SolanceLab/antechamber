# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The read rule: can_read(caller, item, shelf) decides whether one item may reach one caller.

Every read path goes through it (search, recall and auto-recall, open by id, a conversation's lines, chat exports,
notes derived from other stores), by way of adapters.user_info.Visibility, which builds one Access per request.
Any rule that refuses beats every rule that allows. The rules:

  (a) private: an item tagged private (metadata `private: true`, or a private notebook or People fact, which
      Visibility already holds back) reaches only a room with private access. A barred room never receives it;
      the sealed marker rules are unchanged.
  (b) shared shelf: every caller may read it. A shelf is shared unless the owner switched it to siloed.
  (c) siloed shelf: an item belongs to the agent whose badge first claimed its session (rooms.claim_session), or
      to the agent the owner assigned it to (rooms.assign_session: an unscoped claim, for imported copies only).
      A badge may claim only a new live session: never one a shelf already holds, nor one claimed in another room.
      A claim is keyed (room id, setup id, session id). A live record names its scope (metadata `room`, and
      `setup` when it has one): only the claim in that exact scope binds it, never a claim made elsewhere, and
      only when its shelf's index first indexed that session id at or after the claim's time (`since`). A copy
      indexed before the claim (one a race let past the claim's shelf check) stays owner-only until the owner
      assigns the session to the claiming agent; a time that cannot be read on either side binds nothing. An
      imported copy (no scope recorded) is bound only by the owner's assignment, and only when every claim of that
      id, in every scope, names that same agent; a badge's claim alone never binds it. That agent may read it, and so may every agent the owner granted May-read of that
      agent (one way; a grant covers every siloed shelf, never a journal). An item with no session, or a session
      no claim binds to one agent, is unmarked: only the owner credential reads it.
  (d) journal: a file under a folder named "pen" is a journal (pen/<folder>/...): it is always per agent, whatever
      a shelf's switch says, so a siloed enclosing shelf does not apply rule (c) to it. The agent bound to that
      folder in pen/.agents.json reads it from any room carrying its badge; nobody else does (grants never reach
      journals). An unbound folder is read only with the owner credential. Only its private-tagged entries also
      need the room's private switch (rule a).

A note derived from other stores (`shelf.derived_from`: chat notes made from a chat export) takes the strictest of
its own shelf and every source shelf it was drawn from: each such siloed source's rule must also allow the item's
session and the sessions of the source lines it quotes. A chat note records, per export file, whether its conversation and which quoted lines came from it, so a siloed
export is checked only against what its own files gave, never against notes or quotes from other files; a recorded
file of a siloed export that is no longer there (the export moved or removed) withholds the note. A source whose lines cannot all be found (no such shelf, rows missing, a line with
no conversation) leaves the item's provenance unresolved, and the item is withheld. The engine also remembers, beside
the room registry and outside every index folder, which siloed shelf each export file belonged to (rooms silo
memory); a note drawn from a file whose remembered siloed shelf no longer holds it is stamped unresolved at build,
so a rebuild into a fresh index never lifts a silo. Only the owner clears that memory.

The shelf switches, grants and claims are read from the engine's registry once per request (Snapshot), so a change
applies on the next read. Standard library only."""
import json
import os

WITHHOLD = object()      # a derived item's provenance cannot be verified against a siloed source: refuse it
RULE_FIELDS = ("session", "session_id", "room", "setup", "private")   # what a file's own front matter decides
JOURNAL_DIR = "pen"
JOURNAL_MAP = ".agents.json"


class Snapshot:
    """The registry's read-rule state at one moment: siloed shelf names, May-read grants (reader -> agents it may
    read), and session id -> the agents that claimed it. `unreadable` (a registry that exists but cannot be read)
    refuses every caller but the owner."""

    def __init__(self, data=None, unreadable=False):
        data = data if isinstance(data, dict) else {}
        self.unreadable = unreadable
        shelves = data.get("shelves") if isinstance(data.get("shelves"), dict) else {}
        self.siloed = {n for n, s in shelves.items() if isinstance(s, dict) and s.get("siloed") is True}
        self.grants = {}
        for g in data.get("grants") or ():
            if isinstance(g, dict) and isinstance(g.get("reader"), str) and isinstance(g.get("of"), str):
                self.grants.setdefault(g["reader"], set()).add(g["of"])
        self.claims = {}        # (room, setup, session) -> agent: the full claim key
        self.since = {}         # (room, setup, session) -> the claim's time (time.time() scale), when readable
        self.sessions = {}      # session -> every agent that claimed it, in any scope (imports only)
        self.assigned = {}      # session -> the agent the owner assigned it to (the only way an import is bound)
        for c in (data.get("sessions") or {}).values():
            if isinstance(c, dict) and isinstance(c.get("session"), str) and isinstance(c.get("agent"), str) \
                    and isinstance(c.get("room"), str):
                setup = c.get("setup") if isinstance(c.get("setup"), str) else ""
                self.claims[(c["room"], setup, c["session"])] = c["agent"]
                at = _claim_time(c)
                if at is not None:
                    self.since[(c["room"], setup, c["session"])] = at
                self.sessions.setdefault(c["session"], set()).add(c["agent"])
                if c["room"] == "" and c.get("by") == "owner":
                    self.assigned[c["session"]] = c["agent"]

    @classmethod
    def load(cls, registry):
        if registry is None:
            return cls()
        try:
            return cls(registry._read())
        except (OSError, ValueError, TypeError, AttributeError):
            return cls(unreadable=True)

    def bound(self, session, scope=None, indexed=None):
        """The one agent a session is bound to, or None (then nobody's but the owner's). `scope` (room, setup) is a
        live record's own: only the claim with that exact key counts, and only for a copy its shelf first indexed
        (`indexed`, time.time() scale) at or after the claim's time; an older copy, or a time unknown on either
        side, is bound only by the owner's assignment of the session to that same agent. Without a scope (an
        imported copy) only the owner's assignment binds it, and only when every claim of that id names the same
        agent: a badge's claim alone never gives an import away, even if the import is indexed after the claim."""
        if session in (None, ""):
            return None
        if scope is not None:
            key = (scope[0], scope[1], str(session))
            agent = self.claims.get(key)
            if agent is None:
                return None
            since = self.since.get(key)
            if indexed is not None and since is not None and indexed >= since:
                return agent
            return agent if self._owner_pick(str(session)) == agent else None
        return self._owner_pick(str(session))

    def _owner_pick(self, session):
        owner_pick = self.assigned.get(session)
        agents = self.sessions.get(session)
        return owner_pick if owner_pick is not None and agents == {owner_pick} else None


def _claim_time(c):
    """A claim's time on the time.time() scale: `since` (exact), else its `at` stamp (to the second); None when
    neither can be read."""
    v = c.get("since")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    at = c.get("at")
    if isinstance(at, str):
        import datetime
        try:
            t = datetime.datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            return None
        if t.tzinfo is None:
            return None
        return t.timestamp()
    return None


def first_indexed(shelf, session):
    """When `shelf`'s index first indexed this session id, or None (no index, never recorded, or unreadable)."""
    look = getattr(getattr(shelf, "index", None), "first_indexed", None)
    if not callable(look) or session in (None, ""):
        return None
    try:
        got = look(str(session))
    except Exception:
        return None
    return got if isinstance(got, (int, float)) and not isinstance(got, bool) else None


def _meta(item):
    meta = (item or {}).get("metadata")
    return meta if isinstance(meta, dict) else {}


def item_private(item):
    return _meta(item).get("private") is True


def item_session(item):
    meta = _meta(item)
    for v in (meta.get("session"), meta.get("session_id"), (item or {}).get("thread")):
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v):
            return str(v)
    return None


def item_scope(item):
    """(room id, setup id) a live record names, or None for an imported copy that records no room."""
    meta = _meta(item)
    room, setup = meta.get("room"), meta.get("setup")
    if not isinstance(room, str) or not room:
        return None
    return room, setup if isinstance(setup, str) else ""


def _journal_map(pen):
    """{folder: agent id} from pen/.agents.json (agent id -> folder). A folder two ids claim maps to nobody."""
    try:
        from adapters.chats import open_nofollow
        with open_nofollow(os.path.join(pen, JOURNAL_MAP)) as f:
            doc = json.load(f)
        agents = doc.get("agents") if isinstance(doc, dict) else None
        if not isinstance(agents, dict):
            return {}
    except (OSError, ValueError):
        return {}
    out, seen = {}, set()
    for agent_id, folder in agents.items():
        if not isinstance(agent_id, str) or not isinstance(folder, str):
            continue
        if folder in seen:
            out.pop(folder, None)
            continue
        seen.add(folder)
        out[folder] = agent_id
    return out


def journal_of(root, rel):
    """(True, pen folder, agent folder or None) when root/rel lies under a folder named "pen"; (False, None, None)
    otherwise. Every "pen" folder on the way counts, the shelf's own folder included."""
    if not root or not isinstance(rel, str):
        return False, None, None
    full = os.path.normpath(os.path.join(os.path.realpath(root), *[p for p in rel.split("/") if p]))
    parts = full.split(os.sep)
    hits = [i for i, p in enumerate(parts[:-1]) if p.casefold() == JOURNAL_DIR]
    if not hits:
        return False, None, None
    i = hits[-1]
    pen = os.sep.join(parts[:i + 1]) or os.sep
    folder = parts[i + 1] if i + 1 < len(parts) - 1 else None    # a file straight in pen/ belongs to no agent
    return True, pen, folder


def is_journal_shelf(shelf):
    """A shelf whose own folder is a journal folder (pen, or a folder inside it): its switch can never be changed."""
    root = getattr(shelf, "root", None)
    return bool(root) and journal_of(root, "x")[0]


class Access:
    """One caller's read rule for one request. `caller`: a rooms.Caller, a rooms.OwnerCaller, or None (a caller
    with no room: legacy keys, stdio); `private_ok`: whether private-tagged items may reach it."""

    def __init__(self, caller, snapshot, private_ok=None, shelves=()):
        self.caller = caller
        self.snap = snapshot or Snapshot()
        self.owner = bool(getattr(caller, "is_owner", False))
        self.agent = getattr(caller, "agent_id", None) or None
        self.private_ok = bool(getattr(caller, "private", False)) if private_ok is None else bool(private_ok)
        self.shelves = {getattr(s, "name", None): s for s in shelves}
        self._maps = {}
        self._exports = {}
        self._seen = {}         # (shelf, session) -> when that shelf's index first indexed it

    # ---- the rules, each answering for one item; can_read wants every one of them to allow
    def _agent_reads(self, owner_agent, grants=True):
        if owner_agent is None or self.agent is None:
            return False
        return self.agent == owner_agent or (grants and owner_agent in self.snap.grants.get(self.agent, ()))

    def _journal_ok(self, shelf, paths):
        """(allowed, journal): allowed unless a journal path belongs to another agent; journal when every path is
        a journal's (then rule (c) does not apply: a journal is per agent whatever its enclosing shelf says)."""
        root = getattr(shelf, "root", None)
        journals = 0
        for rel in paths:
            journal, pen, folder = journal_of(root, rel)
            if not journal:
                continue
            journals += 1
            if pen not in self._maps:
                self._maps[pen] = _journal_map(pen)
            if not self._agent_reads(self._maps[pen].get(folder) if folder else None, grants=False):
                return False, True
        return True, bool(paths) and journals == len(paths)

    def _siloed_ok(self, sessions, scope=None, shelf=None):
        """Every session binds to an agent this caller may read. `shelf` is where the copies were indexed: a live
        claim binds only copies its index first saw at or after the claim (rule c)."""
        return bool(sessions) and all(
            self._agent_reads(self.snap.bound(s, scope, self._first_indexed(shelf, s) if scope is not None else None))
            for s in sessions)

    def _first_indexed(self, shelf, session):
        key = (id(shelf), session)
        if key not in self._seen:
            self._seen[key] = first_indexed(shelf, session)
        return self._seen[key]

    def _drawn_from(self, src, item):
        """What a derived item draws from source shelf `src`: WITHHOLD when that cannot be verified, None when it
        draws nothing from it, or (own, line ids) to check: whether its own conversation came from that source, and
        the quoted lines that did (None: every line it quotes). A note that records, per export file, what it took
        and which source shelves held that file when it was built (`source_files`, each entry's `shelves`) is checked
        only against the files stamped with `src`'s id, never by where a path resolves now: a stamped file that is
        no longer one of `src`'s export files (moved, removed, link retargeted) cannot be verified, and a note
        stamping no file with `src` draws nothing from it. An entry without a valid stamp, or a note whose recorded
        provenance is unresolved, withholds. A note recording no provenance draws on every source, whole."""
        meta = _meta(item)
        files = meta.get("source_files")
        export = getattr(src, "export_path", None)
        if src is not None and export and meta.get("source_unresolved") is True:
            return WITHHOLD                                  # it recorded provenance that cannot be resolved
        if src is None or not export or meta.get("source_unresolved") is not False or not isinstance(files, dict):
            return True, None
        if any(not isinstance(f, str) or not isinstance(e, dict) or not isinstance(e.get("shelves"), list)
               for f, e in files.items()):
            return WITHHOLD                                  # provenance without a shelf stamp: fail closed
        if export not in self._exports:
            from adapters.memories import export_files
            self._exports[export] = {os.path.realpath(p) for p in export_files(export)}
        listed = self._exports[export]
        mine = [(f, e) for f, e in files.items() if getattr(src, "name", None) in e["shelves"]]
        if not mine:       # no file it came from was this shelf's when it was built: draws nothing from it
            return None
        if not listed or any(f not in listed for f, _ in mine):
            return WITHHOLD
        own = any(e.get("own") is True for _, e in mine)     # its conversation is in this source's export
        lines = []
        for _, e in mine:
            got = e.get("lines")
            if not isinstance(got, list):
                return WITHHOLD
            lines += [str(x) for x in got]
        return own, lines

    def _stamps_known(self, item):
        """False when a derived item names, in its recorded provenance, a source shelf that is not loaded now."""
        files = _meta(item).get("source_files")
        if not isinstance(files, dict):
            return True
        return all(sid in self.shelves for e in files.values() if isinstance(e, dict)
                   for sid in (e.get("shelves") if isinstance(e.get("shelves"), list) else ()))

    def can_read(self, item, shelf, paths=None):
        """True when every rule allows `item` (a search item, or the record an open would read) on `shelf`.
        `paths` (relative to the shelf's folder) default to the item's own; an open passes the paths it would read."""
        if self.owner:
            return True
        if item_private(item) and not self.private_ok:                                     # (a)
            return False
        return self._rest_ok(item, shelf, paths)

    def private_only_refusal(self, item, shelf, paths=None):
        """True when rule (a) is the only rule refusing `item`: a private record this caller would otherwise read.
        The sealed marker counts such records (and nothing another rule withholds)."""
        return (not self.owner and item_private(item) and not self.private_ok
                and self._rest_ok(item, shelf, paths))

    def _rest_ok(self, item, shelf, paths):
        if self.snap.unreadable:
            return False
        if paths is None:
            paths = item_paths(shelf, item.get("id")) if item.get("id") is not None else []
        allowed, journal = self._journal_ok(shelf, paths)                                   # (d)
        if not allowed:
            return False
        session = item_session(item)
        if not journal and getattr(shelf, "name", None) in self.snap.siloed \
                and not self._siloed_ok([session] if session else [], item_scope(item), shelf):
            return False                                                                    # (c)
        if getattr(shelf, "derived_from", None) is not None:
            meta = _meta(item)
            if meta.get("source_unresolved") is True:
                return False                                # where it came from cannot be traced: fail closed
            if not self._stamps_known(item):
                return False                                # a source shelf it was built from is gone: fail closed
        for name in _stamped(item):          # every stamped source is verified first, shared or siloed
            if self._drawn_from(self.shelves.get(name), item) is WITHHOLD:
                return False
        for name in getattr(shelf, "derived_from", None) or ():                             # strictest source
            if name not in self.snap.siloed:
                continue
            src = self.shelves.get(name)
            drawn = self._drawn_from(src, item)
            if drawn is WITHHOLD:
                return False
            if drawn is None:
                continue
            own, lines = drawn
            sessions = _source_sessions(src, item, session if own else None, lines)
            if sessions is None or not self._siloed_ok(sessions, item_scope(item), src):
                return False
        return True                                                                         # (b)


def _stamped(item):
    """The source shelf ids a derived item's recorded provenance stamps on its export files."""
    files = _meta(item).get("source_files")
    if not isinstance(files, dict):
        return []
    return list(dict.fromkeys(sid for e in files.values() if isinstance(e, dict)
                              for sid in (e.get("shelves") if isinstance(e.get("shelves"), list) else ())
                              if isinstance(sid, str)))


def item_paths(shelf, item_id):
    """The files an item id names on a shelf with a folder (notes: "rel/path.md#digest"; vault: "path#section",
    every split). Empty for shelves without a folder."""
    if not getattr(shelf, "root", None) or item_id is None:
        return []
    split = getattr(shelf, "item_paths", None)
    if callable(split):
        try:
            return [p for p in split(str(item_id)) if isinstance(p, str)]
        except (TypeError, ValueError):
            return []
    rel, sep, _ = str(item_id).rpartition("#")
    return [rel] if sep else [str(item_id)]


def _source_sessions(src, item, session, line_ids=None):
    """The sessions a derived item draws on in its source shelf: `session` (its own, when given), and the threads
    of the source lines it quotes from there (`line_ids`, or every line it quotes when None), as the source shelf's
    index records them. None when that provenance cannot be resolved: the source shelf is not loaded, or a quoted
    line is missing from its index or names no conversation."""
    if src is None:
        return None
    out = [session] if session else []
    raw = _meta(item).get("source_line_ids") if line_ids is None else line_ids
    if raw in (None, []):
        return out
    if not isinstance(raw, list):
        return None
    ids = list(dict.fromkeys(str(i) for i in raw))
    index = getattr(src, "index", None)
    if index is None or not callable(getattr(index, "rows", None)):
        return None
    try:
        rows = []
        for start in range(0, len(ids), 400):
            rows += index.rows(ids[start:start + 400])
    except Exception:
        return None
    threads = {str(r.get("id")): r.get("thread") for r in rows if isinstance(r, dict)}
    if any(threads.get(i) in (None, "") for i in ids):
        return None
    out += [str(threads[i]) for i in ids]
    return list(dict.fromkeys(out))


def can_read(caller, item, shelf, snapshot=None, private_ok=None, shelves=()):
    """The read rule for one item (see the module text). Reads the registry when no snapshot is given."""
    if snapshot is None:
        snapshot = Snapshot.load(registry_for(caller))
    return Access(caller, snapshot, private_ok, shelves).can_read(item, shelf)


def registry_for(caller):
    reg = getattr(caller, "_registry", None)
    if reg is not None:
        return reg
    import rooms
    return rooms.default()
