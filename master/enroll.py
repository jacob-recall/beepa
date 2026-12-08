#!/usr/bin/env python3
"""master/enroll.py — one-time enrollment-code issuance for teammate uplinks.

Replaces the manual scoped-token handoff (PLAN-MASTER-SYNC.md §5.3 v1.5,
PLAN-MASTER-SYNC-IMPL.md P3.2). Python 3.9+ stdlib only — no pip deps, no new
public network surface beyond the already-exposed CS API / a localhost action.

Operations
----------
  mint <teammate> [--ttl SECONDS]
      Mint a SHORT-LIVED, SINGLE-USE enrollment code for an already-provisioned
      teammate account (alice, bob, ...). Prints the code on stdout. The store
      keeps only the code's SHA-256, never the plaintext.

  exchange <code>
      Given a VALID, UNUSED, UNEXPIRED code: log in as that teammate to mint a
      FRESH access token SCOPED to that teammate, then return, as JSON, the
      master base URL, the teammate mxid, that fresh scoped token, the manager
      mxid, and the teammate's MASTER_SPACE — and mark the code used. A used,
      expired, or invalid code is refused (exit 3 / HTTP 403).

  serve [--host 127.0.0.1] [--port 8019]
      Loopback HTTP endpoint the uplink + the manager console call:
          GET  /enroll/health                    -> 200 "ok"
          POST /enroll/exchange {"code":…}        -> 200 {enrollment json} | 403
          POST /admin/add-teammate {"username":…} -> 200 {username, code,
               enroll_url, redeem_cmd} | 401/403 (not the manager) | 400
          POST /admin/delete-teammate {"username":…} -> 200 {username, deleted}
               | 401/403 (not the manager) | 400
      /admin/*-teammate requires Authorization: Bearer <manager token>.
      add provisions a brand-new teammate slot (register + space + roster)
      then mints a one-time code — see add_teammate(). delete deactivates
      that account, leaves its rooms as the manager, and drops it from the
      roster — see delete_teammate(). CORS on the admin + exchange endpoints allows
      ONLY the console origin http://127.0.0.1:8011 (never "*"); OPTIONS
      preflight is handled. Bound to loopback only; in production it sits
      behind the SAME TLS reverse proxy as the CS API, so it adds no new
      public exposure.

  provision-account <localpart> [--manager]
      Used by provision.sh. Register the account if absent (shared-secret
      flow), log in with the configured password (below), migrating a legacy
      stored password or a previous-key derivation to the current one on the
      way (logout_devices=false, so nobody's existing token dies), drop that
      account's legacy secret line from .provision-state.local, and print
      ONLY {"mxid","token","migrated"} as JSON. No password ever crosses argv
      or a shell variable.

  password <localpart> [--manager]
      Print the configured password for an account (operator convenience — the
      manager's console login). It prints a secret: never redirect it to a
      file and never wire it into `serve` (there is deliberately no HTTP
      route for it).

Security invariants
-------------------
  * Account passwords are derived by default:
        teammate: urlsafe_b64(HMAC-SHA256(KEY, b"beepa-teammate-password-v1\\0" + localpart))[:32]
        manager : urlsafe_b64(HMAC-SHA256(KEY, b"beepa-manager-password-v1\\0"  + "manager"  ))[:32]
    KEY = the ASCII bytes of TEAMMATE_PASSWORD_KEY in master/synapse/
    .secrets.local (mode 600; written ONLY by master/setup.sh — this module
    never writes that file and fails loudly if the key is absent or short; a
    missing key never falls through to an empty HMAC key). The key grants
    exactly the authority the stored passwords used to (login as any master-
    side account), which REGISTRATION_SHARED_SECRET in the same file already
    implied. Honest caveats: a key read at time T also compromises accounts
    created after T; rotation (TEAMMATE_PASSWORD_KEY_PREV, see master/
    CLAUDE.md) touches accounts using derived passwords. Never copy the key anywhere the
    registration secret is not (not tokens.local, not .env, not a plist).
    This is the ONLY implementation of the derivation; never re-implement it.
    An operator-selected manager password may override the derivation in
    synapse/.manager-password.local (a JSON string, mode 600, gitignored).
    Provisioning, password lookup and restore honor this override; teammate
    passwords always remain derived. Setup preserves it and backup includes it.
  * The returned token is minted by password-logging-in AS the teammate, so it
    is inherently limited to that teammate: @alice's code can never yield a
    token that writes @bob's rooms — Synapse enforces per-account authorization.
  * Codes are single-use (marked used only AFTER a token is successfully issued,
    so a transient master outage never burns a code), expire after their TTL,
    and only the SHA-256 of a code is ever persisted. Store is mode 600.
  * Reads space ids / base URL / manager mxid from master/tokens.local and
    space ids / roster from master/.provision-state.local (both mode 600,
    produced by provision.sh). The state file carries NO secrets any more;
    a legacy PW_<U> / MANAGER_PW line is read once by provision-account, used
    to migrate that account to the configured password, and removed.

Env overrides (mainly for tests):
  ENROLL_STORE     path to the code store           (default: master/enrollments.local)
  MASTER_CS_BASE   master CS API base URL            (default: tokens.local, else 127.0.0.1:8018)
  ENROLL_TTL       default code lifetime in seconds  (default: 600)
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from threading import RLock

try:
    from .recovery import Registry, RecoveryError
    from .crm import ensure_room as ensure_crm_room, CRMRoomError
except ImportError:
    from recovery import Registry, RecoveryError
    from crm import ensure_room as ensure_crm_room, CRMRoomError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from http_limits import read_body
INSTALL_ROOT = os.environ.get("BEEPA_INSTALL_ROOT", os.path.dirname(HERE))
DATA_DIR = os.path.abspath(os.environ.get("BEEPA_MASTER_STATE_DIR") or os.path.join(INSTALL_ROOT, "master"))
STATE_FILE = os.path.join(DATA_DIR, ".provision-state.local")
TOKENS_FILE = os.path.join(DATA_DIR, "tokens.local")
SECRETS_FILE = os.path.join(DATA_DIR, "synapse", ".secrets.local")
MANAGER_PASSWORD_FILE = os.path.join(DATA_DIR, "synapse", ".manager-password.local")
DEFAULT_STORE = os.path.join(DATA_DIR, "enrollments.local")
DEFAULT_CS_BASE = "http://127.0.0.1:8018"
DEFAULT_SERVE_PORT = 8019
DEFAULT_TTL = int(os.environ.get("ENROLL_TTL", "600"))  # 10 minutes

# The ONLY browser origin allowed to call the admin + exchange endpoints. The
# manager console (apps/master) is served by the `views` nginx at this origin;
# no other origin (and never "*") is permitted.
CONSOLE_ORIGIN = "http://127.0.0.1:8011"


class EnrollError(Exception):
    """A refused exchange: invalid / used / expired code, or bad teammate."""


class HttpError(Exception):
    """An auth failure on the admin endpoint, carrying its HTTP status.

    401 = no / invalid bearer token; 403 = a valid token that is NOT the
    manager. Raised BEFORE any provisioning happens, so a rejected caller
    never causes a registration, a space, or a code to be created.
    """

    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


# ------------------------------------------------------------------ shell files
def _parse_shell_vars(path):
    """Parse KEY='value' lines (the format provision.sh writes). Missing -> {}."""
    out = {}
    try:
        with open(path) as f:
            txt = f.read()
    except FileNotFoundError:
        return out
    for m in re.finditer(r"^(\w+)='([^']*)'", txt, re.M):
        out[m.group(1)] = m.group(2)
    return out


def _tokens():
    return _parse_shell_vars(TOKENS_FILE)


def _state():
    return _parse_shell_vars(STATE_FILE)


def _cs_base():
    return (os.environ.get("MASTER_CS_BASE")
            or _tokens().get("MASTER_CS_BASE")
            or DEFAULT_CS_BASE).rstrip("/")


def _public_hs_url():
    """The master CS-API base advertised to TEAMMATES (their uplink connects
    here, possibly across Tailscale) — distinct from _cs_base(), which enroll
    uses locally ON the master host. Set MASTER_PUBLIC_URL (env or tokens.local)
    to the tailnet URL; defaults to _cs_base() so a single-host/local setup is
    unchanged. See master/tailscale-serve.sh."""
    return (os.environ.get("MASTER_PUBLIC_URL")
            or _tokens().get("MASTER_PUBLIC_URL")
            or _cs_base()).rstrip("/")


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def _advertised_hs_url():
    """The CS-API base exchange() hands a REMOTE teammate — refuses a silent
    loopback fallback. A teammate's uplink can never use the master's own
    127.0.0.1, so advertising it is never a valid outcome of a remote
    exchange: it produced a successful-LOOKING enrollment that was guaranteed
    broken and cost a full debugging session to trace. An EXPLICIT loopback
    (MASTER_PUBLIC_URL set in env or tokens.local) stays allowed so
    single-host/local test setups keep working — the gate is on provenance
    (silent fallback), not on the string."""
    pub = _public_hs_url()
    explicit = bool(os.environ.get("MASTER_PUBLIC_URL")
                    or _tokens().get("MASTER_PUBLIC_URL"))
    if not explicit and urllib.parse.urlparse(pub).hostname in _LOOPBACK_HOSTS:
        raise EnrollError(
            "MASTER_PUBLIC_URL is unset, so enrollment would hand out %s — "
            "unusable from any other machine. Run ./master/tailscale-serve.sh "
            "on the master to record the tailnet URL, then retry." % pub)
    return pub


def known_teammates():
    """Teammate localparts that provision.sh issued a scoped account for."""
    toks = _tokens()
    out = []
    for k in toks:
        m = re.match(r"^MASTER_([A-Z0-9]+)_USER$", k)
        if m and m.group(1) not in ("MANAGER", "TEAMMATE"):
            out.append(m.group(1).lower())
    return sorted(out)


def _teammate_facts(teammate):
    """(mxid, space) for a provisioned teammate, or raise EnrollError.

    No password: it is derived at login time (derive_password). A teammate is
    "provisioned" iff tokens.local carries their mxid + space."""
    up = teammate.upper()
    toks = _tokens()
    mxid = toks.get("MASTER_%s_USER" % up)
    space = toks.get("MASTER_SPACE_%s" % up)
    if not mxid or not space:
        raise EnrollError("unknown or unprovisioned teammate: %s" % teammate)
    return mxid, space


# ------------------------------------------------------------------ code store
def _store_path():
    return os.environ.get("ENROLL_STORE") or DEFAULT_STORE


def _load_store():
    path = _store_path()
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {"codes": {}}


def _save_store(store):
    """Atomically write the store mode 600 (never world/group readable)."""
    path = _store_path()
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(store, f, indent=2)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _hash(code):
    return hashlib.sha256(code.encode()).hexdigest()


# ------------------------------------------------------------------ operations
def mint(teammate, ttl=None):
    """Mint a single-use enrollment code for a provisioned teammate."""
    teammate = teammate.lower()
    _teammate_facts(teammate)  # validates the teammate exists (raises otherwise)
    ttl = DEFAULT_TTL if ttl is None else int(ttl)
    code = secrets.token_urlsafe(24)
    now = int(time.time())
    store = _load_store()
    store.setdefault("codes", {})[_hash(code)] = {
        "teammate": teammate,
        "created_at": now,
        "expires_at": now + ttl,
        "used_at": None,
    }
    _save_store(store)
    return code


def _login(cs_base, localpart, password):
    """Password-login as the teammate -> a FRESH access token scoped to them."""
    body = json.dumps({
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": localpart},
        "password": password,
        "initial_device_display_name": "uplink-enrollment",
    }).encode()
    req = urllib.request.Request(
        cs_base + "/_matrix/client/v3/login", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())["access_token"]


# --------------------------------------------------------- derived passwords
# See the module docstring's password invariants. This is the
# single implementation of the derivation; provision.sh calls it through the
# provision-account / password subcommands, never through a shell copy.
_KEY_MIN_LEN = 32
_LOCALPART_RE = re.compile(r"[a-z0-9]{1,64}")
_PW_DOMAINS = {
    "teammate": b"beepa-teammate-password-v1\x00",
    "manager": b"beepa-manager-password-v1\x00",
}


def _password_keys():
    """(current_key_bytes, prev_key_bytes_or_None) from synapse/.secrets.local.

    A missing or short current key raises — never derive from a weak/empty
    key (that would make every password computable from the localpart alone).
    """
    s = _parse_shell_vars(SECRETS_FILE)
    cur = s.get("TEAMMATE_PASSWORD_KEY") or ""
    if len(cur) < _KEY_MIN_LEN:
        raise EnrollError("TEAMMATE_PASSWORD_KEY missing or too short in "
                          "master/synapse/.secrets.local — run master/setup.sh")
    prev = s.get("TEAMMATE_PASSWORD_KEY_PREV") or ""
    return cur.encode("ascii"), (prev.encode("ascii") if len(prev) >= _KEY_MIN_LEN else None)


def derive_password(kind, localpart, key=None):
    """The account's password: urlsafe_b64(HMAC-SHA256(key, domain+localpart))[:32].

    kind is 'teammate' or 'manager' (distinct HMAC domains, so a teammate
    literally named 'manager' could never share the manager's password — and
    is rejected anyway). localpart must match [a-z0-9]{1,64}; anything else
    is rejected, never normalised (a lowercased/trimmed variant would derive
    a DIFFERENT password than the one the account was created with).
    """
    if kind not in _PW_DOMAINS:
        raise EnrollError("unknown password kind: %r" % (kind,))
    if not isinstance(localpart, str) or not _LOCALPART_RE.fullmatch(localpart):
        raise EnrollError("invalid localpart (use lowercase letters and digits)")
    if kind == "teammate" and localpart == "manager":
        raise EnrollError("localpart 'manager' is reserved for the manager kind")
    if kind == "manager" and localpart != "manager":
        raise EnrollError("manager kind derives only for localpart 'manager'")
    if key is None:
        key = _password_keys()[0]
    mac = hmac.new(key, _PW_DOMAINS[kind] + localpart.encode("ascii"),
                   hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode("ascii")[:32]


def account_password(kind, localpart):
    """Resolve the configured password, with an optional manager-only override."""
    derived = derive_password(kind, localpart)
    if kind != "manager":
        return derived
    try:
        with open(MANAGER_PASSWORD_FILE) as f:
            password = json.load(f)
    except FileNotFoundError:
        return derived
    except (ValueError, OSError) as e:
        raise EnrollError("cannot read manager password override") from e
    if not isinstance(password, str) or not password:
        raise EnrollError("manager password override must be a non-empty JSON string")
    return password


def _try_login(cs_base, localpart, password):
    """_login, but a 401/403 (wrong password) returns None instead of raising."""
    try:
        return _login(cs_base, localpart, password)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None
        raise


def _change_password(cs_base, token, localpart, old_password, new_password):
    """Rotate one account's password via the CS API, full UIA.

    logout_devices=False ALWAYS: this is a storage-format migration / key
    rotation, not a credential-compromise response — every token the account
    already holds (enrolled uplinks, the manager console, tokens.local) must
    keep working. The UIA auth uses the OLD password (the one that just
    logged in).
    """
    url = cs_base + "/_matrix/client/v3/account/password"
    headers = {"Authorization": "Bearer " + token}
    body = {"new_password": new_password, "logout_devices": False}
    status, resp = _request("POST", url, headers=headers,
                            data=json.dumps(body).encode())
    if status == 200:
        return
    if status != 401:
        raise EnrollError("password change refused (HTTP %d)" % status)
    try:
        session = json.loads(resp)["session"]
    except (ValueError, KeyError, TypeError):
        raise EnrollError("password change: malformed UIA challenge")
    body["auth"] = {
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": localpart},
        "password": old_password,
        "session": session,
    }
    status, _resp = _request("POST", url, headers=headers,
                             data=json.dumps(body).encode())
    if status != 200:
        raise EnrollError("password change failed (HTTP %d)" % status)


def _remove_shell_vars(path, keys):
    """Drop the given keys from a KEY='value' file, preserving everything else.

    Missing file or none of the keys present -> no-op (no rewrite)."""
    existing = _parse_shell_vars(path)
    if not any(k in existing for k in keys):
        return
    try:
        with open(path) as f:
            first = f.readline().rstrip("\n")
    except FileNotFoundError:
        return
    header = first if first.startswith("#") else "# mode 600, gitignored. Do NOT commit."
    for k in keys:
        existing.pop(k, None)
    lines = [header]
    for k, v in existing.items():
        lines.append("%s='%s'" % (k, v))
    payload = ("\n".join(lines) + "\n").encode()
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(payload)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def provision_account(localpart, manager=False):
    """Register-if-absent + login, migrating to the configured password.

    Order (crash-safe: every step is idempotent and the state file is only
    touched after the server-side rotation is confirmed):
      1. register with the configured password via the shared-secret flow
         (skip if the account exists);
      2. try login with the configured password — the steady state;
      3. else try the current derivation (manager override), previous key's
         derivation (rotation), then the legacy
         stored password (PW_<U>/MANAGER_PW in .provision-state.local; for
         the manager also the MANAGER_PW env var) — on success, rotate to
         configured password (_change_password, logout_devices=False) and
         re-login with that value to prove the rotation took;
      4. drop the account's legacy secret line from the state file;
      5. return {"mxid", "token", "migrated"} — the ONLY output.
    """
    kind = "manager" if manager else "teammate"
    password = account_password(kind, localpart)
    cs_base = _cs_base()
    _register_account(cs_base, _shared_secret(), localpart, password)
    mxid = "@%s:%s" % (localpart, _server_name())

    token = _try_login(cs_base, localpart, password)
    migrated = False
    if token is None:
        _cur, prev = _password_keys()
        candidates = []
        current_derived = derive_password(kind, localpart)
        if current_derived != password:
            candidates.append(current_derived)
        if prev is not None:
            candidates.append(derive_password(kind, localpart, key=prev))
        st = _state()
        legacy = st.get("MANAGER_PW") if manager else st.get("PW_%s" % _key(localpart))
        if legacy:
            candidates.append(legacy)
        if manager and os.environ.get("MANAGER_PW"):
            candidates.append(os.environ["MANAGER_PW"])
        for old in candidates:
            tok = _try_login(cs_base, localpart, old)
            if tok is not None:
                _change_password(cs_base, tok, localpart, old, password)
                token = _login(cs_base, localpart, password)  # prove it took
                migrated = True
                break
        if token is None:
            raise EnrollError(
                "cannot log in as @%s: neither the configured password, a "
                "previous-key derivation, nor a legacy stored password works. "
                "If this account predates key-derived passwords, its password "
                "is unknown — reset it server-side or re-create the account."
                % localpart)

    _remove_shell_vars(STATE_FILE,
                       ["MANAGER_PW"] if manager else ["PW_%s" % _key(localpart)])
    return {"mxid": mxid, "token": token, "migrated": migrated}


def exchange(code):
    """Redeem a code -> scoped enrollment dict. Marks the code used on success.

    Raises EnrollError for an invalid / used / expired code. The code is burned
    ONLY after a fresh scoped token is successfully minted, so a master outage
    (login failure) leaves the code re-usable.
    """
    store = _load_store()
    rec = store.get("codes", {}).get(_hash(code))
    if rec is None:
        raise EnrollError("invalid enrollment code")
    if rec.get("used_at") is not None:
        raise EnrollError("enrollment code already used")
    if int(time.time()) > int(rec["expires_at"]):
        raise EnrollError("enrollment code expired")

    teammate = rec["teammate"]
    # Resolve the advertised URL BEFORE minting/burning: a doomed exchange
    # (silent loopback fallback) must not consume the single-use code.
    advertised = _advertised_hs_url()
    mxid, space = _teammate_facts(teammate)
    cs_base = _cs_base()
    manager = _tokens().get("MASTER_MANAGER_USER", "")
    # fresh token, scoped to this teammate; the password is derived, not stored
    token = _login(cs_base, teammate, derive_password("teammate", teammate))

    # burn the code only now that issuance succeeded
    rec["used_at"] = int(time.time())
    _save_store(store)

    return {
        **_recovery_registry().manifest(),
        "master_hs_url": advertised,         # tailnet URL for the teammate's uplink
        "master_user": mxid,
        "master_token": token,
        "manager_mxid": manager,
        "master_space": space,
    }


def _recovery_registry():
    return Registry(os.path.join(os.path.dirname(STATE_FILE), "recovery.local.json"))


def issue_recovery(token, install_id, recovery_token):
    if not token:
        raise HttpError(401, "missing bearer token")
    who = _whoami(_cs_base(), token)
    if not who:
        raise HttpError(401, "invalid or expired token")
    user = next((name for name in known_teammates()
                 if _tokens().get("MASTER_%s_USER" % _key(name)) == who), None)
    if not user or who == _manager_mxid():
        raise HttpError(403, "recovery is scoped to an enrolled teammate")
    return _recovery_registry().issue(user, install_id, recovery_token)


def recover_pairing(install_id, recovery_token, authority):
    with _recovery_registry().authorized(install_id, recovery_token, authority) as (user, manifest):
        if user not in known_teammates():
            raise RecoveryError("Pairing is no longer enrolled")
        advertised = _advertised_hs_url()
        account = provision_account(user)
        token, mxid = account["token"], account["mxid"]
        U = _key(user)
        space = _tokens().get("MASTER_SPACE_%s" % U, "")
        status = 404
        if space:
            status, _ = _request("GET", _cs_base() + "/_matrix/client/v3/rooms/"
                + urllib.parse.quote(space, safe="") + "/state/m.room.create/",
                headers={"Authorization": "Bearer " + token})
        if status in (403, 404):
            space = _create_space(_cs_base(), token, user)
        elif status != 200:
            raise EnrollError("Cannot verify recovery destination")
        _upsert_shell_vars(STATE_FILE, {"SPACE_%s" % U: space}, "# Master provisioning state")
        _upsert_shell_vars(TOKENS_FILE, {"MASTER_%s_USER" % U: mxid,
            "MASTER_%s_TOKEN" % U: token, "MASTER_SPACE_%s" % U: space}, "# Master scoped tokens")
        return dict(manifest, master_hs_url=advertised, master_user=mxid, master_token=token,
                    master_space=space, manager_mxid=_manager_mxid())


# ------------------------------------------------------------------ admin: add-teammate
#
# A manager-authenticated console action (POST /admin/add-teammate) that
# provisions a brand-new teammate slot end to end — register the account via
# the registration shared secret, create its read-only "space:<name>" with
# @manager invited at power level 0, append it to tokens.local /
# .provision-state.local WITHOUT clobbering existing teammates, and mint a
# one-time enrollment code. It mirrors master/provision.sh's shapes exactly.
#
# Security: EVERY path here first proves the caller is EXACTLY @manager:master
# (whoami against the master CS API). A non-manager (or tokenless) caller is
# refused with 401/403 and NOTHING is provisioned or minted. The shared secret
# and every access token stay out of responses and logs.

def _server_name():
    """The master server_name, derived from the provisioned manager mxid."""
    mgr = _manager_mxid()
    return mgr.split(":", 1)[1] if ":" in mgr else "master"


def _manager_mxid():
    """The provisioned manager mxid (tokens.local), default @manager:master."""
    return _tokens().get("MASTER_MANAGER_USER") or "@manager:master"


def _shared_secret():
    """The registration shared secret, read the same shell-var way as the rest
    (synapse/.secrets.local, produced mode 600 by setup.sh). Never logged/returned."""
    s = _parse_shell_vars(SECRETS_FILE).get("REGISTRATION_SHARED_SECRET")
    if not s:
        raise EnrollError("registration shared secret unavailable")
    return s


def _key(user):
    """Shell-var key segment for a teammate, matching provision.sh's upper():
    uppercase, non-alphanumeric -> '_'. Console usernames are validated to
    [a-z0-9]+ so this is a plain uppercase, keeping known_teammates() in sync."""
    return re.sub(r"[^A-Z0-9]", "_", user.upper())


def _request(method, url, headers=None, data=None, timeout=30):
    """Blocking JSON request that returns (status, body_bytes) even on HTTP
    errors (so whoami/register error bodies can be inspected, not raised)."""
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.getcode(), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _whoami(cs_base, token):
    """Resolve a bearer token to its mxid via the CS API, or None if invalid."""
    status, body = _request(
        "GET", cs_base + "/_matrix/client/v3/account/whoami",
        headers={"Authorization": "Bearer " + token})
    if status != 200:
        return None
    try:
        return json.loads(body).get("user_id")
    except (ValueError, TypeError):
        return None


def _require_manager(token):
    """Prove the caller is EXACTLY the manager before anything is provisioned.

    Raises HttpError(401) for a missing/invalid token and HttpError(403) for a
    valid token that is not @manager:master. Returns the manager mxid on success.
    """
    if not token:
        raise HttpError(401, "missing bearer token")
    who = _whoami(_cs_base(), token)
    if who is None:
        raise HttpError(401, "invalid or expired token")
    manager = _manager_mxid()
    # Accept ONLY the one configured manager mxid; reject every other caller.
    # (Was `who != manager or who != "@manager:master"` — a tautology that is
    # true for every `who`, so it rejected everyone once the manager was renamed
    # and only ever "worked" by the default naming coincidence. AUDIT F4.)
    if who != manager:
        raise HttpError(403, "not authorized: caller is not the manager")
    return manager


def _register_account(cs_base, secret, user, password):
    """Register @user via the register_new_matrix_user nonce+HMAC shared-secret
    flow against the CS API. Returns True if created, False if it already
    exists; raises EnrollError on any other failure. The password is sent to
    Synapse only; neither it nor the secret is ever logged or returned."""
    status, body = _request("GET", cs_base + "/_synapse/admin/v1/register")
    if status != 200:
        raise EnrollError("register nonce request failed (HTTP %d)" % status)
    try:
        nonce = json.loads(body)["nonce"]
    except (ValueError, KeyError, TypeError):
        raise EnrollError("register nonce response malformed")
    mac = hmac.new(secret.encode(), None, hashlib.sha1)
    for part in (nonce, user, password):
        mac.update(part.encode())
        mac.update(b"\x00")
    mac.update(b"notadmin")
    payload = json.dumps({
        "nonce": nonce, "username": user, "password": password,
        "admin": False, "mac": mac.hexdigest(),
    }).encode()
    status, body = _request(
        "POST", cs_base + "/_synapse/admin/v1/register", data=payload)
    if status == 200:
        return True
    txt = body.decode("utf-8", "replace")
    if "already taken" in txt or "M_USER_IN_USE" in txt:
        return False
    raise EnrollError("account registration failed (HTTP %d)" % status)


def _create_space(cs_base, token, user):
    """Create 'space:<user>' owned by the teammate with @manager invited
    read-only — power levels IDENTICAL to provision.sh's create_space. Called
    with the teammate's OWN token so they own the room."""
    server = _server_name()
    manager_mxid = _manager_mxid()
    user_mxid = "@%s:%s" % (user, server)
    body = json.dumps({
        "name": "space:%s" % user,
        "topic": "Read-only master space for %s" % user_mxid,
        "preset": "private_chat",
        "creation_content": {"type": "m.space"},
        "invite": [manager_mxid],
        "power_level_content_override": {
            "events_default": 50, "state_default": 50, "invite": 50,
            "kick": 50, "ban": 50, "redact": 50, "users_default": 0,
            "users": {user_mxid: 100, manager_mxid: 0},
        },
    }).encode()
    status, resp = _request(
        "POST", cs_base + "/_matrix/client/v3/createRoom",
        headers={"Authorization": "Bearer " + token}, data=body)
    if status != 200:
        raise EnrollError("space creation failed (HTTP %d)" % status)
    try:
        return json.loads(resp)["room_id"]
    except (ValueError, KeyError, TypeError):
        raise EnrollError("space creation response malformed")


