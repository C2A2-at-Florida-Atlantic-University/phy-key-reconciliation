# Physical reconciliation pipeline — Alice (gNB) ↔ Bob (UE)

Runs the **information reconciliation** stage of

> J. A. Sanchez Viloria, G. Sklivanitis, D. Pados, E. S. Bentley,
> *AI-Assisted Physical Layer Key Generation for Secure Wireless Communications*,
> 59th Asilomar Conference on Signals, Systems, and Computers, 2025.
> DOI [10.1109/IEEECONF67917.2025.11443725](https://doi.org/10.1109/IEEECONF67917.2025.11443725)

across a **real TCP link between two hosts**, instead of inside one process.

Section IV of the paper specifies exactly this exchange and explicitly leaves the
transport out of scope:

> "Alice transmits the RS parity symbols to Bob, who is assumed to receive them
> reliably (**in practice, this would be ensured through an automatic repeat-request
> mechanism**). Bob then uses these parity symbols to correct his quantized
> sequence and align it with Alice's. The protocol operates without any
> interactive feedback between the parties."

TCP is that ARQ mechanism. This code supplies it. **Nothing in Jose's algorithm
is changed** — his modules are vendored unmodified and his symbol mapping is
verified byte-for-byte by `selftest.py`.

Assumes keys already exist on both sides. Generating them is the quantizer's job
(`Quantization.py` + the RNN feature extractor), upstream of everything here.

---

## What crosses the wire

```
        ALICE  (gNB host, 192.168.1.100)              BOB  (migue, 192.168.1.52)
        key A ──► to_symbols(Z=8)
                  RS encode ──► parity (S symbols)
                  SHA3-512 ──► confirm tag
                        │
                        │   ── one message, no interactive feedback ──►
                        │   { N, K, Z, S, T, parity_hex, confirm_tag }
                        │                                    │
                        │                                    ▼
                        │                        to_symbols(key B, Z=8)
                        │                        RS decode(B ‖ parity)
                        │                        ──► Alice's key, recovered
                        │                        verify confirm tag
                        │   ◄── { confirmed, symbols_corrected, final_key } ──
                        ▼                                    ▼
              SHA3-512 ──► final key            SHA3-512 ──► same final key
```

**Sent:** S parity symbols, a 64-bit confirmation tag, the code parameters.
**Never sent:** either party's key, or any hint of *which* bit positions differ.

The parity is a function of Alice's key alone — this is the syndrome / secure-sketch
construction, not a diff.

---

## Quick start

Everything is stdlib + one vendored file, so any Python 3.8+ works:

```bash
# validate the whole thing, including a real loopback socket
/home/caai/sionna-rk/env/bin/python selftest.py
python3 selftest.py --quick          # or with bare python3, skipping the sweep
```

### Over the 5G link — verified 2026-08-13

The parity must cross the **air interface**, not the lab LAN. Addressing, all
confirmed on the running system:

| | | |
|---|---|---|
| UE (`oaitun_ue1` on migue) | `12.1.1.2` | dynamic — **irrelevant**, Bob dials out |
| gNB host on `oai-traffic` | `192.168.72.129` | Alice binds here |
| `oai-upf` / `oai-ext-dn` | `192.168.72.134` / `.135` | same segment |

migue routes `192.168.72.128/26` via `oaitun_ue1` (the UE launcher installs
this), so traffic to `192.168.72.129` goes over the air. Confirm with
`ip route get 192.168.72.129` on migue — it must name `oaitun_ue1`.

```bash
# Alice, on the gNB host (Spark)
./alice.py --host 192.168.72.129 --port 54321 --demo-seed 777 --bits 512 --once

# Bob, on migue — traffic traverses the 5G link
python3 bob.py --host 192.168.72.129 --port 54321 \
        --demo-seed 777 --bits 512 --demo-bdr 0.03
```

**No route needs adding on the gNB host.** `oai-ext-dn` runs
`iptables -t nat -A POSTROUTING -o eth0 -j MASQUERADE`, so UE traffic reaching
the traffic network is SNAT-ed and replies find their way back without a
`12.1.1.0/24` route on the host. Alice sees the peer as `192.168.72.135`, not
`12.1.1.2`.

One consequence: **Alice cannot identify the UE by source address** — every UE
appears as the SNAT address. That reinforces why the dynamic UE IP is a
non-issue, but it means per-UE identification (once there are several) has to
come from a field in the protocol header, not the socket.

Measured result, real over-the-air run:

```
BOB    connected to 192.168.72.129:54321
       decoded=True symbols_corrected=15 bits_changed=15
       corrected 15 of 512 bits (0.0293 observed BDR)
ALICE  [192.168.72.135:43358] connected
       -> sent parity offer (248 bytes on the wire)
       == RECONCILED. final keys match: True
SRTP   bob (migue): 260fa9cec230688f
       alice (spark): 260fa9cec230688f     <- identical, independently derived
```

### With real keys

```bash
# whatever produced the quantized bits writes them as ASCII 0/1
python -c "open('keyA.bits','w').write(''.join(map(str, bits)))"

./alice.py --host 192.168.72.129 --key-file keyA.bits --once            # gNB
python3 bob.py --host 192.168.72.129 --key-file keyB.bits \
        --out reconciled.bits                                          # migue
```

### Deploying to migue

```bash
scp -r /home/caai/Desktop/reconciliation_pipeline 192.168.1.52:~/
```

Bob needs only `bob.py`, `rs_protocol.py`, `keyio.py`, `srtp_bridge.py` and
`vendor/reedsolo.py`. Verified to run on migue's system `python3` with no numpy
and no tqdm.

### Alternative: Alice inside the core's network namespace

If Alice ever cannot bind on the host, she can share `oai-ext-dn`'s namespace
and listen on `192.168.72.135` — the address the UE already reaches for iperf3.
No host changes, no sudo. Also verified working:

```bash
docker run -d --name plkg-alice --network container:oai-ext-dn \
  -v /home/caai/Desktop/reconciliation_pipeline:/app -w /app \
  python:3-slim python3 -u alice.py --host 0.0.0.0 --port 54321 ...
```

`python3 -u` matters — without it `docker logs` stays empty from buffering. Add
`--pid=host` plus a mount of `plkg_video_demo/` if this variant also needs to
install the SRTP key and signal the host's receiver.

On success both sides print the same SHA3-512 digest. That digest is the paper's
512-bit key (Section V), and it is what `privacy_amplification.py` produces —
`rs_protocol.amplify()` reproduces `PrivacyAmplification.privacyAmplification()`.

---

## Live view

Both roles emit a JSONL event stream with `--events PATH`. One schema, many
renderers — `term_view.py` consumes it now, a web dashboard can consume the same
lines later without touching the instrumentation.

```bash
# Alice, on the Spark
./alice.py --host 192.168.72.129 --demo-seed 2026 --bits 512 --once \
           --events /tmp/alice_events.jsonl

# Bob, on migue
python3 bob.py --host 192.168.72.129 --demo-seed 2026 --bits 512 \
        --demo-bdr 0.03 --events /tmp/bob_events.jsonl

# observer, on the Spark — pulls Bob's stream off migue
./term_view.py --alice /tmp/alice_events.jsonl \
               --bob-remote 192.168.1.52:/tmp/bob_events.jsonl --watch
```

Renders the anatomy of one exchange: the disagreement map, the parity crossing
the wire, the positions RS flipped, and whether both digests agree.

```
  -- [1] KEYS BEFORE RECONCILIATION ----------------------------------------
  disagreement: 15 of 512 bits    BDR 0.0293    symbol errors 13 of 64  (T=31)
     0 |.............X..................................................
    64 |..............X..X............................X.................
   128 |.......................................................XX..X....
  -- [3] REED-SOLOMON DECODE  (Bob) ----------------------------------------
  decoded: yes   symbols corrected: 13   bits flipped: 15
     0 |.............+..................................................
    64 |..............+..+............................+.................
   128 |.......................................................++..+....
  exactly the positions that disagreed -- RS found them without being told where
```

The two maps being identical is the point of the display: RS located every
disagreement without anyone transmitting where they were. Note the `XX` pair
above — 15 bit errors landing in 13 symbols, because two symbols absorbed two
flips each. That is the clustering effect that moves the usable BDR ceiling.

Other modes:

```bash
./term_view.py --role-file /tmp/alice_events.jsonl    # one host's own view
./term_view.py --alice A.jsonl --bob B.jsonl          # both local
--watch --interval 0.5                                # re-render on change
--no-color                                            # for piping/logs
```

### Web dashboard

Second consumer of the same events — no re-instrumentation.

```bash
./dashboard.sh                       # starts the server, opens the browser
./web_view.py --port 8778 --bob /tmp/bob_events.jsonl     # local Bob
```

Serves `http://127.0.0.1:8778/`. Self-contained (zero external references, so it
works offline on a demo machine), polls `/api/state` twice a second, and
auto-flips the bit map from "before" to "after" when a decode lands so the
correction is visible rather than static.

`state.py` does the aggregation and is shared, so a third renderer only has to
consume `build_state()`.

Binds to **localhost by default** — the event files contain key bits unless
`--no-event-keys` was used. `--host 0.0.0.0` if you need it on the network, but
consider the key-material implications first.

### Stale-log guard

The two event logs must describe the **same** exchange. Both viewers compare
Alice's `confirm_tag` against the one Bob received; if they differ, cross-side
comparisons are suppressed and a warning is shown. Without this a leftover file
from a previous run merges silently and the view renders a confident, wrong
picture — diffs against the wrong key, an outcome from a different exchange.
Found while testing exactly that.

### Rolling captures

```bash
./run_exchange.sh --repeat 20              # 20 exchanges
./run_exchange.sh --repeat 0 --interval 30 # continuous, one every 30 s
./run_exchange.sh --repeat 10 --bdr 0.085  # sweep a specific BDR
./run_exchange.sh --repeat 20 --reset      # start a fresh history
```

Each round is a **fresh pair of processes**, not a long-lived Alice. That is
deliberate: `alice.py` builds its offer once, so a persistent Alice would serve
an identical key to every peer — a rotation demo that rotates nothing while
looking perfect. The per-round key comes from `SEED + round`, so keys genuinely
differ; the ~1 s launch cost is nothing beside SRTP's own ~1.5 s rekey gap.

Output, one line per exchange plus a running summary:

```
  [  6] ok   BDR 0.0859  sym 30/64 (T=31)  key 0f00d541c76a
        rolling: RR 0.50 (3/6)  BDR mean 0.08594  distinct keys 3/3
  [  7] FAIL BDR 0.0859  sym 35/64 (T=31)  key -
        rolling: RR 0.43 (3/7)  BDR mean 0.08594  distinct keys 3/3

  rolling summary over 10 exchanges
    reconciliation rate  RR = 0.400  (4/10)
    distinct SRTP keys   4/4
    every exchange produced a distinct key
```

`RR` is the paper's `RRij` — the fraction of exchanges where both parties end up
holding the same key, directly comparable to its Table I. Measured over the air:

| BDR | RR (10 exchanges) | note |
|---|---|---|
| 0.029 | 1.00 | comfortably inside the radius |
| 0.070 | 1.00 | symbol errors 25–31 against T=31 — right at the edge |
| 0.086 | 0.40 | every success had `sym ≤ 31`, every failure `sym ≥ 33` |

That last row is the code radius discriminating exactly as theory says it should.

**The repeated-key guard.** A rotation that reinstalls the same key each round
would look perfect and rotate nothing, so `rolling_stats()` tracks distinct keys
and both the CLI and dashboard shout if one repeats. Verified to fire on repeats,
not merely to stay quiet when things are fine. When `--srtp-out` is not used
there is no fingerprint, so the key identity falls back to the amplified digest
— otherwise the guard would silently do nothing, which is exactly the failure it
exists to catch.

History goes to `/tmp/plkg_history.jsonl` (one JSON record per exchange),
written by the **driver**, not by Alice or Bob: neither participant can compute
the true BDR, since neither holds the other's key, so having one of them record
it would misrepresent who knows what. Numbering resumes across invocations, so a
second run continues the series rather than restarting at 1.

### Desktop launchers

Three trusted `.desktop` files, double-clickable:

| Launcher | Does |
|---|---|
| **PLKG Run Exchange** | preflights the gNB/UE/route, runs one exchange over 5G |
| **PLKG Rolling Capture** | continuous exchanges, one every 30 s, with rolling RR |
| **PLKG Dashboard (Web)** | starts the server, opens the browser |
| **PLKG Reconciliation Observer** | terminal anatomy view, watch mode |

`run_exchange.sh` refuses to run if the gNB is down or the UE is detached, and
warns loudly if the UE's route to Alice does *not* go over `oaitun_ue1` — i.e.
if the parity would cross the LAN instead of the air interface.

**The observer is not a participant.** It shows both keys side by side, which
neither Alice nor Bob can do — that is exactly the property being demonstrated,
which is why the diff is assembled from two local files and nothing is added to
the wire. The header says so on screen.

**Key material at rest.** `--events` writes that host's own key bits into the
file (mode 0600) so the observer can compute the diff. Fine for demo keys; pass
`--no-event-keys` once real keys are in play and the views fall back to counts
and positions.

## Files

| File | Role |
|---|---|
| `rs_protocol.py` | `make_parity()` (Alice) / `correct()` (Bob), split out of `reconcile()`; framing; leakage accounting. Stdlib + vendored reedsolo only |
| `alice.py` | gNB side. Binds and listens (the gNB host has the stable address) |
| `bob.py` | UE side. Connects out. Runs on bare Python 3 — no numpy, no tqdm |
| `keyio.py` | Key file I/O; scattered and clustered error injection for tests |
| `selftest.py` | Equivalence vs Jose's mapping, round trip, TCP loopback, miscorrection check, BDR sweep |
| `vendor/` | Unmodified snapshots — see `vendor/README.md` |

---

## Parameters — Table I of the paper

`K = B/Z` with **Z = 8** throughout (this is why Z=8 is the default, not the
`bits_per_symbol=2` used in the repo's `__main__` demos):

| B (key bits) | RS(N,K) | S = N−K | T correctable | Parity on wire |
|---|---|---|---|---|
| 128 | RS(31,16) | 15 | 7 | 120 bits |
| 256 | RS(63,32) | 31 | 15 | 248 bits |
| 512 | RS(127,64) | 63 | 31 | 504 bits |

`plan(B)` fills these in automatically. Override with `-S`.

---

## Feeding the SRTP video demo

`/home/caai/sionna-rk/plkg_video_demo/` already has the hook. `gen_key.py`:

```python
def random_key() -> bytes:
    """Placeholder: returns cryptographically random key material.
    Replace this function body with CSI → quantize → Cascade → privacy-amp output."""
    return os.urandom(KEY_LEN)      # KEY_LEN = 46
```

46 bytes = 32-byte AES-256 key + 14-byte salt (AES-256-ICM, `GstSrtpCipherType=2`).
`srtp_bridge.py` derives exactly that from a reconciled key:

```
reconciled bits ──► SHA3-512 (privacy amplification) ──► 64 bytes
                                                         ├─ [0:32]  AES-256 master key
                                                         └─ [32:46] salt
```

### What changes in `rotate.sh`

The current script generates one key centrally and ships it:

```bash
scp -q srtp_key.bin "${REMOTE}:${REMOTE_DIR}/srtp_key.bin"   # <-- delete this
ssh "$REMOTE" "... kill -USR1 \$PID ..."                     # <-- and this
```

That scp is the placeholder, and transmitting the key is what PLKG exists to
eliminate. With reconciliation, **each side derives its own key from its own
channel observation and signals only its own local process**. Only public RS
parity crosses the link — 248 bytes for a 512-bit key.

### Running it

```bash
# Alice = gNB host = video RECEIVER
./alice.py --host 192.168.72.129 --key-file keyA.bits --once \
           --srtp-out /home/caai/sionna-rk/plkg_video_demo/srtp_key.bin \
           --rotate-pid /home/caai/sionna-rk/plkg_video_demo/receiver.pid

# Bob = UE (migue) = video SENDER
./bob.py --host 192.168.72.129 --key-file keyB.bits \
         --srtp-out ~/plkg_video_demo/srtp_key.bin \
         --rotate-pid ~/plkg_video_demo/sender.pid
```

Both print a `fingerprint`. **They must match** — that is a stricter end-to-end
check than the confirmation tag, because it exercises the actual 46-byte layout
as well as the key. Verified in testing: independent derivation on two processes
produced byte-identical files.

Standalone, if you already have a reconciled key on disk:

```bash
./srtp_bridge.py reconciled.bits --dry-run          # inspect, write nothing
./srtp_bridge.py reconciled.bits --srtp-out ... --rotate-pid ...
```

Expect the documented ~1.5 s gap in the stream at each rotation, since the
GStreamer pipeline restarts to pick up the new key.

## Two findings from reproducing the paper

### 1. The error *pattern* matters as much as the rate

At Z=8 a symbol is wrong if **any** of its 8 bits flipped, so scattered errors
are expensive: BDR 0.03 already corrupts 22% of symbols. Measured with
`selftest.py`:

| | BDR 0.03 | 0.05 | 0.08 | 0.10 | 0.14 |
|---|---|---|---|---|---|
| **Scattered** errors, RS(127,64) | 1.00 | 1.00 | 0.62 | 0.02 | 0.00 |
| **Clustered** (b=4 quantizer) | 1.00 | 1.00 | 0.95 @ 0.087 | — | 0.38 @ 0.129 |

The paper reports BDR 0.03–0.14 with RR 0.82–0.99, which is only reachable in the
clustered regime — and that is exactly what b-bit fixed-point quantization of
continuous features produces, since a feature landing one level off confines its
error to its own b-bit group. `keyio.flip_quantization_errors()` models this.

**Worth confirming with Jose which regime his quantizer produces**, because it
moves the usable BDR ceiling by roughly 2×.

### 2. The parameter-selection rule may be off

The paper selects codes by:

> "the condition that `Z(K − T) ≥ 80` to ensure that Eve's brute-force attack is
> computationally hard"

For a systematic RS code, publishing S parity symbols constrains the message to
an affine subspace of dimension **K − S** symbols, so residual entropy is
`Z(K − S)`, not `Z(K − T)`:

| RS(N,K) | Paper's `Z(K−T)` | `Z(K−S)` |
|---|---|---|
| RS(31,16) | 72 | 8 bits |
| RS(63,32) | 136 | 8 bits |
| RS(127,64) | 264 | 8 bits |

All three land at 8 bits because S = K−1 in every row. This assumes systematic
encoding, all parity transmitted, and a full-rank parity map — so it may be a
misreading of the construction, and Eve failing to *decode* (the paper's
empirical result) is real and separate from Eve brute-forcing a small residual.
Both quantities are printed by `plan()` so the two can be compared directly, and
neither is silently "corrected". **Raise it with Jose rather than assuming.**

If it holds, the fix is smaller S — but at Z=8 the symbol error rate forces S
large, which is the tension. A binary code (LDPC syndrome, or Cascade) leaks
`≈ B·h₂(BDR)` instead: 37 bits at BDR 0.05 for a 512-bit key.

---

## What this adds beyond `reconcile()`

`vendor/reconciliation.py:81-135` holds both keys in one process. It computes the
parity at `:92-94` and consumes it at `:95-101`, so the parity is never returned
and the roles cannot be separated. Split here, plus:

- **Key confirmation.** `reconcile()` returns `A_str == Breconciled`, computable
  only while holding both keys. Bob gets a hash tag instead, domain-separated
  (`b"reconcile-confirm"`) from the privacy-amplification digest so publishing it
  does not expose the final key.
- **Miscorrection detection.** Past the code radius, RS can decode to the *wrong*
  codeword without raising; `:99-101` only catches loud failure. The tag is the
  sole reliable success signal. `selftest.py` runs 400 trials at BDR 0.05–0.35
  asserting the tag never blesses a wrong key.
- **Explicit decode failure.** `correct()` reports it rather than silently
  returning the uncorrected key.
- **Parameter negotiation.** N, K, Z, S travel in the header, so a mismatched
  code is rejected instead of producing garbage.

### Known issues in the vendored code (not modified here)

- `bin_to_hex()` (Z=4) routes through `hex(int(bits,2))`, dropping leading zeros
  and returning variable-length symbol strings. `to_symbols()` refuses Z=4.
- `reconciliation.py:185-188` — `additional_correct = max_errors` cancels the
  term, so the `__main__` harness always injects exactly 10 bit errors regardless
  of S, i.e. it only ever tests BDR = 10/128 = 0.078.
- `max_errors = int((S/2)*bits_per_symbol)` assumes errors cluster into symbols.
  For scattered errors the capacity is `S/2` bit errors, not `(S/2)·Z`.

---

## Deliberately not implemented

- **Eve.** Out of scope for v1 by request. The paper evaluates her via
  `reconcile_rate()`, which already computes Alice-Eve and Bob-Eve rates; adding
  an `eve.py` that consumes the same offer is straightforward when wanted.
- **Authentication.** The paper assumes "two authenticated SDR nodes". This code
  does not authenticate the peer, so it is not safe on an untrusted network — a
  man in the middle could substitute the parity. Fine on the lab LAN.
- **Key generation.** Upstream, in the quantizer.
