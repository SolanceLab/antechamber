# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Antechamber settings — one file per machine, never in git.

Read from $ANTECHAMBER_CONFIG, else ~/.config/antechamber/config.toml (the plugin's stdio server sets its own default, plugin.toml). Every machine-specific value lives
there (database, embedder, service, and any section an extension reads with get()), so the engine's code names no machine, folder or user. A missing
file leaves generic defaults and LOADED = False — the service reports itself unhealthy, so a deploy without its
settings rolls back instead of running against the wrong database. Example: ../antechamber.example.toml."""
import os
import tomllib

from adapters import normalize_adapters

PATH = os.environ.get("ANTECHAMBER_CONFIG") or os.path.expanduser("~/.config/antechamber/config.toml")


def _read():
    if not os.path.exists(PATH):
        return {}
    with open(PATH, "rb") as f:
        data = tomllib.load(f)
    if "adapters" in data:
        data["adapters"] = normalize_adapters(data["adapters"])
    return data


_d = _read()


def reload():
    """Read the settings file again after engine.toml changes."""
    global _d, LOADED, DIR, INDEX_REFRESH_MINUTES, SHELF_ADAPTERS, SERVICE_EXTENSION_PATHS
    _d = _read()
    LOADED = bool(_d)
    DIR = os.path.dirname(os.path.abspath(PATH))
    INDEX_REFRESH_MINUTES = float(_get("index", "refresh_minutes", 15))
    SHELF_ADAPTERS = [] if STDIO else list(_get("shelves", "adapters", []))
    raw_ep = _get("service", "extension_paths", [])
    SERVICE_EXTENSION_PATHS = [] if STDIO else (list(raw_ep) if isinstance(raw_ep, list) else raw_ep)


def get(section, key, default=None):
    """One setting from the file: [section] key, or `default`. Extensions read their own sections with this."""
    return (_d.get(section) or {}).get(key, default)


_get = get


SERVICE_PORT = int(_get("service", "port", 8790))
EMBED_URL = _get("embedder", "url", "http://localhost:11434/api/embed")
PG_USER = _get("postgres", "user", os.environ.get("USER", ""))
LOADED = bool(_d)
PG_DB = _get("postgres", "database", "antechamber")
EMBED_MODEL = _get("embedder", "model", "qwen3-embedding:4b")
PG_PORT = str(_get("postgres", "port", 5432))
PG_BIN = _get("postgres", "bin_dir", "")                       # '' = psql on PATH
EMBED_DIMS = int(_get("embedder", "dimensions", 2000))
PG_HOST = _get("postgres", "host", "localhost")
# Discovery (spec 2026-10-14, phase 2): which shelf adapters and service extensions this machine loads.
# "module:attr" strings, imported with SHELF_IMPORT_ROOT (relative to this engine folder) appended to sys.path.
SHELF_ADAPTERS = list(_get("shelves", "adapters", []))           # each names an ordered list of Shelf
SHELF_IMPORT_ROOT = _get("shelves", "import_root", "..")
SERVICE_EXTENSIONS = list(_get("service", "extensions", []))     # each names a register(service) function
_raw_ext_paths = _get("service", "extension_paths", [])
SERVICE_EXTENSION_PATHS = list(_raw_ext_paths) if isinstance(_raw_ext_paths, list) else _raw_ext_paths
# The plugin's stdio server (the launcher sets ANTECHAMBER_STDIO=1) stands alone: it never imports modules a settings
# file names. IGNORED_SERVICE_ONLY lists what was named and skipped, so the server can say so once.
STDIO = os.environ.get("ANTECHAMBER_STDIO") == "1"
IGNORED_SERVICE_ONLY = []
if STDIO:
    IGNORED_SERVICE_ONLY = [k for k, v in (("[shelves] adapters", SHELF_ADAPTERS),
                                           ("[service] extensions", SERVICE_EXTENSIONS),
                                           ("[service] extension_paths", SERVICE_EXTENSION_PATHS)) if v]
    SHELF_ADAPTERS, SERVICE_EXTENSIONS, SERVICE_EXTENSION_PATHS = [], [], []
INDEX_REFRESH_MINUTES = float(_get("index", "refresh_minutes", 15))   # public adapters' index refresh (recall_service)
DIR = os.path.dirname(os.path.abspath(PATH))                    # the settings file's folder: relative paths in it resolve here


def raw():
    """The whole settings file as read (a deep copy) plus `_config_dir` = its folder: what the public adapters
    (engine/adapters/) build themselves from. {"_config_dir": ...} alone when there is no file."""
    import copy
    d = copy.deepcopy(_d)
    d["_config_dir"] = DIR
    return d


def psql_cmd(db=None):
    """psql argv up to and including -d <db>; callers append their own flags."""
    return [os.path.join(PG_BIN, "psql") if PG_BIN else "psql", "-h", PG_HOST, "-p", PG_PORT, "-U", PG_USER, "-d", db or PG_DB]
