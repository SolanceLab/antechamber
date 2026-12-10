#!/usr/bin/env python3
# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The local recall service: Antechamber recall over HTTP on localhost.

GET /antechamber/recall?q=...&limit=...   one call, every default shelf searched, winners only
GET /health                              ok (settings loaded, adapters installed, every extension loaded) + config
Everything else comes from extensions named in the settings file ([service] extensions = ["module:fn"]); each
is called with this module at startup and adds routes (add_get, add_post, add_verb) and hooks (add_hook).
Public adapters' indexes refresh in the background (start_refresher), never inside a recall."""
import ipaddress, json, os, re, sys, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import config as C   # machine settings (~/.config/antechamber/config.toml), never in code
import antechamber_recall
import remote_access
import rooms

LIVE_CHRONO=False    # True when an extension hands the CHRONO ordering to its caller: answers then say order=chrono

# ---- the generic recall service: routes, hooks, extensions
GET_ROUTES, POST_ROUTES = {}, {}
CORE_EXTENSIONS = frozenset({"mcp_http:register"})
EXTENSIONS_LOADED = []
EXTENSIONS_FAILED = {}   # spec -> reason string for add-ons skipped at startup
VERB_ROUTES = {}   # (method, path) -> fn(handler) for PUT/DELETE/PATCH; unregistered pairs keep the stdlib 501
HOOKS = {"before_recall": [], "after_recall": [], "on_error": [], "health_extra": [], "resolve_message": []}

def add_get(path, fn):
    """fn(handler, qs) answers GET path (it calls handler._send(code, obj))."""
    GET_ROUTES[path] = fn

def add_post(path, fn):
    """fn(handler) answers POST path."""
    POST_ROUTES[path] = fn

def add_verb(method, path, fn):
    """fn(handler) answers method on path; POST goes to POST_ROUTES, PUT/DELETE/PATCH to VERB_ROUTES."""
    m = method.upper()
    if m == "POST":
        POST_ROUTES[path] = fn
    elif m in ("PUT", "DELETE", "PATCH"):
        VERB_ROUTES[(m, path)] = fn
    else:
        raise ValueError(m)

def add_hook(name, fn):
    """before_recall(q) -> (early answer or None, extra keys); after_recall(q, out); on_error(q, e) -> (code, obj);
    health_extra() -> extra /health keys; resolve_message(id) -> where the reader finds a message whose id is not an
    export's own (see reader_ui), or None. Hooks run in the order they were added; adding one twice is a no-op."""
    if fn not in HOOKS[name]:
        HOOKS[name].append(fn)

