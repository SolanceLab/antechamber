# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Scriptorium's owner notebook, with live per-fact visibility and an allowed-rooms filter."""

import json
import os
import sqlite3
from collections import Counter

import access
from query import STOP as QUERY_STOP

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


# The one sealed marker returned by the randomized response in barred rooms.
# Fixed text: no fact, quote, topic, count or source. The model speaks of it only when asked about it, in its own words.
SEALED_MARKER = ("[private] Something private matched this and is sealed for this room; nothing about it can be "
                 "shown here. Do not mention it unless you are asked directly about something it could touch; "
                 "then say, in your own words, that it is private.")


# Indexed fields a live People record may carry over: what ranking and routing need, never content.
ROUTING_KEYS = ("id", "path", "score", "rank")

def _holds(text, snippet):
    """True when `snippet` (a search hit's text) is in `text` (the file it came from, as read now), spacing aside:
    the hit is from this revision of the file, not an older one. Case aside too: a search may lower-case its snippet
    (vault-map's whole-note search does), which changes no word."""
    want = " ".join(str(snippet or "").split()).casefold()
    return bool(want) and isinstance(text, str) and want in " ".join(text.split()).casefold()


def _names_file(rel, value):
    """True when a hit's title is just its file's name (its path, base name or stem), not text from inside it."""
    if not isinstance(rel, str) or not rel:
        return False
    base = rel.rsplit("/", 1)[-1]
    return str(value) in (rel, base, os.path.splitext(base)[0])


def _fields_hold(text, item, rel):
    """True when every text field a hit returns (its text, title and section) is in the file as read now: the
    title may also be the file's own name. A field the file no longer holds (a removed heading) withholds the hit."""
    if not _holds(text, item.get("text")):
        return False
    title, section = item.get("title"), item.get("section")
    if title not in (None, "") and not (_holds(text, title) or _names_file(rel, title)):
        return False
    return section in (None, "") or _holds(text, section)


