#!/usr/bin/env bash
# Run one reconciliation exchange over the 5G link and record events for the
# observer.
#
#   ./run_exchange.sh                    # synthetic keys, BDR 0.03
#   ./run_exchange.sh 0.06               # synthetic keys at a chosen BDR
#   ./run_exchange.sh --keys A.bits B.bits   # real quantizer output
#
# Alice runs here (gNB host). Bob is started on the UE host and connects back
# over the 5G data path, so the parity crosses the air interface -- not the LAN.

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

ALICE_ADDR="${ALICE_ADDR:-192.168.72.129}"      # gNB host on oai-traffic
PORT="${PORT:-54321}"
BOB_HOST="${BOB_HOST:-192.168.1.52}"            # UE host, for launching Bob
BOB_DIR="${BOB_DIR:-~/reconciliation_pipeline}"
ALICE_EVENTS="${ALICE_EVENTS:-/tmp/plkg_alice_events.jsonl}"
BOB_EVENTS="${BOB_EVENTS:-/tmp/plkg_bob_events.jsonl}"
SEED="${SEED:-2026}"
BITS="${BITS:-512}"
PY="${PY:-/home/caai/sionna-rk/env/bin/python}"
[ -x "$PY" ] || PY=python3

KEY_A=""; KEY_B=""; BDR="0.03"
if [ "${1:-}" = "--keys" ]; then
    KEY_A="${2:?need Alice's key file}"; KEY_B="${3:?need Bob's key file}"
elif [ -n "${1:-}" ]; then
    BDR="$1"
fi

red()  { printf '\033[1;31m%s\033[0m\n' "$*"; }
grn()  { printf '\033[1;32m%s\033[0m\n' "$*"; }
dim()  { printf '\033[2m%s\033[0m\n' "$*"; }

# --- preflight: the things that actually go wrong
printf '\033[1m  preflight\033[0m\n'
if ! docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^oai-gnb$'; then
    red "  gNB not running. Start it:  cd /home/caai/sionna-rk && ./scripts/start_system.sh x410"
    exit 1
fi
dim "  gNB up"

if ! ip -4 addr show oai-traffic 2>/dev/null | grep -q "$ALICE_ADDR"; then
    red "  $ALICE_ADDR is not on oai-traffic. Check: ip -4 addr show oai-traffic"
    exit 1
fi
dim "  Alice address $ALICE_ADDR present on oai-traffic"

UE_IP=$(ssh -o ConnectTimeout=5 -o BatchMode=yes "$BOB_HOST" \
        'ip -4 -br addr show oaitun_ue1 2>/dev/null | awk "{print \$3}"' 2>/dev/null)
if [ -z "$UE_IP" ]; then
    red "  UE not attached on $BOB_HOST (no oaitun_ue1)."
    dim  "  Attach it:  ~/Desktop/NR-UE-b210-band77-51prb.sh 001010000000004 26 3113EE5"
    exit 1
fi
dim "  UE attached: $UE_IP"

# confirm the parity will actually traverse the air, not the LAN
VIA=$(ssh -o ConnectTimeout=5 -o BatchMode=yes "$BOB_HOST" \
      "ip route get $ALICE_ADDR 2>/dev/null | head -1" 2>/dev/null)
case "$VIA" in
    *oaitun_ue1*) dim "  route to Alice goes over the 5G link" ;;
    *)            red "  WARNING: UE reaches Alice via: $VIA"
                  red "  that is NOT the air interface -- parity would cross the LAN" ;;
esac

# --- run
printf '\n\033[1m  exchange\033[0m\n'
rm -f "$ALICE_EVENTS"
ssh -o BatchMode=yes "$BOB_HOST" "rm -f $BOB_EVENTS" 2>/dev/null

if [ -n "$KEY_A" ]; then
    A_ARGS="--key-file $KEY_A"
    B_ARGS="--key-file $KEY_B"
    dim "  keys: from file (real quantizer output)"
else
    A_ARGS="--demo-seed $SEED --bits $BITS"
    B_ARGS="--demo-seed $SEED --bits $BITS --demo-bdr $BDR"
    dim "  keys: synthetic, seed $SEED, target BDR $BDR"
fi

"$PY" -u alice.py --host "$ALICE_ADDR" --port "$PORT" $A_ARGS --once \
      --events "$ALICE_EVENTS" > /tmp/plkg_alice.log 2>&1 &
ALICE_PID=$!
trap 'kill $ALICE_PID 2>/dev/null' EXIT

for _ in $(seq 1 40); do
    grep -q listening /tmp/plkg_alice.log 2>/dev/null && break
    sleep 0.25
done
grep -q listening /tmp/plkg_alice.log || { red "  Alice failed to listen:"; cat /tmp/plkg_alice.log; exit 1; }
dim "  Alice listening on $ALICE_ADDR:$PORT"

ssh -o BatchMode=yes "$BOB_HOST" \
    "cd $BOB_DIR && python3 -u bob.py --host $ALICE_ADDR --port $PORT $B_ARGS \
     --events $BOB_EVENTS" 2>&1 | sed 's/^/    /'
BOB_RC=${PIPESTATUS[0]}

wait $ALICE_PID 2>/dev/null; ALICE_RC=$?
trap - EXIT

printf '\n'
sed 's/^/    /' /tmp/plkg_alice.log | tail -8
printf '\n'
if [ "$BOB_RC" -eq 0 ] && [ "$ALICE_RC" -eq 0 ]; then
    grn "  == RECONCILED. View it with ./observe.sh (or it is already live)"
else
    red "  == FAILED (alice rc=$ALICE_RC bob rc=$BOB_RC)"
    dim "  At Z=8 a BDR much above 0.05 exceeds the code radius -- expected, not a bug."
fi
exit $(( BOB_RC | ALICE_RC ))