def route_recall(h, qs):
    q=(qs.get("q") or [""])[0]
    try: n=int((qs.get("limit") or ["8"])[0])
    except ValueError: n=8
    if not q.strip(): return h._send(400,{"error":"q required"})
    headers = getattr(h, "headers", None) or {}
    auth = headers.get("Authorization")
    room, refused = None, False
    remote = is_remote_request(h)
    from mcp_http import badge_header, owner_reader
    badge = badge_header(headers)      # every repeated badge field, so several badges always read as ambiguous
    if auth:
        room, refused = owner_reader(auth, remote)   # the owner reads everything (local requests only)
    if room is None and not refused and (auth or badge):
        from mcp_http import room_auth
        # Auto-recall (the plugin's hook): a valid room key with a missing, unknown, revoked, other-room or
        # ambiguous badge reads shared shelves only, answered like any recall, so nothing hints at what was withheld.
        room, refused = room_auth(auth, badge, lenient=True)
    if refused or (auth and room is None):
        # a failed room key or badge, or any other credential (the retired shared key and channel keys): refused,
        # never read as a keyless recall nor answered by a hook
        return h._send(401, {"error": "unauthorized"})
    if room is None and (remote or C.get("service", "require_room_key", True) is not False):
        return h._send(401, {"error": "a room key is required"})     # keyless recall is off by default (and never remote)
    # ?shelves= names exactly the shelves to search; ?since= is not supported and is never ignored.
    full = dict(qs)
    path = getattr(h, "path", None)
    if isinstance(path, str):      # a blank value ("?since=") is still "present"
        full.update({k: v for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(path).query, keep_blank_values=True).items()
                     if k in ("shelves", "since")})
    if "since" in full:
        return h._send(400, {"error": "since is not supported by this engine", "reason": "narrowing_not_applied"})
    named = None
    if "shelves" in full:
        named = []
        for part in ",".join(full["shelves"]).split(","):
            part = part.strip()
            if part and part not in named: named.append(part)
        if not named: return h._send(400, {"error": "shelves is empty"})
        if len(named) > 20: return h._send(400, {"error": "too many shelves (at most 20)"})
        for name in named:
            if name not in antechamber_recall.SHELVES: return h._send(400, {"error": f"unknown shelf: {name}"})
    pick = {"shelves": named, "solo": True} if named is not None else {}
    extras={}
    for hook in HOOKS["before_recall"]:
        early, more = hook(q)
        if early is not None:
            if named is None: return h._send(200, early)
            continue      # a named-shelf request always runs the filtered recall; the hook's early answer and extras are dropped
        extras.update(more or {})
    try:
        if room is not None:
            out = antechamber_recall.recall(q, n=n, windows=False, room=room, sealed_marker=False, **pick)
        else:      # keyless, on a service without require_room_key: shared shelves, no private item
            out = antechamber_recall.recall(q, n=n, windows=False, sealed_marker=False, **pick)
        # v2.2 DATES: the resolved dates ride inside the line text, so every renderer shows them with no
        # change of its own: "...yesterday...  (yesterday = Sunday 7 May 2023)"
        for w in out["winners"]:
            for ln in w.get("lines") or []:
                notes=ln.pop("dates", None)
                if notes:
                    ln["message"]=f'{ln.get("message") or ""}  ({"; ".join(notes)})'
        if antechamber_recall.WIDE and antechamber_recall.is_list_question(q): out["wide"]=True
        if LIVE_CHRONO: out["order"]="chrono"
        for hook in HOOKS["after_recall"]:
            hook(q, out)
        out.update(extras)
        if named is not None: out["filtered"] = {"shelves": named, "since": None}
        return h._send(200,out)
    except Exception as e:
        code, obj = HOOKS["on_error"][0](q, e) if HOOKS["on_error"] else (500, {"error": str(e)[:200]})
        return h._send(code, obj)

_SERVING=False
_STOP_REFRESHER=[None]
REFRESH_ERRORS=set()   # names of public shelves whose latest refresh errored
REFRESHED=set()   # names of public shelves whose index has refreshed without error at least once


def public_ready():
    """True when every installed public adapter's index has had one good refresh (vacuously true with none):
    shelves without an index (service, pgvector) have nothing to refresh and never block it; until then recall could answer empty, so /health must not say ok."""
    return all(s.name in REFRESHED for s in antechamber_recall.PUBLIC_SHELVES if getattr(s, "index", None) is not None)


def _extensions_ready():
    """True when every configured extension has loaded, or (for add-ons) was skipped on failure."""
    return all(
        s in EXTENSIONS_LOADED or (s in EXTENSIONS_FAILED and s not in CORE_EXTENSIONS)
        for s in C.SERVICE_EXTENSIONS
    )


def public_indexing():
    """True when the engine is loaded and configured, and at least one indexed public shelf is still doing its first
    refresh (not yet refreshed and not errored). Reported separately from ok so connect never restarts an indexing engine."""
    return (C.LOADED and bool(antechamber_recall.SHELVES)
            and _extensions_ready()
            and any(s.name not in REFRESHED and s.name not in REFRESH_ERRORS
                    for s in antechamber_recall.PUBLIC_SHELVES if getattr(s, "index", None) is not None))


def _note_round(results):
    for name, r in results.items():
        if isinstance(r, dict) and "skipped" in r:
            continue                  # another process held the index: nothing was refreshed — readiness unchanged
        if isinstance(r, dict) and "error" not in r:
            REFRESHED.add(name)
            REFRESH_ERRORS.discard(name)
        else:
            REFRESHED.discard(name)
            REFRESH_ERRORS.add(name)


