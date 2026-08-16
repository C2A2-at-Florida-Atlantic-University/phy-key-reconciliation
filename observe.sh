#!/usr/bin/env bash
# Live observer for PLKG reconciliation. Launched by PLKG-Observer.desktop, or
# run directly from a terminal.
#
# Renders the anatomy of each exchange as it happens: which key bits disagreed,
# what crossed the wire, which symbols Reed-Solomon corrected, whether both
# sides landed on the same SRTP key.
#
# This is a MONITORING view. It reads event logs written by alice.py and bob.py
# and takes no part in the protocol -- nothing here touches the socket the
# parity travels on.

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Site config, if present. Keeps addresses and paths out of the code and out of
# the repo (demo.env is gitignored). See demo.env.example.
# shellcheck disable=SC1091
[ -f ./demo.env ] && . ./demo.env

BOB_HOST="${BOB_HOST:-192.168.1.52}"
ALICE_EVENTS="${ALICE_EVENTS:-/tmp/plkg_alice_events.jsonl}"
BOB_EVENTS="${BOB_EVENTS:-/tmp/plkg_bob_events.jsonl}"
PY="${PY:-/home/caai/sionna-rk/env/bin/python}"
[ -x "$PY" ] || PY=python3

printf '\033[1m  PLKG RECONCILIATION -- LIVE OBSERVER\033[0m\n\n'
printf '  alice events : %s (local)\n' "$ALICE_EVENTS"
printf '  bob events   : %s:%s\n' "$BOB_HOST" "$BOB_EVENTS"
printf '  \033[2mmonitoring only -- takes no part in the protocol\033[0m\n\n'

if [ ! -f "$ALICE_EVENTS" ]; then
    printf '  \033[33mNo exchange recorded yet.\033[0m\n\n'
    printf '  Run one with:   \033[1m./run_exchange.sh\033[0m\n'
    printf '  or start Alice yourself:\n'
    printf '    ./alice.py --host 192.168.72.129 --demo-seed 2026 --bits 512 \\\n'
    printf '               --once --events %s\n\n' "$ALICE_EVENTS"
    printf '  Waiting for the first exchange ...\n\n'
fi

# --watch re-renders on change, so this stays useful across repeated exchanges
exec "$PY" term_view.py \
    --alice "$ALICE_EVENTS" \
    --bob-remote "${BOB_HOST}:${BOB_EVENTS}" \
    --watch --interval 0.5
