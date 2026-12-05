# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Scriptorium's owner notebook, with live section visibility and a local word index."""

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
                                        for k in ("sections", "facts", "excluded_channels")):
        raise ValueError("invalid notebook")
    if any(not isinstance(channel, str) or not channel.strip() for channel in doc["excluded_channels"]):
        raise ValueError("invalid channel exclusions")
    return doc


def live_item(raw):
    return dict(make_item(raw), text=raw["text"])


def notebook_items(doc):
    """Yield (private, item, source message ids) for every searchable entry."""
    sections = {}
    for section in doc["sections"]:
        private = section["private"]
        if not isinstance(private, bool):
            raise ValueError("invalid section visibility")
        if section["id"] in sections:
            raise ValueError("duplicate section id")
        sections[section["id"]] = section
        if section["starting_page"].strip():
            yield private, live_item({
                "id": f'starting-page/{section["id"]}', "text": section["starting_page"],
                "section": section["name"],
            }), ()

    fact_ids = set()
    for fact in doc["facts"]:
        fact_id = fact["id"]
        if not isinstance(fact_id, str) or fact_id.startswith("starting-page/") or fact_id in fact_ids:
            raise ValueError("invalid or duplicate fact id")
        fact_ids.add(fact_id)
        section = sections[fact["section"]]
        source = fact["source"]
        aliases = source["message_ids"]
        if not isinstance(aliases, list):
            raise ValueError("invalid message ids")
        message_ids = (source["message_id"], *aliases)
        if any(not isinstance(mid, str) or not mid for mid in message_ids):
            raise ValueError("invalid message id")
        label = " / ".join(filter(None, (source["site"], source.get("title") or source["conversation_id"])))
        yield section["private"], live_item({
            "id": fact_id, "text": f'{fact["fact"]}\n{fact["quote"]}',
            "section": section["name"], "date": fact.get("said_on") or fact.get("recorded_on"),
            "source": label, "metadata": {"source": source},
        }), message_ids


def removed_private_ids(doc):
    """Message ids cited by removed facts that sat in a private section. Removing a fact does not make the
    chat line it quoted public; a removal record whose section is missing or unknown counts as private."""
    public = {section["id"] for section in doc["sections"] if section.get("private") is False}
    ids = set()
    for entry in doc.get("removed", []):
        if not isinstance(entry, dict):
            continue
        if entry.get("section") in public:   # only a section known to be public lets the line show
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


class Visibility:
    """One current notebook snapshot per request, shared by search and its chat windows."""

    def __init__(self, shelves, channel):
        self.items = {}
        self.denied_ids = set()
        self.unreadable = False
        for shelf in shelves:
            path = getattr(shelf, "notebook_path", None)
            if path is None:
                continue
            self.items[shelf.name] = visible = {}
            try:
                doc = read_notebook(path)
                excluded = {c.strip().casefold() for c in doc["excluded_channels"]}
                private_allowed = bool(channel) and channel.strip().casefold() not in excluded
                if not private_allowed:
                    self.denied_ids.update(removed_private_ids(doc))
                for private, item, ids in notebook_items(doc):
                    if private and not private_allowed:
                        self.denied_ids.update(str(mid) for mid in ids if mid)
                    else:
                        visible[item["id"]] = dict(item, _ns=shelf.name)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                visible.clear()
                self.unreadable = True

    def allows_message(self, item_id):
        if self.unreadable:
            return False
        raw = str(item_id)
        base, _, part = raw.rpartition("#")  # a long export message indexes as id, id#2, id#3, ...
        return raw not in self.denied_ids and (not part.isdecimal() or base not in self.denied_ids)

    def filter_pool(self, shelf, pool):
        if shelf.name in self.items:
            visible = self.items[shelf.name]
            return [dict(visible[it["id"]], _cover=it["_cover"]) for it in pool
                    if it["id"] in visible and it["text"] == visible[it["id"]]["text"][:TEXT_CAP]]
        if not getattr(shelf, "open_visible", None):
            return pool
        out = []
        for item in pool:
            if not self.allows_message(item["id"]):
                continue
            if not all(self.allows_message(mid) for mid in item["metadata"].get("source_line_ids", ())):
                continue
            if item.get("lines"):
                item = dict(item, lines=[line for line in item["lines"] if self.allows_message(line["id"])])
            out.append(item)
        return out

    def open_item(self, shelf, item_id):
        if shelf.name in self.items:
            item = self.items[shelf.name].get(item_id)
            if item is None:
                raise ValueError("not found")
            heading = " · ".join(filter(None, (item["date"], item["source"], item["section"])))
            return f'{heading}\n\n{item["text"]}'
        if getattr(shelf, "open_visible", None):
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
