# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The plugin's connector into the one engine: `antechamber-mcp` (MCP over stdio, forwarded) and `antechamber-hook`.

`antechamber-mcp` never runs an engine of its own. It works out the app (ANTECHAMBER_APP, set by the plugin's server
entry, else the variables the app itself sets) and the setup (CLAUDE_CONFIG_DIR / CODEX_HOME, or the app's default
folder), reads that setup's room key and badges from the keychain (the names `antechamber connect` wrote, or the key
file connect was told to use), and forwards each MCP message from stdin to the engine's HTTP /mcp with the room key
and the session's badge. If the engine on this computer does not answer, it starts the installed user service
(launchd or systemd) and waits briefly. With no room key for this setup it exposes one tool that says how to connect.

Which badge: a setup with one agent uses it; with several, the agent named by ANTECHAMBER_AGENT (a name or an id,
looked up only among this setup's badges); otherwise no badge, which reaches shared shelves only, and it says so once.

The same badge goes on every call; the connector keeps no claim state of its own, and the engine's read rule alone
decides what a badge may read. `antechamber-hook claim` (SessionStart) claims the app's session id in the engine with
that badge; when the engine is down it starts the service and waits briefly. Its result, a refusal included, is logged
on this computer only and never shown to the model. `antechamber-hook recall` (UserPromptSubmit) sends the prompt to
the engine's recall with the room key and that badge and returns the matches as extra context; 3 seconds at most for
the whole hook, and any failure lets the prompt go on without it.
ANTECHAMBER_AUTO_RECALL=0 turns recall off.

The keychain, HTTP, service manager and clock are passed in, so the tests never touch the real ones."""
import json
import os
import sys
import threading
import time
import urllib.parse

from cli_cmd import run_command
import connect as K

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
HOOK_SECONDS = 3.0         # the whole recall hook, keychain included
PROMPT_CAP = 2000
RECALL_LIMIT = 5
STDIN_CAP = 1_000_000
FORWARD_SECONDS = 120.0    # one forwarded MCP message
SCRIPTORIUM_STATUS_TOOL = {
    "name": "scriptorium_status",
    "description": "Scriptorium is not added to the Antechamber engine yet. Call this to see how to add it.",
    "inputSchema": {"type": "object", "properties": {}},
}
APPS = ("claude-code", "codex", "antigravity")
CLAIM_WAIT = 5.0           # how long the claim hook waits for a service it started
START_WAIT = 10.0          # seconds to wait for the engine after starting its service
CLAIM_SECONDS = 8.0        # the whole claim hook, starting the service included
STATUS_TOOL = {"name": "antechamber_status",
               "description": "Antechamber is not connected in this app yet. Call this to see how to connect it.",
               "inputSchema": {"type": "object", "properties": {}}}
ROUTES = {"": "/mcp", "antechamber": "/mcp", "scriptorium": "/mcp/scriptorium"}


def parse_route(argv=None, environ=None, hint=None):
    """The requested route name ('' for default /mcp, or 'scriptorium').
    Precedence: explicit hint > --route in argv > ANTECHAMBER_ROUTE in environ."""
    if hint is not None:
        return str(hint).strip()
    if argv:
        args = list(argv)
        for i, arg in enumerate(args):
            if arg == "--route":
                return str(args[i + 1]).strip() if i + 1 < len(args) else "__missing__"
            if arg.startswith("--route="):
                return arg.split("=", 1)[1].strip()
    if environ is not None:
        return str(environ.get("ANTECHAMBER_ROUTE") or "").strip()
    return ""


def scriptorium_connect_command(app, ext_dir=None):
    ext = str(ext_dir or "").strip()
    if ext:
        return run_command(["connect", app, "--plugin", "scriptorium", "--extension-dir", ext])
    return run_command(["connect", app, "--plugin", "scriptorium"]) + " --extension-dir <dir>"


def scriptorium_missing_message(app, ext_dir=None, connected=True):
    cmd = scriptorium_connect_command(app, ext_dir)
    if connected:
        return f"The Scriptorium add-on is not installed in the Antechamber engine yet. Run once in a terminal: {cmd}"
    return f"Scriptorium is not connected in this app yet. Run once in a terminal: {cmd}"


def down_message(app):
    return f"The Antechamber engine on this computer isn't answering. Run once in a terminal: {run_command(['connect', app])}"


def disconnected_message(app):
    return f"This app was disconnected from Antechamber. Run once in a terminal: {run_command(['connect', app])}"


def not_connected(app):
    return f"Antechamber is not connected in this app yet. Run once in a terminal: {run_command(['connect', app])}"


def detect_app(environ, hint=None):
    """The app that started this process: `hint` (the hook's explicit --app) first; else ANTECHAMBER_APP (set by the
    plugin's server entry); else a variable only that app sets (CLAUDECODE, CLAUDE_CODE_ENTRYPOINT / CODEX_THREAD_ID,
    CODEX_SESSION_ID), which a child process may inherit from the other app; else a config folder variable
    (CLAUDE_CONFIG_DIR / CODEX_HOME), which a person may have set for both apps."""
    if hint in APPS:
        return hint
    given = str(environ.get("ANTECHAMBER_APP") or "").strip()
    if given in APPS:
        return given
    if environ.get("CLAUDECODE") or environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude-code"
    if environ.get("CODEX_THREAD_ID") or environ.get("CODEX_SESSION_ID"):
        return "codex"
    if environ.get("CLAUDE_CONFIG_DIR"):
        return "claude-code"
    if environ.get("CODEX_HOME"):
        return "codex"
    return None


def choose_agent(stored, wanted=None):
    """(agent id or None, note or None). `stored` is the setup's keychain record ({"badges": {agent id: badge},
    "agents": {agent id: name}}; a record from before engine-issued ids keys its badges by name). A setup with one
    badge always uses it; ANTECHAMBER_AGENT chooses only when there are several."""
    badges = (stored or {}).get("badges") or {}
    agents = (stored or {}).get("agents") or {}
    wanted = str(wanted or "").strip()
    if not badges:
        return None, "This app's key carries no agent, so Antechamber reads shared shelves only."
    if len(badges) == 1:
        return next(iter(badges)), None
    if wanted:
        if wanted in badges:
            return wanted, None
        ids = [i for i, n in agents.items() if n == wanted and i in badges]
        if len(ids) == 1:
            return ids[0], None
        why = "is the name of several agents here" if ids else "is not an agent in this app's key"
        return None, (f'ANTECHAMBER_AGENT "{wanted}" {why}, so Antechamber reads shared shelves only. '
                      "Set it to one agent's id.")
    names = ", ".join(sorted(agents.get(i, i) for i in badges))
    return None, (f"This app's key carries several agents ({names}). Set ANTECHAMBER_AGENT to one of them; until "
                  "then Antechamber reads shared shelves only.")


def choose_badge(stored, wanted=None):
    """(badge or None, note or None): the badge of choose_agent's pick."""
    agent, note = choose_agent(stored, wanted)
    return (((stored or {}).get("badges") or {}).get(agent) if agent else None), note


