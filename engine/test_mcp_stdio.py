# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The old stdio entry (python3 mcp_stdio.py) in a subprocess: it starts no engine of its own. Not connected, it says
how to connect; connected, it forwards to the one engine with the room key. Keys come from a key file in a temp home,
never the real keychain; the engine is a local stand-in."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import connect as K

ENGINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(ENGINE)


def rpc(i, method, **params):
    return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}


def call(i, name, **args):
    return rpc(i, "tools/call", name=name, arguments=args)


class Stdio(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.home = os.path.join(self.tmp, "home")
        self.cfg_dir = os.path.join(self.home, ".config", "antechamber")
        os.makedirs(self.cfg_dir)
        self.key_file = os.path.join(self.home, "keys.json")
        with open(os.path.join(self.cfg_dir, "engine.json"), "w") as f:     # keys from a file, never the keychain
            json.dump({"key_file": self.key_file}, f)
        with open(os.path.join(self.cfg_dir, "plugin.toml"), "w") as f:     # a 1.5.0 plugin's settings: never read
            f.write('[[adapters.notes]]\nid = "notes"\nfolder = "notes"\n')

    def run_server(self, msgs, env=None):
        env = dict({"PATH": os.environ.get("PATH", ""), "HOME": self.home, "TMPDIR": self.tmp,
                    "ANTECHAMBER_APP": "claude-code"}, **(env or {}))
        p = subprocess.run([sys.executable, os.path.join(ENGINE, "mcp_stdio.py")],
                           input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True,
                           env=env, cwd=self.tmp, timeout=60)
        out = {}
        for ln in p.stdout.splitlines():
            a = json.loads(ln)                      # stdout carries JSON-RPC lines only
            out[a["id"]] = a
        return p, out

    def files(self):
        return sorted(os.path.relpath(os.path.join(r, f), self.home) for r, _, fs in os.walk(self.home) for f in fs)

    def test_not_connected_says_how_and_starts_no_engine(self):
        before = self.files()
        p, a = self.run_server([rpc(1, "initialize", protocolVersion="2025-06-18"), rpc(2, "tools/list"),
                                call(3, "recall", query="zebra")])
        self.assertEqual([t["name"] for t in a[2]["result"]["tools"]], ["antechamber_status"])
        self.assertIn(K.run_command(["connect", "claude-code"]), a[3]["result"]["content"][0]["text"])
        self.assertNotIn("setup_stores", json.dumps(a))
        self.assertEqual(self.files(), before)            # no index, no settings, no notes: nothing was started

    def test_importing_it_loads_no_engine(self):
        code = ("import sys; sys.path.insert(0, %r); import mcp_stdio; "
                "print(sorted(m for m in ('antechamber_recall', 'setup_stores', 'recall_service') "
                "if m in sys.modules))" % ENGINE)
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                           env={"PATH": os.environ.get("PATH", ""), "HOME": self.home})
        self.assertEqual(p.stdout.strip(), "[]", p.stderr)

    def test_connected_forwards_to_the_engine_with_the_room_key(self):
        seen = []

        class Engine(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                body = b'{"ok": true}'
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers.get("Authorization"), msg.get("method")))
                body = json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": True}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Engine)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        K.KeyFile(self.key_file).set(K.key_name("claude-code", K.resolve_setup("claude-code", {}, self.home).id),
                                     json.dumps({"key": "ak_room_test", "engine": url, "badges": {}, "agents": {}}))
        p, a = self.run_server([call(1, "recall", query="zebra")])
        self.assertEqual(a[1]["result"], {"ok": True}, p.stderr)
        self.assertEqual(seen, [("/mcp", "Bearer ak_room_test", "tools/call")])

    def test_launcher_finds_the_bundled_engine(self):
        p = subprocess.run([sys.executable, "-m", "antechamber_launch", "--where"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.isfile(os.path.join(p.stdout.strip(), "connector.py")))


if __name__ == "__main__":
    unittest.main()