def _embedding_health():
    """Whether the vectors are being made: None when no shelf embeds; else {"ok", "error"?, "failed"?, "total"?}."""
    sts, names = [], []
    for s in antechamber_recall.PUBLIC_SHELVES:
        ix = getattr(s, "index", None)
        st = ix.embedding_status() if ix is not None and hasattr(ix, "embedding_status") else None
        if st is not None:
            sts.append(st)
            names.append(s.name)
    if not sts:
        return None
    bad = [st for st in sts if not st["ok"]]
    part = [st for st in sts if st["ok"] and st.get("failed")]
    out = {"ok": not bad}
    if bad:
        out["error"] = bad[0]["error"]
        out["failed_shelves"] = [n for n, st in zip(names, sts) if not st["ok"]]
        out["shelves"] = len(sts)
        nw = [n for n, st in zip(names, sts) if not st["ok"] and st.get("words_fallback") is False]
        if nw:
            out["no_words_shelves"] = nw      # failed shelves with no word search to fall back on
    if part:
        f, t = sum(st["failed"] for st in part), sum(st["total"] for st in part)
        out["failed"], out["total"] = f, t
        if not bad:
            out["error"] = f"{f} of {t} items could not be embedded"
    return out


def route_health(h, qs):
    indexing = public_indexing()
    d={"ok":C.LOADED and bool(antechamber_recall.SHELVES) and public_ready() and _extensions_ready(),
       "indexing":indexing,
       "config":C.PATH if C.LOADED else "MISSING"}
    emb = _embedding_health()
    if emb is not None:
        d["embedding"] = emb
    for hook in HOOKS["health_extra"]:
        d.update(hook())
    return h._send(200,d)

def route_reload_stores(h):
    """POST /antechamber/stores/reload: local owner-only reload of engine.toml and public store indexes."""
    if remote_access.is_remote_request(h):
        return h._send(404, {"error": "not found"})
    cred = rooms._bearer(h)
    try:
        ok = isinstance(cred, str) and bool(cred) and rooms.default().is_owner(cred)
    except (OSError, ValueError):
        ok = False
    if not ok:
        return h._send(403, {"error": "owner credential required"})
    try:
        shelves = reload_stores()
    except Exception as e:
        return h._send(500, {"error": str(e)[:200]})
    return h._send(200, {"ok": True, "shelves": shelves})


add_get("/antechamber/recall", route_recall)
add_get("/health", route_health)
add_post("/antechamber/stores/reload", route_reload_stores)
rooms.register(sys.modules[__name__])   # owner-only room management (local requests only)

# "Local" is decided by the socket's peer address AND the absence of any forwarding or tunnel header: a request from
# another computer or through a local proxy/tunnel is never local, whatever its Host header says (a tunnel can rewrite
# Host to localhost). A local peer must still name a local host (and, from a browser, a local origin), so a page on
# another site cannot reach this service through DNS rebinding; the Host check can only refuse, never make a request
# local. [service] allowed_hosts adds local names (for example a hosts-file alias for 127.0.0.1). Do not point a tunnel
# at the local port; tunnels get their own remote port in a later version.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
FORWARDING_HEADERS = remote_access.FORWARDING_HEADERS
has_forwarding_header = remote_access.has_forwarding_header
loopback_peer = remote_access.loopback_peer
is_remote_request = remote_access.is_remote_request
_HOST_LABEL_RE = re.compile(r"^[a-z0-9.-]+$")


class MalformedHost(ValueError):
    """A Host header that cannot be parsed (unclosed bracket, bad port, whitespace, duplicate Host, etc.)."""


def _header_values(hdrs, name):
    if not hdrs:
        return []
    get_all = getattr(hdrs, "get_all", None)
    if callable(get_all):
        return list(get_all(name) or ())
    low = name.lower()
    items = hdrs.items() if hasattr(hdrs, "items") else ()
    return [v for k, v in items if str(k).lower() == low and v is not None]