class Connection:
    """This setup's way into the engine: app, setup, engine address, room key and badge (or why there is none)."""

    def __init__(self, app, setup=None, url=None, key=None, badge=None, note=None, problem=None, local=True,
                 agent=None, badges=None, route="", path="/mcp", ext_dir=""):
        self.app, self.setup, self.url, self.key, self.badge = app, setup, url, key, badge
        self.note, self.problem, self.local = note, problem, local
        self.agent, self.badges = agent, dict(badges or {})
        self.route, self.path, self.ext_dir = route, path, ext_dir

    def headers(self, badge=False):
        """The engine headers; `badge` overrides this process's badge (None sends none)."""
        badge = self.badge if badge is False else badge
        h = {"Authorization": f"Bearer {self.key}"}
        if badge:
            h["X-Antechamber-Badge"] = badge
        return h


def _state(paths):
    try:
        with open(paths.state, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def resolve(environ=None, home=None, keys=None, app=None, route=None):
    """The Connection for this process (`app`: a hint, see detect_app). Never raises: a missing key or keychain gives a Connection with `problem`."""
    environ = os.environ if environ is None else environ
    home = home or os.path.expanduser("~")
    raw_route = parse_route(environ=environ, hint=route)
    canon_route = "" if raw_route in ("", "antechamber") else raw_route
    ext_dir = str(environ.get("SCRIPTORIUM_EXTENSION_DIR") or "").strip()
    app = detect_app(environ, app)
    if canon_route not in ROUTES:
        shown = "(missing)" if raw_route == "__missing__" else repr(raw_route)
        return Connection(app or "claude-code", problem=f"Unknown route {shown}. Use --route scriptorium or omit --route.")
    path = ROUTES[canon_route]
    if app is None:
        return Connection("claude-code", problem=(
            "Antechamber can't tell which app started it. Set ANTECHAMBER_APP to claude-code, codex, or antigravity."),
            route=canon_route, path=path, ext_dir=ext_dir)
    paths = K.Paths(home)
    state = _state(paths)
    setup = K.resolve_setup(app, environ, home)
    if keys is None:
        kf = state.get("key_file")
        keys = K.KeyFile(kf) if kf else K.Keychain()
    names = [K.key_name(app, setup.id)] + ([f"room:{app}"] if setup.default else [])   # the old name, read only
    raw = None
    try:
        for name in names:
            raw = keys.get(name)
            if raw:
                break
    except K.Stop as e:
        return Connection(app, setup, problem=f"Antechamber can't read this app's key. {e}",
                          route=canon_route, path=path, ext_dir=ext_dir)
    try:
        stored = json.loads(raw) if raw else None
    except ValueError:
        stored = None
    if not isinstance(stored, dict) or not stored.get("key"):
        problem = (scriptorium_missing_message(app, ext_dir, connected=False)
                   if canon_route == "scriptorium" else not_connected(app))
        return Connection(app, setup, problem=problem, route=canon_route, path=path, ext_dir=ext_dir)
    url = str(stored.get("engine") or "").rstrip("/")
    if not url or not K._safe_address(url):
        url = f"http://127.0.0.1:{int(state.get('port') or K.DEFAULT_PORT)}"
    badges = stored.get("badges") if isinstance(stored.get("badges"), dict) else {}
    agent, note = choose_agent(stored, environ.get("ANTECHAMBER_AGENT"))
    return Connection(app, setup, url, stored["key"], badges.get(agent) if agent else None, note,
                      local=K._loopback(url), agent=agent, badges=badges,
                      route=canon_route, path=path, ext_dir=ext_dir)


# ---------------------------------------------------------------- the engine's service
def _service(home, run=None, system=None, uid=None):
    paths, system = K.Paths(home), system or sys.platform
    run = run or (lambda cmd: K._real_run(cmd, timeout=10))
    if system == "darwin":
        uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
        return paths, K.Launchd(paths, run, uid), run, system, uid
    if system.startswith("linux"):
        return paths, K.Systemd(paths, run), run, system, uid
    return paths, None, run, system, uid


def _rewrite_if_stale(svc, paths, log=None):
    """Rewrite and restart `svc` only when its program is missing or its installed engine version is older than ours.
    A newer or equal-version engine whose program exists is left alone (logging once when this plugin is older).
    Returns True when rewritten, False when unchanged, or None when rewriting/restarting failed."""
    status, installed_ver = K.service_status(svc, paths)
    if status == "newer":
        if log is not None:
            log(f"the installed engine ({installed_ver}) is newer than this plugin ({K.package_version()}); "
                "leaving the engine as it is.")
        return False
    if status != "rewrite":
        return False
    try:
        svc.install(*K.service_program(paths))
    except K.Stop:
        return None
    return True


def start_service(home, run=None, system=None, uid=None, log=None):
    """Starts the installed user service, rewriting it first only if its program is missing or its version is older.
    False when none is installed here (nothing is run then)."""
    paths, svc, run, system, uid = _service(home, run, system, uid)
    if svc is None or not svc.installed():
        return False
    rewrote = _rewrite_if_stale(svc, paths, log=log)
    if rewrote is not False:
        return bool(rewrote)
    if system == "darwin":
        if run(["launchctl", "kickstart", f"gui/{uid}/{K.LABEL}"]):          # not loaded: load it
            run(["launchctl", "bootstrap", f"gui/{uid}", svc.file])
        return True
    if system.startswith("linux"):
        run(["systemctl", "--user", "start", K.UNIT])
        return True
    return False


def healthy(http, url, timeout=2):
    status, body = http.get(url + "/health", timeout=timeout)
    return status == 200 and isinstance(body, dict) and (body.get("ok") is True or body.get("indexing") is True)


def ensure_engine(conn, http, home, run=None, system=None, sleep=time.sleep, wait=START_WAIT, log=None):
    """True once the engine answers. Rewrites and restarts a local service only when its program is missing or its
    version is older than ours (never downgrades), or starts the local service once when it is down; never waits past `wait`."""
    if conn.local:
        paths, svc, _, _, _ = _service(home, run, system)
        if svc is not None and svc.installed():
            rewrote = _rewrite_if_stale(svc, paths, log=log)
            if rewrote is True:
                if healthy(http, conn.url, timeout=1):
                    return True
                for _ in range(max(1, int(wait / 0.5))):
                    sleep(0.5)
                    if healthy(http, conn.url, timeout=1):
                        return True
                return False
            if rewrote is None:
                return False
    if healthy(http, conn.url):
        return True
    if not conn.local or not start_service(home, run, system):
        return False
    for _ in range(max(1, int(wait / 0.5))):
        sleep(0.5)
        if healthy(http, conn.url, timeout=1):
            return True
    return False


# ---------------------------------------------------------------- MCP over stdio
def _ids(msg):
    """The request messages (with an id) in one line's body."""
    items = msg if isinstance(msg, list) else [msg]
    return [m for m in items if isinstance(m, dict) and m.get("id") is not None]


def _say(m, text):
    """The answer to one request when the engine can't give it: a tool answer for a tool call, an error otherwise."""
    if m.get("method") == "tools/call":
        return {"jsonrpc": "2.0", "id": m["id"], "result": {"content": [{"type": "text", "text": text}],
                                                            "isError": True}}
    return {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32603, "message": text}}


