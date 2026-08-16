#!/usr/bin/env bash
# Keep the encrypted-video demo alive.
#
#   ./watchdog.sh              # watch, restart what has died, log to /tmp
#   ./watchdog.sh --once       # single check, useful from cron
#   ./watchdog.sh --dry-run    # report only, change nothing
#
# The sender on the UE has died silently more than once: its log ends cleanly at
# "streaming ->" with no error, and video keeps arriving at mediamtx for minutes
# afterwards while a buffer drains. That drain is indistinguishable from a
# healthy stream if you look once, and it reads to a viewer as a large added
# delay rather than as a failure. So this watches THROUGHPUT, sampled twice, and
# never trusts a process list or the relay log -- both of which lie:
#
#   * the relay prints "pipeline PLAYING", and even "key provided for SSRC ...",
#     while holding a completely wrong key. GStreamer cannot tell.
#   * a dead sender still leaves bytes moving for a while.
#
# It deliberately does NOT restart the 5G stack or re-attach the UE. Those are
# operator decisions with radio-side consequences; the watchdog only restarts
# the two userspace processes it owns.

set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Site config, if present. Keeps addresses and paths out of the code and out of
# the repo (demo.env is gitignored). See demo.env.example.
# shellcheck disable=SC1091
[ -f ./demo.env ] && . ./demo.env

UE_HOST="${UE_HOST:-192.168.1.52}"
ALICE_ADDR="${ALICE_ADDR:-192.168.72.129}"
DGX_DEMO="${DGX_DEMO:-/home/caai/sionna-rk/plkg_video_demo}"
UE_DEMO="${UE_DEMO:-\$HOME/plkg_video_demo}"
RELAY_DIR="${RELAY_DIR:-/home/caai/sionna-rk/oai-video-conference/oaibox}"
API="${API:-http://127.0.0.1:9997}"
BITRATE="${BITRATE:-800}"
INTERVAL="${INTERVAL:-20}"
LOG="${LOG:-/tmp/plkg_watchdog.log}"
GRACE="${GRACE:-3}"          # consecutive bad checks before acting
PY="${PY:-/home/caai/sionna-rk/env/bin/python}"
[ -x "$PY" ] || PY=python3

ONCE=0; DRY=0
for a in "$@"; do
    case "$a" in
        --once)    ONCE=1 ;;
        --dry-run) DRY=1 ;;
        -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    esac
done

