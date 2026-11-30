# Google Messages connection helper

`connect.py` provides the provisioning transport and CLI; `connect_server.py`
serves the local Beepa UI on `127.0.0.1:8020` by default. Isolated installations
set `BEEPA_GMESSAGES_PORT` and `BEEPA_APP_PORT` through their owning LaunchAgent;
`helper_config.py` validates these ports. `run-connect.sh` runs it
under launchd. Read the installed plist to find its actual label and paths.

## Connection flow

- `GET /connect/health`: liveness only, no credentials, API calls or CORS.
- `POST /connect/gmessages/status`: reads provisioning status and returns only
  account localparts and connection states; never sends a bot command.
- `POST /connect/gmessages/start`: reads the bridge-owned login list and starts
  Google login with that account as `login_id` override. Reuses saved cookies
  when the bridge can repair them. Multiple accounts fail without guessing.
- `POST /connect/gmessages/session`: accepts `{session: <copied request>}` only
  during the server-held cookies step. `parse_session` accepts cookie JSON or
  the `/web/config` request copied as cURL (bash). It parses data, never executes
  the command, and forwards only the seven Google cookies the bridge supports.
- `POST /connect/gmessages/wait`: waits for phone emoji confirmation using only
  the server-held login ID. The browser cannot select another login ID.

Responses are `session_required`, `waiting` (with emoji), `complete` (with
account localpart), or a fixed error. Every failed/complete bridge attempt clears
local state. Restart abandons/cancels the previous attempt. Invalid session input
can be retried while the cookies step remains active.

The UI never automatically opens a normal signed-in Messages tab. If a new
session is needed, follow the [upstream private-session instructions](https://docs.mau.fi/bridges/go/gmessages/authentication.html):
use one account in private Firefox at
`https://accounts.google.com/AccountChooser?continue=https://messages.google.com/web/config`,
copy that request as cURL (bash), paste into Beepa, then tap the displayed emoji
on the phone. Do not navigate elsewhere in that private session. The CLI accepts
that same input with a hidden prompt. No browser automation is required.

## Security invariants

1. Every POST checks Origin (only `http://127.0.0.1:<app-port>` or
   `http://localhost:<app-port>`, default 8011), JSON Content-Type and `X-Beepa-Connect: 1` before
   reading the body or calling the bridge. Missing, null or foreign origins
   fail closed. CORS preflights allow only those origins and known endpoints.
2. Bodies are limited to 64 KiB and read with a deadline. Only one local login
   may be in progress. Validate server-returned login IDs before path use.
3. Credentials and raw bridge replies never enter logs or client responses.
   The curl provisioning transport uses stdin config, not a shell or secret
   arguments; it returns parsed JSON or an allowlisted error. HTTP failure is
   distinct from transport timeout. Error bodies are never printed.
4. No automatic login at import, process start, on timers or health requests.
   No browser cookie store or Keychain reads. No credential-bearing Matrix
   messages. Private-session input is cleared from the form on submission.
5. Bind only `127.0.0.1`, including when an explicit --host argument is given.

## Validation

Run `python3 tests/unit/gmessages_connect.test.py`,
`node tests/unit/gmessages_connect_ui.test.js`, and
`python3 tests/unit/install_portability.test.py`. These use synthetic inputs and
mocked transports; they cannot send messages or read real credentials.
Health and unauthorized POST checks are safe live. Authorized `/start` is a
real account pairing action, never a routine unattended test. Live completion
requires the user's phone confirmation or private-session login.