def _roster_add(roster_str, user):
    """Append user to a space-separated roster string, de-duplicated, order kept."""
    parts = roster_str.split() if roster_str else []
    if user not in parts:
        parts.append(user)
    return " ".join(parts)


def _roster_remove(roster_str, user):
    """Drop every copy of user from a space-separated roster string."""
    return " ".join(p for p in (roster_str.split() if roster_str else []) if p != user)


def _burn_teammate_codes(teammate):
    """Drop every enrollment-code record for this teammate (used or not)."""
    store = _load_store()
    codes = store.get("codes") or {}
    store["codes"] = {h: rec for h, rec in codes.items()
                      if rec.get("teammate") != teammate}
    _save_store(store)


def _upsert_shell_vars(path, updates, header):
    """Rewrite a KEY='value' shell-var file mode 600, preserving EVERY existing
    key (so existing teammates like jkali are never clobbered) and setting/
    appending the given updates. Values may not contain a single quote."""
    for k, v in updates.items():
        if "'" in str(v):
            raise EnrollError("refusing to persist a value containing a quote")
    existing = _parse_shell_vars(path)   # ordered = file order
    existing.update(updates)             # updates in place; new keys appended
    lines = [header]
    for k, v in existing.items():
        lines.append("%s='%s'" % (k, v))
    payload = ("\n".join(lines) + "\n").encode()
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(payload)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def add_teammate(token, username, enroll_url=None):
    """Manager-authenticated: provision a new teammate slot + mint a code.

    Order: (1) prove the caller is the manager — else raise HttpError and do
    nothing; (2) if the teammate is already provisioned, skip straight to
    minting (idempotent); (3) otherwise register the account, create its
    read-only space, and append it to tokens.local / .provision-state.local
    without clobbering existing teammates; (4) mint a one-time enrollment code;
    (5) return the console-facing contract.
    """
    _require_manager(token)   # raises HttpError(401/403) before any side effect

    user = (username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9]{1,64}", user or ""):
        raise EnrollError("invalid username (use lowercase letters and digits)")
    if user == "manager":
        raise EnrollError("username 'manager' is reserved")

    cs_base = _cs_base()
    server = _server_name()

    if user not in known_teammates():
        secret = _shared_secret()
        password = derive_password("teammate", user)  # derived, never stored
        created = _register_account(cs_base, secret, user, password)
        if not created:
            # Account exists on the server but we hold no space/roster entry
            # for it (not console-managed). Deliberately refuse rather than
            # silently adopt it — even though the derived password might now
            # log it in, an unmanaged account's provenance is unknown.
            raise EnrollError(
                "@%s:%s already exists but is not managed here" % (user, server))
        tok = _login(cs_base, user, password)      # fresh, scoped to this user
        space = _create_space(cs_base, tok, user)  # created as the teammate
        U = _key(user)
        st = _state()
        _upsert_shell_vars(STATE_FILE, {
            "SPACE_%s" % U: space,
            "TEAMMATES": _roster_add(st.get("TEAMMATES", ""), user),
        }, "# matrix-master provisioning state (mode 600, gitignored). Do NOT commit.")
        toks = _tokens()
        _upsert_shell_vars(TOKENS_FILE, {
            "MASTER_%s_USER" % U: "@%s:%s" % (user, server),
            "MASTER_%s_TOKEN" % U: tok,
            "MASTER_SPACE_%s" % U: space,
            "MASTER_TEAMMATES": _roster_add(toks.get("MASTER_TEAMMATES", ""), user),
        }, "# matrix-master access tokens — mode 600, gitignored. Do NOT commit.")

    code = mint(user)   # reuses existing single-use / hashed-store mint logic
    if not enroll_url:
        enroll_url = (os.environ.get("ENROLL_PUBLIC_URL")
                      or _tokens().get("ENROLL_PUBLIC_URL")
                      or ("http://127.0.0.1:%d" % DEFAULT_SERVE_PORT)).rstrip("/")
    redeem_cmd = "bash agents/uplink/link.sh '%s' '%s'" % (enroll_url, code)
    return {"username": user, "code": code,
            "enroll_url": enroll_url, "redeem_cmd": redeem_cmd}


