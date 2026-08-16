#!/usr/bin/env bash
# Start the PLKG web dashboard and open it in a browser.
# Launched by PLKG-Dashboard.desktop, or run directly.
#
# Serves a self-contained page (no CDN, works offline) that renders the anatomy
# of the current exchange: which key bits disagreed, what crossed the wire,
# which symbols RS corrected, and whether both sides derived the same SRTP key.
#
# MONITORING ONLY -- reads event logs, takes no part in the protocol. Binds to
# localhost, because the event files contain key bits unless alice/bob were run
# with --no-event-keys.

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Site config, if present. Keeps addresses and paths out of the code and out of
# the repo (demo.env is gitignored). See demo.env.example.
# shellcheck disable=SC1091
[ -f ./demo.env ] && . ./demo.env

PORT="${PORT:-8778}"
ALICE_EVENTS="${ALICE_EVENTS:-/tmp/plkg_alice_events.jsonl}"
BOB_HOST="${BOB_HOST:-192.168.1.52}"
BOB_EVENTS="${BOB_EVENTS:-/tmp/plkg_bob_events.jsonl}"
PY="${PY:-/home/caai/sionna-rk/env/bin/python}"
[ -x "$PY" ] || PY=python3

URL="http://127.0.0.1:${PORT}/"

printf '\033[1m  PLKG DASHBOARD\033[0m\n\n'

if curl -s -m 2 -o /dev/null "$URL" 2>/dev/null; then
    printf '  server already running on port %s\n' "$PORT"
else
    printf '  starting server on port %s ...\n' "$PORT"
    # Bob's events live on the UE host; the server pulls them on a timer, so a
    # dead SSH path degrades freshness instead of hanging the page.
    "$PY" -u web_view.py --port "$PORT" \
        --alice "$ALICE_EVENTS" \
        --bob-remote "${BOB_HOST}:${BOB_EVENTS}" \
        > /tmp/plkg_webview.log 2>&1 &
    for _ in $(seq 1 40); do
        curl -s -m 1 -o /dev/null "$URL" 2>/dev/null && break
        sleep 0.25
    done
    if ! curl -s -m 2 -o /dev/null "$URL" 2>/dev/null; then
        printf '\033[1;31m  server failed to start:\033[0m\n'
        sed 's/^/    /' /tmp/plkg_webview.log
        exit 1
    fi
fi

printf '  \033[1;32m%s\033[0m\n\n' "$URL"
printf '  alice events : %s\n' "$ALICE_EVENTS"
printf '  bob events   : %s:%s\n' "$BOB_HOST" "$BOB_EVENTS"
printf '  \033[2mmonitoring only -- takes no part in the protocol\033[0m\n\n'

if [ ! -s "$ALICE_EVENTS" ]; then
    printf '  \033[33mNo exchange recorded yet.\033[0m Run one with:  \033[1m./run_exchange.sh\033[0m\n\n'
fi

command -v xdg-open >/dev/null && xdg-open "$URL" >/dev/null 2>&1 &

printf '  log: /tmp/plkg_webview.log\n'
printf '  the server keeps running in the background; stop it with:\n'
printf '    kill %s\n' "$(pgrep -f 'python.*web_view[.]py' | head -1 || echo '<pid>')"