def offline_answer(msg, text, tool=None, server_name="antechamber"):
    """The whole MCP surface when this setup is not connected: one tool, and every call to it says `text`."""
    if not isinstance(msg, dict) or msg.get("id") is None:
        return None
    rid, method, params = msg["id"], msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0], "capabilities": {"tools": {}},
            "serverInfo": {"name": server_name, "version": "1.0.0"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": [tool or STATUS_TOOL]}}
    if method == "tools/call":
        return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}]}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}


class Forwarder:
    def __init__(self, conn, http, home, run=None, system=None, sleep=time.sleep, log=None, older_logged=None):
        self.conn, self.http, self.home = conn, http, home
        self.run, self.system, self.sleep = run, system, sleep
        self.log = log or (lambda s: print(f"antechamber: {s}", file=sys.stderr, flush=True))
        self._logged_missing = False
        self._older_logged = [False] if older_logged is None else older_logged

    def _log_older(self, text):
        if not self._older_logged[0]:
            self._older_logged[0] = True
            self.log(text)

    def _post(self, msg):
        return self.http.post(self.conn.url + self.conn.path, msg, timeout=FORWARD_SECONDS, headers=self.conn.headers())

    def _offline(self, msg, text):
        tool = SCRIPTORIUM_STATUS_TOOL if self.conn.route == "scriptorium" else STATUS_TOOL
        name = "scriptorium" if self.conn.route == "scriptorium" else "antechamber"
        if isinstance(msg, list):
            return [a for a in (offline_answer(m, text, tool=tool, server_name=name) for m in msg) if a is not None] or None
        return offline_answer(msg, text, tool=tool, server_name=name)

    def handle_line(self, line):
        """One stdin line -> the answer to write (a dict or list), or None."""
        try:
            msg = json.loads(line)
        except ValueError:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if self.conn.problem:
            return self._offline(msg, self.conn.problem)
        status, body = self._post(msg)
        if status is None:           # nothing answered: start the service once, then try again
            if ensure_engine(self.conn, self.http, self.home, self.run, self.system, self.sleep, log=self._log_older):
                status, body = self._post(msg)
        if status == 200 and body is not None:
            return body
        if status == 202 or (status == 200 and body is None):
            return None
        app = self.conn.app
        if status == 404 and self.conn.route == "scriptorium":
            text = scriptorium_missing_message(app, self.conn.ext_dir, connected=True)
            if not self._logged_missing:
                self.log(text)
                self._logged_missing = True
            return self._offline(msg, text)
        if status == 401:
            text = (f"This app was disconnected from Antechamber. Run once in a terminal: "
                    f"{scriptorium_connect_command(app, self.conn.ext_dir)}"
                    if self.conn.route == "scriptorium" and self.conn.ext_dir else disconnected_message(app))
        elif status is None:
            text = down_message(app)
        else:
            text = f"The Antechamber engine answered {status}."
        self.log(text)
        answers = [_say(m, text) for m in _ids(msg)]
        if not answers:
            return None
        return answers if isinstance(msg, list) else answers[0]

    def serve(self, stdin=None, stdout=None):
        stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
        for line in stdin:
            if not line.strip():
                continue
            try:
                answer = self.handle_line(line)
            except Exception as e:          # one bad message never ends the session
                self.log(f"{type(e).__name__}: {e}")
                answer = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "internal error"}}
            if answer is not None:
                stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
                stdout.flush()