def parse_host(hdrs):
    """The request's normalized host name (port removed, lowercased), or "" when no Host header was sent.
    Raises MalformedHost on duplicate, empty, unclosed-bracket, bad-port or otherwise malformed Host headers."""
    values = _header_values(hdrs, "Host")
    if not values:
        return ""
    if len(values) > 1:
        raise MalformedHost("multiple Host headers")
    raw = str(values[0]).strip()
    if not raw:
        raise MalformedHost("empty Host header")
    if any(ord(c) <= 0x20 or ord(c) >= 0x7F or c in "/?#@\\" for c in raw):
        raise MalformedHost("invalid character in Host header")
    host = raw.lower()
    if host.startswith("["):
        end = host.find("]")
        if end < 0:
            raise MalformedHost("unclosed IPv6 bracket in Host header")
        literal, rest = host[1:end], host[end + 1:]
        try:
            ipaddress.IPv6Address(literal)
        except ValueError:
            raise MalformedHost("invalid IPv6 literal in Host header") from None
        if rest:
            if not rest.startswith(":"):
                raise MalformedHost("trailing characters after IPv6 literal in Host header")
            port = rest[1:]
            if not port or not port.isascii() or not port.isdigit() or not (1 <= int(port) <= 65535):
                raise MalformedHost("invalid port in Host header")
        return host[:end + 1]
    if "[" in host or "]" in host:
        raise MalformedHost("unexpected bracket in Host header")
    if host.count(":") > 1:
        raise MalformedHost("unexpected colons in Host header")
    if ":" in host:
        name, port = host.rsplit(":", 1)
        if not name or not port or not port.isascii() or not port.isdigit() or not (1 <= int(port) <= 65535):
            raise MalformedHost("invalid port in Host header")
    else:
        name = host
    if not _HOST_LABEL_RE.fullmatch(name) or name.startswith(".") or ".." in name:
        raise MalformedHost("invalid hostname in Host header")
    return name


def local_request(h):
    h.remote_identity = None                     # set only by remote_access.admit, for a verified Access request
    hdrs = getattr(h, "headers", None) or {}     # a real request always has headers; in-process callers may not
    try:
        name = parse_host(hdrs)
    except MalformedHost:
        return False
    if remote_access.is_remote(h):               # the opt-in remote door: /mcp only, Access JWT and a room key
        return remote_access.admit(h, urllib.parse.urlparse(getattr(h, "path", "") or "").path, getattr(h, "command", ""))
    if not loopback_peer(h) or has_forwarding_header(h):   # another computer or a proxy/tunnel: never local
        return False
    allowed = LOCAL_HOSTS | {str(x).lower() for x in (C.get("service", "allowed_hosts", []) or [])}
    if name and name not in allowed:             # no Host at all (HTTP/1.0 tools) cannot be a browser's rebinding request
        return False
    origin = (hdrs.get("Origin") or "").strip().lower()
    if origin and origin != "null":
        try:
            o = urllib.parse.urlparse(origin).hostname or ""
        except ValueError:
            return False
        if o not in allowed and f"[{o}]" not in allowed:
            return False
    return True


class H(BaseHTTPRequestHandler):
    remote_identity = None
    def log_message(self,*a): pass
    def _check_access(self):
        try:
            parse_host(getattr(self, "headers", None))
        except MalformedHost:
            self._send(400, {"error": "malformed Host header"})
            return False
        if not local_request(self):
            import rooms_ui
            if rooms_ui.is_hidden_path(urllib.parse.urlparse(getattr(self, "path", "") or "").path):
                self._send(404, {"error": "not found"})
            else:
                self._send(403, {"error": "not a local request"})
            return False
        return True
    def do_POST(self):
        if not self._check_access(): return
        fn=POST_ROUTES.get(urllib.parse.urlparse(self.path).path)
        if fn is None: return self._send(404,{"error":"not found"})
        return fn(self)
    def do_GET(self):
        if not self._check_access(): return
        u=urllib.parse.urlparse(self.path); qs=urllib.parse.parse_qs(u.query)
        fn=GET_ROUTES.get(u.path)
        if fn is None: return self._send(404,{"error":"not found"})
        return fn(self, qs)
    def _other(self):
        fn=VERB_ROUTES.get((self.command, urllib.parse.urlparse(self.path).path))
        if fn is None: return self.send_error(501, "Unsupported method (%r)" % self.command)
        if not self._check_access(): return
        return fn(self)
    do_PUT = do_DELETE = do_PATCH = _other
    def _send(self,code,obj):
        b=json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def _send_bytes(self, code, body, content_type, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or ()):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)


