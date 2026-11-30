#!/usr/bin/env bash
# Local Google Messages reconnect helper. Only authorized POSTs may use the
# bridge provisioning API. No browser cookie-store reads or automatic login.
# See gmessages-connect/CLAUDE.md for endpoints and security constraints.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="/Applications/Docker.app/Contents/Resources/bin:${PATH}"
exec "${BEEPA_PYTHON:-/usr/bin/python3}" "${HERE}/connect_server.py" --host 127.0.0.1 --port 8020
