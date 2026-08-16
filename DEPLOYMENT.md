# Deploying to a new gNB and UE

The pipeline itself is portable — it is a TCP protocol between two hosts, and
nothing in it is specific to a radio. What ties it to a site is **ten values**,
all in `demo.env`. There is no code to change.

```bash
cp demo.env.example demo.env      # then edit; demo.env is gitignored
```

Every script sources it automatically.

---

## What must be true of the new environment

Get these right and the rest is configuration.

### 1. The UE must reach Alice **over the air**

This is the one that actually matters. If the UE reaches Alice over Ethernet,
everything still "works" and the demo proves nothing — the parity never touches
the radio.

```bash
# on the UE, after attaching:
ip route get <ALICE_ADDR>
#   must name the tunnel interface (oaitun_ue1 on OAI), not eth0/wlan0
```

On an OAI core, `ALICE_ADDR` is the gNB host's address on the traffic bridge:

```bash
ip -4 addr show oai-traffic        # e.g. 192.168.72.129
```

`launch_demo.sh` preflights this and warns loudly if the route is wrong. **Do not
ignore that warning** — it is the difference between a demonstration and a
decoration.

**No route is needed on the gNB host.** The core NATs UE traffic, so replies find
their way back. Alice sees the peer as the NAT address, never the UE's real one —
which also means Alice cannot identify a UE by source address. With several UEs
you would need an identifier in the protocol header.

### 2. Key-based SSH from gNB host → UE

Used only for orchestration: starting Bob, starting the sender, pulling event
logs. **No key material ever travels over it.**

```bash
ssh-copy-id <user>@<ue-host>
ssh -n <user>@<ue-host> true       # must succeed without a prompt
```

### 3. Python 3.8+ on both hosts

The protocol is standard library only, plus the vendored single-file
`reedsolo.py`. The UE side needs no numpy, no tqdm, nothing to install. Verified
on the UE's system `python3`.

### 4. Clocks roughly in sync

Only matters if you later measure latency. NTP on both is enough.

---

## Minimum deployment — reconciliation only

If you only want key agreement, skip the video entirely.

```bash
# 1. on both hosts
git clone https://github.com/C2A2-at-Florida-Atlantic-University/phy-key-reconciliation
cd phy-key-reconciliation

# 2. on the gNB host only
cp demo.env.example demo.env       # set ALICE_ADDR, UE_HOST, BOB_DIR, PY
python3 selftest.py                # 10/10 before touching the radio

# 3. attach the UE, then:
./run_exchange.sh
```

`selftest.py` passing first is worth the thirty seconds — it separates "the code
is fine, the radio is not" from the reverse, and that distinction is most of
debugging.

---

## Full deployment — with the encrypted video demo

Additionally required on the gNB host: **mediamtx**, GStreamer with `srtpdec`
and `rtspclientsink`, and the relay script. On the UE: GStreamer with `srtpenc`,
an encoder, and a camera.

```bash
for e in srtpdec srtpenc rtspclientsink udpsrc; do gst-inspect-1.0 $e >/dev/null \
  && echo "$e ok" || echo "$e MISSING"; done
```

Then set `DGX_DEMO`, `UE_DEMO`, `RELAY_DIR`, `API` and `BROWSER_URL` in
`demo.env`, and:

```bash
./dashboard.sh        # opens the browser view
# press Launch demo
```

### The SRTP key contract

The bridge writes **exactly 46 bytes**: 32-byte AES-256 key + 14-byte salt. Both
the relay and the sender must expect that. If your GStreamer is 1.16.x it will
only do AES-128-ICM and both sides use the **first 30 bytes** — that is fine, as
long as *both* do it. A mismatch here decrypts nothing and reports no error.

---

## What to change per site

| Variable | What it is | How to find it |
|---|---|---|
| `ALICE_ADDR` | gNB host address the UE reaches **over the air** | `ip -4 addr show oai-traffic` |
| `UE_HOST` / `BOB_HOST` | UE host for SSH orchestration | your LAN |
| `BOB_DIR` | this repo's path on the UE | wherever you cloned it |
| `PY` | Python on the gNB host | `which python3` |
| `DGX_DEMO` / `UE_DEMO` | SRTP demo dirs holding `srtp_key.bin` and the pid files | your video demo layout |
| `RELAY_DIR` | where `gst_srtp_relay_rtsp.py` lives | your video demo layout |
| `API` | mediamtx control API | usually `http://127.0.0.1:9997` |
| `BROWSER_URL` | page a human opens | an address a browser can reach |
| `BITRATE` | video bitrate | **measure** your uplink, do not guess |
| `CAPTURE_CONFIG` | OAI capture cap file | only if you run the capture plugins |

### Choosing BITRATE

Measure what the uplink actually carries rather than assuming:

```bash
docker logs oai-gnb 2>&1 | grep "MAC:" | tail -2     # RX bytes, twice, timed
```

Then set `BITRATE` comfortably below it. Running near capacity queues packets,
and the queue *is* the delay. On the FAU testbed the uplink carried ~1378 kbit/s
and 800 was a comfortable setting.

---

## Radio-side assumptions

The pipeline does **not** configure the radio, and deliberately so — the
watchdog will never restart your stack or re-attach a UE, because those have
consequences it cannot judge. Bring the link up yourself, confirm a UE is
attached with a working data path, then run the pipeline.

Nothing here depends on band, bandwidth, PRB count, or duplex scheme. It needs
only an IP path between two hosts that traverses the radio.

---

## Verifying a new deployment

In order. Each step isolates a different failure.

```bash
python3 selftest.py                  # 1. code intact, no radio involved
./run_exchange.sh                    # 2. reconciliation over the air
./launch_demo.sh --status            # 3. video actually flowing
./watchdog.sh --once --dry-run       # 4. health checks agree
```

Step 2 must show the UE routing to Alice via the tunnel. Step 3 judges liveness
by **throughput**, which is the only check that cannot be fooled — process lists
and the relay log both lie. The relay prints `pipeline PLAYING` while holding a
completely wrong key, and a dead sender leaves a draining buffer that reads as a
healthy stream for minutes.

---

## Things that will bite you

Learned the hard way on the FAU testbed; all are environment-independent.

- **A silently dying sender.** Its log ends cleanly with no error and video keeps
  arriving for minutes while a buffer drains — which looks like a large added
  *delay*, not a failure. Launch it with `setsid` and run the watchdog.
- **Stale pid files.** If `receiver.pid` outlives the relay, every rotation
  signal goes to a dead process and the stream dies with no error anywhere.
  `--stop` clears them; the dashboard's "Keys in use" panel exposes the desync.
- **`ssh` without `-n` from a daemon** blocks forever on inherited stdin. Fine
  from a terminal, hangs from a service. All calls here use `-n` — but note that
  `-n` breaks any ssh you pipe data *into*, such as `tar | ssh`.
- **`pgrep -f <pattern>`** matches the shell running it. Exclude your own PID or
  read `/proc/*/cmdline`.
- **A camera pointed at a blank wall** makes a frozen frame indistinguishable
  from live video. Point it at something that moves before demoing.