def main(environ=None, home=None, keys=None, http=None, run=None, system=None, sleep=time.sleep,
         stdin=None, stdout=None, stderr=None, argv=None, route=None):
    """`antechamber-mcp`. The first log line says plainly when this app is not connected."""
    stderr = stderr or sys.stderr
    home = home or os.path.expanduser("~")
    eff_env = os.environ if environ is None else environ
    eff_route = parse_route(argv=argv, environ=eff_env, hint=route)
    conn = resolve(eff_env, home, keys, route=eff_route)
    log = lambda s: print(f"antechamber: {s}", file=stderr, flush=True)
    http = http or K.Http()
    older_logged = [False]
    def log_older(s):
        if not older_logged[0]:
            older_logged[0] = True
            log(s)
    if conn.problem:
        log(conn.problem)
    else:
        route_note = f", {conn.route}" if conn.route else ""
        log(f"forwarding to the engine at {conn.url} ({K.app_label(conn.app)}{route_note})")
        if conn.note:
            log(conn.note)
        if not ensure_engine(conn, http, home, run, system, sleep, log=log_older):
            log(down_message(conn.app))
    Forwarder(conn, http, home, run, system, sleep, log, older_logged=older_logged).serve(stdin, stdout)


# ---------------------------------------------------------------- hooks
def _hook_log(home, text):
    """One line in this computer's hook log (never a key or a badge)."""
    try:
        d = K.Paths(home).logs
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "hooks.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {text}\n")
    except OSError:
        pass