def _deactivate_account(cs_base, token, localpart, password):
    """Deactivate the signed-in account (CS API + UIA password), same shape as
    _change_password. erase=True asks Synapse to GDPR-erase where it can."""
    url = cs_base + "/_matrix/client/v3/account/deactivate"
    headers = {"Authorization": "Bearer " + token}
    body = {"erase": True}
    status, resp = _request("POST", url, headers=headers,
                            data=json.dumps(body).encode())
    if status == 200:
        return
    if status != 401:
        raise EnrollError("deactivate refused (HTTP %d)" % status)
    try:
        session = json.loads(resp)["session"]
    except (ValueError, KeyError, TypeError):
        raise EnrollError("deactivate: malformed UIA challenge")
    body["auth"] = {
        "type": "m.login.password",
        "identifier": {"type": "m.id.user", "user": localpart},
        "password": password,
        "session": session,
    }
    status, _resp = _request("POST", url, headers=headers,
                             data=json.dumps(body).encode())
    if status != 200:
        raise EnrollError("deactivate failed (HTTP %d)" % status)


def _leave_teammate_rooms(cs_base, manager_token, mxid):
    """Leave every joined room whose m.room.create sender is this teammate.

    Best-effort: a failed leave on one room does not abort the rest. The
    manager is PL 0 in these rooms and can still leave them.
    """
    headers = {"Authorization": "Bearer " + manager_token}
    status, body = _request(
        "GET", cs_base + "/_matrix/client/v3/joined_rooms", headers=headers)
    if status != 200:
        return
    try:
        rooms = json.loads(body).get("joined_rooms") or []
    except (ValueError, TypeError):
        return
    for rid in rooms:
        if not isinstance(rid, str) or not rid.startswith("!"):
            continue
        enc = urllib.parse.quote(rid, safe="")
        st, ev = _request(
            "GET", cs_base + "/_matrix/client/v3/rooms/" + enc + "/state/m.room.create",
            headers=headers)
        if st != 200:
            continue
        try:
            sender = json.loads(ev).get("sender")
        except (ValueError, TypeError):
            continue
        if sender != mxid:
            continue
        _request("POST", cs_base + "/_matrix/client/v3/rooms/" + enc + "/leave",
                 headers=headers, data=b"{}")


