#!/usr/bin/env python3
"""Reconnect Google Messages through its provisioning API, without browser automation.

Reuse the saved bridge account first. If Google requires a fresh session, the
user supplies a private-window /web/config request via the local UI or hidden
CLI prompt. Requests are parsed as data and never executed or logged.
"""
import subprocess, json, os, sys, re
from urllib.parse import quote

CODE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.environ.get('BEEPA_INSTALL_ROOT', CODE_ROOT)
CONFIG = os.path.join(REPO, "gmessages", "config.yaml")
sys.path.insert(0, CODE_ROOT)
from install_config import configured_identity, compose_prefix
SERVICE = "mautrix-gmessages"
BASE = "http://localhost:29336/_matrix/provision/v3"
STEP_ID = "fi.mau.gmessages.google_account"

def die(msg):
    print("ERROR:", msg); sys.exit(1)

def valid_login_id(s):
    """F2: True only for a bridge login_id of ^[A-Za-z0-9_-]+$.

    The server validates any bridge-returned login_id with this BEFORE it is
    interpolated into a provisioning-API path, so a hostile/garbled bridge
    response can never inject path segments or query into the URL.
    """
    return isinstance(s, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", s))

def shared_secret():
    with open(CONFIG) as f:
        for line in f:
            m = re.match(r"\s*shared_secret:\s*(\S+)", line)
            if m and m.group(1) not in ("generate", "null", "disable", '""'):
                return m.group(1)
    die("provisioning shared_secret not found in gmessages/config.yaml")

class BridgeError(Exception):
    """Only an allowlisted error code can escape the provisioning transport."""
    def __init__(self, code="bridge_failed"):
        self.code = code
        super().__init__(code)


ERROR_MESSAGES = {
    "bridge_failed": "Google Messages pairing failed. Try a fresh private Google session.",
    "transport_failed": "Could not reach the Google Messages bridge. Check that Beepa is running.",
    "timeout": "Google Messages pairing timed out. Keep the phone app open and retry.",
    "phone_inactive": "Open Google Messages on your phone, check Device pairing uses the same Google account, then retry.",
    "phone_missing": "Open Google Messages on your phone and enable account pairing, then retry.",
    "wrong_emoji": "The phone received a different emoji. Start again and tap the emoji shown here.",
    "cancelled": "Pairing was cancelled on the phone. Start again when ready.",
    "no_permission": "This Google account cannot pair with Google Messages for Web.",
    "multiple_accounts": "Multiple saved Google Messages accounts were found. Choose the account in the bridge console before reconnecting.",
}
ERROR_CODES = {
    "FI.MAU.GMESSAGES.PAIR_TIMEOUT": "timeout",
    "FI.MAU.GMESSAGES.PAIR_INIT_TIMEOUT": "phone_inactive",
    "FI.MAU.GMESSAGES.PAIR_PHONE_INACTIVE": "phone_inactive",
    "FI.MAU.GMESSAGES.PAIR_PHONE_NOT_FOUND": "phone_missing",
    "FI.MAU.GMESSAGES.PAIR_NO_DEVICES": "phone_missing",
    "FI.MAU.GMESSAGES.PAIR_INCORRECT_EMOJI": "wrong_emoji",
    "FI.MAU.GMESSAGES.PAIR_CANCELLED": "cancelled",
    "FI.MAU.GMESSAGES.ACCOUNT_CANT_PAIR": "no_permission",
}


def api(path, secret, body=None, method="POST", timeout=15, login_id=None):
    """Preserve HTTP failures; credentials travel on stdin, never shell/argv."""
    url = f"{BASE}{path}?user_id={quote(configured_identity(REPO), safe='')}"
    if login_id is not None:
        url += "&login_id=" + quote(login_id, safe="")
    config = ["header = " + json.dumps("Authorization: Bearer " + secret),
              'header = "Content-Type: application/json"']
    if method != "GET":
        config.append("data = " + json.dumps(json.dumps(body if body is not None else {})))
    command = compose_prefix(REPO, CODE_ROOT) + [
        "exec", "-T", SERVICE, "curl", "--silent", "--show-error",
        "--max-time", str(timeout), "--request", method,
        "--write-out", "\n%{http_code}", "--config", "-", url]
    try:
        result = subprocess.run(command, input=("\n".join(config) + "\n").encode(),
                                capture_output=True, cwd=REPO, timeout=timeout + 20)
    except subprocess.TimeoutExpired:
        raise BridgeError("timeout") from None
    except OSError:
        raise BridgeError("transport_failed") from None
    if result.returncode:
        raise BridgeError("timeout" if result.returncode == 28 else "transport_failed")
    raw, sep, status = result.stdout.decode("utf-8", "replace").rpartition("\n")
    if not sep or not status.isdigit():
        raise BridgeError()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise BridgeError() from None
    if not isinstance(data, dict):
        raise BridgeError()
    if not 200 <= int(status) < 300 or data.get("errcode"):
        code = data.get("errcode")
        raise BridgeError(ERROR_CODES.get(code, "bridge_failed") if isinstance(code, str) else "bridge_failed")
    return data


REQUIRED_COOKIES = ("SID", "HSID", "SSID", "OSID", "APISID", "SAPISID")
COOKIE_NAMES = REQUIRED_COOKIES + ("__Secure-1PSIDTS",)


class SessionInputError(ValueError):
    """Fixed instructions authored here, safe to show without request content."""


def parse_session(value):
    """Read a pasted JSON jar or copied cURL as data. Never execute it."""
    import shlex
    from urllib.parse import urlsplit
    if not isinstance(value, str) or not value.strip() or len(value) > 60000:
        raise SessionInputError("Paste the private session request copied from Google Messages.")
    try:
        jar = json.loads(value)
    except ValueError:
        jar = None
    if isinstance(jar, list):
        raise SessionInputError("You pasted the page response. In Developer Tools → Network, reload, right-click the config request and choose Copy → Copy as cURL. Paste the text beginning with curl here.")
    if not isinstance(jar, dict):
        try:
            args = shlex.split(value.replace("\\\n", ""))
        except ValueError:
            raise SessionInputError("Copy the request as cURL (bash), then paste it again.") from None
        if not args or args[0] != "curl":
            raise SessionInputError("Use a cookie JSON object or the request copied as cURL (bash).")
        urls = [urlsplit(x) for x in args if x.startswith("https://")]
        if not any(u.hostname == "messages.google.com" and u.path == "/web/config" for u in urls):
            raise SessionInputError("Copy the messages.google.com/web/config request.")
        headers = []
        for i, arg in enumerate(args[:-1]):
            if arg in ("-H", "--header") and args[i+1].lower().startswith("cookie:"):
                headers.append(args[i+1].split(":", 1)[1])
            elif arg in ("-b", "--cookie"):
                headers.append(args[i+1])
        jar = {}
        for header in headers:
            for part in header.split(";"):
                name, sep, content = part.strip().partition("=")
                if sep and name in COOKIE_NAMES:
                    if name in jar and jar[name] != content:
                        raise SessionInputError("Use a private session signed into only one Google account.")
                    jar[name] = content
    cookies = {k: jar[k] for k in COOKIE_NAMES if k in jar}
    if any(not isinstance(v, str) or not v or len(v) > 10000 or
           any(ord(c) < 33 or ord(c) > 126 for c in v) for v in cookies.values()):
        raise SessionInputError("The Google session contains invalid cookie values.")
    if any(not cookies.get(k) for k in REQUIRED_COOKIES):
        raise SessionInputError("The copied request is missing Google session cookies. Sign in in a private window and copy /web/config again.")
    return cookies


def begin_login(secret):
    """Reuse the server-owned account; never guess between multiple logins."""
    logins = api("/logins", secret, method="GET").get("login_ids")
    if not isinstance(logins, list) or any(not isinstance(x, str) or not x for x in logins):
        raise BridgeError()
    if len(logins) > 1:
        raise BridgeError("multiple_accounts")
    return api("/login/start/google", secret, body={},
               login_id=logins[0] if logins else None, timeout=45)


def main():
    import getpass
    try:
        secret = shared_secret()
        step = begin_login(secret)
        lid = step.get("login_id")
        if not valid_login_id(lid):
            raise BridgeError()
        if step.get("type") == "cookies":
            print("Sign into one Google account in a private Firefox window at:")
            print("https://accounts.google.com/AccountChooser?continue=https://messages.google.com/web/config")
            print("Copy the /web/config request as cURL (bash) from Network tools.")
            lines = [getpass.getpass("Paste the request here (hidden): ")]
            while lines[-1].rstrip().endswith("\\"):
                if sum(map(len, lines)) > 60000:
                    raise ValueError("The pasted request is too large.")
                lines.append(getpass.getpass("Continue request (hidden): "))
            cookies = parse_session("\n".join(lines))
            lines.clear()
            step = api(f"/login/step/{lid}/{STEP_ID}/cookies", secret, body=cookies, timeout=45)
        if step.get("type") == "display_and_wait":
            print("Open Google Messages on your phone and tap:", step.get("display_and_wait", {}).get("data", ""))
            step = api(f"/login/step/{lid}/fi.mau.gmessages.emoji/display_and_wait", secret, body={}, timeout=110)
        if step.get("type") != "complete":
            raise BridgeError()
        print("Connected. Your chats will sync shortly.")
    except BridgeError as exc:
        die(ERROR_MESSAGES[exc.code])
    except ValueError as exc:
        die(str(exc))


if __name__ == "__main__":
    main()