def _left(deadline, margin=0.3):
    return max(0.05, deadline - time.monotonic() - margin)


def _send_claim(conn, http, home, sid, deadline):
    """One claim request with this setup's badge; returns the HTTP status (None: no answer). Only logged."""
    status, body = http.post(conn.url + "/antechamber/rooms/claim", {"session": sid, "setup": conn.setup.id},
                             timeout=_left(deadline), headers=conn.headers())
    if status != 200:
        why = (body or {}).get("error") if isinstance(body, dict) else None
        _hook_log(home, f"claim of session {sid} not accepted ({status or 'no answer'}"
                        f"{': ' + str(why) if why else ''})")
    return status


def _is_antigravity_turn_start(event):
    """True when an Antigravity PreInvocation payload is the first model call of a turn (invocationNum == 0)."""
    if not isinstance(event, dict):
        return False
    ev_name = event.get("hookEventName")
    if ev_name and ev_name != "PreInvocation":
        return False
    inv = event.get("invocationNum")
    return type(inv) is int and inv == 0


def _recall_output(app, event, text):
    """Hook stdout object for one recall result: strict PreInvocation injectSteps for Antigravity,
    hookSpecificOutput for Claude Code and Codex."""
    if app == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": (event or {}).get("hook_event_name") or "UserPromptSubmit",
                                   "additionalContext": text}}


def claim(event, conn, http, home, run=None, system=None, sleep=time.sleep, deadline=None):
    """SessionStart: claims the session in the engine with the badge the setup rules choose. Prints nothing and keeps
    no state here; the result only goes to the hook log. The engine alone decides what a badge may read. With the
    engine down it starts the service, waits briefly and tries once more."""
    deadline = deadline or time.monotonic() + CLAIM_SECONDS
    if conn.app == "antigravity":
        ev_name = (event or {}).get("hookEventName")
        if ev_name and ev_name != "SessionStart":
            return
        sid = str((event or {}).get("conversationId") or "").strip()
    else:
        sid = str((event or {}).get("session_id") or "").strip()
    if conn.problem or not sid:
        return
    if not conn.badge:
        _hook_log(home, f"claim skipped for session {sid}: no badge. {conn.note or ''}".strip())
        return
    status = _send_claim(conn, http, home, sid, deadline)
    if status is None:
        wait = min(CLAIM_WAIT, _left(deadline, 1.0))
        if ensure_engine(conn, http, home, run, system, sleep, wait=wait,
                         log=lambda s: _hook_log(home, s)) and time.monotonic() < deadline:
            _send_claim(conn, http, home, sid, deadline)


