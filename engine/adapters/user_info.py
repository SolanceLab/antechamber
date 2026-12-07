# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Scriptorium's owner notebook, with live per-fact visibility and an allowed-rooms filter."""

import json
import os

from . import index as ix
from .chats import open_nofollow
from .embedders import ConfigError
from .item import TEXT_CAP, make_item
from .notes import base_dir_of, resolve


def read_notebook(path):
    with open_nofollow(path) as f:
        doc = json.load(f)
    if not isinstance(doc, dict) or any(not isinstance(doc.get(k), list)
                                        for k in ("sections", "facts")):
        raise ValueError("invalid notebook")
    allowed = doc.get("allowed_channels")
    if allowed is not None and (
        not isinstance(allowed, list)
        or any(not isinstance(channel, str) or not channel.strip() for channel in allowed)
    ):
        raise ValueError("invalid allowed channels")
    return doc


def live_item(raw):
    return dict(make_item(raw), text=raw["text"])


def notebook_items(doc):
    """Yield (private, item, source message ids) for every searchable entry."""
    sections = {}
    for section in doc["sections"]:
        if section["id"] in sections:
            raise ValueError("duplicate section id")
        sections[section["id"]] = section
        legacy_private = section.get("private")
        if legacy_private is not None and not isinstance(legacy_private, bool):
            raise ValueError("invalid section visibility")
        if section["starting_page"].strip():
            # An unmigrated notebook may still mark a whole section private; keep its starting page private.
            yield legacy_private is True, live_item({
                "id": f'starting-page/{section["id"]}', "text": section["starting_page"],
                "section": section["name"],
            }), ()

    fact_ids = set()
    for fact in doc["facts"]:
        fact_id = fact["id"]
        if not isinstance(fact_id, str) or fact_id.startswith("starting-page/") or fact_id in fact_ids:
            raise ValueError("invalid or duplicate fact id")
        fact_ids.add(fact_id)
        raw_private = fact.get("private")
        if raw_private is not None and not isinstance(raw_private, bool):
            raise ValueError("invalid fact visibility")
        private = raw_private is not False
        section = sections[fact["section"]]
        source = fact["source"]
        aliases = source["message_ids"]
        if not isinstance(aliases, list):
            raise ValueError("invalid message ids")
        message_ids = (source["message_id"], *aliases)
        if any(not isinstance(mid, str) or not mid for mid in message_ids):
            raise ValueError("invalid message id")
        label = " / ".join(filter(None, (source["site"], source.get("title") or source["conversation_id"])))
        yield private, live_item({
            "id": fact_id, "text": f'{fact["fact"]}\n{fact["quote"]}',
            "section": section["name"], "date": fact.get("said_on") or fact.get("recorded_on"),
            "source": label, "metadata": {"source": source},
        }), message_ids


def removed_private_ids(doc):
    """Message ids cited by removed private facts. Removing a fact does not make the
    chat line it quoted public; a removal record without an explicit private=False counts as private."""
    ids = set()
    for entry in doc.get("removed", []):
        if not isinstance(entry, dict):
            continue
        if entry.get("private") is False:
            continue
        source = entry.get("source") or {}
        for mid in (source.get("message_id"), *(source.get("message_ids") or ())):
            if isinstance(mid, str) and mid:
                ids.add(mid)
    return ids


def read_passages(path):
    for _, item, _ in notebook_items(read_notebook(path)):
        yield dict(item, text=item["text"][:TEXT_CAP])


def scan(path):
    try:
        st = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return {}
    return {path: (st.st_mtime, st.st_size)}


# The one sealed marker: what a room without private access gets in place of private records that matched.
# Fixed text: no fact, quote, topic, count or source. The model speaks of it only when asked about it, in its own words.
SEALED_MARKER = ("[private] Something private matched this and is sealed for this room; nothing about it can be "
                 "shown here. Do not mention it unless you are asked directly about something it could touch; "
                 "then say, in your own words, that it is private.")


# Indexed fields a live People record may carry over: what ranking and routing need, never content.
ROUTING_KEYS = ("id", "path", "score", "rank")

