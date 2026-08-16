#!/usr/bin/env bash
# Run reconciliation exchange(s) over the 5G link and record events for the
# observer.
#
#   ./run_exchange.sh                        # one exchange, synthetic, BDR 0.03
#   ./run_exchange.sh 0.06                   # one exchange at a chosen BDR
#   ./run_exchange.sh --repeat 20            # rolling: 20 exchanges
#   ./run_exchange.sh --repeat 0 --interval 30   # forever, one every 30 s
#   ./run_exchange.sh --keys A.bits B.bits   # real quantizer output
#
# Alice runs here (gNB host). Bob is started on the UE host and connects back
# over the 5G data path, so the parity crosses the air interface -- not the LAN.
#
# ROLLING MODE
# Each round is a fresh pair of processes rather than a long-lived Alice. That
# is deliberate: alice.py builds its offer once, so a persistent Alice would
# serve an identical key to every peer -- a rotation demo that rotates nothing
# while looking perfect. One --once process per round also makes each exchange
# independently inspectable, and the ~1 s launch cost is nothing beside SRTP's
# own ~1.5 s rekey gap.
#
# The per-round key comes from SEED+round, so keys genuinely differ. With
# --keys, re-read the same files each round -- point them at whatever the
# quantizer just wrote.

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Site config, if present. Keeps addresses and paths out of the code and out of
# the repo (demo.env is gitignored). See demo.env.example.
# shellcheck disable=SC1091
[ -f ./demo.env ] && . ./demo.env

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

HISTORY="${HISTORY:-/tmp/plkg_history.jsonl}"
# --rotate-video makes each round install its key into the SRTP demo and signal
# the local GStreamer process, so a rolling run continuously rekeys the live
# stream. Each side signals only ITS OWN process -- no key crosses the network.
ROTATE_VIDEO=0
DGX_DEMO="${DGX_DEMO:-/home/caai/sionna-rk/plkg_video_demo}"
UE_DEMO="${UE_DEMO:-\$HOME/plkg_video_demo}"
KEY_A=""; KEY_B=""; BDR="0.03"; REPEAT=1; INTERVAL=5; RESET_HISTORY=0

while [ $# -gt 0 ]; do
    case "$1" in
        --keys)     KEY_A="${2:?need Alice's key file}"
                    KEY_B="${3:?need Bob's key file}"; shift 3 ;;
        --repeat)   REPEAT="${2:?}"; shift 2 ;;        # 0 = run forever
        --interval) INTERVAL="${2:?}"; shift 2 ;;
        --reset)    RESET_HISTORY=1; shift ;;
        --rotate-video) ROTATE_VIDEO=1; shift ;;
        --bdr)      BDR="${2:?}"; shift 2 ;;
        -h|--help)  sed -n '2,32p' "$0"; exit 0 ;;
        *)          BDR="$1"; shift ;;                 # bare number = BDR
    esac
done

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
[ "$RESET_HISTORY" = "1" ] && { rm -f "$HISTORY"; dim "  history reset"; }

if [ "$ROTATE_VIDEO" = "1" ]; then
    # rotating into a demo that is not running would silently write keys nobody
    # reads, and every round would look like a success
    if [ ! -f "$DGX_DEMO/receiver.pid" ] || \
       ! kill -0 "$(cat "$DGX_DEMO/receiver.pid" 2>/dev/null)" 2>/dev/null; then
        red "  --rotate-video needs the video demo running (./launch_demo.sh)"
        exit 1
    fi
    dim "  --rotate-video: each round rekeys the live stream (~1.9 s blackout)"
fi

# resume numbering so a second invocation continues the series rather than
# restarting at 1 and making the rolling stats nonsense
if [ -f "$HISTORY" ]; then START=$(( $(wc -l < "$HISTORY") + 1 )); else START=1; fi
if [ "$REPEAT" = "0" ]; then
    printf '\n\033[1m  rolling: continuous, one every %ss (ctrl-c to stop)\033[0m\n' "$INTERVAL"
elif [ "$REPEAT" -gt 1 ]; then
    printf '\n\033[1m  rolling: %s exchanges, one every %ss\033[0m\n' "$REPEAT" "$INTERVAL"
else
    printf '\n\033[1m  exchange\033[0m\n'
fi
[ "$START" -gt 1 ] && dim "  continuing history at #$START ($HISTORY)"

