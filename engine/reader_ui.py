# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The reader: browse and search one shelf at a time, and open one chat message by its id. Reads only.

The page is /antechamber/rooms/page/reader (a shell holding no data, served like the Rooms page). Its JSON routes,
all GET, take the owner credential (Bearer) or the Rooms page session; every other caller, and every non-local
request, gets the same 404 as an unknown path.

    /antechamber/rooms/reader/list?shelf=&offset=              what is on a shelf (shelves with no listing: search only)
    /antechamber/rooms/reader/search?shelf=&q=                 the engine's own search, on that shelf alone
    /antechamber/rooms/reader/open?shelf=&path=|id=|thread=&from=
    /antechamber/rooms/reader/message?id=&shelf=               the conversation around one message
    /antechamber/rooms/reader/can-open?id=                     asked by a host before it links to a message

A shelf says what can be listed with `reader_kind`: "files" (reader_files() and open.exact), "chats" or "chatnotes"
(a local Index). Any other shelf is search only.

Message ids from a chats shelf's own export open by themselves. An add-on resolves other ids with
service.add_hook("resolve_message", fn): fn(message_id) returns None (not mine), or
{"id": export message id, "shelf": chats shelf id (optional)}, or the messages themselves:
{"title": str, "messages": [{"id", "sender", "text", "date"}], "hit": id, "earlier": id, "later": id}.
Standard library only."""
import json
import logging
import os
import re

import remote_access
import rooms
import rooms_ui

log = logging.getLogger("antechamber.reader")

SNIPPET = 600
NOT_YET = "The full message isn't in the reader yet."
SPACING_NOTE = "Spacing in some long messages may differ: their export file has changed or can't be read."
BEFORE_HIT = 10             # of those, how many come before the message asked for
LIST_PAGE = 50
QUERY_MAX = 500
THREAD_PAGE = 40            # messages in one page of a conversation
_PART = re.compile(r"^(.+)#(\d+)$")
INDEX_NOTE = "New files show here after the engine's next index refresh."
RESOLVER_MAX = 200


def _missing(message="Not found."):
    return {"found": False, "message": message}


def _shelf(name):
    import antechamber_recall
    return antechamber_recall.SHELVES.get(name)


def _chat_shelves(name=None):
    import antechamber_recall
    return [s for s in antechamber_recall.SHELVES.values()
            if getattr(s, "reader_kind", None) == "chats" and (not name or s.name == name)]


def _head(shelf):
    return {"found": True, "shelf": shelf.name, "label": getattr(shelf, "label", None) or shelf.name,
            "about": getattr(shelf, "about", None), "kind": getattr(shelf, "reader_kind", None)}


def _meta(row):
    try:
        meta = json.loads(row.get("metadata") or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _text(value):
    return value if isinstance(value, str) else ""


# ---- listing
def _files(shelf):
    """[(relative path, mtime)] of the shelf's notes, newest first. Hidden files cannot be opened, so not listed."""
    root = os.path.realpath(shelf.root)
    out = []
    for path, (mtime, _size) in shelf.reader_files().items():
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        if not any(part.startswith(".") for part in rel.split("/")):
            out.append((rel, mtime))
    return sorted(out, key=lambda f: (-f[1], f[0]))