log(){ printf '%s  %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG"; }

bitrate() {
    local a b
    a=$(curl -s -m 4 "$API/v3/paths/list" 2>/dev/null | "$PY" -c \
        "import json,sys;d=json.load(sys.stdin)['items'];print(d[0]['bytesReceived'] if d else 0)" 2>/dev/null)
    sleep 4
    b=$(curl -s -m 4 "$API/v3/paths/list" 2>/dev/null | "$PY" -c \
        "import json,sys;d=json.load(sys.stdin)['items'];print(d[0]['bytesReceived'] if d else 0)" 2>/dev/null)
    [ -n "${a:-}" ] && [ -n "${b:-}" ] && echo $(( (b - a) * 8 / 4 / 1000 )) || echo 0
}

relay_alive() {
    local pid
    pid=$(cat "$DGX_DEMO/receiver.pid" 2>/dev/null) || return 1
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

sender_alive() {
    local n
    n=$(ssh -n -o ConnectTimeout=5 -o BatchMode=yes "$UE_HOST" \
        'pgrep -cf "gst_srtp_sender[.]py"' 2>/dev/null) || return 1
    [ "${n:-0}" -ge 1 ]
}

keys_in_sync() {
    local d u
    d=$(xxd -p -l4 "$DGX_DEMO/srtp_key.bin" 2>/dev/null)
    u=$(ssh -n -o ConnectTimeout=5 -o BatchMode=yes "$UE_HOST" \
        "xxd -p -l4 $UE_DEMO/srtp_key.bin" 2>/dev/null)
    [ -n "$d" ] && [ "$d" = "$u" ]
}

restart_sender() {
    log "  restarting sender on $UE_HOST"
    ssh -n -o BatchMode=yes "$UE_HOST" \
        "for p in \$(pgrep -f 'gst_srtp_sender[.]py'); do kill \$p 2>/dev/null; done
         sleep 2; rm -f /tmp/sender.log; cd \$HOME && \
         setsid nohup python3 -u gst_srtp_sender.py --host $ALICE_ADDR \
           --encoder x264enc --bitrate $BITRATE > /tmp/sender.log 2>&1 < /dev/null &
         disown" 2>/dev/null
    sleep 8
}

restart_relay() {
    log "  restarting relay"
    # explicit pid, never pkill -f: the pattern appears in this script's own
    # command line and pkill would match it
    local pid; pid=$(cat "$DGX_DEMO/receiver.pid" 2>/dev/null)
    [ -n "$pid" ] && kill "$pid" 2>/dev/null
    rm -f "$DGX_DEMO/receiver.pid" /tmp/relay.log
    ( cd "$RELAY_DIR" && nohup /usr/bin/python3 -u gst_srtp_relay_rtsp.py \
        > /tmp/relay.log 2>&1 & )
    sleep 6
}

resync_relay() {
    local pid; pid=$(cat "$DGX_DEMO/receiver.pid" 2>/dev/null)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        log "  relay holds a stale key -- signalling reload"
        kill -USR1 "$pid" 2>/dev/null
        sleep 6
        return 0
    fi
    log "  receiver.pid is stale; relay cannot be signalled"
    return 1
}

check() {
    local kb; kb=$(bitrate)
    if [ "$kb" -gt 100 ]; then
        echo "ok $kb"; return 0
    fi

    # video is not moving -- work out which part is at fault before acting,
    # because restarting the wrong thing wastes a demo
    local why="unknown"
    if ! relay_alive;      then why="relay dead"
    elif ! sender_alive;   then why="sender dead"
    elif ! keys_in_sync;   then why="key files differ between hosts"
    else
        local want got
        want=$(xxd -p -l4 "$DGX_DEMO/srtp_key.bin" 2>/dev/null)
        got=$(grep -o "] key: [0-9a-f]*" /tmp/relay.log 2>/dev/null | tail -1 | awk '{print $3}')
        [ -n "$got" ] && [ "$got" != "$want" ] && why="relay on stale key ($got, want $want)"
    fi
    echo "down:$why $kb"; return 1
}

log "watchdog started (interval ${INTERVAL}s, grace ${GRACE} checks, dry-run=$DRY)"
bad=0
while :; do
    result=$(check)
    state=${result%% *}

    if [ "$state" = "ok" ]; then
        [ "$bad" -gt 0 ] && log "recovered (${result})"
        # a single check that reports nothing is useless from cron or by hand
        [ "$ONCE" = "1" ] && log "ok -- video flowing at ${result#ok } kbit/s"
        bad=0
    else
        bad=$(( bad + 1 ))
        why=${state#down:}
        log "check failed (${bad}/${GRACE}): $why"
        if [ "$bad" -ge "$GRACE" ]; then
            if [ "$DRY" = "1" ]; then
                log "  [dry-run] would act on: $why"
            else
                case "$why" in
                    "sender dead")        restart_sender ;;
                    "relay dead")         restart_relay ;;
                    "relay on stale key"*) resync_relay || restart_relay ;;
                    *)
                        # key files differ, or cause unclear -- a partial
                        # restart cannot fix a key mismatch, so re-derive
                        log "  full relaunch (cause: $why)"
                        ./launch_demo.sh >>"$LOG" 2>&1
                        ;;
                esac
            fi
            bad=0
        fi
    fi

    [ "$ONCE" = "1" ] && break
    sleep "$INTERVAL"
done