def delete_teammate(token, username):
    """Manager-authenticated: deactivate a console-managed teammate + drop roster.

    Order: (1) prove the caller is the manager; (2) username must be a
    known roster localpart, never 'manager'; (3) try to log in as that
    teammate and deactivate (already-deactivated -> skip); (4) manager
    leaves rooms that teammate created; (5) drop tokens.local /
    .provision-state.local keys and burn enrollment codes.
    """
    _require_manager(token)

    user = (username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9]{1,64}", user or ""):
        raise EnrollError("invalid username (use lowercase letters and digits)")
    if user == "manager":
        raise EnrollError("username 'manager' is reserved")
    if user not in known_teammates():
        raise EnrollError("unknown or unprovisioned teammate: %s" % user)

    _recovery_registry().revoke_user(user)
    cs_base = _cs_base()
    mxid = "@%s:%s" % (user, _server_name())
    password = derive_password("teammate", user)
    teammate_tok = _try_login(cs_base, user, password)
    if teammate_tok:
        _deactivate_account(cs_base, teammate_tok, user, password)
    _leave_teammate_rooms(cs_base, token, mxid)

    U = _key(user)
    toks = _tokens()
    st = _state()
    _remove_shell_vars(TOKENS_FILE, [
        "MASTER_%s_USER" % U, "MASTER_%s_TOKEN" % U, "MASTER_SPACE_%s" % U,
    ])
    _upsert_shell_vars(TOKENS_FILE, {
        "MASTER_TEAMMATES": _roster_remove(toks.get("MASTER_TEAMMATES", ""), user),
    }, "# matrix-master access tokens — mode 600, gitignored. Do NOT commit.")
    _remove_shell_vars(STATE_FILE, ["SPACE_%s" % U, "PW_%s" % U])
    _upsert_shell_vars(STATE_FILE, {
        "TEAMMATES": _roster_remove(st.get("TEAMMATES", ""), user),
    }, "# matrix-master provisioning state (mode 600, gitignored). Do NOT commit.")
    _burn_teammate_codes(user)
    return {"username": user, "deleted": True}


