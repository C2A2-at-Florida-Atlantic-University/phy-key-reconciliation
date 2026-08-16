#!/usr/bin/env bash
# Launch the full PLKG encrypted-video demo in one command.
#
#   ./launch_demo.sh              # clear stale procs, reconcile, relay, sender, verify
#   ./launch_demo.sh --rotate     # rotate the key on a already-running demo
#   ./launch_demo.sh --bad-key    # negative test: wrong key -> stream vanishes
#   ./launch_demo.sh --stop       # shut the demo down (leaves the 5G stack up)
#   ./launch_demo.sh --status     # what is running, and is video actually flowing
#
# Runs on the DGX (Alice / relay side). Reaches migue over ssh to drive the UE
# side. Does NOT start or stop the 5G stack -- bring that up first with
#   cd /home/caai/sionna-rk && ./scripts/start_system.sh x410
# and attach the UE on migue with
#   ~/Desktop/NR-UE-b210-band77-51prb.sh 001010000000001 36 3113EE5

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Site config, if present. Keeps addresses and paths out of the code and out of
# the repo (demo.env is gitignored). See demo.env.example.
# shellcheck disable=SC1091
[ -f ./demo.env ] && . ./demo.env

UE_HOST="${UE_HOST:-192.168.1.52}"
ALICE_ADDR="${ALICE_ADDR:-192.168.72.129}"     # DGX on oai-traffic; UE routes here over the air
PORT="${PORT:-54321}"
DGX_DEMO="${DGX_DEMO:-/home/caai/sionna-rk/plkg_video_demo}"
UE_DEMO="${UE_DEMO:-\$HOME/plkg_video_demo}"
RELAY_DIR="${RELAY_DIR:-/home/caai/sionna-rk/oai-video-conference/oaibox}"
BROWSER_URL="${BROWSER_URL:-http://192.168.1.100:8080/conference.html}"
API="${API:-http://127.0.0.1:9997}"
BITS="${BITS:-512}"
BDR="${BDR:-0.03}"
BITRATE="${BITRATE:-800}"
BADKEY_HOLD="${BADKEY_HOLD:-20}"   # long enough to actually watch it fail
FAIL_BDR="${FAIL_BDR:-0.15}"      # well past T=31 for RS(127,64) at Z=8
HISTORY="${HISTORY:-/tmp/plkg_history.jsonl}"   # UL has carried 1378 kbit/s; keep headroom
PY="${PY:-/home/caai/sionna-rk/env/bin/python}"
[ -x "$PY" ] || PY=python3

grn(){ printf '\033[1;32m%s\033[0m\n' "$*"; }
red(){ printf '\033[1;31m%s\033[0m\n' "$*"; }
yel(){ printf '\033[1;33m%s\033[0m\n' "$*"; }
dim(){ printf '\033[2m%s\033[0m\n' "$*"; }
hdr(){ printf '\n\033[1m%s\033[0m\n' "$*"; }

# throughput into mediamtx over N seconds -- the ONLY trustworthy liveness test.
# The relay prints "pipeline PLAYING" and even "key provided for SSRC ..." while
# holding a WRONG key, because GStreamer does not know the key is wrong; it just
# silently fails every authentication. Never trust the relay log for this.
bitrate() {
    local secs="${1:-4}" a b
    a=$(curl -s -m 4 "$API/v3/paths/list" 2>/dev/null | "$PY" -c \
        "import json,sys;d=json.load(sys.stdin)['items'];print(d[0]['bytesReceived'] if d else 0)" 2>/dev/null)
    sleep "$secs"
    b=$(curl -s -m 4 "$API/v3/paths/list" 2>/dev/null | "$PY" -c \
        "import json,sys;d=json.load(sys.stdin)['items'];print(d[0]['bytesReceived'] if d else 0)" 2>/dev/null)
    [ -n "${a:-}" ] && [ -n "${b:-}" ] && echo $(( (b - a) * 8 / secs / 1000 )) || echo 0
}

