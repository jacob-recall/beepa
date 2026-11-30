#!/usr/bin/env python3
"""Loopback Google Messages reconnection helper.

Only guarded POSTs may use the provisioning API. Reconnect the existing
server-owned account first; if necessary accept a private-session request
as data via /session. No browser automation, cookie-store reads, shell execution
of pasted input, logging of credentials, or sending through Matrix rooms.

Origin must be the local Beepa app, Content-Type application/json and
X-Beepa-Connect: 1. Login process ID and step stay server-side. Responses
contain only status, emoji, account localpart or fixed error text. Health has
no side effects and no CORS. One request is processed at a time.
"""
import argparse
import json
import sys

import connect  # gmessages-connect/connect.py — same dir; imported side-effect-free

from http_limits import BoundedBodyMixin

# The teammate app's browser origin (apps/user, served by the `views` nginx).
# 127.0.0.1 and localhost are the same loopback app — a viewer may open either,
# so BOTH are allowed; nothing else is (never "*"). An off-machine or foreign
# origin is still refused. These are aliases of the user's OWN app, not a
# widening to any other site.
from helper_config import app_origins, helper_port
APP_ORIGINS = app_origins()

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = helper_port('gmessages')

# Server-held state for the single in-flight login. The client never sees or
# supplies this — /wait uses ONLY what /start stored here (F2).
_login_id = None
_login_step = None