# ------------------------------------------------------------------ HTTP serve
_notifications_service = None
_notifications_init_lock = RLock()


def _recruiting_scope(bearer, usage=False):
    """Only the hash of the integration credential lives on this server."""
    if not bearer:
        raise HttpError(401, 'Recruiting reader authentication required')
    try:
        filename = 'central-usage.local.json' if usage else 'recruiting-reader.local.json'
        with open(os.path.join(DATA_DIR, filename)) as stream:
            config = json.load(stream)
        digest = hashlib.sha256(bearer.encode()).hexdigest()
        if (isinstance(config, dict) and isinstance(config.get('token_sha256'), str)
                and re.fullmatch('[0-9a-f]{64}', config['token_sha256'])
                and hmac.compare_digest(digest, config['token_sha256'])):
            if usage and config.get('scope') == 'all_shared':
                return None
            if not usage and isinstance(config.get('list_id'), str) and re.fullmatch(
                    r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', config['list_id']):
                return config['list_id']
    except (OSError, ValueError):
        pass
    raise HttpError(403, 'Recruiting reader unavailable')


def _control_request(data):
    """Private worker proxy. Each caller authorizes its own allowed actions."""
    status, raw = _request('POST', 'http://127.0.0.1:8023/control',
                           headers={'Authorization': 'Bearer ' + _tokens()['MASTER_MANAGER_TOKEN'],
                                    'Content-Type': 'application/json'},
                           data=json.dumps(data).encode(), timeout=90)
    if status != 200:
        raise ValueError('Control request unavailable or refused')
    return json.loads(raw)


def _notifications():
    with _notifications_init_lock:
        return _notifications_unlocked()


def _notifications_unlocked():
    global _notifications_service
    if _notifications_service is None:
        try:
            from .notifications import Notifications
        except ImportError:
            from notifications import Notifications
        def matrix(path):
            token = _tokens().get('MASTER_MANAGER_TOKEN')
            if not token:
                raise RuntimeError('Manager reader unavailable')
            status, body = _request('GET', _cs_base() + '/_matrix/client/v3' + path,
                                    headers={'Authorization': 'Bearer ' + token}, timeout=15)
            if status in (403, 404):
                raise ValueError('Conversation is no longer shared')
            if status != 200:
                raise RuntimeError('Master reader unavailable')
            return json.loads(body)
        def roster():
            tokens = _tokens()
            return {tokens.get('MASTER_' + name.upper() + '_USER'): tokens.get('MASTER_SPACE_' + name.upper())
                    for name in tokens.get('MASTER_TEAMMATES', '').split()}
        canonical = _control_request if os.path.isfile(os.path.join(DATA_DIR, 'control.local', 'enabled')) else None
        _notifications_service = Notifications(os.path.join(DATA_DIR, 'notifications.local'), matrix, roster, canonical=canonical)
        _notifications_service.start()
    return _notifications_service


# Enrollment redemption and roster mutations remain serialized. Control and
# notification requests may call back into the CRM verifier, so they must not
# occupy the enrollment server's only request thread while waiting.
_admin_mutation_lock = RLock()

def _make_handler():
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def log_message(self, *a):  # quiet; avoid noisy stderr access logs
            pass

        # CORS: the admin + exchange endpoints are reachable from the manager
        # console browser origin ONLY (never "*"). Applied only on those
        # responses; health carries no CORS headers.
        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", CONSOLE_ORIGIN)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")

        def _json(self, code, obj, cors=False):
            payload = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if self.path in ('/admin/recruiting/read', '/admin/recruiting/usage'):
                self.send_header('Cache-Control', 'no-store')
            if cors:
                self._cors()
            self.end_headers()
            self.wfile.write(payload)

        def _read_json_body(self):
            raw = read_body(self, 65536)
            data = json.loads(raw or b"{}")
            if not isinstance(data, dict):
                raise ValueError("request must be an object")
            return data

        def _bearer(self):
            auth = self.headers.get("Authorization", "") or ""
            if auth[:7].lower() == "bearer ":
                return auth[7:].strip()
            return None

        def _public_enroll_url(self):
            env = os.environ.get("ENROLL_PUBLIC_URL")
            if env:
                return env.rstrip("/")
            # tokens.local is recorded by master/tailscale-serve.sh — prefer it
            # over the Host header: a manager console calling over loopback
            # would otherwise mint an enroll URL no teammate can reach.
            tok = _tokens().get("ENROLL_PUBLIC_URL")
            if tok:
                return tok.rstrip("/")
            host = self.headers.get("Host")
            if host:
                return "http://" + host
            return "http://127.0.0.1:%d" % DEFAULT_SERVE_PORT

        def do_OPTIONS(self):
            if self.path in ("/admin/add-teammate", "/admin/delete-teammate", "/admin/crm-room", "/admin/control", "/admin/notifications", "/admin/notifications/receipt", "/enroll/exchange"):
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
            if self.path == "/enroll/health":
                self._json(200, {"status": "ok"})
            elif self.path == "/enroll/manifest":
                self._json(200, _recovery_registry().manifest())
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path in ('/admin/recruiting/read', '/admin/recruiting/usage', '/admin/control', '/admin/notifications', '/admin/notifications/receipt'):
                return self._post()
            with _admin_mutation_lock:
                return self._post()

        def _post(self):
            if self.path in ('/admin/recruiting/read', '/admin/recruiting/usage'):
                try:
                    token = self._bearer()
                    usage = self.path == '/admin/recruiting/usage'
                    scope = _recruiting_scope(token, usage)
                    data = self._read_json_body()
                    if usage:
                        if set(data) - {'after'} or not isinstance(data.get('after',''), str) or len(data.get('after','')) > 64:
                            raise ValueError('Invalid usage cursor')
                        query = {'action':'central_messenger_usage', 'after':data.get('after','')}
                    elif ('binding_id' in data and set(data) <= {'binding_id', 'query', 'room_id', 'cursor'}
                            and all(isinstance(v, str) and 0 < len(v) < 2048 for v in data.values())
                            and ('cursor' not in data or ('room_id' in data and 'query' not in data))):
                        query = dict(data, action='candidate_activity')
                    elif (data.get('view') == 'central_messenger_usage' and set(data) <= {'view', 'after'}
                            and isinstance(data.get('after', ''), str) and len(data.get('after', '')) <= 64):
                        query = {'action': 'central_messenger_usage', 'after': data.get('after', '')}
                    elif set(data) <= {'after'} and isinstance(data.get('after', ''), str):
                        query = {'action': 'candidate_roster', 'after': data.get('after', '')}
                    else:
                        raise ValueError('Invalid recruiting read')
                    result = _control_request(dict(query, list_id=scope, hosted_reader=True))
                    if _recruiting_scope(token, usage) != scope:
                        raise HttpError(403, 'Recruiting reader scope changed')
                    self._json(200, result)
                except HttpError as error:
                    self._json(error.status, {'error': str(error)})
                except (ValueError, TypeError):
                    self._json(400, {'error': 'Recruiting read unavailable'})
                except Exception:
                    self._json(503, {'error': 'Recruiting service unavailable'})
                return
            if self.path == '/admin/control':
                try:
                    _require_manager(self._bearer())
                    result = _control_request(self._read_json_body())
                    self._json(200, result, cors=True)
                except HttpError as error:
                    self._json(error.status, {'error': str(error)}, cors=True)
                except (ValueError, TypeError):
                    self._json(400, {'error': 'Control request unavailable or refused'}, cors=True)
                except Exception:
                    self._json(503, {'error': 'Telegram control is temporarily unavailable'}, cors=True)
                return
            if self.path == '/admin/notifications/receipt':
                # Opaque per-delivery capability; deliberately cannot read data,
                # trigger pushes or change follows. No browser-stored bearer.
                try:
                    result = _notifications().receipt(self._read_json_body())
                    self._json(200, result, cors=True)
                except (ValueError, TypeError):
                    self._json(403, {'error': 'Invalid notification receipt'}, cors=True)
                except Exception:
                    self._json(503, {'error': 'Notifications are temporarily unavailable'}, cors=True)
                return
            if self.path == '/admin/notifications':
                try:
                    _require_manager(self._bearer())
                    data = self._read_json_body()
                    result = _notifications().handle(data)
                    self._json(200, result, cors=True)
                except HttpError as error:
                    self._json(error.status, {'error': str(error)}, cors=True)
                except (ValueError, TypeError) as error:
                    self._json(400, {'error': str(error)}, cors=True)
                except Exception:
                    self._json(503, {'error': 'Notifications are temporarily unavailable'}, cors=True)
                return
            if self.path == "/admin/crm-room":
                self._admin_crm_room()
                return
            if self.path in ("/enroll/recovery/issue", "/enroll/recovery"):
                try:
                    data = self._read_json_body()
                    if self.path.endswith("/issue"):
                        result = issue_recovery(self._bearer(), data.get("install_id"), data.get("recovery_token"))
                    else:
                        result = recover_pairing(data.get("install_id"), data.get("recovery_token"), data.get("master_authority_id"))
                    self._json(200, result)
                except HttpError as error:
                    self._json(error.status, {"error": str(error)})
                except RecoveryError as error:
                    self._json(403, {"error": str(error)})
                except (ValueError, TypeError, TimeoutError):
                    self._json(400, {"error": "malformed recovery request"})
                except Exception:
                    self._json(502, {"error": "recovery currently unavailable"})
                return
            if self.path == "/admin/add-teammate":
                self._admin_add_teammate()
                return
            if self.path == "/admin/delete-teammate":
                self._admin_delete_teammate()
                return
            if self.path != "/enroll/exchange":
                self._json(404, {"error": "not found"})
                return
            try:
                data = self._read_json_body()
                code = data.get("code")
            except (ValueError, TypeError, TimeoutError):
                self._json(400, {"error": "malformed request"}, cors=True)
                return
            if not code or not isinstance(code, str):
                self._json(400, {"error": "missing code"}, cors=True)
                return
            try:
                self._json(200, exchange(code), cors=True)
            except EnrollError as e:
                # refuse used/expired/invalid codes with 403 Forbidden
                self._json(403, {"error": str(e)}, cors=True)
            except Exception as e:  # e.g. master unreachable during login
                self._json(502, {"error": "issuance failed: %s" % e}, cors=True)

        def _admin_crm_room(self):
            token = self._bearer()
            try:
                manager = _require_manager(token)
            except HttpError as error:
                self.close_connection = True
                self._json(error.status, {"error": str(error)}, cors=True)
                return
            except Exception:
                self.close_connection = True
                self._json(502, {"error": "manager authentication unavailable"}, cors=True)
                return
            try:
                if self._read_json_body():
                    raise ValueError("CRM bootstrap takes no parameters")
            except (ValueError, TypeError, TimeoutError):
                self._json(400, {"error": "CRM bootstrap requires an empty object"}, cors=True)
                return
            try:
                result = ensure_crm_room(request=_request, cs_base=_cs_base(),
                                         token=token, manager_mxid=manager)
                self._json(200, result, cors=True)
            except CRMRoomError as error:
                self._json(409, {"error": str(error)}, cors=True)
            except Exception:
                self._json(502, {"error": "CRM bootstrap unavailable"}, cors=True)

        def _admin_add_teammate(self):
            token = self._bearer()
            try:
                _require_manager(token)
            except HttpError as e:
                self.close_connection = True
                self._json(e.status, {"error": str(e)}, cors=True)
                return
            except Exception:
                self.close_connection = True
                self._json(502, {"error": "manager authentication unavailable"}, cors=True)
                return
            try:
                data = self._read_json_body()
            except (ValueError, TypeError, TimeoutError):
                self._json(400, {"error": "malformed request"}, cors=True)
                return
            username = data.get("username") if isinstance(data, dict) else None
            try:
                result = add_teammate(token, username, self._public_enroll_url())
                self._json(200, result, cors=True)
            except HttpError as e:              # 401 no/invalid token, 403 not manager
                self._json(e.status, {"error": str(e)}, cors=True)
            except EnrollError as e:            # bad username / provisioning refusal
                self._json(400, {"error": str(e)}, cors=True)
            except Exception as e:              # e.g. master unreachable mid-provision
                self._json(502, {"error": "add-teammate failed: %s" % e}, cors=True)

        def _admin_delete_teammate(self):
            token = self._bearer()
            try:
                _require_manager(token)
            except HttpError as e:
                self.close_connection = True
                self._json(e.status, {"error": str(e)}, cors=True)
                return
            except Exception:
                self.close_connection = True
                self._json(502, {"error": "manager authentication unavailable"}, cors=True)
                return
            try:
                data = self._read_json_body()
            except (ValueError, TypeError, TimeoutError):
                self._json(400, {"error": "malformed request"}, cors=True)
                return
            username = data.get("username") if isinstance(data, dict) else None
            try:
                result = delete_teammate(token, username)
                self._json(200, result, cors=True)
            except HttpError as e:
                self._json(e.status, {"error": str(e)}, cors=True)
            except EnrollError as e:
                self._json(400, {"error": str(e)}, cors=True)
            except Exception as e:
                self._json(502, {"error": "delete-teammate failed: %s" % e}, cors=True)

    return Handler