path_state() {
    curl -s -m 4 "$API/v3/paths/list" 2>/dev/null | "$PY" -c "
import json,sys
d=json.load(sys.stdin).get('items',[])
print(f\"{d[0]['name']} ready={d[0]['ready']} readers={len(d[0]['readers'])}\" if d else 'NO PATH')" 2>/dev/null || echo "API unreachable"
}

new_seed() {
    # vary per run so successive rotations produce genuinely different keys --
    # a fixed seed reinstalls the identical key and the rotation is cosmetic
    date +%s | tail -c 6
}

reconcile() {
    local seed="$1" rot="${2:-}" a_extra="" b_extra=""
    if [ -n "$rot" ]; then
        a_extra="--rotate-pid $DGX_DEMO/receiver.pid"
        b_extra="--rotate-pid $UE_DEMO/sender.pid"
    fi
    local KEY_BEFORE
    KEY_BEFORE=$(sha256sum "$DGX_DEMO/srtp_key.bin" 2>/dev/null | cut -d' ' -f1)
    rm -f /tmp/plkg_alice_events.jsonl /tmp/launch_alice.log
    "$PY" -u alice.py --host "$ALICE_ADDR" --port "$PORT" \
        --demo-seed "$seed" --bits "$BITS" --once \
        --events /tmp/plkg_alice_events.jsonl \
        --srtp-out "$DGX_DEMO/srtp_key.bin" $a_extra > /tmp/launch_alice.log 2>&1 &
    local apid=$!
    local ok=0
    for _ in $(seq 1 40); do
        grep -q listening /tmp/launch_alice.log 2>/dev/null && { ok=1; break; }
        sleep 0.25
    done
    [ "$ok" = "1" ] || { red "  Alice failed to listen:"; sed 's/^/    /' /tmp/launch_alice.log; kill $apid 2>/dev/null; return 1; }

    ssh -n -o BatchMode=yes "$UE_HOST" \
        "cd ~/reconciliation_pipeline && python3 -u bob.py --host $ALICE_ADDR --port $PORT \
         --demo-seed $seed --bits $BITS --demo-bdr $BDR \
         --events /tmp/plkg_bob_events.jsonl --srtp-out $UE_DEMO/srtp_key.bin $b_extra" \
        2>&1 | grep -E "RECONCILED|FAILED|corrected|fingerprint|signalled" | sed 's/^/    /'
    local brc=${PIPESTATUS[0]}
    wait $apid 2>/dev/null; local arc=$?

    # A bare reconciliation that SUCCEEDS rewrites the key file, and a running
    # relay would keep the old key in memory and silently publish nothing -- so
    # resync it, but ONLY if the key actually changed. A FAILED reconciliation
    # writes no key (alice.py installs only on success); signalling the relay
    # then restarts its pipeline for nothing, dropping the stream for ~2 s with
    # no key change behind it. That artifact made "force reconcile fail" look
    # like it was breaking the video, which is precisely what it does not do.
    if [ -z "$rot" ] \
       && [ "$KEY_BEFORE" != "$(sha256sum "$DGX_DEMO/srtp_key.bin" 2>/dev/null | cut -d' ' -f1)" ] \
       && [ -f "$DGX_DEMO/receiver.pid" ] \
       && kill -0 "$(cat "$DGX_DEMO/receiver.pid" 2>/dev/null)" 2>/dev/null; then
        kill -USR1 "$(cat "$DGX_DEMO/receiver.pid")" 2>/dev/null \
            && dim "  key changed -- signalled the relay to reload"
        sleep 3
    elif [ -z "$rot" ]; then
        dim "  key unchanged -- relay left alone (no needless stream blip)"
    fi

    local dh uh
    dh=$(sha256sum "$DGX_DEMO/srtp_key.bin" 2>/dev/null | cut -c1-16)
    uh=$(ssh -n -o BatchMode=yes "$UE_HOST" "sha256sum $UE_DEMO/srtp_key.bin 2>/dev/null | cut -c1-16")
    if [ "$dh" = "$uh" ] && [ -n "$dh" ]; then
        grn "  keys match: $dh  (derived independently, never transmitted)"
        return 0
    fi
    red "  KEY MISMATCH  dgx=$dh ue=$uh"; return 1
}

stop_demo() {
    hdr "stopping demo"
    # explicit pids, never `pkill -f` -- the pattern appears in this script's own
    # command line, so pkill would match and kill the shell running it
    for p in $(pgrep -f "gst_srtp_relay_rtsp[.]py" 2>/dev/null); do
        kill "$p" 2>/dev/null && dim "  relay pid $p stopped"; done
    ssh -n -o BatchMode=yes "$UE_HOST" \
        'for p in $(pgrep -f "gst_srtp_sender[.]py"); do kill $p 2>/dev/null && echo "  sender pid $p stopped"; done' 2>/dev/null
    for p in $(pgrep -f "alice[.]py" 2>/dev/null); do
        kill "$p" 2>/dev/null && dim "  orphan alice pid $p stopped"; done
    rm -f "$DGX_DEMO/receiver.pid"
    ssh -n -o BatchMode=yes "$UE_HOST" "rm -f $UE_DEMO/sender.pid" 2>/dev/null
    sleep 1
    dim "  pid files cleared"
    dim "  (5G stack left running)"
}

status() {
    hdr "status"
    local n
    n=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -c '^oai-')
    [ "$n" -ge 5 ] && dim "  5G stack: $n containers up" || red "  5G stack: only $n containers -- start_system.sh x410"
    local ue
    ue=$(ssh -n -o ConnectTimeout=5 -o BatchMode=yes "$UE_HOST" \
         'ip -4 -br addr show oaitun_ue1 2>/dev/null | awk "{print \$3}"' 2>/dev/null)
    [ -n "$ue" ] && dim "  UE attached: $ue" || red "  UE not attached"
    dim "  relay:  $(pgrep -cf 'gst_srtp_relay_rtsp[.]py' 2>/dev/null || echo 0) process"
    dim "  sender: $(ssh -n -o BatchMode=yes "$UE_HOST" 'pgrep -cf "gst_srtp_sender[.]py"' 2>/dev/null || echo 0) process"
    dim "  keys:   dgx $(sha256sum "$DGX_DEMO/srtp_key.bin" 2>/dev/null | cut -c1-16)  ue $(ssh -n -o BatchMode=yes "$UE_HOST" "sha256sum $UE_DEMO/srtp_key.bin 2>/dev/null | cut -c1-16")"
    dim "  path:   $(path_state)"
    local kb; kb=$(bitrate 4)
    if [ "$kb" -gt 100 ]; then grn "  video:  $kb kbit/s FLOWING"
    else red  "  video:  $kb kbit/s -- not flowing"; fi
}

