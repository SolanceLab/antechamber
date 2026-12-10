# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The local Rooms page: local-only serving, one-time token sign-in, HttpOnly cookie + CSRF header auth,
`antechamber rooms` CLI, and every page action calling the existing /antechamber/rooms/* owner routes."""
FAKE_PAGE_TOKEN = "fake-" + "x" * 12  # a test stand-in, not a credential
import http.client
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import antechamber_recall as recall
import config as C
import connect
import recall_service
import remote_access
import rooms
import rooms_ui


class Clock:
    def __init__(self, start=1_800_000_000.0):
        self.now = start

    def __call__(self):
        return self.now


def _dispatch(method, path, peer="127.0.0.1", headers=None, body=None, remote_identity=None):
    """Run one request through recall_service.H without opening a socket, capturing status, headers and body."""
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    hdrs = {"Host": "127.0.0.1:8790", "Content-Length": str(len(raw))}
    if headers:
        hdrs.update(headers)
    h = recall_service.H.__new__(recall_service.H)
    h.path = path
    h.command = method.upper()
    h.client_address = (peer, 54321) if peer is not None else None
    h.headers = hdrs
    h.rfile = io.BytesIO(raw)
    h.wfile = io.BytesIO()
    h.remote_identity = remote_identity
    resp = {"status": None, "headers": []}
    h.send_response = lambda code, msg=None: resp.__setitem__("status", code)
    h.send_header = lambda k, v: resp["headers"].append((k, v))
    h.end_headers = lambda: None
    getattr(h, "do_" + method.upper())()
    resp["body"] = h.wfile.getvalue()
    return resp


def _header(resp, name):
    low = name.lower()
    return [v for k, v in resp["headers"] if k.lower() == low]


def _extract_cookie(set_cookie_header):
    return set_cookie_header.split(";", 1)[0].strip()


class RoomsPageCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.rooms_path = self.root / "rooms.json"
        self.clock = Clock()
        self.auth = rooms_ui.PageAuth(clock=self.clock)
        self.enterContext(patch.object(rooms_ui, "AUTH", self.auth))
        self.enterContext(patch.dict(C._d, {"rooms": {"path": str(self.rooms_path)}, "remote": {}}))
        self.reg = rooms.Registry(str(self.rooms_path), clock=self.clock)
        self.enterContext(patch.object(rooms, "default", lambda: rooms.Registry(str(self.rooms_path), clock=self.clock)))
        self.owner = self.reg.create_owner(computer_id="desk", computer_name="Desk Mac")
        self.room = self.reg.enrol(self.owner, "claude-code", "desk", "Desk Mac", agents=["Tamsin", "Sable"])
        self.room_id = self.room["room"]["id"]
        self.room_key = self.room["key"]
        self.badge = next(iter(self.room["badges"].values()))
        self.notebook = self.root / "you.json"
        self.notebook.write_text(json.dumps({"allowed_channels": ["old-desktop", "old-phone"],
                                             "sections": [], "facts": []}),
                                 encoding="utf-8")
        self.fake_shelves = {
            "notes": SimpleNamespace(name="notes", notebook_path=None),
            "user-info": SimpleNamespace(name="user-info", notebook_path=str(self.notebook)),
        }
        self.enterContext(patch.dict(recall.SHELVES, self.fake_shelves, clear=True))

    def _mint_and_exchange(self):
        tok_resp = _dispatch("POST", "/antechamber/rooms/page/token",
                             headers={"Authorization": f"Bearer {self.owner}"}, body={})
        self.assertEqual(tok_resp["status"], 200)
        token = json.loads(tok_resp["body"])["token"]
        sess_resp = _dispatch("POST", "/antechamber/rooms/page/session", body={"token": token})
        self.assertEqual(sess_resp["status"], 200)
        set_cookie = _header(sess_resp, "Set-Cookie")[0]
        csrf = json.loads(sess_resp["body"])["csrf"]
        return token, _extract_cookie(set_cookie), csrf, set_cookie


class LocalOnlyServing(RoomsPageCase):
    def test_page_and_assets_served_only_to_loopback_without_forwarding_headers(self):
        for path, ctype in (
            ("/antechamber/rooms/page", "text/html"),
            ("/antechamber/rooms/page/rooms.css", "text/css"),
            ("/antechamber/rooms/page/rooms.js", "application/javascript"),
        ):
            with self.subTest(path=path):
                ok = _dispatch("GET", path, peer="127.0.0.1")
                self.assertEqual(ok["status"], 200)
                self.assertIn(ctype, _header(ok, "Content-Type")[0])
                ok6 = _dispatch("GET", path, peer="::1", headers={"Host": "[::1]:8790"})
                self.assertEqual(ok6["status"], 200)
                # Non-loopback peers -> 404
                for peer in ("10.0.0.5", "192.168.1.20", "203.0.113.9", "2001:db8::1"):
                    self.assertEqual(_dispatch("GET", path, peer=peer)["status"], 404, (path, peer))
                # Loopback peer carrying ANY forwarding/tunnel header -> 404
                for hdr in ("X-Forwarded-For", "Forwarded", "X-Forwarded-Host", "X-Forwarded-Proto",
                            "X-Real-IP", "CF-Connecting-IP", "CF-Ray", "Cf-Access-Jwt-Assertion", "Via"):
                    r = _dispatch("GET", path, peer="127.0.0.1", headers={hdr: "1.2.3.4"})
                    self.assertEqual(r["status"], 404, (path, hdr))
                # Non-local Host or Origin -> 404
                self.assertEqual(_dispatch("GET", path, headers={"Host": "evil.example"})["status"], 404)
                self.assertEqual(_dispatch("GET", path, headers={"Origin": "https://evil.example"})["status"], 404)

    def test_page_unreachable_through_configured_remote_host(self):
        with patch.dict(C._d, {"remote": {"host": "tunnel.example.com", "access_team": "https://t.example",
                                          "access_aud": "aud"}}):
            r = _dispatch("GET", "/antechamber/rooms/page", peer="127.0.0.1",
                          headers={"Host": "tunnel.example.com", "Cf-Access-Jwt-Assertion": "x.y.z"})
            self.assertEqual(r["status"], 404)

    def test_served_html_never_contains_any_key_or_token(self):
        token, cookie, csrf, _ = self._mint_and_exchange()
        cookie_val = cookie.split("=", 1)[1]
        # Unauthenticated GET: empty CSRF meta tag, zero secrets
        anon = _dispatch("GET", "/antechamber/rooms/page")
        self.assertEqual(anon["status"], 200)
        html_anon = anon["body"].decode("utf-8")
        self.assertIn('<meta name="antechamber-csrf" content="">', html_anon)
        self.assertIn(f'<meta name="antechamber-rooms-command" content="{rooms.run_command(["rooms"])}">', html_anon)
        # Authenticated GET (reload): populates CSRF meta, still contains zero keys/tokens/cookies
        authed = _dispatch("GET", "/antechamber/rooms/page", headers={"Cookie": cookie})
        self.assertEqual(authed["status"], 200)
        html_authed = authed["body"].decode("utf-8")
        self.assertIn(f'<meta name="antechamber-csrf" content="{csrf}">', html_authed)
        for html in (html_anon, html_authed):
            for secret in (self.owner, self.room_key, self.badge, token, cookie_val,
                           rooms.OWNER_PREFIX, rooms.ROOM_KEY_PREFIX, "ak_badge_",
                           rooms_ui.TOKEN_PREFIX, rooms_ui.SESSION_PREFIX):
                self.assertNotIn(secret, html)
        # Query string token is never echoed or accepted
        qs_resp = _dispatch("GET", f"/antechamber/rooms/page?t={token}")
        self.assertEqual(qs_resp["status"], 200)
        self.assertNotIn(token, qs_resp["body"].decode("utf-8"))
        self.assertEqual(_header(qs_resp, "Set-Cookie"), [])


class TokenAndCookieAuth(RoomsPageCase):
    def test_token_is_single_use_and_expires_after_five_minutes(self):
        tok_resp = _dispatch("POST", "/antechamber/rooms/page/token",
                             headers={"Authorization": f"Bearer {self.owner}"}, body={})
        self.assertEqual(tok_resp["status"], 200)
        token = json.loads(tok_resp["body"])["token"]
        # First exchange succeeds and sets hardened cookie
        first = _dispatch("POST", "/antechamber/rooms/page/session", body={"token": token})
        self.assertEqual(first["status"], 200)
        sc = _header(first, "Set-Cookie")[0]
        self.assertIn("HttpOnly", sc)
        self.assertIn("SameSite=Strict", sc)
        self.assertIn("Path=/antechamber/rooms", sc)
        self.assertIn("Max-Age=43200", sc)
        # Second exchange of the same token fails (single use)
        second = _dispatch("POST", "/antechamber/rooms/page/session", body={"token": token})
        self.assertEqual(second["status"], 403)
        # Fresh token expires at 5 minutes
        tok2 = json.loads(_dispatch("POST", "/antechamber/rooms/page/token",
                                    headers={"Authorization": f"Bearer {self.owner}"}, body={})["body"])["token"]
        self.clock.now += 5 * 60
        expired = _dispatch("POST", "/antechamber/rooms/page/session", body={"token": tok2})
        self.assertEqual(expired["status"], 403)

    def test_mint_token_requires_bearer_owner_credential_never_cookie_or_room_key(self):
        _, cookie, csrf, _ = self._mint_and_exchange()
        for label, hdrs in (
            ("anonymous", {}),
            ("room-key", {"Authorization": f"Bearer {self.room_key}"}),
            ("badge", {"Authorization": f"Bearer {self.badge}"}),
            ("wrong-owner", {"Authorization": "Bearer ak_owner_wrong"}),
            ("page-cookie", {"Cookie": cookie, "X-Antechamber-CSRF": csrf}),
        ):
            with self.subTest(label=label):
                r = _dispatch("POST", "/antechamber/rooms/page/token", headers=hdrs, body={})
                self.assertEqual(r["status"], 403)
        # Non-local request with real owner cred gets 404
        r = _dispatch("POST", "/antechamber/rooms/page/token", peer="10.0.0.5",
                      headers={"Authorization": f"Bearer {self.owner}"}, body={})
        self.assertEqual(r["status"], 404)

    def test_cookie_refused_without_csrf_header_or_with_wrong_csrf_or_non_local(self):
        _, cookie, csrf, _ = self._mint_and_exchange()
        # Missing CSRF header -> 403
        self.assertEqual(_dispatch("GET", "/antechamber/rooms", headers={"Cookie": cookie})["status"], 403)
        # Empty / wrong CSRF header -> 403
        self.assertEqual(_dispatch("GET", "/antechamber/rooms",
                                   headers={"Cookie": cookie, "X-Antechamber-CSRF": ""})["status"], 403)
        self.assertEqual(_dispatch("GET", "/antechamber/rooms",
                                   headers={"Cookie": cookie, "X-Antechamber-CSRF": "wrong"})["status"], 403)
        # Valid cookie + valid CSRF on non-local peer -> 403
        self.assertEqual(_dispatch("GET", "/antechamber/rooms", peer="10.0.0.5",
                                   headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf})["status"], 403)
        # Valid cookie + valid CSRF with forwarding header -> 403
        self.assertEqual(_dispatch("GET", "/antechamber/rooms",
                                   headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf,
                                            "X-Forwarded-For": "1.2.3.4"})["status"], 403)
        # Valid cookie + valid CSRF directly into _managed with remote_identity -> 403
        out = []
        h = SimpleNamespace(remote_identity="user@example.com",
                            headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf},
                            _send=lambda c, o: out.append((c, o)))
        recall_service.GET_ROUTES["/antechamber/rooms"](h, {})
        self.assertEqual(out[0][0], 403)

    def test_stale_and_forged_cookies_are_refused(self):
        _, cookie, csrf, _ = self._mint_and_exchange()
        # Forged cookie
        for bad in (f"{rooms_ui.COOKIE_NAME}=ak_psess_forged", f"{rooms_ui.COOKIE_NAME}=junk", ""):
            r = _dispatch("GET", "/antechamber/rooms", headers={"Cookie": bad, "X-Antechamber-CSRF": csrf})
            self.assertEqual(r["status"], 403)
        # Valid before 12 h
        self.clock.now += 12 * 3600 - 1
        self.assertEqual(_dispatch("GET", "/antechamber/rooms",
                                   headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf})["status"], 200)
        # Stale at 12 h
        self.clock.now += 1
        self.assertEqual(_dispatch("GET", "/antechamber/rooms",
                                   headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf})["status"], 403)

    def test_cookie_does_not_open_mcp_or_recall(self):
        _, cookie, csrf, _ = self._mint_and_exchange()
        r = _dispatch("GET", "/antechamber/recall?q=hello",
                      headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf})
        self.assertEqual(r["status"], 401)


class PageActionsUseExistingOwnerRoutes(RoomsPageCase):
    def test_every_page_action_calls_existing_owner_routes(self):
        _, cookie, csrf, _ = self._mint_and_exchange()
        hdrs = {"Cookie": cookie, "X-Antechamber-CSRF": csrf}

        # 1. List rooms (+ engine info)
        r = _dispatch("GET", "/antechamber/rooms", headers=hdrs)
        self.assertEqual(r["status"], 200)
        body = json.loads(r["body"])
        self.assertEqual(len(body["rooms"]), 1)
        self.assertTrue(body["rooms"][0]["shared_key"])
        self.assertEqual(body["rooms"][0]["reconnect_command"], rooms.run_command(["connect", "claude-code"]))
        self.assertEqual(body["engine"]["computer_name"], "Desk Mac")

        # 2. Switch private access on & off
        r = _dispatch("POST", "/antechamber/rooms/private", headers=hdrs, body={"id": self.room_id, "on": True})
        self.assertEqual(r["status"], 200)
        self.assertTrue(json.loads(r["body"])["private"])
        self.assertTrue(self.reg.identify(self.room_key).private)

        # 3. Make join code & redeem to get a join-origin agent
        r = _dispatch("POST", "/antechamber/rooms/code", headers=hdrs, body={"app": "antigravity"})
        self.assertEqual(r["status"], 200)
        code_obj = json.loads(r["body"])
        self.assertEqual(set(code_obj), {"code", "command", "expires_at"})
        self.assertEqual(code_obj["command"], rooms.run_command(["connect", "antigravity", "--join", code_obj["code"]]))
        joined = self.reg.redeem_join_code(code_obj["code"], "Travel laptop", agents=["Pip"])
        pip_id = joined["agents"][0]["id"]

        # 4. List agents & promote join-origin agent ("Make this mine")
        r = _dispatch("GET", "/antechamber/rooms/agents", headers=hdrs)
        self.assertEqual(r["status"], 200)
        agents = json.loads(r["body"])["agents"]
        tamsin_id = next(a["id"] for a in agents if a["name"] == "Tamsin")
        self.assertEqual(next(a["origin"] for a in agents if a["id"] == pip_id), "join")

        r = _dispatch("POST", "/antechamber/rooms/agents/promote", headers=hdrs, body={"id": pip_id})
        self.assertEqual(r["status"], 200)
        self.assertEqual(json.loads(r["body"])["origin"], "owner")

        # 5. Grants ("May read")
        r = _dispatch("POST", "/antechamber/rooms/grants", headers=hdrs,
                      body={"reader": tamsin_id, "of": pip_id, "on": True})
        self.assertEqual(r["status"], 200)
        r = _dispatch("GET", "/antechamber/rooms/grants", headers=hdrs)
        self.assertEqual(json.loads(r["body"])["grants"], [{"reader": tamsin_id, "of": pip_id}])

        # 6. Shelves & Siloed switch
        r = _dispatch("GET", "/antechamber/rooms/shelves", headers=hdrs)
        self.assertEqual(r["status"], 200)
        self.assertIn("notes", [s["name"] for s in json.loads(r["body"])["shelves"]])
        r = _dispatch("POST", "/antechamber/rooms/shelves/siloed", headers=hdrs, body={"name": "notes", "on": True})
        self.assertEqual(r["status"], 200)
        self.assertTrue(json.loads(r["body"])["siloed"])

        # 7. Old typed names & Clear
        r = _dispatch("GET", "/antechamber/rooms/old-names", headers=hdrs)
        self.assertEqual(r["status"], 200)
        self.assertEqual(json.loads(r["body"])["names"], ["old-desktop", "old-phone"])
        r = _dispatch("POST", "/antechamber/rooms/old-names/clear", headers=hdrs, body={})
        self.assertEqual(r["status"], 200)
        self.assertEqual(json.loads(r["body"])["names"], [])

        # 8. Cancel room key
        r = _dispatch("POST", "/antechamber/rooms/cancel", headers=hdrs, body={"id": joined["room"]["id"]})
        self.assertEqual(r["status"], 200)
        self.assertIsNone(self.reg.identify(joined["key"]))

    def test_rooms_endpoint_keeps_stable_oldest_first_order_across_loads(self):
        _, cookie, csrf, _ = self._mint_and_exchange()
        hdrs = {"Cookie": cookie, "X-Antechamber-CSRF": csrf}
        self.clock.now += 15
        codex = self.reg.enrol(self.owner, "codex", "desk", "Desk Mac", agents=["Tamsin"])
        self.clock.now += 15
        anti = self.reg.enrol(self.owner, "antigravity", "desk", "Desk Mac", agents=["Sable"])
        # Seeing the newest room later must not reorder the cards
        self.clock.now += 120
        self.reg.identify(anti["key"])
        want = [self.room_id, codex["room"]["id"], anti["room"]["id"]]
        for _ in range(3):
            r = _dispatch("GET", "/antechamber/rooms", headers=hdrs)
            self.assertEqual(r["status"], 200)
            self.assertEqual([rm["id"] for rm in json.loads(r["body"])["rooms"]], want)


class LiveHttpLoopbackFlow(RoomsPageCase):
    def test_end_to_end_over_real_local_http_server(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), recall_service.H)
        srv.daemon_threads = True
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))

        def req(method, path, headers=None, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                raw = None if body is None else json.dumps(body).encode("utf-8")
                hdrs = dict(headers or {})
                if raw is not None:
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=raw, headers=hdrs)
                r = conn.getresponse()
                return r.status, dict(r.getheaders()), r.read()
            finally:
                conn.close()

        # Mint token with owner credential
        code, _, data = req("POST", "/antechamber/rooms/page/token",
                            headers={"Authorization": f"Bearer {self.owner}"}, body={})
        self.assertEqual(code, 200)
        token = json.loads(data)["token"]

        # Exchange token for cookie
        code, hdrs, data = req("POST", "/antechamber/rooms/page/session", body={"token": token})
        self.assertEqual(code, 200)
        cookie = _extract_cookie(hdrs["Set-Cookie"])

        # Reload HTML with cookie -> meta tag carries CSRF value, never any key or token
        code, hdrs, html_bytes = req("GET", "/antechamber/rooms/page", headers={"Cookie": cookie})
        self.assertEqual(code, 200)
        self.assertIn("default-src 'none'", hdrs.get("Content-Security-Policy", ""))
        html = html_bytes.decode("utf-8")
        m = re.search(r'<meta name="antechamber-csrf" content="([^"]+)">', html)
        self.assertIsNotNone(m)
        csrf = m.group(1)
        self.assertNotIn(self.owner, html)
        self.assertNotIn(token, html)
        self.assertNotIn(cookie.split("=", 1)[1], html)

        # Cookie without CSRF refused; cookie + CSRF from meta tag succeeds
        self.assertEqual(req("GET", "/antechamber/rooms", headers={"Cookie": cookie})[0], 403)
        code, _, data = req("GET", "/antechamber/rooms", headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data)["rooms"][0]["id"], self.room_id)


class CliOpenRooms(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("ANTECHAMBER_CONFIG", None)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key_file = str(self.home / "keys.json")
        self.paths = connect.Paths(str(self.home))
        os.makedirs(self.paths.config_dir, exist_ok=True)
        self.reg = rooms.Registry(self.paths.rooms)
        self.owner = self.reg.create_owner(computer_id="desk", computer_name="Desk Mac")
        connect.KeyFile(self.key_file).set("owner", self.owner)
        with open(self.paths.state, "w", encoding="utf-8") as f:
            json.dump({"role": "host", "port": 8799, "key_file": self.key_file}, f)

    def test_cli_mints_token_and_opens_fragment_url_without_printing_token(self):
        seen_posts = []
        opened = []
        said = []

        class FakeHttp:
            def post(self, url, body, headers=None, timeout=10):
                seen_posts.append((url, body, headers))
                return 200, {"token": FAKE_PAGE_TOKEN, "expires_at": "2026-12-08T12:05:00+00:00"}

        rc = connect.main(["rooms", "--key-file", self.key_file],
                          home=str(self.home), http=FakeHttp(), open_url=lambda u: opened.append(u) or True,
                          say=said.append)
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_posts), 1)
        self.assertEqual(seen_posts[0][0], "http://127.0.0.1:8799/antechamber/rooms/page/token")
        self.assertEqual(seen_posts[0][2], {"Authorization": f"Bearer {self.owner}"})
        self.assertEqual(opened, ["http://127.0.0.1:8799/antechamber/rooms/page#t=" + FAKE_PAGE_TOKEN])
        self.assertNotIn("?", opened[0])
        joined_out = "\n".join(said)
        self.assertNotIn(FAKE_PAGE_TOKEN, joined_out)
        self.assertNotIn(self.owner, joined_out)

    def test_cli_stops_cleanly_without_owner_or_when_engine_down(self):
        empty_home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        said = []
        rc = connect.main(["rooms", "--key-file", str(empty_home / "keys.json")],
                          home=str(empty_home), open_url=lambda u: True, say=said.append)
        self.assertEqual(rc, 4)

        class DownHttp:
            def post(self, url, body, headers=None, timeout=10):
                return None, None

        said2 = []
        rc2 = connect.main(["rooms", "--key-file", self.key_file],
                           home=str(self.home), http=DownHttp(), open_url=lambda u: True, say=said2.append)
        self.assertEqual(rc2, 5)


class ShelfPlainNames(RoomsPageCase):
    def test_shelves_response_carries_label_and_about_or_nulls(self):
        self.fake_shelves["notes"].label = "My notes"
        self.fake_shelves["notes"].about = "The notes in your notes folder."
        recall.SHELVES["notes"] = self.fake_shelves["notes"]
        _, cookie, csrf, _ = self._mint_and_exchange()
        r = _dispatch("GET", "/antechamber/rooms/shelves",
                      headers={"Cookie": cookie, "X-Antechamber-CSRF": csrf})
        self.assertEqual(r["status"], 200)
        got = {s["name"]: s for s in json.loads(r["body"])["shelves"]}
        self.assertEqual((got["notes"]["label"], got["notes"]["about"]),
                         ("My notes", "The notes in your notes folder."))
        self.assertIsNone(got["user-info"]["label"])
        self.assertIsNone(got["user-info"]["about"])
        self.assertEqual(set(got["notes"]), {"name", "label", "about", "siloed", "journal"})


class StaticPageChecks(unittest.TestCase):
    def test_page_files_have_no_external_assets_and_meet_ui_and_a11y_contract(self):
        page_dir = Path(rooms_ui.PAGE_DIR)
        files = sorted(p.name for p in page_dir.iterdir() if not p.name.startswith("."))
        self.assertEqual(files, ["index.html", "reader.html", "reader.js", "rooms.css", "rooms.js"])
        html = (page_dir / "index.html").read_text(encoding="utf-8")
        css = (page_dir / "rooms.css").read_text(encoding="utf-8")
        js = (page_dir / "rooms.js").read_text(encoding="utf-8")
        # No outside scripts, fonts, or stylesheets (ignoring the repo copyright header comment)
        for text in (html, css, js):
            body_text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
            self.assertNotIn("http://", body_text)
            self.assertNotIn("https://", body_text)
            self.assertNotIn("@import", body_text)
            self.assertNotIn("@font-face", body_text)
        # Accessibility & structure
        self.assertIn('role="tablist"', html)
        self.assertIn('role="tab"', html)
        self.assertIn('role="tabpanel"', html)
        self.assertIn('name="antechamber-csrf"', html)
        self.assertIn(":focus-visible", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn("aria-pressed", js)
        self.assertIn("may see a sealed marker", js)
        self.assertIn("From your old list, not connected", js)
        self.assertIn("Make this mine", js)
        self.assertIn("May read", js)
        self.assertIn("Add a second computer", js)
        self.assertIn("This code has expired. Make a new code.", js)
        self.assertIn("This code works once and expires at", js)
        self.assertNotIn("Expires in", js)
        self.assertNotRegex(js, r"(?<![A-Za-z0-9_])App:")
        self.assertNotIn("App:", html)
        self.assertIn("Computer:", js)
        self.assertIn("Connected", js)
        self.assertIn("Last seen", js)
        # Page source builds no commands itself; it renders what the engine sends
        self.assertNotIn("uvx", js)
        self.assertNotIn("uvx", html)
        self.assertNotIn("antechamber connect", js)
        self.assertNotIn("antechamber rooms", js)
        self.assertNotIn("--join", js)
        self.assertNotIn("cliApp", js)
        self.assertIn("room.reconnect_command", js)
        self.assertIn("made.command", js)
        self.assertIn('name="antechamber-rooms-command"', html)
        self.assertNotIn("connect it again and it gets a new key", js)
        self.assertIn("it gets a new key and you choose its agents again.", js)
        self.assertIn("No rooms are connected.", js)
        self.assertIn("Your engine is not answering", js)
        # A shelf shows its plain name with the id underneath; without one, the id
        self.assertIn("esc(sh.label || sh.name)", js)
        self.assertIn('<span class="shelf-id">${esc(sh.name)}</span>', js)
        self.assertIn("esc(sh.about)", js)
        self.assertIn('data-toggle-shelf="${esc(sh.name)}"', js)
        # Every API path in JS is an existing owner route (plus /page/session exchange)
        paths = set(re.findall(r'["\'](/antechamber/rooms[^"\']*)["\']', js))
        expected = {
            "/antechamber/rooms/page/session",
            "/antechamber/rooms",
            "/antechamber/rooms/agents",
            "/antechamber/rooms/shelves",
            "/antechamber/rooms/grants",
            "/antechamber/rooms/old-names",
            "/antechamber/rooms/private",
            "/antechamber/rooms/cancel",
            "/antechamber/rooms/old-names/clear",
            "/antechamber/rooms/code",
            "/antechamber/rooms/agents/promote",
            "/antechamber/rooms/shelves/siloed",
            "/antechamber/rooms/page/reader",     # the reader page a shelf row opens
        }
        self.assertEqual(paths, expected)


if __name__ == "__main__":
    unittest.main()
