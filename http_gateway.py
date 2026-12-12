#!/usr/bin/env python3
"""HTTP gateway: serves an MCP server (stdio-style handle(req) function) as a web connector.

Standard library only. Listens on 127.0.0.1 by default. Every request needs the secret key (otherwise: 404 without a header, 401 with a wrong Bearer header),
sent either as the header  Authorization: Bearer <key>  or as the first part of the web
address:  https://your-host/s/<key>/mcp   (claude.ai custom connectors take only a URL, so
the second form is the one to paste there).

Run:  python http_gateway.py --module uc_server --token-file token.txt --port 8765
The key must be at least 24 characters. The program refuses to start without one.
"""
import argparse
import hmac
import importlib
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()


def load_token(args):
    tok = os.environ.get("MCP_CONNECTOR_TOKEN", "")
    if args.token_file:
        with open(args.token_file, "r", encoding="utf-8") as f:
            tok = f.read().strip()
    if len(tok) < 24:
        sys.exit("Refusing to start: the secret key must be at least 24 characters "
                 "(use --token-file or MCP_CONNECTOR_TOKEN). See SETUP.md, step 2.")
    return tok


def make_handler(mod, token):
    class H(BaseHTTPRequestHandler):
        server_version = "mcp-gateway/1.0"

        def log_message(self, fmt, *a):  # keep the key out of any log
            sys.stderr.write("%s %s\n" % (self.address_string(), (fmt % a).replace(token, "***")))

        def _reply(self, code, obj=None):
            body = b"" if obj is None else json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _deny(self):
            # Without a key the server pretends the page does not exist (404). A 401 would make
            # connector clients start a sign-in (OAuth) search, which this server does not offer.
            # If the caller did send an Authorization header, a wrong key gets a plain 401.
            if self.headers.get("Authorization"):
                return self._reply(401, {"error": "unauthorized"})
            return self._reply(404, {"error": "not found"})

        def _auth_and_path(self):
            path = self.path.split("?", 1)[0]
            prefix = "/s/"
            given = ""
            if path.startswith(prefix):
                rest = path[len(prefix):]
                given, _, tail = rest.partition("/")
                path = "/" + tail
            hdr = self.headers.get("Authorization", "")
            if hdr.lower().startswith("bearer "):
                given = hdr[7:].strip()
            ok = hmac.compare_digest(given.encode("utf-8"), token.encode("utf-8"))
            return ok, path

        def do_GET(self):
            ok, path = self._auth_and_path()
            if not ok:
                return self._deny()
            if path == "/health":
                return self._reply(200, {"ok": True})
            self._reply(405, {"error": "use POST /mcp"})

        def do_POST(self):
            ok, path = self._auth_and_path()
            if not ok:
                return self._deny()
            if path.rstrip("/") != "/mcp":
                return self._reply(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return self._reply(400, {"error": "bad json"})
            items = req if isinstance(req, list) else [req]
            out = []
            for r in items:
                try:
                    resp = mod.handle(r)
                except Exception as e:
                    resp = {"jsonrpc": "2.0", "id": r.get("id"),
                            "error": {"code": -32603, "message": str(e)}}
                if resp is not None:
                    out.append(resp)
            if not out:
                return self._reply(202)
            self._reply(200, out if isinstance(req, list) else out[0])

        def do_DELETE(self):
            self._reply(405, {"error": "no sessions to close"})

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--module", required=True, help="server module name, e.g. uc_server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token-file")
    args = ap.parse_args()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    mod = importlib.import_module(args.module)
    token = load_token(args)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(mod, token))
    sys.stderr.write("serving %s on http://%s:%d/mcp (key hidden)\n" % (args.module, args.host, args.port))
    srv.serve_forever()


if __name__ == "__main__":
    main()