case "${1:-}" in
    --stop)   stop_demo; exit 0 ;;
    --status) status; exit 0 ;;
    --rotate)
        hdr "rotating key (relay + sender restart, ~1.9 s blackout)"
        [ -f "$DGX_DEMO/receiver.pid" ] || { red "  relay not running"; exit 1; }
        reconcile "$(new_seed)" rotate || exit 1
        sleep 4
        # Verify the relay actually picked up the new key. It can miss a
        # SIGUSR1 (stale pid file, or a signal arriving mid-restart), after
        # which it authenticates nothing and the stream dies silently -- the
        # relay log still says "pipeline PLAYING". Re-signal until it agrees.
        want=$(xxd -p -l4 "$DGX_DEMO/srtp_key.bin" 2>/dev/null)
        for attempt in 1 2 3; do
            got=$(grep -o "] key: [0-9a-f]*" /tmp/relay.log 2>/dev/null | tail -1 | awk "{print \$3}")
            [ "$got" = "$want" ] && break
            yel "  relay still on $got, want $want -- re-signalling (attempt $attempt)"
            if [ -f "$DGX_DEMO/receiver.pid" ] && kill -0 "$(cat "$DGX_DEMO/receiver.pid")" 2>/dev/null; then
                kill -USR1 "$(cat "$DGX_DEMO/receiver.pid")" 2>/dev/null
            else
                red "  receiver.pid is stale -- the relay cannot be signalled at all"
                red "  run ./launch_demo.sh to restart it cleanly"
                break
            fi
            sleep 5
        done
        # record the exchange so the rolling panel advances. Without this a
        # rotation driven from the dashboard is invisible to the RR statistics,
        # and the panel sits on whatever run_exchange.sh last wrote.
        scp -q -o ConnectTimeout=5 -o BatchMode=yes \
            "$UE_HOST:/tmp/plkg_bob_events.jsonl" /tmp/plkg_bob_events_driver.jsonl 2>/dev/null
        NEXT=$(( $( [ -f "$HISTORY" ] && wc -l < "$HISTORY" || echo 0 ) + 1 ))
        "$PY" record_exchange.py --alice /tmp/plkg_alice_events.jsonl \
              --bob /tmp/plkg_bob_events_driver.jsonl \
              --history "$HISTORY" --exchange "$NEXT" 2>/dev/null | sed 's/^/  /'
        kb=$(bitrate 4)
        [ "$kb" -gt 100 ] && grn "  video back: $kb kbit/s" || red "  video has not returned ($kb kbit/s)"
        dim "  browser may need a moment to re-attach"
        exit 0 ;;
    --bad-key)
        # Toggle, not a timed cycle. A 20 s window that closes by itself is
        # useless when you want to STOP and explain what is on screen -- so the
        # wrong key stays until it is explicitly restored.
        if [ -f /tmp/plkg_badkey.json ]; then
            hdr "restoring the correct key"
            [ -f /tmp/good_key.bin ] || { red "  /tmp/good_key.bin missing"; exit 1; }
            cp /tmp/good_key.bin "$DGX_DEMO/srtp_key.bin"
            kill -USR1 "$(cat "$DGX_DEMO/receiver.pid")" 2>/dev/null
            rm -f /tmp/plkg_badkey.json
            sleep 8
            kb=$(bitrate 4)
            [ "$kb" -gt 100 ] && grn "  correct key restored, video back: $kb kbit/s" \
                              || red "  restored, but video has not returned ($kb kbit/s)"
            exit 0
        fi
        hdr "injecting a WRONG key at the relay"
        [ -f "$DGX_DEMO/receiver.pid" ] || { red "  relay not running"; exit 1; }
        cp "$DGX_DEMO/srtp_key.bin" /tmp/good_key.bin
        GOOD=$(xxd -p -l4 /tmp/good_key.bin)
        GOOD16=$(xxd -p -l16 /tmp/good_key.bin | tr -d '\n')
        "$PY" -c "import os;open('$DGX_DEMO/srtp_key.bin','wb').write(os.urandom(46))"
        BAD=$(xxd -p -l4 "$DGX_DEMO/srtp_key.bin")
        BAD16=$(xxd -p -l16 "$DGX_DEMO/srtp_key.bin" | tr -d '\n')
        printf '{"good":"%s","bad":"%s","good16":"%s","bad16":"%s","t":%s}\n' \
            "$GOOD" "$BAD" "$GOOD16" "$BAD16" "$(date +%s)" \
            > /tmp/plkg_badkey.json
        grn "  correct key: $GOOD"
        red "  injected:    $BAD   <-- wrong"
        kill -USR1 "$(cat "$DGX_DEMO/receiver.pid")" 2>/dev/null
        sleep 8
        yel "  $(path_state)"
        dim "  srtpdec authenticates zero packets, so no H264 track is published"
        dim "  the relay still logs 'pipeline PLAYING' -- it cannot tell"
        printf '\n'
        grn "  The wrong key STAYS until you press the button again to restore it."
        exit 0 ;;
    --fail-reconcile)
        # Distinct from --bad-key. This runs a REAL exchange whose BDR exceeds
        # the code radius, so RS genuinely cannot decode -- the reconciliation
        # panel lights up with a failure. --bad-key, by contrast, reconciles
        # fine and breaks only the video decryption.
        hdr "forcing a reconciliation FAILURE (BDR $FAIL_BDR, past T)"
        dim "  the key files are untouched -- this exercises RS, not the video"
        BDR="$FAIL_BDR" reconcile "$(new_seed)" && \
            yel "  unexpectedly succeeded -- raise --fail-bdr" || \
            grn "  reconciliation failed as intended; see the anatomy panel"
        scp -q -o ConnectTimeout=5 -o BatchMode=yes \
            "$UE_HOST:/tmp/plkg_bob_events.jsonl" /tmp/plkg_bob_events_driver.jsonl 2>/dev/null
        NEXT=$(( $( [ -f "$HISTORY" ] && wc -l < "$HISTORY" || echo 0 ) + 1 ))
        "$PY" record_exchange.py --alice /tmp/plkg_alice_events.jsonl \
              --bob /tmp/plkg_bob_events_driver.jsonl \
              --history "$HISTORY" --exchange "$NEXT" 2>/dev/null | sed 's/^/  /'
        exit 0 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