def serve(host, port):
    from http.server import ThreadingHTTPServer
    httpd = ThreadingHTTPServer((host, port), _make_handler())
    if os.path.isdir(os.path.join(DATA_DIR, 'notifications.local')):
        _notifications()  # Resume persisted follows even with every browser closed.
    sys.stderr.write("[enroll] serving on http://%s:%d (loopback)\n"
                     % (host, port))
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


# ------------------------------------------------------------------ CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="teammate uplink enrollment")
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("mint", help="mint a single-use code for a teammate")
    m.add_argument("teammate")
    m.add_argument("--ttl", type=int, default=None,
                   help="code lifetime in seconds (default %d)" % DEFAULT_TTL)

    x = sub.add_parser("exchange", help="redeem a code -> scoped enrollment json")
    x.add_argument("code")

    s = sub.add_parser("serve", help="loopback exchange endpoint for the uplink")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8019)

    pa = sub.add_parser("provision-account",
                        help="register-if-absent + login (migrating to the "
                             "configured password); prints {mxid, token, migrated}")
    pa.add_argument("localpart")
    pa.add_argument("--manager", action="store_true")

    pw = sub.add_parser("password",
                        help="print the configured password for an account "
                             "(secret: never redirect to a file)")
    pw.add_argument("localpart")
    pw.add_argument("--manager", action="store_true")

    args = ap.parse_args(argv)
    if args.cmd == "provision-account":
        try:
            print(json.dumps(provision_account(args.localpart, manager=args.manager)))
        except (EnrollError, urllib.error.URLError, OSError) as e:
            sys.stderr.write("enroll: provision-account %s: %s\n" % (args.localpart, e))
            return 2
        return 0
    if args.cmd == "password":
        try:
            print(account_password("manager" if args.manager else "teammate",
                                   args.localpart))
        except EnrollError as e:
            sys.stderr.write("enroll: %s\n" % e)
            return 2
        return 0
    if args.cmd == "mint":
        try:
            print(mint(args.teammate, args.ttl))
        except EnrollError as e:
            sys.stderr.write("enroll: %s\n" % e)
            return 2
        return 0
    if args.cmd == "exchange":
        try:
            print(json.dumps(exchange(args.code), indent=2))
        except EnrollError as e:
            sys.stderr.write("enroll: refused: %s\n" % e)
            return 3
        return 0
    if args.cmd == "serve":
        serve(args.host, args.port)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
