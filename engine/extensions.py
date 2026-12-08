# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Engine add-on bundles (currently Scriptorium): validation, atomic owner-only installation, version checks,
root migration and engine.toml updates. Standard library only."""
import contextlib
import json
import os
import re
import shutil
import stat
import tempfile
import tomllib
import uuid

SCRIPTORIUM_PLUGIN = "scriptorium"
MARKER = "antechamber-extension.json"
SCRIPTORIUM_SPEC = "engine_extension:register"
SCRIPTORIUM_ITEMS = (MARKER, "mcp", "engine")
_VER_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$")
_CARRIED_SCRIPTORIUM_KEYS = ("cards", "out", "pen_timezone")
_BARE = re.compile(r"[A-Za-z0-9_-]+")
_KEY_LINE_RE = re.compile(r'^\s*(?:"([^"]+)"|\'([^\']+)\'|([A-Za-z0-9_-]+))\s*=')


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


def _split_toml_blocks(text):
    blocks, current, in_delim = [], [], None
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


def parse_version(raw):
    """Parse a dotted numeric version (with optional prerelease/build) into (core_tuple, prerelease_or_None, build_or_None)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("add-on version must be a non-empty string")
    m = _VER_RE.fullmatch(raw.strip())
    if not m:
        raise ValueError(f"invalid add-on version: {raw!r}")
    core = tuple(int(part) for part in m.group(1).split("."))
    pre = None
    if m.group(2) is not None:
        parts = m.group(2).split(".")
        if any(not p for p in parts):
            raise ValueError(f"invalid add-on version: {raw!r}")
        pre = tuple(int(p) if p.isdigit() else p for p in parts)
    return core, pre, m.group(3)


def compare_versions(a, b):
    """-1 if a < b, 0 if equal precedence, 1 if a > b."""
    core_a, pre_a, _ = parse_version(a)
    core_b, pre_b, _ = parse_version(b)
    width = max(len(core_a), len(core_b))
    pa = core_a + (0,) * (width - len(core_a))
    pb = core_b + (0,) * (width - len(core_b))
    if pa != pb:
        return -1 if pa < pb else 1
    if pre_a is None and pre_b is None:
        return 0
    if pre_a is None:
        return 1
    if pre_b is None:
        return -1
    for sa, sb in zip(pre_a, pre_b):
        if sa == sb:
            continue
        if isinstance(sa, int) and isinstance(sb, int):
            return -1 if sa < sb else 1
        if isinstance(sa, int):
            return -1
        if isinstance(sb, int):
            return 1
        return -1 if sa < sb else 1
    if len(pre_a) != len(pre_b):
        return -1 if len(pre_a) < len(pre_b) else 1
    return 0