def _make_handler():
    from http.server import BaseHTTPRequestHandler

    class Handler(BoundedBodyMixin, BaseHTTPRequestHandler):
        def log_message(self, *a):  # F6: no access log (never risk logging a header/body)
            pass

        # Diagnostic line: METHOD PATH origin -> status. Safe — the Origin
        # header is not a secret and NO body/cookie/header value beyond Origin
        # is ever written. Lets a silent 403/415 be seen when diagnosing.
        def _diag(self, status):
            try:
                sys.stderr.write("[connect] %s %s origin=%r -> %d\n"
                                 % (self.command, self.path,
                                    self.headers.get("Origin"), status))
                sys.stderr.flush()
            except Exception:
                pass

        def _origin(self):
            """The request Origin if it is one of the allowed loopback aliases,
            else None (fail closed)."""
            og = self.headers.get("Origin")
            return og if og in APP_ORIGINS else None

        # CORS echoed ONLY for an allowed origin, only on the POST endpoints
        # (health carries none — F5). Never "*".
        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", self._origin() or APP_ORIGINS[0])
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Beepa-Connect")

        def _json(self, code, obj, cors=False):
            payload = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if cors:
                self._cors()
            self.end_headers()
            self.wfile.write(payload)

        def _discard_body(self):
            return self._bounded_body(65536) is not None


        # ---- F1: the authorization gate, run at the TOP of every do_POST,
        # BEFORE any cookie read or bridge call. Fails closed on all three.
        def _authorized(self):
            if self._origin() is None:                     # (a) primary gate
                self._json(403, {"error": "forbidden"}, cors=True); self._diag(403)
                return False
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":               # (b)
                self._json(415, {"error": "unsupported media type"}, cors=True); self._diag(415)
                return False
            if self.headers.get("X-Beepa-Connect") != "1":  # (c)
                self._json(403, {"error": "forbidden"}, cors=True); self._diag(403)
                return False
            return True

        def do_OPTIONS(self):
            # Preflight only for the allowed origin + the POST endpoints.
            if (self._origin() is not None
                    and self.path in ("/connect/gmessages/start",
                                      "/connect/gmessages/wait",
                                      "/connect/gmessages/session",
                                      "/connect/gmessages/status")):
                self.send_response(204)
                self._cors()
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_GET(self):
            # F5: liveness only — no cookies, no Keychain, no bridge, no CORS.
            if self.path == "/connect/health":
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            self._diag(-1)   # arrival (before auth) — origin visible for diagnosis
            if self.path == "/connect/gmessages/start":
                if not self._authorized():   # F1: gate BEFORE any side effect
                    return
                if not self._discard_body():
                    return
                self._start()
            elif self.path == "/connect/gmessages/status":
                if not self._authorized() or not self._discard_body():
                    return
                try:
                    data = connect.api("/whoami", connect.shared_secret(), method="GET")
                    logins = data.get("logins")
                    if not isinstance(logins, list):
                        raise connect.BridgeError()
                    states = {"CONNECTED", "CONNECTING", "BAD_CREDENTIALS", "LOGGED_OUT",
                              "TRANSIENT_DISCONNECT", "UNKNOWN_ERROR", "UNCONFIGURED"}
                    result = []
                    for login in logins:
                        account = login.get("id", "")
                        state = login.get("state", {}).get("state_event")
                        if not isinstance(account, str) or not account:
                            raise connect.BridgeError()
                        result.append({"name": account.split("/")[0],
                                       "state": state if state in states else "UNKNOWN_ERROR"})
                    self._json(200, {"logins": result}, cors=True)
                except (Exception, SystemExit):
                    self._json(502, {"error": "Could not read Google Messages connection status."}, cors=True)
            elif self.path == "/connect/gmessages/session":
                if not self._authorized():
                    return
                raw = self._bounded_body(65536)
                if raw is None:
                    return
                try:
                    data = json.loads(raw)
                    cookies = connect.parse_session(data.get("session") if isinstance(data, dict) else None)
                except connect.SessionInputError as exc:
                    self._json(400, {"error": str(exc)}, cors=True)
                    return
                except (ValueError, TypeError):
                    self._json(400, {"error": "Paste the /web/config request copied as cURL (bash) from a private Google session, or its cookie JSON."}, cors=True)
                    return
                self._session(cookies)
            elif self.path == "/connect/gmessages/wait":
                if not self._authorized():   # F1: gate BEFORE any side effect
                    return
                if not self._discard_body():
                    return
                self._wait()
            else:
                self._json(404, {"error": "not found"})

        def _failure(self, exc):
            global _login_id, _login_step
            _login_id = _login_step = None
            code = exc.code if isinstance(exc, connect.BridgeError) else "bridge_failed"
            self._json(502, {"status": "timeout" if code == "timeout" else "failed",
                             "error": connect.ERROR_MESSAGES[code]}, cors=True)

        def _accept(self, step):
            global _login_id, _login_step
            lid, kind = step.get("login_id"), step.get("type")
            if not connect.valid_login_id(lid):
                raise connect.BridgeError()
            if kind == "complete":
                who = step.get("complete", {}).get("user_login_id", "")
                if not isinstance(who, str) or not who:
                    raise connect.BridgeError()
                _login_id = _login_step = None
                self._json(200, {"status": "complete", "account": who.split("/")[0]}, cors=True)
            elif kind == "cookies" and step.get("step_id") == connect.STEP_ID:
                _login_id, _login_step = lid, kind
                self._json(200, {"status": "session_required"}, cors=True)
            elif kind == "display_and_wait" and step.get("step_id") == "fi.mau.gmessages.emoji":
                emoji = step.get("display_and_wait", {}).get("data")
                if not isinstance(emoji, str) or not emoji or len(emoji) > 32:
                    raise connect.BridgeError()
                _login_id, _login_step = lid, kind
                self._json(200, {"status": "waiting", "emoji": emoji}, cors=True)
            else:
                raise connect.BridgeError()

        def _start(self):
            global _login_id, _login_step
            previous = _login_id
            _login_id = _login_step = None
            try:
                secret = connect.shared_secret()
                if previous:
                    try:
                        connect.api("/login/cancel/" + previous, secret, body={})
                    except connect.BridgeError:
                        pass
                self._accept(connect.begin_login(secret))
            except (Exception, SystemExit) as exc:
                self._failure(exc)

        def _session(self, cookies):
            if not _login_id or _login_step != "cookies":
                self._json(409, {"error": "Start connecting again before submitting a session."}, cors=True)
                return
            try:
                self._accept(connect.api(
                    "/login/step/%s/%s/cookies" % (_login_id, connect.STEP_ID),
                    connect.shared_secret(), body=cookies, timeout=45))
            except (Exception, SystemExit) as exc:
                self._failure(exc)

        def _wait(self):
            if not _login_id or _login_step != "display_and_wait":
                self._json(409, {"error": "No phone confirmation is in progress. Start connecting again."}, cors=True)
                return
            try:
                self._accept(connect.api(
                    "/login/step/%s/fi.mau.gmessages.emoji/display_and_wait" % _login_id,
                    connect.shared_secret(), body={}, timeout=110))
            except (Exception, SystemExit) as exc:
                self._failure(exc)

    return Handler


def serve(host, port):
    if host != "127.0.0.1":
        raise ValueError("Google Messages helper must bind to 127.0.0.1")
    from http.server import HTTPServer  # single-threaded: serial, no state race
    httpd = HTTPServer((host, port), _make_handler())
    sys.stderr.write("[connect] serving on http://%s:%d (loopback)\n" % (host, port))
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="local Google Messages connect helper")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args(argv)
    serve(args.host, args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