def list_shelf(shelf, offset=0):
    out = _head(shelf)
    kind, end = out["kind"], offset + LIST_PAGE
    if kind == "files":
        from adapters.item import normalize_date
        found = _files(shelf)
        items = [{"title": os.path.splitext(rel.rsplit("/", 1)[-1])[0], "detail": rel,
                  "date": normalize_date(mtime), "open": {"path": rel}} for rel, mtime in found[offset:end]]
        more = len(found) > end
    elif kind == "chats":
        found = shelf.index.threads(LIST_PAGE + 1, offset)
        items = [{"title": t["title"] or "Untitled conversation",
                  "detail": f'{t["messages"]} message{"" if t["messages"] == 1 else "s"}',
                  "date": t["last"], "open": {"thread": t["thread"]}} for t in found[:LIST_PAGE]]
        more = len(found) > LIST_PAGE
        out["note"] = INDEX_NOTE
    elif kind == "chatnotes":
        found = shelf.index.entries(LIST_PAGE + 1, offset)
        items = [{"title": r["title"] or "Chat note", "snippet": _text(r["text"])[:SNIPPET], "date": r["date"],
                  "open": {"id": r["id"]}} for r in found[:LIST_PAGE]]
        more = len(found) > LIST_PAGE
        out["note"] = INDEX_NOTE
    else:
        return dict(out, listing=False, items=[], offset=0, next=None)
    return dict(out, listing=True, items=items, offset=offset, next=end if more else None)


# ---- search
def search_shelf(shelf, question, owner):
    import antechamber_recall
    out = _head(shelf)
    try:
        got = antechamber_recall.recall(question, n=20, shelves=[shelf.name], solo=True, windows=False,
                                        room=owner, sealed_marker=False, extra_seats=False)
    except antechamber_recall.AllShelvesFailed:
        return dict(out, items=[], note="Search failed on this shelf.")
    opens = callable(getattr(shelf, "open", None)) or bool(getattr(shelf, "notebook_path", None))
    items = []
    for w in got["winners"]:
        body = w.get("text") or w.get("snippet") or w.get("summary") or "\n".join(
            _text(ln.get("message")) for ln in w.get("lines") or [])
        item_id, target = w.get("id"), None
        if item_id is not None and out["kind"] == "chats":
            target = {"message": str(item_id)}
        elif item_id is not None and opens:
            target = {"id": str(item_id)}
        items.append({"title": w.get("title") or w.get("source") or w.get("path") or "Result",
                      "detail": w.get("section"), "date": w.get("date"),
                      # with nothing to open, the result is all there is to read: show it whole
                      "snippet": body[:SNIPPET] if target else body, "open": target})
    note = "Search failed on this shelf." if got.get("failed") else None
    return dict(out, items=items, note=note)


# ---- one conversation
def _messages_of(index, thread):
    """[(message id, [passage ids])] of a conversation: the parts of a long message (id, id#2, ...) kept together."""
    groups, by_id = [], {}
    for pid in index.thread_ids(thread):
        part = _PART.match(pid)
        base = part.group(1) if part else pid
        if base not in by_id:
            by_id[base] = []
            groups.append((base, by_id[base]))
        by_id[base].append(pid)
    return groups


def _originals(shelf, thread, split):
    """{message id: exact text} for messages indexed in parts ([(id, their rows)]), read from the export files."""
    by_path = {}
    for _base, have in split:
        by_path.setdefault(have[0]["path"], []).extend(have)
    out = {}
    for path, rows in by_path.items():
        out.update(shelf.reader_originals(path, thread, rows))
    return out


def _joined(parts):
    from adapters.chats import PART_CHARS
    text = ""
    for i, part in enumerate(parts):
        if i:
            text += "" if len(parts[i - 1]) >= PART_CHARS else " "     # a full part was cut mid-word
        text += part
    return text