class Visibility:
    """One current notebook snapshot per request, shared by search, its chat windows and direct item reads.

    The engine's one visibility check. `room` (a rooms.Caller) decides private access by its room id's switch, and
    the notebook's typed allowed_channels grant it nothing. A barred room's search can get a randomized sealed
    marker. A direct read treats a withheld ID exactly like a missing one.
    A caller with no room (a keyless local recall on a self-run service) never sees private facts. `channel` is
    accepted for older callers and grants nothing: typed channel names were retired with the channel keys.

    People shelves (`shelf.people = True`, any adapter) go through the same check. Each item's metadata says what it
    is: `identity: True` (name, nickname, pronouns, chat ids) is readable to every room; any other fact is shown to a
    room without private access only when it carries `private: False` (no flag reads as private). A People shelf
    provides `fact(item_id)` -> the current item (with its text and metadata) or None; search, recall and direct
    reads all take the flag and the text from it, never from the index's copy. Without it, a barred caller gets no People facts.
    The marker uses live keyword candidates from indexed People shelves for rarity and matching. A shelf
    without keyword lookup can provide `fact_ids()` to enumerate live records."""

    def __init__(self, shelves, channel, room=None):
        self.items = {}
        self.hidden = {}
        self.denied_ids = set()
        self.unreadable = False
        self.room = room
        self.shelves = tuple(shelves)
        self.people_shelves = []
        for shelf in self.shelves:
            if getattr(shelf, "people", False):
                self.people_shelves.append(shelf)
            path = getattr(shelf, "notebook_path", None)
            if path is None:
                continue
            self.items[shelf.name] = visible = {}
            self.hidden[shelf.name] = hidden = {}
            try:
                doc = read_notebook(path)
                private_allowed = room is not None and bool(room.private)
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
        # People facts: a room by its switch; a caller with no room, never.
        self.people_allowed = room is not None and bool(room.private)
        # The read rule (access.can_read) on top of every check above: shelf switches, session claims, grants and
        # journals, read from the registry now, so a change applies on this read.
        self.access = access.Access(room, access.Snapshot.load(access.registry_for(room)), self.people_allowed,
                                    self.shelves)
        self.private_denied = []   # texts the read rule held back only for being private (the sealed marker's)
        self._files = {}           # (shelf, id) -> the read-rule fields of the file an open of that id reads

    def can_read(self, shelf, item, paths=None):
        return self.access.can_read(item, shelf, paths)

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

    def allows_message(self, item_id):
        if self.unreadable:
            return False
        raw = str(item_id)
        base, _, part = raw.rpartition("#")  # a long export message indexes as id, id#2, id#3, ...
        return raw not in self.denied_ids and (not part.isdecimal() or base not in self.denied_ids)

    def _allows_chat_item(self, item_id, source_ids):
        return self.allows_message(item_id) and all(self.allows_message(mid) for mid in source_ids)

    def filter_pool(self, shelf, pool):
        """The items of one shelf's pool this caller may receive: the private checks below, then the read rule.
        A shelf with a folder is judged by the file an open of the item would read (its own front matter), so
        search and open always agree; a file that cannot be read is withheld. Records the rule holds back only
        for being private feed the sealed marker."""
        out = []
        for item in self._private_filter(shelf, pool):
            checked, paths = self._as_file_says(shelf, item)
            if checked is None:
                continue
            if self.can_read(shelf, checked, paths):
                out.append(checked)
            elif self.access.private_only_refusal(checked, shelf, paths):
                self.private_denied.append(str(item.get("text") or ""))
        return out

    def _as_file_says(self, shelf, item):
        """(item judged by the file it came from, the paths to judge) or (None, None). A shelf with a folder reads
        the hit's own file (a vault hit names it: `metadata.path`), once: the rule takes that file's front matter,
        and the hit counts only while its text is in that same read, so an older revision's text never passes
        under newer metadata. Its title and section count too: each must be in that same read."""
        if shelf.name in self.items or not self._opens_files(shelf):
            return item, None
        rel = self._hit_path(shelf, item)
        text = []
        fields = self._file_fields(shelf, item.get("id"), text, rel=rel)
        name = rel if rel is not None else next(iter(access.item_paths(shelf, item.get("id"))), None)
        if fields is None or not _fields_hold(text[0], item, name):
            return None, None
        meta = {k: v for k, v in (item.get("metadata") or {}).items() if k not in access.RULE_FIELDS}
        return (dict(item, metadata=dict(meta, **fields), date=self._file_date(shelf, name, text[0])),
                ([rel] if rel is not None else None))

    @staticmethod
    def _file_date(shelf, rel, text):
        """A hit's date as the file says now: its front matter date, else the file's modified time; never the
        index's copy (a date since removed from the note's front matter is not returned)."""
        from .item import normalize_date
        from .notes import front_matter
        date = normalize_date(front_matter(text)[0].get("date"))
        if date or not isinstance(rel, str) or not rel:
            return date
        try:
            return normalize_date(os.lstat(os.path.join(shelf.root, *[p for p in rel.split("/") if p])).st_mtime)
        except (OSError, TypeError, ValueError):
            return None

    @staticmethod
    def _hit_path(shelf, item):
        path = (item.get("metadata") or {}).get("path")
        if callable(getattr(shelf, "open_path", None)) and isinstance(path, str) and path:
            return path
        return None

    @staticmethod
    def _opens_files(shelf):
        return bool(getattr(shelf, "root", None)) and callable(getattr(shelf, "open", None))

    def _file_fields(self, shelf, item_id, text_out=None, rel=None):
        """The read-rule fields (session, room, setup, private) of the file an open of `item_id` reads (or, with
        `rel`, of exactly that file), or None when it cannot be read. `text_out` (a list) receives the text read:
        the fields and the text always come from the same read."""
        from .notes import front_matter, read_rule_fields
        key = (shelf.name, "id", str(item_id)) if rel is None else (shelf.name, "path", rel)
        if key not in self._files:
            try:
                text = shelf.open(item_id) if rel is None else shelf.open_path(rel)
            except Exception:
                text = None
            fields = read_rule_fields(front_matter(text)[0]) if isinstance(text, str) else None
            self._files[key] = (fields, text if fields is not None else None)
        fields, text = self._files[key]
        if text_out is not None and fields is not None:
            text_out.append(text)
        return fields

    def _private_filter(self, shelf, pool):
        if shelf.name in self.items:
            visible = self.items[shelf.name]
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
            return out
        if not getattr(shelf, "open_visible", None):
            return pool
        out = []
        for item in pool:
            if not self._allows_chat_item(item["id"], item["metadata"].get("source_line_ids", ())):
                continue
            if item.get("lines"):
                item = dict(item, lines=[line for line in item["lines"] if self.allows_message(line["id"])])
            out.append(item)
        return out

    def _live_people(self, asked):
        """Read live People records for keyword candidates, or enumerate a shelf without keyword lookup."""
        question = " ".join(sorted(asked))
        for shelf in self.people_shelves:
            index = getattr(shelf, "index", None)
            keyword = getattr(index, "keyword", None)
            fact_ids = getattr(shelf, "fact_ids", None)
            try:
                if callable(keyword):
                    ids = [item_id for item_id, _ in keyword(question, k=None)]
                elif callable(fact_ids):
                    ids = fact_ids()
                else:
                    continue
            except (OSError, ValueError, sqlite3.Error):
                continue
            for item_id in ids:
                fact = self._live_fact(shelf, {"id": item_id})
                if fact:
                    yield fact

    def _indexed_chat_visibility(self, item_id, metadata):
        """Return None if visibility cannot be resolved from the indexed metadata."""
        try:
            meta = json.loads(metadata or "{}")
        except (TypeError, ValueError):
            return None
        if not isinstance(meta, dict):
            return None
        if meta.get("private") is True and not self.people_allowed:
            return False
        source_ids = meta.get("source_line_ids", ())
        if not isinstance(source_ids, (list, tuple)):
            return None
        return self._allows_chat_item(item_id, source_ids)

    def _hidden_chat_matches(self, rare):
        if self.unreadable:
            return False
        question = " ".join(sorted(rare))
        for shelf in self.shelves:
            index = getattr(shelf, "index", None)
            if index is None or not getattr(shelf, "open_visible", None):
                continue
            try:
                candidates = [item_id for item_id, _ in index.keyword(question, k=None)]
                for start in range(0, len(candidates), 400):
                    for row in index.rows(candidates[start:start + 400]):
                        if len(rare & ix.words(row["text"])) < 2:
                            continue
                        try:
                            meta = json.loads(row.get("metadata") or "{}")
                        except (TypeError, ValueError):
                            meta = None
                        if not isinstance(meta, dict):
                            continue
                        if self.denied_ids:
                            source_ids = meta.get("source_line_ids", ())
                            if isinstance(source_ids, (list, tuple)) and not self._allows_chat_item(row["id"], source_ids):
                                return True
                        if meta.get("private") is True and self.access.private_only_refusal(
                                dict(row, metadata=meta), shelf):
                            return True
            except (OSError, ValueError, sqlite3.Error):
                continue
        return False

    def _rule_visible(self, shelf):
        """sqlite callback (id, metadata) -> whether the read rule lets this caller see an indexed passage, judged
        like a search hit or an open: on the fields of its own file as read now, never on the index's copy (a note
        made private since the last refresh leaves the rarity corpus at once). The rarity corpus counts only what
        the caller could be shown, and only passages the file as read now still holds (a phrase edited out of a
        note, or a heading renamed, leaves the corpus at once, as it leaves search: the same text, title and section
        check). One read per file."""
        seen = {}

        def visible(item_id, metadata, passage=None, title=None, section=None):
            try:
                paths = access.item_paths(shelf, item_id)
                key = tuple(paths) or (str(item_id),)
                if key not in seen:
                    text = []
                    fields = self._file_fields(shelf, item_id, text)
                    ok = fields is not None and self.can_read(shelf, {"id": item_id, "metadata": fields}, paths)
                    seen[key] = text[0] if ok else None
                return seen[key] is not None and _fields_hold(
                    seen[key], {"text": passage, "title": title, "section": section}, next(iter(paths), None))
            except Exception:
                return False
        visible.with_text = True        # the index passes each passage's text, title and section
        return visible

    def _candidates(self, shelf, rare):
        """Every item of a shelf with a folder that holds any of the rare words, past any result pool."""
        fn = getattr(shelf, "candidates", None)
        if callable(fn):
            return list(fn(rare) or ())
        index = getattr(shelf, "index", None)
        if not callable(getattr(index, "keyword", None)) or not callable(getattr(index, "rows", None)):
            return []
        ids = [item_id for item_id, _ in index.keyword(" ".join(sorted(rare)), k=None)]
        out = []
        for start in range(0, len(ids), 400):
            out += [ix.row_item(shelf.name, r, shelf.name) for r in index.rows(ids[start:start + 400])]
        return out

    def _hidden_file_matches(self, rare):
        """True when a record on a shelf with a folder holds two rare words and only its private tag keeps it from
        this caller, judged like a search hit (its own file, as read now)."""
        found = False
        for shelf in self.shelves:
            if shelf.name in self.items or not self._opens_files(shelf):
                continue
            try:
                items = self._candidates(shelf, rare)
            except (OSError, ValueError, TypeError, sqlite3.Error):
                continue
            for item in items:
                if len(rare & ix.words(item.get("text"))) < 2:
                    continue
                checked, paths = self._as_file_says(shelf, item)
                if checked is not None and self.access.private_only_refusal(checked, shelf, paths):
                    found = True
        return found

    def sealed_marker(self, question):
        """Decide whether a search that already spent a probe gets a marker."""
        if self.room is None or self.room.private:
            return False
        asked = ix.words(question) - QUERY_STOP
        if len(asked) < 2:
            return False
        frequency = Counter()
        total = 0
        for shelf in self.shelves:
            if shelf.name in self.items or getattr(shelf, "people", False):
                continue  # Use the live record below, including current visibility.
            term_frequencies = getattr(getattr(shelf, "index", None), "term_frequencies", None)
            if term_frequencies is None:
                continue
            visible = self._rule_visible(shelf) if self._opens_files(shelf) else None
            if getattr(shelf, "open_visible", None):
                if self.unreadable:
                    continue
                visible = self._indexed_chat_visibility
            try:
                count, counts = term_frequencies(asked, visible)
            except (OSError, ValueError, sqlite3.Error):
                continue
            total += count
            frequency.update(counts)
        for items in self.items.values():
            total += len(items)
            for item in items.values():
                frequency.update(asked & ix.words(item["text"]))
        private_people = []
        for fact in self._live_people(asked):
            if not self._person_visible(fact):
                private_people.append(fact)
            else:
                total += 1
                frequency.update(asked & ix.words(fact.get("text")))

        # A word absent from visible passages is rare. Two rare words must occur in one private record.
        cutoff = ix.inverse_document_frequency(2, 1)
        rare = {word for word in asked if not frequency[word]
                or ix.inverse_document_frequency(max(2, total), frequency[word]) >= cutoff}
        matched = len(rare) >= 2 and (
            any(len(rare & ix.words(item["text"])) >= 2
                for items in self.hidden.values() for item in items.values())
            or any(len(rare & ix.words(fact.get("text"))) >= 2 for fact in private_people)
            or any(len(rare & ix.words(text)) >= 2 for text in self.private_denied)
            or self._hidden_chat_matches(rare)
            or self._hidden_file_matches(rare))
        # All buckets do the same decision work. The coin uses the full query word set.
        coin = self.room.sealed_coin(asked)
        return coin == 0 or (coin in (1, 2) and matched)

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

    def _record(self, shelf, item_id):
        """What an open would read, as the read rule needs it, or None (then the open is refused as not found).
        A shelf with a folder opens a whole file: its record is that file's own front matter (session, private),
        read from the very text the open returns (`_text`), never from an index row a crafted id may not match.
        An indexed shelf knows its items: an id it does not hold is not found."""
        if shelf.name in self.items:
            return self.items[shelf.name].get(item_id) or {"id": item_id}
        if getattr(shelf, "people", False) and callable(getattr(shelf, "fact", None)):
            fact = self._live_fact(shelf, {"id": item_id})
            return fact if fact else None
        if self._opens_files(shelf):
            text = []
            fields = self._file_fields(shelf, item_id, text)
            if fields is None:
                return None
            return {"id": item_id, "metadata": fields, "_text": text[0]}
        index = getattr(shelf, "index", None)
        rows = None
        try:
            rows = index.rows([str(item_id)]) if callable(getattr(index, "rows", None)) else None
        except Exception:
            rows = None
        if rows:
            row = dict(rows[0])
            try:
                meta = json.loads(row.get("metadata") or "{}")
            except (TypeError, ValueError):
                meta = {}
            row["metadata"] = meta if isinstance(meta, dict) else {}
            return row
        if callable(getattr(index, "rows", None)):
            return None
        return {"id": item_id, "metadata": {}}

    def open_item(self, shelf, item_id):
        # The read rule first, on the record and on every file the id could open: refused reads as "not found".
        record = self._record(shelf, item_id)
        if record is None or not self.can_read(shelf, record, access.item_paths(shelf, item_id)):
            raise ValueError("not found")
        if "_text" in record:
            return record["_text"]                 # the very text the rule was checked on
        if shelf.name in self.items:
            item = self.items[shelf.name].get(item_id)
            if item is None:
                raise ValueError("not found")
            heading = " · ".join(filter(None, (item["date"], item["source"], item["section"])))
            return f'{heading}\n\n{item["text"]}'
        if getattr(shelf, "people", False):
            if not self.people_allowed:
                fact = self._live_fact(shelf, {"id": item_id})
                if not fact or not self._person_visible(fact):
                    raise ValueError("not found")
            return shelf.open(item_id)
        if getattr(shelf, "open_visible", None):
            if self.room is not None and not self.room.private and not self._allows_chat_item(
                    item_id, self._source_ids(shelf, item_id)):
                raise ValueError("not found")
            return shelf.open_visible(item_id, self.allows_message)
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