run_one() {
    local n="$1" rc_a rc_b
    # Per-round key. SEED+n so successive rounds genuinely differ -- a fixed
    # seed would reinstall the identical key every round and the "rotation"
    # would be cosmetic. With --keys we re-read the files, so point them at
    # whatever the quantizer just produced.
    local rseed=$(( SEED + n ))
    local a_args b_args
    if [ -n "$KEY_A" ]; then
        a_args="--key-file $KEY_A"; b_args="--key-file $KEY_B"
    else
        a_args="--demo-seed $rseed --bits $BITS"
        b_args="--demo-seed $rseed --bits $BITS --demo-bdr $BDR"
    fi
    if [ "$ROTATE_VIDEO" = "1" ]; then
        a_args="$a_args --srtp-out $DGX_DEMO/srtp_key.bin --rotate-pid $DGX_DEMO/receiver.pid"
        b_args="$b_args --srtp-out $UE_DEMO/srtp_key.bin --rotate-pid $UE_DEMO/sender.pid"
    fi

    rm -f "$ALICE_EVENTS"
    ssh -o BatchMode=yes "$BOB_HOST" "rm -f $BOB_EVENTS" 2>/dev/null

    "$PY" -u alice.py --host "$ALICE_ADDR" --port "$PORT" $a_args --once \
          --events "$ALICE_EVENTS" > /tmp/plkg_alice.log 2>&1 &
    local apid=$!

    local ready=0
    for _ in $(seq 1 40); do
        grep -q listening /tmp/plkg_alice.log 2>/dev/null && { ready=1; break; }
        sleep 0.25
    done
    if [ "$ready" = "0" ]; then
        red "  [$n] Alice failed to listen:"; sed 's/^/      /' /tmp/plkg_alice.log
        kill $apid 2>/dev/null; return 1
    fi

    ssh -o BatchMode=yes "$BOB_HOST" \
        "cd $BOB_DIR && python3 -u bob.py --host $ALICE_ADDR --port $PORT $b_args \
         --events $BOB_EVENTS" > /tmp/plkg_bob.log 2>&1
    rc_b=$?
    wait $apid 2>/dev/null; rc_a=$?

    # pull Bob's log so the driver can compute the true BDR neither party knows
    scp -q -o ConnectTimeout=5 -o BatchMode=yes \
        "$BOB_HOST:$BOB_EVENTS" /tmp/plkg_bob_events_driver.jsonl 2>/dev/null

    "$PY" record_exchange.py --alice "$ALICE_EVENTS" \
          --bob /tmp/plkg_bob_events_driver.jsonl \
          --history "$HISTORY" --exchange "$n"

    return $(( rc_a | rc_b ))
}

if [ "$REPEAT" = "1" ]; then
    if [ -n "$KEY_A" ]; then dim "  keys: from file (real quantizer output)"
    else dim "  keys: synthetic, seed $SEED, target BDR $BDR"; fi
    run_one "$START"; RC=$?
    printf '\n'; sed 's/^/    /' /tmp/plkg_bob.log | tail -8; printf '\n'
    if [ "$RC" -eq 0 ]; then
        grn "  == RECONCILED. View it with ./dashboard.sh or ./observe.sh"
    else
        red "  == FAILED"
        dim "  At Z=8 a BDR much above 0.05 exceeds the code radius -- expected, not a bug."
    fi
    exit $RC
fi

# rolling
trap 'printf "\n  stopped after %s exchanges\n" "$DONE"; exit 0' INT
DONE=0; n="$START"
while :; do
    # run_one keeps alice/bob chatter in /tmp logs and lets record_exchange.py
    # print the one-line-per-round summary, so the rolling view stays readable
    run_one "$n" || true
    DONE=$(( DONE + 1 )); n=$(( n + 1 ))
    [ "$REPEAT" != "0" ] && [ "$DONE" -ge "$REPEAT" ] && break
    sleep "$INTERVAL"
done

printf '\n'
"$PY" - <<PYEOF
import sys; sys.path.insert(0,".")
from events import read_history
from state import rolling_stats
r = rolling_stats(read_history("$HISTORY"))
print(f"  \033[1mrolling summary over {r['n']} exchanges\033[0m")
print(f"    reconciliation rate  RR = {r['rr']:.3f}  ({r['reconciled']}/{r['n']})")
print(f"    BDR  mean {r['bdr_mean']}  min {r['bdr_min']}  max {r['bdr_max']}")
print(f"    distinct SRTP keys   {r['keys_distinct']}/{r['keys_seen']}")
if r.get('keys_all_distinct') is False:
    print("    \033[1;31mrepeated keys seen -- rotation is not producing fresh material\033[0m")
elif r.get('keys_all_distinct'):
    print("    \033[32mevery exchange produced a distinct key\033[0m")
PYEOF
exit 0
