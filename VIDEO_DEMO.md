# Driving the SRTP video demo from reconciliation

Verified over the air 2026-08-13. No code in *this* repo was needed — the
reconciled key already lands in exactly the format the video demo expects. This
file records how the two connect, and the fixes the demo itself needed.

## The connection

The demo reads a **46-byte** key file: 32-byte master + 14-byte salt. Both ends
use the first 30 (AES-128-ICM), because migue runs GStreamer 1.16.3, which does
not support AES-256-ICM. The DGX is on 1.24.2 and could, so this ceiling is set
by the UE and is worth revisiting if migue is ever upgraded.

`srtp_bridge.py` already emits exactly 46 bytes, so nothing needed changing:

```
reconciled bits → SHA3-512 (privacy amplification) → 64 bytes
                                                     ├─ [0:32] master key
                                                     └─ [32:46] salt
```

| | key file | pid file |
|---|---|---|
| relay, DGX | `/home/caai/sionna-rk/plkg_video_demo/srtp_key.bin` | `…/receiver.pid` |
| sender, migue | `~/plkg_video_demo/srtp_key.bin` | `~/plkg_video_demo/sender.pid` |

```bash
# DGX
./alice.py --host 192.168.72.129 --demo-seed <N> --bits 512 --once \
   --srtp-out /home/caai/sionna-rk/plkg_video_demo/srtp_key.bin \
   --rotate-pid /home/caai/sionna-rk/plkg_video_demo/receiver.pid

# migue, same seed
python3 bob.py --host 192.168.72.129 --demo-seed <N> --bits 512 --demo-bdr 0.03 \
   --srtp-out ~/plkg_video_demo/srtp_key.bin \
   --rotate-pid ~/plkg_video_demo/sender.pid
```

Each side signals **only its own local process**. `rotate.sh`'s
`scp srtp_key.bin` step is what this replaces, and it is the whole point: the
key stops travelling over the network.

## What was measured

| Scenario | Result |
|---|---|
| Normal | ~1,100–1,140 kbit/s H264, `readers=1` |
| Rotation | **1.86 s** pipeline blackout (4 Hz sampling at mediamtx ingest) |
| Wrong key | path **vanishes** from mediamtx — `srtpdec` authenticates zero packets, so no H264 track is ever published |

Successive rotations gave distinct keys, independently derived on both hosts:
`b8f3ae8a…` → `895f315e…` → `e6115624…` → `ea303c29…`.

## Fixes the demo page needed

In `/home/caai/sionna-rk/oai-video-conference/oaibox/conference.html`
(backup: `conference.html.bak-hardcoded-ip`; patch archived in the v1.2 release):

1. **Hardcoded `192.168.1.55`** for the mediamtx API and WebRTC endpoints — a
   host not on the network. Now `location.hostname`.
2. **No reconnect after a dropped WebRTC session.** The page only reconnected
   when a path disappeared from its poll; a rotation restarts the relay for
   ~1.9 s, shorter than the 3 s poll, so the path looked continuously present
   and the tile froze on a dead peer connection. Added
   `pc.onconnectionstatechange` — `failed`/`closed` drop at once, `disconnected`
   gets a 3 s grace period since WebRTC uses it transiently.
3. **`POLL_MS` 3000 → 1000.**

`conference_srtp.html` has the same hardcoded address on port 8892, not fixed.

## Two traps

**The camera points at a blank wall.** A frozen frame and live video look
identical, so a stalled stream appears perfectly healthy. Verify with the API,
which cannot be fooled:

```bash
curl -s http://127.0.0.1:9997/v3/paths/list          # bytesReceived climbing?
curl -s http://127.0.0.1:9997/v3/webrtcsessions/list # any readers at all?
```

**The relay reports success while holding a wrong key** — `pipeline PLAYING`
and even `key provided for SSRC …`. GStreamer does not know the key is wrong;
it silently fails every authentication. Trust the mediamtx path state, not the
relay log.

## Not yet wired

`run_exchange.sh --repeat` does not pass `--srtp-out`/`--rotate-pid`, so rolling
rotations are not automatic yet. And all of this still uses synthetic keys:
the demo proves the mechanism, not that the channel supplies entropy.
