#!/usr/bin/env python3
"""Live terminal view of one reconciliation exchange.

Renders the anatomy of a single run: which bits disagreed, what crossed the
wire, which symbols Reed-Solomon corrected, and whether both sides landed on
the same key.

MODES
    --alice A.jsonl --bob B.jsonl      observer: the full picture, both sides
    --role-file events.jsonl           one host's own view
    --bob-remote user@host:PATH        pull Bob's stream over ssh (observer,
                                       live, across the two machines)
    --watch                            re-render whenever a file changes

THE OBSERVER IS NOT A PARTICIPANT
---------------------------------
Observer mode shows Alice's key and Bob's key side by side. Neither party can
see this -- that is the entire point of the protocol, and it is why the diff is
assembled here from two local files rather than from anything on the socket.
The header says so on screen, because a viewer showing both keys at once
invites exactly the wrong conclusion.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from events import read_events  # noqa: E402

COLS = 64          # bits per row in the map; 512 bits -> 8 rows, fits in 80 cols


class Style:
    def __init__(self, enabled=True):
        self.on = enabled

    def _w(self, code, s):
        return f"\033[{code}m{s}\033[0m" if self.on else s

    def dim(self, s):    return self._w("2;37", s)
    def red(self, s):    return self._w("1;31", s)
    def green(self, s):  return self._w("1;32", s)
    def yellow(self, s): return self._w("1;33", s)
    def cyan(self, s):   return self._w("1;36", s)
    def bold(self, s):   return self._w("1", s)
    def inv(self, s):    return self._w("7", s)


def find(events, name, role=None):
    for e in events:
        if e.get("event") == name and (role is None or e.get("role") == role):
            return e.get("data", {})
    return None


def bits_of(data):
    b = (data or {}).get("bits")
    return [int(c) for c in b] if b else None


def bitmap(st, n, marked, mark_char="X", mark_style=None, width=COLS):
    """Grid of n positions, `marked` highlighted. Agreement is deliberately
    quiet so the disagreements are what the eye lands on."""
    mark_style = mark_style or st.red
    marked = set(marked or [])
    lines = []
    for row0 in range(0, n, width):
        row = []
        for i in range(row0, min(row0 + width, n)):
            row.append(mark_style(mark_char) if i in marked else st.dim("."))
        lines.append(f"  {row0:>4} |" + "".join(row))
    return lines


def rule(st, text="", w=76):
    if not text:
        return st.dim("  " + "-" * w)
    pad = w - len(text) - 3
    return st.dim("  -- ") + st.bold(text) + st.dim(" " + "-" * max(0, pad - 3))


def render(alice, bob, st, observer=True):
    out = []
    A = {e["event"]: e.get("data", {}) for e in alice}
    B = {e["event"]: e.get("data", {}) for e in bob}
    params = A.get("params") or B.get("offer_received") or {}
    a_host = next((e.get("host") for e in alice if e.get("host")), "?")
    b_host = next((e.get("host") for e in bob if e.get("host")), "?")

    out.append("")
    out.append(st.bold("  PLKG RECONCILIATION  -- anatomy of one exchange"))
    if observer and alice and bob:
        out.append(st.dim("  observer view: shows BOTH keys. Neither Alice nor "
                          "Bob can see this."))
    out.append(rule(st))

    listen = A.get("listening", {})
    peer = A.get("peer_connected", {})
    lhs = f"ALICE {a_host} {listen.get('host','?')}:{listen.get('port','?')}"
    rhs = f"BOB {b_host}"
    out.append(f"  {st.cyan(lhs):<52}{st.cyan(rhs)}")
    if params:
        out.append(f"  code RS(N={params.get('N')}, K={params.get('K')})  "
                   f"Z={params.get('Z')}  S={params.get('S')}  "
                   f"T={params.get('T')} correctable symbol errors  "
                   f"B={params.get('B')} bits")
    if peer:
        out.append(st.dim(f"  peer seen as {peer.get('peer_ip')}:"
                          f"{peer.get('peer_port')}  ({peer.get('note','')})"))

    # ---- [1] the two keys
    ka = bits_of(A.get("key_loaded"))
    kb = bits_of(B.get("key_loaded"))
    kc = bits_of(B.get("key_corrected"))
    dec = B.get("decode_done", {})
    n = params.get("B") or (len(ka) if ka else (len(kb) if kb else 0))

    # the two logs must describe the same exchange, or every cross-side number
    # below is meaningless -- a stale file otherwise merges silently
    tag_a = (A.get("parity_made") or {}).get("confirm_tag")
    tag_b = (A.get("offer_received") or B.get("offer_received") or {}).get("confirm_tag")
    mismatched = bool(tag_a and tag_b and tag_a != tag_b)
    if mismatched:
        out.append("")
        out.append("  " + st.red("!! Alice's and Bob's logs are from DIFFERENT "
                                 "exchanges (confirmation tags differ)."))
        out.append("  " + st.red("   One file is stale; cross-side comparisons "
                                 "below are suppressed."))
        ka = kb = None

    out.append("")
    out.append(rule(st, "[1] KEYS BEFORE RECONCILIATION"))
    if ka and kb and len(ka) == len(kb):
        diff = [i for i in range(len(ka)) if ka[i] != kb[i]]
        bdr = len(diff) / len(ka)
        out.append(f"  disagreement: {st.red(str(len(diff)))} of {len(ka)} bits"
                   f"    BDR {st.bold(f'{bdr:.4f}')}"
                   f"    symbol errors {st.yellow(str(len(set(i // (params.get('Z') or 8) for i in diff))))}"
                   f" of {params.get('K','?')}  (T={params.get('T','?')})")
        out.append(st.dim(f"  '.' = agree   ") + st.red("X") + st.dim(" = disagree"))
        out.extend(bitmap(st, len(ka), diff))
    elif ka or kb:
        who = "Alice" if ka else "Bob"
        out.append(st.yellow(f"  only {who}'s key present -- "
                             "run with both files for the diff"))
        out.append(st.dim("  (or --no-event-keys was set: showing counts only)"))
        d = A.get("key_loaded") or B.get("key_loaded")
        out.append(f"  {d.get('nbits')} bits, {d.get('ones')} ones "
                   f"(balance {d.get('balance')})")
    else:
        out.append(st.dim("  no key bits in the event stream"))

    # ---- [2] what crossed the wire
    out.append("")
    out.append(rule(st, "[2] WHAT CROSSED THE WIRE  (Alice -> Bob)"))
    pm = A.get("parity_made", {})
    sent = A.get("offer_sent", {})
    ph = pm.get("parity_hex") or (B.get("offer_received") or {}).get("parity_hex") or ""
    if ph:
        head = " ".join(ph[i:i + 2] for i in range(0, min(len(ph), 48), 2))
        out.append(f"  parity  {st.yellow(str(pm.get('symbols', len(ph)//2)))} symbols "
                   f"/ {pm.get('bits', len(ph)*4)} bits")
        out.append(f"          {st.dim(head)}{st.dim(' ...' if len(ph) > 48 else '')}")
    tag = pm.get("confirm_tag") or (B.get("offer_received") or {}).get("confirm_tag")
    if tag:
        out.append(f"  tag     {st.dim(tag)}   (64-bit key confirmation)")
    if sent:
        out.append(f"  total   {st.bold(str(sent.get('wire_bytes')))} bytes on the socket")
    out.append("  " + st.green("no key material transmitted") +
               st.dim(" -- parity is a function of Alice's key alone"))

    # ---- [3] decode
    out.append("")
    out.append(rule(st, "[3] REED-SOLOMON DECODE  (Bob)"))
    if dec:
        okd = dec.get("decoded")
        out.append(f"  decoded: {(st.green('yes') if okd else st.red('no'))}"
                   f"   symbols corrected: "
                   f"{st.yellow(str(dec.get('symbols_corrected')))}"
                   f"   bits flipped: {st.yellow(str(dec.get('bits_changed')))}")
        if dec.get("error"):
            out.append(f"  {st.red(dec['error'])}")
        flipped = dec.get("flipped_positions") or []
        if flipped and n:
            out.append(st.dim("  positions RS flipped:"))
            out.extend(bitmap(st, n, flipped, mark_char="+", mark_style=st.green))
            if ka and kb:
                truth = {i for i in range(len(ka)) if ka[i] != kb[i]}
                if set(flipped) == truth:
                    out.append("  " + st.green(
                        "exactly the positions that disagreed -- "
                        "RS found them without being told where"))
                else:
                    out.append("  " + st.red(
                        f"MISMATCH: flipped {len(flipped)}, "
                        f"actually disagreed {len(truth)}"))
    else:
        out.append(st.dim("  no decode event yet"))

    # ---- [4] confirm + amplify
    out.append("")
    out.append(rule(st, "[4] CONFIRM AND AMPLIFY"))
    conf = B.get("confirm", {})
    if conf:
        c = conf.get("confirmed")
        out.append(f"  tag verified: {(st.green('YES') if c else st.red('NO'))}"
                   + st.dim(f"   {conf.get('note','')}"))
    ampA = (A.get("amplified") or {}).get("digest")
    ampB = (B.get("amplified") or {}).get("digest")
    if ampA:
        out.append(f"  Alice SHA3-512 {st.dim(ampA[:48])}...")
    if ampB:
        out.append(f"  Bob   SHA3-512 {st.dim(ampB[:48])}...")
    if ampA and ampB:
        out.append("  " + (st.green("digests identical")
                           if ampA == ampB else st.red("DIGESTS DIFFER")))

    sa = (A.get("srtp_installed") or {}).get("fingerprint")
    sb = (B.get("srtp_installed") or {}).get("fingerprint")
    if sa or sb:
        out.append("")
        out.append(rule(st, "[5] SRTP KEY"))
        if sa:
            out.append(f"  alice  {st.bold(sa)}   -> {(A.get('srtp_installed') or {}).get('path','')}")
        if sb:
            out.append(f"  bob    {st.bold(sb)}   -> {(B.get('srtp_installed') or {}).get('path','')}")
        if sa and sb:
            out.append("  " + (st.inv(st.green(" KEYS MATCH -- stream will decrypt "))
                               if sa == sb else st.inv(st.red(" KEYS DIFFER "))))

    # ---- verdict
    out.append("")
    oa = (A.get("outcome") or {}).get("reconciled")
    ob = (B.get("outcome") or {}).get("reconciled")
    done = oa if oa is not None else ob
    if done is True:
        out.append("  " + st.green(">> RECONCILED"))
    elif done is False:
        out.append("  " + st.red(">> FAILED"))
    else:
        out.append("  " + st.yellow(">> in progress ..."))
    out.append("")
    return "\n".join(out)


def pull_remote(spec, dest):
    """Copy Bob's event file off migue. scp beats `ssh tail -f` here: each run
    truncates the file, so a long-lived tail would follow a stale inode."""
    try:
        subprocess.run(["scp", "-q", "-o", "ConnectTimeout=5", spec, dest],
                       check=True, capture_output=True, timeout=20)
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--alice", help="Alice's event JSONL")
    ap.add_argument("--bob", help="Bob's event JSONL (local)")
    ap.add_argument("--bob-remote",
                    help="pull Bob's stream, e.g. 192.168.1.52:/tmp/bob_events.jsonl")
    ap.add_argument("--role-file", help="single host's own stream")
    ap.add_argument("--watch", action="store_true", help="re-render on change")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()

    st = Style(not args.no_color and sys.stdout.isatty())
    if not (args.alice or args.bob or args.role_file or args.bob_remote):
        ap.error("need --alice/--bob, or --role-file")

    tmp_bob = "/tmp/.plkg_bob_events.jsonl"

    def load():
        if args.role_file:
            ev = read_events(args.role_file)
            role = next((e.get("role") for e in ev if e.get("role")), "")
            return (ev, []) if role == "alice" else ([], ev)
        a = read_events(args.alice) if args.alice else []
        if args.bob_remote:
            pull_remote(args.bob_remote, tmp_bob)
            b = read_events(tmp_bob)
        else:
            b = read_events(args.bob) if args.bob else []
        return a, b

    if not args.watch:
        a, b = load()
        print(render(a, b, st, observer=bool(a and b)))
        return 0

    last = None
    try:
        while True:
            a, b = load()
            sig = (len(a), len(b),
                   a[-1]["t"] if a else 0, b[-1]["t"] if b else 0)
            if sig != last:
                last = sig
                if st.on:
                    sys.stdout.write("\033[2J\033[H")
                print(render(a, b, st, observer=bool(a and b)))
                sys.stdout.write(st.dim(f"  watching (ctrl-c to stop)  "
                                        f"{time.strftime('%H:%M:%S')}\n"))
                sys.stdout.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