def _read_marker(bundle_dir, expected_name=SCRIPTORIUM_PLUGIN):
    marker_path = os.path.join(bundle_dir, MARKER)
    if os.path.islink(marker_path) or not os.path.isfile(marker_path):
        raise ValueError(f"Not a valid {expected_name} add-on bundle: missing {MARKER}.")
    try:
        with open(marker_path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise ValueError(f"Not a valid {expected_name} add-on bundle: unreadable {MARKER} ({e}).") from None
    if not isinstance(doc, dict):
        raise ValueError(f"Not a valid {expected_name} add-on bundle: {MARKER} must be a JSON object.")
    name = doc.get("name")
    if name != expected_name:
        raise ValueError(f"Not a valid {expected_name} add-on bundle: {MARKER} names {name!r}, expected {expected_name!r}.")
    version = doc.get("version")
    try:
        parse_version(version)
    except ValueError as e:
        raise ValueError(f"Not a valid {expected_name} add-on bundle: {e}.") from None
    return {"name": name, "version": version.strip()}


def _check_no_symlinks(root):
    if os.path.islink(root):
        raise ValueError(f"Add-on bundle may not contain symbolic links ({os.path.basename(root)}).")
    for cur, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for d in dirs:
            if os.path.islink(os.path.join(cur, d)):
                raise ValueError(f"Add-on bundle may not contain symbolic links ({d}).")
        for fn in files:
            if fn.endswith(".pyc"):
                continue
            if os.path.islink(os.path.join(cur, fn)):
                raise ValueError(f"Add-on bundle may not contain symbolic links ({fn}).")


def validate_bundle(bundle_dir, expected_name=SCRIPTORIUM_PLUGIN):
    """Validate that `bundle_dir` holds a Scriptorium add-on bundle (marker with name & version,
    mcp/engine_extension.py, and engine/ with no symlinks). Returns {"name", "version", "dir"}."""
    if not isinstance(bundle_dir, str) or not bundle_dir.strip():
        raise ValueError(f"Give the folder holding the {expected_name} add-on bundle (--extension-dir).")
    path = os.path.abspath(os.path.expanduser(bundle_dir.strip()))
    if os.path.islink(path) or not os.path.isdir(path):
        raise ValueError(f"Add-on folder not found: {bundle_dir}.")
    meta = _read_marker(path, expected_name=expected_name)
    mcp_dir = os.path.join(path, "mcp")
    ext_py = os.path.join(mcp_dir, "engine_extension.py")
    eng_dir = os.path.join(path, "engine")
    if os.path.islink(mcp_dir) or not os.path.isdir(mcp_dir) or os.path.islink(ext_py) or not os.path.isfile(ext_py):
        raise ValueError(f"Not a valid {expected_name} add-on bundle: missing mcp/engine_extension.py.")
    if os.path.islink(eng_dir) or not os.path.isdir(eng_dir):
        raise ValueError(f"Not a valid {expected_name} add-on bundle: missing engine/ folder.")
    _check_no_symlinks(mcp_dir)
    _check_no_symlinks(eng_dir)
    return {"name": meta["name"], "version": meta["version"], "dir": os.path.realpath(path)}


def installed_bundle(target_dir, expected_name=SCRIPTORIUM_PLUGIN):
    """Return {"name", "version", "intact"} for an installed copy in `target_dir`, or None if absent/unmarked."""
    if not os.path.isdir(target_dir) or os.path.islink(target_dir):
        return None
    try:
        meta = validate_bundle(target_dir, expected_name=expected_name)
        return {"name": meta["name"], "version": meta["version"], "intact": True}
    except ValueError:
        try:
            meta = _read_marker(target_dir, expected_name=expected_name)
            return {"name": meta["name"], "version": meta["version"], "intact": False}
        except ValueError:
            return None


def check_install(bundle_dir, target_dir, expected_name=SCRIPTORIUM_PLUGIN):
    """Validate `bundle_dir` and decide the action against any existing copy in `target_dir`:
    'install', 'update', or 'keep'. Raises ValueError when invalid or older than the installed copy."""
    bundle = validate_bundle(bundle_dir, expected_name=expected_name)
    current = installed_bundle(target_dir, expected_name=expected_name)
    if current is None:
        return {"action": "install", "version": bundle["version"], "previous": None, "bundle": bundle}
    cmp = compare_versions(bundle["version"], current["version"])
    if cmp < 0:
        raise ValueError(
            f"Scriptorium {current['version']} is already installed in the engine; "
            f"refusing to replace it with older version {bundle['version']}."
        )
    if cmp > 0 or bundle["version"] != current["version"] or not current["intact"]:
        return {"action": "update", "version": bundle["version"], "previous": current["version"], "bundle": bundle}
    return {"action": "keep", "version": bundle["version"], "previous": current["version"], "bundle": bundle}


def _copy_tree_owner_only(src, dst):
    os.makedirs(dst, mode=0o700, exist_ok=True)
    os.chmod(dst, 0o700)
    for cur, dirs, files in os.walk(src, followlinks=False):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = os.path.relpath(cur, src)
        out_dir = dst if rel == "." else os.path.join(dst, rel)
        os.makedirs(out_dir, mode=0o700, exist_ok=True)
        os.chmod(out_dir, 0o700)
        for fn in files:
            if fn.endswith(".pyc"):
                continue
            src_file = os.path.join(cur, fn)
            if os.path.islink(src_file):
                raise ValueError(f"Add-on bundle may not contain symbolic links ({fn}).")
            dst_file = os.path.join(out_dir, fn)
            shutil.copyfile(src_file, dst_file)
            os.chmod(dst_file, 0o600)


def install_bundle(bundle_dir, target_dir, expected_name=SCRIPTORIUM_PLUGIN):
    """Validate and atomically install/update `bundle_dir` into `target_dir` with owner-only permissions (0700/0600)."""
    plan = check_install(bundle_dir, target_dir, expected_name=expected_name)
    if plan["action"] == "keep":
        return plan
    parent = os.path.dirname(target_dir)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    os.chmod(parent, 0o700)
    staging = tempfile.mkdtemp(prefix=f".{expected_name}-new-", dir=parent)
    try:
        os.chmod(staging, 0o700)
        src_dir = plan["bundle"]["dir"]
        marker_dst = os.path.join(staging, MARKER)
        shutil.copyfile(os.path.join(src_dir, MARKER), marker_dst)
        os.chmod(marker_dst, 0o600)
        _copy_tree_owner_only(os.path.join(src_dir, "mcp"), os.path.join(staging, "mcp"))
        _copy_tree_owner_only(os.path.join(src_dir, "engine"), os.path.join(staging, "engine"))
        if os.path.lexists(target_dir):
            backup = os.path.join(parent, f".{expected_name}-old-{os.getpid()}-{uuid.uuid4().hex[:8]}")
            os.replace(target_dir, backup)
            try:
                os.replace(staging, target_dir)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.replace(backup, target_dir)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        else:
            os.replace(staging, target_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return plan


# ---------------------------------------------------------------- Scriptorium root discovery
def _expand_home(raw, home, base_dir=None):
    text = str(raw or "").strip()
    if not text:
        return ""
    if text == "~":
        return os.path.abspath(home)
    if text.startswith("~/") or (os.sep != "/" and text.startswith("~" + os.sep)):
        return os.path.abspath(os.path.join(home, text[2:]))
    if os.path.isabs(text):
        return os.path.abspath(text)
    return os.path.abspath(os.path.join(base_dir or home, text))


def _checked_root(path, home):
    real = os.path.realpath(path)
    home_real = os.path.realpath(home)
    if not real or real == os.path.sep or real == home_real:
        raise ValueError("Scriptorium root must be a dedicated folder, not your home folder or /.")
    return path


def _extract_scriptorium_table(table):
    if not isinstance(table, dict):
        return None, {}
    raw_root = table.get("root")
    if not isinstance(raw_root, str) or not raw_root.strip():
        return None, {}
    extras = {
        k: table[k].strip()
        for k in _CARRIED_SCRIPTORIUM_KEYS
        if isinstance(table.get(k), str) and table[k].strip()
    }
    return raw_root.strip(), extras


def _read_legacy_scriptorium_config(paths):
    """Look for an earlier [scriptorium] root in ~/.config/antechamber/{config,plugin}.toml or
    ~/.config/scriptorium/{config,scriptorium}.toml / {config,server}.json."""
    for name in ("config.toml", "plugin.toml"):
        p = os.path.join(paths.config_dir, name)
        try:
            with open(p, "rb") as f:
                cfg = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        root, extras = _extract_scriptorium_table(cfg.get("scriptorium"))
        if root:
            return _expand_home(root, paths.home, base_dir=paths.config_dir), extras, p
    scr_cfg_dir = os.path.join(paths.home, ".config", "scriptorium")
    for name in ("config.toml", "scriptorium.toml"):
        p = os.path.join(scr_cfg_dir, name)
        try:
            with open(p, "rb") as f:
                cfg = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        table = cfg.get("scriptorium") if isinstance(cfg.get("scriptorium"), dict) else cfg
        root, extras = _extract_scriptorium_table(table)
        if root:
            return _expand_home(root, paths.home, base_dir=scr_cfg_dir), extras, p
    for name in ("config.json", "server.json"):
        p = os.path.join(scr_cfg_dir, name)
        try:
            with open(p, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        table = doc.get("scriptorium") if isinstance(doc, dict) and isinstance(doc.get("scriptorium"), dict) else doc
        root, extras = _extract_scriptorium_table(table)
        if root:
            return _expand_home(root, paths.home, base_dir=scr_cfg_dir), extras, p
    return None, {}, None


def find_scriptorium_root(paths, environ=None, current_cfg=None):
    """Resolve [scriptorium] root: existing engine.toml -> earlier config -> SCRIPTORIUM_ROOT -> <home>/scriptorium.
    Returns {"root": path, "write": bool, "extras": dict, "source": str}."""
    cur_scr = (current_cfg or {}).get("scriptorium") if isinstance(current_cfg, dict) else None
    cur_root, _ = _extract_scriptorium_table(cur_scr)
    if cur_root:
        expanded = _checked_root(_expand_home(cur_root, paths.home, base_dir=paths.config_dir), paths.home)
        return {"root": expanded, "write": False, "extras": {}, "source": "engine.toml"}
    carried_root, extras, src = _read_legacy_scriptorium_config(paths)
    if carried_root:
        return {"root": _checked_root(carried_root, paths.home), "write": True, "extras": extras, "source": src}
    env_root = str((environ or {}).get("SCRIPTORIUM_ROOT") or "").strip()
    if env_root:
        expanded = _checked_root(_expand_home(env_root, paths.home), paths.home)
        return {"root": expanded, "write": True, "extras": {}, "source": "SCRIPTORIUM_ROOT"}
    default_root = os.path.join(paths.home, "scriptorium")
    return {"root": _checked_root(default_root, paths.home), "write": True, "extras": {}, "source": "default"}


# ---------------------------------------------------------------- engine.toml updates
def _block_table_name(block):
    for line in block.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[["):
            return None
        if s.startswith("["):
            head = s.split("#", 1)[0].strip()
            if head.startswith("[") and head.endswith("]"):
                return head[1:-1].strip()
        return None
    return None


def _assignment_end(lines, start):
    """Last line index (inclusive) of the TOML assignment starting at lines[start]."""
    in_delim = None
    brackets = 0
    braces = 0
    for idx in range(start, len(lines)):
        line = lines[idx]
        i = line.find("=") + 1 if idx == start else 0
        n = len(line)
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
                if ch == "[":
                    brackets += 1
                elif ch == "]":
                    brackets = max(0, brackets - 1)
                elif ch == "{":
                    braces += 1
                elif ch == "}":
                    braces = max(0, braces - 1)
                i += 1
        if in_delim is None and brackets == 0 and braces == 0:
            return idx
    return len(lines) - 1


def _set_table_keys(raw_text, table_name, updates):
    if not updates:
        return raw_text
    blocks = _split_toml_blocks(raw_text)
    target_idx = next((i for i, b in enumerate(blocks) if _block_table_name(b) == table_name), None)
    if target_idx is None:
        lines = [f"[{table_name}]"] + [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in updates.items()]
        head = raw_text.rstrip()
        return (head + "\n\n" + "\n".join(lines) + "\n") if head else ("\n".join(lines) + "\n")
    lines = blocks[target_idx].splitlines(keepends=True)
    for key, val in updates.items():
        rendered = f"{_toml_key(key)} = {_toml_value(val)}\n"
        in_delim = None
        replaced = False
        idx = 0
        # skip table header line
        while idx < len(lines):
            s = lines[idx].strip()
            idx += 1
            if s and not s.startswith("#"):
                break
        while idx < len(lines):
            line = lines[idx]
            if in_delim is None:
                m = _KEY_LINE_RE.match(line)
                if m and (m.group(1) or m.group(2) or m.group(3)) == key:
                    end = _assignment_end(lines, idx)
                    lines[idx:end + 1] = [rendered]
                    replaced = True
                    break
            in_delim = _advance_multiline(line, in_delim)
            idx += 1
        if not replaced:
            insert_at = len(lines)
            while insert_at > 0 and not lines[insert_at - 1].strip():
                insert_at -= 1
            if insert_at > 0 and not lines[insert_at - 1].endswith("\n"):
                lines[insert_at - 1] += "\n"
            lines.insert(insert_at, rendered)
    blocks[target_idx] = "".join(lines)
    return "".join(blocks)


def _same_path(raw, want_real, config_dir=None):
    if not isinstance(raw, str) or not raw.strip():
        return False
    p = os.path.expanduser(raw.strip())
    if not os.path.isabs(p) and config_dir:
        p = os.path.join(config_dir, p)
    return os.path.realpath(p) == want_real


def update_engine_toml(raw_text, ext_mcp_path, root_info, spec=SCRIPTORIUM_SPEC, config_dir=None):
    """Add `spec` to [service] extensions, `ext_mcp_path` to [service] extension_paths, and [scriptorium] root
    (when root_info['write'] is True). Returns (new_text, changed)."""
    cfg = tomllib.loads(raw_text)
    svc = cfg.get("service") if isinstance(cfg.get("service"), dict) else {}
    cur_exts = svc.get("extensions")
    if cur_exts is None:
        cur_exts = []
    if not isinstance(cur_exts, list):
        raise ValueError("[service] extensions must be a list")
    new_exts = list(cur_exts)
    if spec not in new_exts:
        new_exts.append(spec)
    cur_paths = svc.get("extension_paths")
    if cur_paths is None:
        cur_paths = []
    if not isinstance(cur_paths, list):
        raise ValueError("[service] extension_paths must be a list")
    new_paths = list(cur_paths)
    want_real = os.path.realpath(ext_mcp_path)
    if not any(p == ext_mcp_path or _same_path(p, want_real, config_dir) for p in new_paths):
        new_paths.append(ext_mcp_path)
    svc_updates = {}
    if new_exts != cur_exts or "extensions" not in svc:
        svc_updates["extensions"] = new_exts
    if new_paths != cur_paths or "extension_paths" not in svc:
        svc_updates["extension_paths"] = new_paths

    cur_scr = cfg.get("scriptorium") if isinstance(cfg.get("scriptorium"), dict) else {}
    scr_updates = {}
    if root_info.get("write") and not str(cur_scr.get("root") or "").strip():
        scr_updates["root"] = root_info["root"]
        for k, v in (root_info.get("extras") or {}).items():
            if k not in cur_scr:
                scr_updates[k] = v

    if not svc_updates and not scr_updates:
        return raw_text, False
    out = _set_table_keys(raw_text, "service", svc_updates)
    out = _set_table_keys(out, "scriptorium", scr_updates)
    check = tomllib.loads(out)
    if spec not in (check.get("service") or {}).get("extensions", []):
        raise ValueError("failed to add extension to [service] extensions")
    if not any(
        p == ext_mcp_path or _same_path(p, want_real, config_dir)
        for p in (check.get("service") or {}).get("extension_paths", [])
    ):
        raise ValueError("failed to add path to [service] extension_paths")
    if not str((check.get("scriptorium") or {}).get("root") or "").strip():
        raise ValueError("failed to set [scriptorium] root")
    return out, True


def _delete_table_keys(raw_text, table_name, keys):
    if not keys:
        return raw_text
    key_set = set(keys)
    blocks = _split_toml_blocks(raw_text)
    target_idx = next((i for i, b in enumerate(blocks) if _block_table_name(b) == table_name), None)
    if target_idx is None:
        return raw_text
    lines = blocks[target_idx].splitlines(keepends=True)
    out = []
    idx = 0
    while idx < len(lines):
        s = lines[idx].strip()
        out.append(lines[idx])
        idx += 1
        if s and not s.startswith("#"):
            break
    in_delim = None
    while idx < len(lines):
        line = lines[idx]
        if in_delim is None:
            m = _KEY_LINE_RE.match(line)
            if m and (m.group(1) or m.group(2) or m.group(3)) in key_set:
                idx = _assignment_end(lines, idx) + 1
                continue
        out.append(line)
        in_delim = _advance_multiline(line, in_delim)
        idx += 1
    blocks[target_idx] = "".join(out)
    return "".join(blocks)


def _remove_table(raw_text, table_name):
    blocks = _split_toml_blocks(raw_text)
    kept = [b for b in blocks if _block_table_name(b) != table_name]
    if len(kept) == len(blocks):
        return raw_text
    text = "".join(kept)
    return (text.rstrip() + "\n") if text.strip() else ""


def remove_from_engine_toml(raw_text, ext_mcp_path, spec=SCRIPTORIUM_SPEC, config_dir=None):
    """Remove `spec` from [service] extensions, `ext_mcp_path` from [service] extension_paths (dropping the key
    when empty), and the [scriptorium] table. Returns (new_text, changed)."""
    cfg = tomllib.loads(raw_text)
    svc = cfg.get("service") if isinstance(cfg.get("service"), dict) else {}
    svc_updates = {}
    svc_deletes = []
    cur_exts = svc.get("extensions")
    if isinstance(cur_exts, list) and spec in cur_exts:
        svc_updates["extensions"] = [x for x in cur_exts if x != spec]
    cur_paths = svc.get("extension_paths")
    want_real = os.path.realpath(ext_mcp_path)
    if isinstance(cur_paths, list):
        new_paths = [p for p in cur_paths if not (p == ext_mcp_path or _same_path(p, want_real, config_dir))]
        if new_paths != cur_paths:
            if new_paths:
                svc_updates["extension_paths"] = new_paths
            else:
                svc_deletes.append("extension_paths")
    has_scr = "scriptorium" in cfg
    if not svc_updates and not svc_deletes and not has_scr:
        return raw_text, False
    out = _set_table_keys(raw_text, "service", svc_updates)
    out = _delete_table_keys(out, "service", svc_deletes)
    if has_scr:
        out = _remove_table(out, "scriptorium")
    tomllib.loads(out)
    return out, True