esac

# ---------------------------------------------------------------- full launch
hdr "preflight"
n=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -c '^oai-')
[ "$n" -ge 5 ] || { red "  5G stack not up ($n containers)"
                    dim "  cd ${STACK_DIR:-/home/caai/sionna-rk} && ${STACK_START:-./scripts/start_system.sh x410}"; exit 1; }
dim "  5G stack up ($n containers)"

ip -4 addr show oai-traffic 2>/dev/null | grep -q "$ALICE_ADDR" \
    || { red "  $ALICE_ADDR not on oai-traffic"; exit 1; }
dim "  Alice address $ALICE_ADDR present"

UE_IP=$(ssh -n -o ConnectTimeout=5 -o BatchMode=yes "$UE_HOST" \
        'ip -4 -br addr show oaitun_ue1 2>/dev/null | awk "{print \$3}"' 2>/dev/null)
[ -n "$UE_IP" ] || { red "  UE not attached on $UE_HOST"
                     dim "  ${UE_LAUNCH_HINT:-~/Desktop/NR-UE-b210-band77-51prb.sh 001010000000001 36 3113EE5}"; exit 1; }
dim "  UE attached: $UE_IP"

# the parity must cross the AIR, not the LAN. If this route is wrong the demo
# still "works" but proves nothing about the 5G link.
VIA=$(ssh -n -o ConnectTimeout=5 -o BatchMode=yes "$UE_HOST" \
      "ip route get $ALICE_ADDR 2>/dev/null | head -1" 2>/dev/null)
