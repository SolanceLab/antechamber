# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Owner CLI helpers for managing searchable stores in engine.toml. Standard library only."""
import json
import os
import re
import tomllib

import adapters
from cli_cmd import run_command
import setup_stores

_LOOK_TO_ADD = {
    "notes": ("notes", None),
    "obsidian vault": ("vault", None),
    "scriptorium chat notes": ("chatnotes", None),
    "claude export": ("chats", "claude"),
    "chatgpt export": ("chats", "chatgpt"),
}
_CANONICAL_SECTION = {"vault": "vaultmap", "memories": "chatnotes"}
_BARE = re.compile(r"[A-Za-z0-9_-]+")


def expand_path(raw, home):
    """Expand a leading ~ against `home` and resolve relative paths against cwd (without following symlinks)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text == "~":
        return home
    if text.startswith("~/") or (os.sep != "/" and text.startswith("~" + os.sep)):
        return os.path.join(home, text[2:])
    p = os.path.expanduser(text)
    return p if os.path.isabs(p) else os.path.abspath(p)


def look_command(info):
    """The pinned `store add` command for one setup_stores._look() result, or None if not an addable store."""
    spec = _LOOK_TO_ADD.get(info.get("looks_like"))
    if spec is None:
        return None
    kind, fmt = spec
    args = ["store", "add", kind, info["path"]]
    if fmt:
        args += ["--format", fmt]
    return run_command(args)


def format_look(info):
    """Human-readable lines for one `antechamber store look` result (including a pinned `store add` hint when valid)."""
    extra = ""
    if info.get("notes"):
        extra += f", {info['notes']} notes"
    elif info.get("files") and info.get("looks_like") == "scriptorium chat notes":
        extra += f", {info['files']} files"
    if info.get("note"):
        extra += f" ({info['note']})"
    cap = " (scan stopped at the cap)" if info.get("scan_capped") else ""
    lines = [f"{info['path']}: {info['looks_like']}{extra}{cap}"]
    cmd = look_command(info)
    if cmd:
        lines.append(f"  Add it: {cmd}")
    return lines


def _resolve_location(raw, config_dir):
    if not isinstance(raw, str) or not raw.strip():
        return "", ""
    expanded = os.path.expanduser(raw.strip())
    if not os.path.isabs(expanded) and config_dir:
        expanded = os.path.normpath(os.path.join(config_dir, expanded))
    return raw.strip(), os.path.realpath(expanded)


def list_stores(cfg, config_dir=None):
    """Every configured [[adapters.*]] store in `cfg` as a list of dicts."""
    ad = (cfg or {}).get("adapters")
    if not isinstance(ad, dict):
        return []
    out = []
    for section, entries in ad.items():
        if not isinstance(entries, list):
            continue
        canon = _CANONICAL_SECTION.get(section, section)
        for inst in entries:
            if not isinstance(inst, dict):
                continue
            sid = str(inst.get("id") or section)
            name = str(inst.get("name") or sid)
            loc_raw = (inst.get("folder") or inst.get("path") or inst.get("graph")
                       or inst.get("url") or inst.get("config") or inst.get("table") or "")
            is_fs = any(k in inst for k in ("folder", "path", "graph", "config"))
            if is_fs:
                location, real_path = _resolve_location(loc_raw, config_dir)
            else:
                location, real_path = str(loc_raw), ""
            fmt = str(inst.get("format") or "") if canon == "chats" else ""
            out.append({
                "id": sid,
                "kind": canon,
                "section": section,
                "name": name,
                "location": location,
                "real_path": real_path,
                "format": fmt,
            })
    return out


def format_list(items):
    """Human-readable lines for `antechamber store list`."""
    lines = []
    for item in items:
        tag = f"{item['kind']}, {item['format']}" if item.get("format") else item["kind"]
        parts = [f"{item['id']}  [{tag}]"]
        if item.get("name") and item["name"] != item["id"]:
            parts.append(item["name"])
        if item.get("location"):
            parts.append(item["location"])
        lines.append("  ".join(parts))
    return lines


def next_id(base, used_ids):
    """Pick an unused id: `base`, then `base-2`, `base-3`, ..."""
    n, sid = 1, base
    while sid in used_ids:
        n += 1
        sid = f"{base}-{n}"
    return sid


def _toml_key(k):
    return k if _BARE.fullmatch(str(k)) else json.dumps(str(k), ensure_ascii=False)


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
    return json.dumps(str(v), ensure_ascii=False)


def render_adapter_block(section, table):
    """Render one [[adapters.<section>]] TOML table block."""
    lines = [f"[[adapters.{_toml_key(section)}]]"]
    lines += [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in table.items()]
    return "\n".join(lines) + "\n"


def _advance_multiline(line, in_delim):
    """Scan one TOML line and return the updated multiline string delimiter (None, '\"\"\"', or \"'''\")."""
    i, n = 0, len(line)
    while i < n:
        if in_delim is not None:
            if in_delim == '"""' and line[i] == "\\":
                i += 2
                continue
            if line[i:i + 3] == in_delim:
                in_delim = None
                i += 3
                continue
            i += 1
        else:
            ch = line[i]
            if ch == "#":
                break
            if line[i:i + 3] in ('"""', "'''"):
                in_delim = line[i:i + 3]
                i += 3
                continue
            if ch == '"':
                i += 1
                while i < n:
                    if line[i] == "\\":
                        i += 2
                    elif line[i] == '"':
                        i += 1
                        break
                    else:
                        i += 1
                continue
            if ch == "'":
                i += 1
                while i < n and line[i] != "'":
                    i += 1
                i += 1
                continue
            i += 1
    return in_delim


def split_toml_blocks(text):
    """Split a TOML document into top-level table blocks while respecting multiline strings."""
    blocks = []
    current = []
    in_delim = None
    for line in text.splitlines(keepends=True):
        if in_delim is None and line.lstrip().startswith("["):
            if current:
                blocks.append("".join(current))
            current = [line]
        else:
            current.append(line)
        in_delim = _advance_multiline(line, in_delim)
    if current:
        blocks.append("".join(current))
    return blocks


def add_store_to_toml(raw_text, config_dir, store):
    """Append one validated store (from setup_stores._check / _vaults_or_notes) to TOML text.
    Returns (new_text, store_dict, duplicate_dict). If already configured, new_text is None and duplicate_dict is set.
    Raises ValueError if the updated config fails validation."""
    cfg = tomllib.loads(raw_text)
    existing = list_stores(cfg, config_dir)
    target_canon = _CANONICAL_SECTION.get(store["kind"], store["kind"])
    real = os.path.realpath(store["path"])
    for item in existing:
        if item["kind"] == target_canon and item["real_path"] == real:
            if target_canon != "chats" or item.get("format") == store.get("format"):
                return None, None, item
    raw_adapters = cfg.get("adapters") if isinstance(cfg.get("adapters"), dict) else {}
    section = setup_stores.SECTION.get(store["kind"], store["kind"])
    if section == "chatnotes" and "memories" in raw_adapters and "chatnotes" not in raw_adapters:
        section = "memories"
    used_ids = {item["id"] for item in existing}
    sid = next_id(store["kind"], used_ids)
    added = dict(store)
    added["id"] = sid
    added["name"] = store.get("name") or sid.capitalize()
    table = {"id": added["id"], "name": added["name"]}
    if added["kind"] == "chats":
        table["path"] = added["path"]
        table["format"] = added["format"]
    else:
        table["folder"] = added["path"]
    if added["kind"] == "vault":
        table["vault_map"] = added["vault_map"]
        table["vault_map_sha256"] = added["vault_map_sha256"]
    block = render_adapter_block(section, table)
    head = raw_text.rstrip()
    candidate = (head + "\n\n" + block) if head else block
    new_cfg = tomllib.loads(candidate)
    before_probs = set(adapters.check_config(dict(cfg, _config_dir=config_dir)))
    after_probs = adapters.check_config(dict(new_cfg, _config_dir=config_dir))
    new_probs = [p for p in after_probs if p not in before_probs]
    if new_probs:
        raise ValueError("; ".join(new_probs))
    return candidate, added, None


def _block_store_id(block):
    """If `block` is a single [[adapters.<kind>]] table, return its store id; else None."""
    stripped = block.lstrip()
    if not stripped.startswith("[["):
        return None
    try:
        parsed = tomllib.loads(block)
    except tomllib.TOMLDecodeError:
        return None
    if list(parsed.keys()) != ["adapters"] or not isinstance(parsed["adapters"], dict):
        return None
    ad = parsed["adapters"]
    if len(ad) != 1:
        return None
    section, entries = next(iter(ad.items()))
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        return None
    return str(entries[0].get("id") or section)


def remove_store_from_toml(raw_text, config_dir, store_id):
    """Remove the [[adapters.*]] table with `id == store_id` from TOML text.
    Returns (new_text, status) where status is 'ok', 'missing', or 'custom'."""
    cfg = tomllib.loads(raw_text)
    existing = list_stores(cfg, config_dir)
    if not any(item["id"] == store_id for item in existing):
        return None, "missing"
    blocks = split_toml_blocks(raw_text)
    kept = []
    removed = False
    for block in blocks:
        if not removed and _block_store_id(block) == store_id:
            removed = True
            continue
        kept.append(block)
    if not removed:
        return None, "custom"
    new_text = re.sub(r"\n{3,}", "\n\n", "".join(kept)).rstrip() + "\n"
    new_cfg = tomllib.loads(new_text)
    if any(item["id"] == store_id for item in list_stores(new_cfg, config_dir)):
        return None, "custom"
    return new_text, "ok"