def conversation(shelf, thread, start=0, hit=None):
    """One page of a conversation from message number `start`; with `hit` (a message id), the page around it."""
    groups = _messages_of(shelf.index, thread)
    if not groups:
        return _missing()
    if hit is not None:
        at = next((i for i, (base, _) in enumerate(groups) if base == hit), None)
        if at is None:
            return _missing(NOT_YET)
        start = max(0, at - BEFORE_HIT)
    start = max(0, min(start, len(groups) - 1))
    page = groups[start:start + THREAD_PAGE]
    ids = [pid for _, parts in page for pid in parts]
    rows = {}
    for i in range(0, len(ids), 400):
        rows.update((r["id"], r) for r in shelf.index.rows(ids[i:i + 400]))
    held = [(base, [rows[p] for p in parts if p in rows]) for base, parts in page]
    held = [(base, have) for base, have in held if have]
    split = [(base, have) for base, have in held if len(have) > 1]
    exact = _originals(shelf, thread, split) if split else {}
    messages, title = [], None
    for base, have in held:
        title = title or have[0].get("title")
        text = exact[base] if base in exact else _joined([r["text"] for r in have])
        messages.append({"id": base, "sender": have[0].get("sender"), "date": have[0].get("date"), "text": text})
    note = SPACING_NOTE if any(base not in exact for base, _ in split) else None
    end = start + len(page)
    return dict(_head(shelf), view="conversation", note=note, thread=thread, title=title or "Conversation", messages=messages,
                hit=hit, start=start, end=end, total=len(groups),
                earlier=max(0, start - THREAD_PAGE) if start else None, later=end if end < len(groups) else None)


# ---- one message by id
def _in_exports(message_id, shelf_name=None):
    """(shelf, thread, message id) when a chats shelf has indexed this export message, else None."""
    part = _PART.match(message_id)
    base = part.group(1) if part else message_id
    for shelf in _chat_shelves(shelf_name):
        rows = shelf.index.rows([base])
        if rows and rows[0].get("thread") is not None:
            return shelf, rows[0]["thread"], base
    return None


def _given(answer, message_id):
    """A resolver's own messages, kept to plain text fields."""
    messages = [{k: (str(m[k]) if m.get(k) is not None else None) for k in ("id", "sender", "text", "date")}
                for m in answer["messages"][:RESOLVER_MAX] if isinstance(m, dict) and isinstance(m.get("text"), str)]
    if not messages:
        return None
    return {"found": True, "view": "conversation", "title": _text(answer.get("title")) or "Conversation",
            "messages": messages, "hit": str(answer.get("hit") or message_id),
            "earlier_id": _text(answer.get("earlier")) or None, "later_id": _text(answer.get("later")) or None}


def find_message(message_id, resolvers=(), shelf_name=None):
    """The page of conversation holding `message_id`, or None. The engine's own exports first, then each resolver."""
    found = _in_exports(message_id, shelf_name)
    if found:
        return conversation(found[0], found[1], hit=found[2])
    for resolve in resolvers:
        try:
            answer = resolve(message_id)
            if not isinstance(answer, dict):
                continue
            if isinstance(answer.get("messages"), list):
                page = _given(answer, message_id)
            else:
                found = _in_exports(str(answer["id"]), answer.get("shelf"))
                page = conversation(found[0], found[1], hit=found[2]) if found else None
            if page:
                return page
        except Exception as e:            # one broken add-on never hides what the others can open
            log.warning("reader: a message resolver failed (%s)", type(e).__name__)
    return None


def saved_quotes(message_id):
    """What the notebook kept of a message that cannot be opened: [{quote, fact, date}]."""
    import antechamber_recall
    from adapters.user_info import read_notebook
    out = []
    for shelf in antechamber_recall.SHELVES.values():
        path = getattr(shelf, "notebook_path", None)
        if not path:
            continue
        try:
            for fact in read_notebook(path)["facts"]:
                source = fact.get("source") or {}
                if message_id in (source.get("message_id"), *(source.get("message_ids") or ())):
                    out.append({"quote": _text(fact.get("quote")), "fact": _text(fact.get("fact")),
                                "date": fact.get("said_on") or fact.get("recorded_on")})
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return out