def _resolve_extension_paths(paths, config_dir=None):
    """Validate [service] extension_paths: every entry must resolve strictly inside the engine's config folder.
    Raises ValueError on any path outside that folder (including symlinks pointing outside)."""
    if not paths:
        return []
    if not isinstance(paths, (list, tuple)):
        raise ValueError("service.extension_paths must be a list of folders")
    base = os.path.realpath(C.DIR if config_dir is None else config_dir)
    resolved = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"invalid extension path: {raw!r}")
        expanded = os.path.expanduser(raw.strip())
        candidate = expanded if os.path.isabs(expanded) else os.path.join(base, expanded)
        real = os.path.realpath(candidate)
        try:
            inside = os.path.commonpath([base, real]) == base and real != base
        except ValueError:
            inside = False
        if not inside:
            raise ValueError(f"extension path must be inside the engine's config folder ({base}): {raw}")
        resolved.append(real)
    return resolved


def load_extensions(specs=None, extension_paths=None, config_dir=None):
    """Call each configured "module:fn" with this service. An add-on that fails to load (import error or its
    register raising, including SystemExit) is skipped with one log line and any partial routes/hooks rolled back,
    so the engine keeps serving /mcp and the add-on's route answers 404."""
    import importlib
    specs = C.SERVICE_EXTENSIONS if specs is None else specs
    paths = C.SERVICE_EXTENSION_PATHS if extension_paths is None else extension_paths
    checked = _resolve_extension_paths(paths, config_dir=config_dir)
    if specs:
        antechamber_recall._import_root()
    for p in checked:
        if p not in sys.path:
            sys.path.append(p)
    for spec in specs:
        if spec in EXTENSIONS_LOADED:
            continue
        mod, _, fn = spec.partition(":")
        saved_get = dict(GET_ROUTES)
        saved_post = dict(POST_ROUTES)
        saved_verb = dict(VERB_ROUTES)
        saved_hooks = {k: list(v) for k, v in HOOKS.items()}
        try:
            getattr(importlib.import_module(mod), fn or "register")(sys.modules[__name__])
        except (Exception, SystemExit) as e:
            GET_ROUTES.clear(); GET_ROUTES.update(saved_get)
            POST_ROUTES.clear(); POST_ROUTES.update(saved_post)
            VERB_ROUTES.clear(); VERB_ROUTES.update(saved_verb)
            for k, v in saved_hooks.items():
                HOOKS[k][:] = v
            if spec in CORE_EXTENSIONS:
                raise
            why = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            EXTENSIONS_FAILED[spec] = why
            print(f"antechamber: skipped add-on {spec} ({why})", file=sys.stderr, flush=True)
            continue
        EXTENSIONS_FAILED.pop(spec, None)
        EXTENSIONS_LOADED.append(spec)


load_extensions()


def start_refresher(minutes=None):
    """Refresh the public adapters' local indexes now and every [index] refresh_minutes (default 15) in a
    background thread, never inside a recall. /health reports ok only after each public index has refreshed once. Returns stop(), or None when no public adapter is installed."""
    if callable(_STOP_REFRESHER[0]):
        _STOP_REFRESHER[0]()
    _STOP_REFRESHER[0] = None
    shelves = list(antechamber_recall.PUBLIC_SHELVES)
    if not shelves:
        return None
    import adapters
    _STOP_REFRESHER[0] = adapters.start_refresher(shelves, C.INDEX_REFRESH_MINUTES if minutes is None else minutes, on_round=_note_round)
    return _STOP_REFRESHER[0]


def reload_stores(refresh=True):
    """Reload settings from config.PATH, swap in the configured public shelves, refresh their indexes once,
    and restart the background refresher when serving."""
    was_running = callable(_STOP_REFRESHER[0])
    if was_running:
        _STOP_REFRESHER[0]()
    _STOP_REFRESHER[0] = None
    try:
        C.reload()
        antechamber_recall.load_configured()
        REFRESHED.clear()
        REFRESH_ERRORS.clear()
        if refresh and antechamber_recall.PUBLIC_SHELVES:
            import adapters
            _note_round(adapters.refresh_all(antechamber_recall.PUBLIC_SHELVES))
    finally:
        if was_running or _SERVING:
            start_refresher()
    return sorted(antechamber_recall.SHELVES)


def make_server(port=None):
    return ThreadingHTTPServer(("127.0.0.1",port or C.SERVICE_PORT),H)


if __name__=="__main__":
    _SERVING = True
    print(f"local recall service on 127.0.0.1:{C.SERVICE_PORT} (config {C.PATH if C.LOADED else 'MISSING'})",flush=True)
    start_refresher()
    make_server().serve_forever()