def recall_context(event, conn, http, home, deadline=None):
    """UserPromptSubmit / PreInvocation: the extra context for this prompt, or None. Never raises."""
    deadline = deadline or time.monotonic() + HOOK_SECONDS
    if conn.app == "antigravity":
        if not _is_antigravity_turn_start(event):
            return None
        prompt = str((event or {}).get("lastUserInput") or "").strip()[:PROMPT_CAP]
    else:
        prompt = str((event or {}).get("prompt") or "").strip()[:PROMPT_CAP]
    if conn.problem or not prompt:
        return None
    q = urllib.parse.urlencode({"q": prompt, "limit": RECALL_LIMIT})
    status, body = http.get(f"{conn.url}/antechamber/recall?{q}", timeout=_left(deadline), headers=conn.headers())
    if status != 200 or not isinstance(body, dict):
        _hook_log(home, f"recall gave nothing ({status or 'no answer'})")
        return None
    if not body.get("winners"):
        return None
    return "Antechamber found these in your own notes for this message (use them only if they help):\n\n" \
        + format_winners(body)


def format_winners(out):
    """Winners as numbered plain text, as mcp_http writes them (kept here so a hook never loads the engine)."""
    parts = []
    for i, w in enumerate(out.get("winners") or [], 1):
        head = " · ".join(str(x) for x in (w.get("date"), w.get("source"), w.get("title"), w.get("section")) if x)
        body = w.get("text") or w.get("snippet") or w.get("summary") or ""
        lines = w.get("lines") or []
        if lines:
            body = "\n".join(f'{">>" if ln.get("hit") else "  "} [{ln.get("sender") or "?"}]: {ln.get("message") or ""}'
                             for ln in lines)
        ref = f'\n[store: {w["store"]} | id: {w["id"]}]' if w.get("store") and w.get("id") else ""
        parts.append(f"{i}. {head or w.get('kind', 'result')}{ref}\n{body}".rstrip())
    return "\n\n".join(parts)


def _read_event(stdin):
    try:
        data = json.loads(stdin.read(STDIN_CAP) or "null")
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def hook(argv=None, environ=None, home=None, keys=None, http=None, stdin=None, stdout=None, run=None, system=None,
         sleep=time.sleep):
    """`antechamber-hook claim|recall [--app APP]`. Always exits 0; recall prints one JSON line or nothing. The whole
    hook, keychain included, is bounded: recall by HOOK_SECONDS, claim by CLAIM_SECONDS."""
    argv = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if environ is None else environ
    home = home or os.path.expanduser("~")
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    what = argv[0] if argv else ""
    app = argv[argv.index("--app") + 1] if "--app" in argv[:-1] else None
    if what == "recall" and str(environ.get("ANTECHAMBER_AUTO_RECALL", "")).strip() == "0":
        return 0
    if what not in ("claim", "recall"):
        print("usage: antechamber-hook claim|recall [--app claude-code|codex|antigravity]", file=sys.stderr)
        return 0
    limit = HOOK_SECONDS if what == "recall" else CLAIM_SECONDS
    deadline = time.monotonic() + limit
    box = {}

    def work():
        try:
            event = _read_event(stdin)
            if what == "recall" and detect_app(environ, app) == "antigravity" and not _is_antigravity_turn_start(event):
                return
            conn = resolve(environ, home, keys, app)
            web = http or K.Http()
            if what == "claim":
                claim(event, conn, web, home, run, system, sleep, deadline)
                return
            text = recall_context(event, conn, web, home, deadline)
            if text:
                box["out"] = _recall_output(conn.app, event, text)
        except Exception as e:            # a hook never stops the app
            _hook_log(home, f"{what} failed: {type(e).__name__}")

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(max(0.0, deadline - time.monotonic()))
    if t.is_alive():
        _hook_log(home, f"{what} gave up after {limit:g} s")
        return 0
    if box.get("out"):
        stdout.write(json.dumps(box["out"], ensure_ascii=False) + "\n")
        stdout.flush()
    return 0