# ---- one item
def open_item(shelf, owner, path=None, item_id=None, thread=None, start=0):
    import antechamber_recall
    kind = getattr(shelf, "reader_kind", None)
    if thread:
        return conversation(shelf, thread, start) if kind == "chats" else _missing()
    if path:
        if kind != "files":
            return _missing()
        try:
            text = shelf.open.exact(path)           # the guarded opener: inside the folder, no links, no hidden files
        except ValueError:
            return _missing()
        return dict(_head(shelf), view="text", title=os.path.splitext(path.rsplit("/", 1)[-1])[0], detail=path,
                    text=text)
    if not item_id:
        return _missing()
    if kind == "chatnotes":
        rows = shelf.index.rows([item_id])
        if not rows:
            return _missing()
        meta = _meta(rows[0])
        lines = [{"id": ln.get("id"), "sender": ln.get("sender"), "text": ln.get("message")}
                 for ln in meta.get("lines") or [] if isinstance(ln, dict)]
        fields = [{"name": name, "value": ", ".join(map(str, v)) if isinstance(v, list) else str(v)}
                  for name, v in (("Topic", meta.get("topic")), ("Feelings", meta.get("emotions")),
                                  ("Salience", meta.get("salience")), ("Valence", meta.get("valence")),
                                  ("Private", "yes" if meta.get("private") else "no"))
                  if v not in (None, "", [])]
        return dict(_head(shelf), view="chatnote", title=rows[0].get("title") or "Chat note",
                    date=rows[0].get("date"), text=rows[0].get("text"), fields=fields, lines=lines)
    if not callable(getattr(shelf, "open", None)) and not getattr(shelf, "notebook_path", None):
        return _missing("This shelf can only be searched.")
    from adapters.user_info import Visibility
    try:
        text = Visibility(antechamber_recall.SHELVES.values(), None, owner).open_item(shelf, item_id)
    except Exception:                 # refused ids and missing items: plain words only, never a local path
        return _missing()
    if not isinstance(text, str) or not text.strip():
        return _missing()
    return dict(_head(shelf), view="text", title=getattr(shelf, "label", None) or shelf.name, text=text)


# ---- routes
def _arg(qs, name):
    return (qs.get(name) or [""])[0]


def _route(fn):
    def route(h, qs):
        hidden = {"error": "not found"}
        if remote_access.is_remote_request(h):
            return h._send(404, hidden)
        try:
            reg = rooms.default()
            owner = reg.owner_caller(rooms._bearer(h) or rooms_ui.session_owner(h, reg))
        except (OSError, ValueError, rooms.NotOwner):
            return h._send(404, hidden)
        try:
            out = fn(owner, qs)
        except Exception as e:        # never a local path in the answer
            log.warning("reader: %s", e)
            return h._send(500, {"error": "the reader could not read this"})
        return h._send(200, out)
    return route


def _on_shelf(fn):
    def run(owner, qs):
        shelf = _shelf(_arg(qs, "shelf"))
        return fn(shelf, owner, qs) if shelf is not None else _missing("No such shelf.")
    return run


def register(service):
    def resolvers():
        return list(getattr(service, "HOOKS", {}).get("resolve_message", ()))

    def search(shelf, owner, qs):
        question = _arg(qs, "q").strip()[:QUERY_MAX]
        return search_shelf(shelf, question, owner) if question else dict(_head(shelf), items=[])

    def message(owner, qs):
        message_id = _arg(qs, "id")
        page = find_message(message_id, resolvers(), _arg(qs, "shelf") or None) if message_id else None
        if page and page["found"]:
            return page
        return dict(_missing(NOT_YET), quotes=saved_quotes(message_id) if message_id else [])

    def can_open(owner, qs):
        page = message(owner, qs)
        return {"can_open": True} if page["found"] else {"can_open": False, "message": NOT_YET}

    for name, fn in (
        ("list", _on_shelf(lambda shelf, owner, qs: list_shelf(shelf, rooms._count(_arg(qs, "offset"), 0)))),
        ("search", _on_shelf(search)),
        ("open", _on_shelf(lambda shelf, owner, qs: open_item(
            shelf, owner, path=_arg(qs, "path"), item_id=_arg(qs, "id"), thread=_arg(qs, "thread"),
            start=rooms._count(_arg(qs, "from"), 0)))),
        ("message", message),
        ("can-open", can_open),
    ):
        service.add_get(f"/antechamber/rooms/reader/{name}", _route(fn))