case "$VIA" in
    *oaitun_ue1*) dim "  UE reaches Alice over the 5G link" ;;
    *) red "  WARNING: UE reaches Alice via: $VIA"
       red "  that is NOT the air interface -- parity would cross the LAN" ;;
esac

CAP=$(head -1 "${CAPTURE_CONFIG:-/home/caai/sionna-rk/plugins/nr_pusch_capture/capture_config.txt}" 2>/dev/null)
DONE=$(docker logs oai-gnb 2>&1 | grep -oP "Captured \K[0-9]+" | tail -1)
if [ -n "$CAP" ] && [ -n "$DONE" ] && [ "$CAP" -gt 0 ]; then
    PCT=$(( DONE * 100 / CAP ))
    if [ "$PCT" -ge 80 ]; then
        yel "  PUSCH capture at $DONE/$CAP (${PCT}%) -- on completion it flushes"
        yel "  pending records in one burst, which has aborted the gNB before."
        yel "  Raise the cap in plugins/nr_pusch_capture/capture_config.txt first."
    else
        dim "  PUSCH capture $DONE/$CAP (${PCT}%)"
    fi
fi

hdr "1/4  clearing stale processes"
stop_demo >/dev/null 2>&1
ss -ltn 2>/dev/null | grep -q ":$PORT " && { red "  port $PORT still bound"; exit 1; }
dim "  clear"

hdr "2/4  deriving the key by reconciliation over the 5G link"
reconcile "$(new_seed)" || exit 1

hdr "3/4  starting the relay (DGX)"
rm -f /tmp/relay.log "$DGX_DEMO/receiver.pid"
( cd "$RELAY_DIR" && nohup /usr/bin/python3 -u gst_srtp_relay_rtsp.py > /tmp/relay.log 2>&1 & )
for _ in $(seq 1 24); do grep -q "pipeline PLAYING" /tmp/relay.log 2>/dev/null && break; sleep 0.5; done
grep -q "pipeline PLAYING" /tmp/relay.log || { red "  relay failed:"; sed 's/^/    /' /tmp/relay.log; exit 1; }
sed 's/^/    /' /tmp/relay.log

hdr "4/4  starting the sender (UE)"
ssh -n -o BatchMode=yes "$UE_HOST" \
    "rm -f /tmp/sender.log $UE_DEMO/sender.pid; cd \$HOME && \
     setsid nohup python3 -u gst_srtp_sender.py --host $ALICE_ADDR --encoder x264enc \
     --bitrate $BITRATE > /tmp/sender.log 2>&1 < /dev/null & disown" 2>/dev/null
sleep 8
ssh -n -o BatchMode=yes "$UE_HOST" 'tail -3 /tmp/sender.log' 2>/dev/null | sed 's/^/    /'

hdr "verifying"
KB=$(bitrate 5)
dim "  path: $(path_state)"
if [ "$KB" -gt 100 ]; then
    grn "  $KB kbit/s of H264 flowing -- encrypted over 5G, decrypted with the reconciled key"
    hdr "open the browser"
    grn "  $BROWSER_URL"
    dim "  (hard-refresh if it was open before: ctrl-shift-R)"
    printf '\n'
    yel "  The camera faces a blank wall -- a frozen frame and live video look"
    yel "  identical. Verify with ./launch_demo.sh --status, not with your eyes."
    printf '\n'
    dim "  ./launch_demo.sh --rotate    rotate the key (~1.9 s blackout)"
    dim "  ./launch_demo.sh --bad-key   negative test (stream vanishes)"
    dim "  ./launch_demo.sh --status    is it actually alive?"
    dim "  ./launch_demo.sh --stop      shut the demo down"
else
    red "  only $KB kbit/s -- video is not flowing"
    dim "  relay:  /tmp/relay.log"
    dim "  sender: ssh $UE_HOST cat /tmp/sender.log"
    exit 1
fi
