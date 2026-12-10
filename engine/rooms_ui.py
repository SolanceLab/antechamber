# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The local Rooms page and its browser session auth.

Serves the static page (engine/rooms_page/: one HTML, one CSS, one plain JS file) on the local port only
(loopback peer, no forwarding headers; anything else gets 404).

Sign-in flow:
1. `antechamber rooms` calls POST /antechamber/rooms/page/token with the owner credential (Bearer only; never a
   room key or page cookie) and gets a 5-minute single-use page token.
2. The CLI opens http://127.0.0.1:<port>/antechamber/rooms/page#t=<token>.
3. The page reads #t=<token>, clears the fragment from the address bar, and exchanges it once at
   POST /antechamber/rooms/page/session for an HttpOnly, SameSite=Strict, Path=/antechamber/rooms (12 h) session
   cookie plus a paired CSRF header value stored in a <meta name="antechamber-csrf"> tag.
4. Every page API call hits the existing /antechamber/rooms/* owner routes with the cookie and X-Antechamber-CSRF.
   No token or key ever appears in a URL query, a log line or the page HTML.
Standard library only."""
import hashlib
import html as _html
import json
import os
import secrets
import threading
import time

from cli_cmd import run_command
import remote_access
import rooms

CSRF_HEADER = "X-Antechamber-CSRF"
MAX_ENTRIES = 64
_CONNECT_CMD_META = '<meta name="antechamber-connect-command" content="">'
SESSION_PREFIX = "ak_psess_"
TOKEN_PREFIX = "ak_ptok_"
PAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rooms_page")
SESSION_TTL = 12 * 3600       # 12 hours
_ROOMS_CMD_META = '<meta name="antechamber-rooms-command" content="">'
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
       "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
COOKIE_NAME = "antechamber_rooms"
_CSRF_META = '<meta name="antechamber-csrf" content="">'
TOKEN_TTL = 5 * 60            # 5 minutes, single use
_STATUS_CMD_META = '<meta name="antechamber-status-command" content="">'


def _hash(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def is_page_path(path):
    """True for /antechamber/rooms/page and everything under /antechamber/rooms/page/."""
    return path == "/antechamber/rooms/page" or path.startswith("/antechamber/rooms/page/")


def is_hidden_path(path):
    """Paths a non-local request is told do not exist: the page, and the reader's routes."""
    return is_page_path(path) or path.startswith("/antechamber/rooms/reader/")


class PageSession:
    """Verified local Rooms page session, bound to the registry's owner hash.
    Only PageAuth.verify_cookie() makes one."""
    __slots__ = ("owner_hash",)

    def __init__(self, owner_hash):
        self.owner_hash = owner_hash


class PageAuth:
    """In-memory one-time page tokens (5 min) and browser sessions (12 h). Only hashes of secrets are kept."""

    def __init__(self, clock=time.time):
        self._lock = threading.Lock()
        self._tokens = {}     # hash(token) -> {owner_hash, expires}
        self._sessions = {}   # hash(cookie) -> {owner_hash, csrf, expires}
        self.clock = clock

    def clear(self):
        with self._lock:
            self._tokens.clear()
            self._sessions.clear()

    def _prune(self, store, now):
        for k in [k for k, v in store.items() if now >= v["expires"]]:
            del store[k]
        while len(store) >= MAX_ENTRIES:
            oldest = min(store, key=lambda k: store[k]["expires"])
            del store[oldest]

    def mint_token(self, owner_hash):
        """Issue one 5-minute single-use page sign-in token bound to `owner_hash`."""
        if not isinstance(owner_hash, str) or not owner_hash:
            raise ValueError("owner hash required")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._prune(self._tokens, now)
            expires = now + TOKEN_TTL
            self._tokens[_hash(token)] = {"owner_hash": owner_hash, "expires": expires}
        return token, expires

    def exchange_token(self, token, current_owner_hash):
        """Consume `token` once and issue (cookie, csrf) valid for 12 h, or None."""
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or not current_owner_hash:
            return None
        with self._lock:
            now = self.clock()
            entry = self._tokens.pop(_hash(token), None)    # single use: popped even when expired
            self._prune(self._tokens, now)
            if entry is None or now >= entry["expires"]:
                return None
            if not secrets.compare_digest(entry["owner_hash"], current_owner_hash):
                return None
            self._prune(self._sessions, now)
            cookie = SESSION_PREFIX + secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(24)
            self._sessions[_hash(cookie)] = {
                "owner_hash": entry["owner_hash"],
                "csrf": csrf,
                "expires": now + SESSION_TTL,
            }
            return cookie, csrf

    def csrf_for_cookie(self, cookie, current_owner_hash):
        """The CSRF header value paired to a valid, unexpired session cookie, else ''."""
        if not isinstance(cookie, str) or not cookie.startswith(SESSION_PREFIX) or not current_owner_hash:
            return ""
        with self._lock:
            now = self.clock()
            key = _hash(cookie)
            sess = self._sessions.get(key)
            if sess is None:
                return ""
            if now >= sess["expires"]:
                del self._sessions[key]
                return ""
            if not secrets.compare_digest(sess["owner_hash"], current_owner_hash):
                return ""
            return sess["csrf"]

    def verify_cookie(self, cookie, csrf, current_owner_hash):
        """PageSession when `cookie` and `csrf` match a valid, unexpired session for `current_owner_hash`, else None."""
        if (not isinstance(cookie, str) or not cookie.startswith(SESSION_PREFIX)
                or not isinstance(csrf, str) or not csrf or not current_owner_hash):
            return None
        with self._lock:
            now = self.clock()
            key = _hash(cookie)
            sess = self._sessions.get(key)
            if sess is None:
                return None
            if now >= sess["expires"]:
                del self._sessions[key]
                return None
            if not (secrets.compare_digest(csrf, sess["csrf"])
                    and secrets.compare_digest(sess["owner_hash"], current_owner_hash)):
                return None
            return PageSession(sess["owner_hash"])


AUTH = PageAuth()


def _header_values(h, name):
    hdrs = getattr(h, "headers", None) or {}
    get_all = getattr(hdrs, "get_all", None)
    if callable(get_all):
        return [str(v) for v in (get_all(name) or ()) if v is not None]
    low = name.lower()
    items = hdrs.items() if hasattr(hdrs, "items") else ()
    return [str(v) for k, v in items if str(k).lower() == low and v is not None]


def _cookie_value(h, name=COOKIE_NAME):
    found = None
    for raw in _header_values(h, "Cookie"):
        for part in raw.split(";"):
            k, eq, v = part.strip().partition("=")
            if eq and k.strip() == name:
                if found is not None:
                    return ""                 # duplicate session cookie: fail closed
                found = v.strip()
    return found or ""


def _csrf_value(h):
    vals = [v.strip() for v in _header_values(h, CSRF_HEADER) if v.strip()]
    return vals[0] if len(vals) == 1 else ""


def session_owner(h, reg):
    """PageSession for a valid local cookie + CSRF header, or None."""
    if remote_access.is_remote_request(h):
        return None
    cookie = _cookie_value(h)
    csrf = _csrf_value(h)
    if not cookie or not csrf:
        return None
    return AUTH.verify_cookie(cookie, csrf, reg.owner_hash())


def _send_raw(h, code, body, content_type, headers=()):
    send_bytes = getattr(h, "_send_bytes", None)
    if callable(send_bytes):
        return send_bytes(code, body, content_type, headers)
    h.send_response(code)
    h.send_header("Content-Type", content_type)
    h.send_header("Content-Length", str(len(body)))
    for k, v in headers:
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(body)


def _read_page_file(name):
    with open(os.path.join(PAGE_DIR, name), "rb") as f:
        return f.read()


def _serve_html(h, qs, name="index.html"):
    if remote_access.is_remote_request(h):
        return h._send(404, {"error": "not found"})
    try:
        raw = _read_page_file(name).decode("utf-8")
    except OSError:
        return h._send(404, {"error": "not found"})
    csrf = ""
    cookie = _cookie_value(h)
    if cookie:
        try:
            csrf = AUTH.csrf_for_cookie(cookie, rooms.default().owner_hash())
        except (OSError, ValueError):
            csrf = ""
    if csrf:
        raw = raw.replace(_CSRF_META, f'<meta name="antechamber-csrf" content="{csrf}">', 1)
    rooms_cmd = _html.escape(run_command(["rooms"]), quote=True)
    raw = raw.replace(_ROOMS_CMD_META, f'<meta name="antechamber-rooms-command" content="{rooms_cmd}">', 1)
    connect_cmd = _html.escape(run_command(["connect", "claude-code"]), quote=True)
    raw = raw.replace(_CONNECT_CMD_META, f'<meta name="antechamber-connect-command" content="{connect_cmd}">', 1)
    status_cmd = _html.escape(run_command(["engine", "status"]), quote=True)
    raw = raw.replace(_STATUS_CMD_META, f'<meta name="antechamber-status-command" content="{status_cmd}">', 1)
    headers = (
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"),
        ("Content-Security-Policy", CSP),
    )
    _send_raw(h, 200, raw.encode("utf-8"), "text/html; charset=utf-8", headers)


def _serve_asset(name, content_type):
    def route(h, qs):
        if remote_access.is_remote_request(h):
            return h._send(404, {"error": "not found"})
        try:
            data = _read_page_file(name)
        except OSError:
            return h._send(404, {"error": "not found"})
        headers = (
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        )
        _send_raw(h, 200, data, content_type, headers)
    return route


def _mint_token(h):
    """POST /antechamber/rooms/page/token: owner credential (Bearer only, never a page cookie) -> one-time token."""
    if remote_access.is_remote_request(h):
        return h._send(404, {"error": "not found"})
    cred = rooms._bearer(h)
    reg = rooms.default()
    try:
        ok = isinstance(cred, str) and bool(cred) and reg.is_owner(cred)
    except (OSError, ValueError):
        ok = False
    if not ok:
        return h._send(403, {"error": "owner credential required"})
    token, expires = AUTH.mint_token(rooms._hash(cred))
    payload = json.dumps({"token": token, "expires_at": rooms._iso(expires)}).encode("utf-8")
    _send_raw(h, 200, payload, "application/json", (("Cache-Control", "no-store"),))


def _exchange_session(h):
    """POST /antechamber/rooms/page/session: exchange one-time token in JSON body for an HttpOnly session cookie."""
    if remote_access.is_remote_request(h):
        return h._send(404, {"error": "not found"})
    body = rooms._body(h)
    if body is None:
        return h._send(400, {"error": "bad request"})
    token = body.get("token")
    try:
        owner_hash = rooms.default().owner_hash()
    except (OSError, ValueError):
        owner_hash = ""
    got = AUTH.exchange_token(token, owner_hash)
    if got is None:
        return h._send(403, {"error": "invalid or expired token"})
    cookie, csrf = got
    set_cookie = (f"{COOKIE_NAME}={cookie}; HttpOnly; SameSite=Strict; "
                  f"Path=/antechamber/rooms; Max-Age={SESSION_TTL}")
    payload = json.dumps({"ok": True, "csrf": csrf}).encode("utf-8")
    headers = (
        ("Set-Cookie", set_cookie),
        ("Cache-Control", "no-store"),
    )
    _send_raw(h, 200, payload, "application/json", headers)


def register(service):
    service.add_get("/antechamber/rooms/page", _serve_html)
    service.add_get("/antechamber/rooms/page/rooms.css", _serve_asset("rooms.css", "text/css; charset=utf-8"))
    service.add_get("/antechamber/rooms/page/rooms.js", _serve_asset("rooms.js", "application/javascript; charset=utf-8"))
    service.add_post("/antechamber/rooms/page/token", _mint_token)
    service.add_post("/antechamber/rooms/page/session", _exchange_session)
    service.add_get("/antechamber/rooms/page/reader", lambda h, qs: _serve_html(h, qs, "reader.html"))
    service.add_get("/antechamber/rooms/page/reader.js", _serve_asset("reader.js", "application/javascript; charset=utf-8"))
    import reader_ui
    reader_ui.register(service)