class Visibility:
    """One current notebook snapshot per request, shared by search, its chat windows and direct item reads.

    The engine's one visibility check. `room` (a rooms.Caller) decides private access by its room id's switch, and
    the notebook's typed allowed_channels grant it nothing. A room without private access gets SEALED_MARKER where a
    private record matched (`sealed` turns True), and no marker when none did.
    TODO(one-engine plan, "How a badge is tied to an agent": "After the upgrade has moved every note, the old shared
    key is retired, and the engine stops accepting it"): callers without a room (channel keys, the shared key, the
    stdio channel) keep today's allowed_channels rule and today's reply until the upgrade step retires them.

    People shelves (`shelf.people = True`, any adapter) go through the same check. Each item's metadata says what it
    is: `identity: True` (name, nickname, pronouns, chat ids) is readable to every room; any other fact is shown to a
    room without private access only when it carries `private: False` (no flag reads as private). A People shelf
    provides `fact(item_id)` -> the current item (with its text and metadata) or None; search, recall and direct
    reads all take the flag and the text from it, never from the index's copy. Without it, a barred caller gets no People facts."""

    def __init__(self, shelves, channel, room=None):
        self.items = {}
        self.hidden = {}
        self.denied_ids = set()
        self.unreadable = False
        self.seal = room is not None and not room.private
        self.sealed = False
        legacy_allowed = False
        for shelf in shelves:
            path = getattr(shelf, "notebook_path", None)
            if path is None:
                continue
            self.items[shelf.name] = visible = {}
            self.hidden[shelf.name] = hidden = {}
            try:
                doc = read_notebook(path)
                if room is not None:
                    private_allowed = bool(room.private)
                else:
                    allowed = {c.strip().casefold() for c in (doc.get("allowed_channels") or [])}
                    private_allowed = bool(channel) and channel.strip().casefold() in allowed
                    legacy_allowed = legacy_allowed or private_allowed
                if not private_allowed:
                    self.denied_ids.update(removed_private_ids(doc))
                for private, item, ids in notebook_items(doc):
                    if private and not private_allowed:
                        self.denied_ids.update(str(mid) for mid in ids if mid)
                        hidden[item["id"]] = item
                    else:
                        visible[item["id"]] = dict(item, _ns=shelf.name)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                visible.clear()
                hidden.clear()
                self.unreadable = True
        # People facts: a room by its switch; a legacy caller by the typed allowed_channels (an unreadable notebook
        # allows nothing).
        self.people_allowed = bool(room.private) if room is not None else (legacy_allowed and not self.unreadable)

    def _person_visible(self, item):
        meta = (item or {}).get("metadata") or {}
        return self.people_allowed or meta.get("identity") is True or meta.get("private") is False

    @staticmethod
    def _live_fact(shelf, item):
        """The shelf's current record for a People search hit: its flag, not the index's copy, decides. False when
        the fact is gone; None (read as private) when the shelf cannot say or the read fails."""
        fact = getattr(shelf, "fact", None)
        if not callable(fact):
            return None
        try:
            live = fact(item["id"])
        except Exception:
            return None
        return False if live is None else live

    def _matched_private(self, item):
        """A withheld item counts as a match when it shares a word with the question (or carries no word share)."""
        if self.seal and (item.get("_cover") is None or item.get("_cover") > 0):
            self.sealed = True

    def allows_message(self, item_id):
        if self.unreadable:
            return False
        raw = str(item_id)
        base, _, part = raw.rpartition("#")  # a long export message indexes as id, id#2, id#3, ...
        return raw not in self.denied_ids and (not part.isdecimal() or base not in self.denied_ids)

    def filter_pool(self, shelf, pool):
        if shelf.name in self.items:
            visible, hidden = self.items[shelf.name], self.hidden[shelf.name]
            for it in pool:      # a withheld fact counts only while its indexed text is still the live text
                if it["id"] in hidden and it["text"] == hidden[it["id"]]["text"][:TEXT_CAP]:
                    self._matched_private(it)
            return [dict(visible[it["id"]], _cover=it["_cover"]) for it in pool
                    if it["id"] in visible and it["text"] == visible[it["id"]]["text"][:TEXT_CAP]]
        if getattr(shelf, "people", False):
            if self.people_allowed:
                return pool
            out = []
            for item in pool:
                live = self._live_fact(shelf, item)
                if live is False:          # gone from the shelf since it was indexed: nothing to show or seal
                    continue
                if live is not None and self._person_visible(live):
                    if isinstance(live.get("text"), str):   # the live record only; the index adds ranking keys
                        out.append(dict({k: v for k, v in item.items() if k in ROUTING_KEYS or k.startswith("_")},
                                        **live))
                else:
                    self._matched_private(item)
            return out
        if not getattr(shelf, "open_visible", None):
            return pool
        out = []
        for item in pool:
            if not self.allows_message(item["id"]) or not all(
                    self.allows_message(mid) for mid in item["metadata"].get("source_line_ids", ())):
                if not self.unreadable:
                    self._matched_private(item)
                continue
            if item.get("lines"):
                item = dict(item, lines=[line for line in item["lines"] if self.allows_message(line["id"])])
            out.append(item)
        return out

    def probe_hidden(self, shelf, question):
        """Words match over this notebook's withheld facts only (search itself never ranks them)."""
        hidden = self.hidden.get(shelf.name)
        if self.seal and not self.sealed and hidden:
            # Matched against the live private text, not the index: words an unrefreshed edit removed seal nothing,
            # words the live fact still holds do.
            asked = ix.words(question)
            if asked and any(asked & ix.words(item["text"]) for item in hidden.values()):
                self.sealed = True

    def _source_ids(self, shelf, item_id):
        """The conversation lines an indexed item (a chat note) was drawn from, as its index records them."""
        index = getattr(shelf, "index", None)
        try:
            rows = index.rows([str(item_id)]) if index is not None else []
            meta = json.loads(rows[0].get("metadata") or "{}") if rows else {}
            ids = meta.get("source_line_ids") or () if isinstance(meta, dict) else ()
            return ids if isinstance(ids, list) else ()
        except (OSError, ValueError, TypeError, AttributeError):
            return ()

    def _sealed_or_missing(self):
        """A barred room's one reply for a direct read it can't see, the same whether the id is private or doesn't
        exist, so ids can't be probed."""
        if self.seal:
            self.sealed = True
            return SEALED_MARKER
        raise ValueError("not found")

    def open_item(self, shelf, item_id):
        if shelf.name in self.items:
            item = self.items[shelf.name].get(item_id)
            if item is None:
                return self._sealed_or_missing()
            heading = " · ".join(filter(None, (item["date"], item["source"], item["section"])))
            return f'{heading}\n\n{item["text"]}'
        if getattr(shelf, "people", False):
            if not self.people_allowed:
                fact = shelf.fact(item_id) if callable(getattr(shelf, "fact", None)) else None
                if fact is None or not self._person_visible(fact):
                    return self._sealed_or_missing()
            return shelf.open(item_id)
        if getattr(shelf, "open_visible", None):
            if self.seal and not self.unreadable and (not self.allows_message(item_id) or not all(
                    self.allows_message(mid) for mid in self._source_ids(shelf, item_id))):
                return self._sealed_or_missing()
            try:
                return shelf.open_visible(item_id, self.allows_message)
            except ValueError:
                return self._sealed_or_missing()
        return shelf.open(item_id)

def from_config(cfg):
    base = base_dir_of(cfg)
    shelves = []
    for inst in cfg["adapters"].get("user_info") or []:
        iid, _ = ix.instance_ids(inst, "user_info")
        if not inst.get("folder"):
            raise ConfigError(f"[[adapters.user_info]] {iid}: folder is missing")
        folder = resolve(base, inst["folder"])
        if not os.path.isdir(folder):
            raise ConfigError(f"[[adapters.user_info]] {iid}: folder {folder} does not exist")
        path = os.path.join(folder, "you.json")
        name = inst.get("name") or "User info"
        # Keep notebook text local even when other adapters use a hosted embedder.
        index = ix.Index(ix.index_path(cfg, iid, base), {"adapter": "user_info", "path": path},
                         None, lambda p=path: scan(p), read_passages, max_passages=2_000_000, opener=open_nofollow)

        def to_item(row, store=iid, label=name):
            return ix.row_item(store, row, label)

        def keyword_ids(ctx, store=iid):
            return getattr(ctx, "notebook_items", {}).get(store, {})

        shelf = ix.local_shelf(iid, index, None, to_item, int(inst.get("limit", 20)), keyword_ids=keyword_ids)
        shelf.notebook_path = path
        shelves.append(shelf)
    return shelves
