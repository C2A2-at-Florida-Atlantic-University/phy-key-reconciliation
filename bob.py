#!/usr/bin/env python3
"""BOB -- UE side (migue). Receives Alice's parity, corrects his key toward hers.

Bob connects out, because the gNB host holds the stable address.

Bob's key is NEVER sent. He receives S parity symbols plus a confirmation tag,
runs the RS decoder over (his symbols || Alice's parity), and checks the tag to
learn whether he actually landed on Alice's key. The tag is the only reliable
success signal: an RS decode past the code radius can return the WRONG codeword
without raising.

    # real keys, from the quantizer
    ./bob.py --host 192.168.1.50 --key-file keyB.bits

    # synthetic pair: same seed as Alice, then flip bits to hit a target BDR
    ./bob.py --host 192.168.1.50 --demo-seed 1234 --bits 512 --demo-bdr 0.03

Stdlib only, so this runs on a bare Python 3 -- no numpy, no tqdm.
"""
from __future__ import annotations

import argparse
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rs_protocol as P                                                # noqa: E402
from keyio import load_key, demo_key, flip_to_bdr, describe, save_key  # noqa: E402
from events import EventLog                                            # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True, help="Alice's address")
    ap.add_argument("--port", type=int, default=54321)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--key-file", help="file of 0/1 bits (whitespace ignored)")
    src.add_argument("--demo-seed", type=int,
                     help="same seed as Alice, then perturbed (TEST ONLY)")
    ap.add_argument("--bits", type=int, default=512,
                    help="key length for --demo-seed")
    ap.add_argument("--demo-bdr", type=float, default=0.03,
                    help="fraction of bits to flip with --demo-seed")
    ap.add_argument("--out", help="write the reconciled key here on success")
    ap.add_argument("--srtp-out",
                    help="on success, install the 46-byte SRTP key here, e.g. "
                         "~/plkg_video_demo/srtp_key.bin")
    ap.add_argument("--rotate-pid",
                    help="SIGUSR1 this pid file after installing (the LOCAL "
                         "sender; no key is ever sent to the peer)")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--events", help="write a JSONL event stream here for "
                                     "term_view.py / the web dashboard")
    ap.add_argument("--no-event-keys", action="store_true",
                    help="keep key bits out of the event file (use with real keys)")
    args = ap.parse_args()

    if args.key_file:
        key = load_key(args.key_file)
    else:
        # deliberately a DIFFERENT rng stream for the flips, so Bob's noise is
        # not something Alice could reproduce
        key = flip_to_bdr(demo_key(args.demo_seed, args.bits),
                          args.demo_bdr, seed=args.demo_seed + 1)
    print(f"BOB    key: {describe(key)}")

    ev = EventLog(args.events, "bob", include_keys=not args.no_event_keys)
    ev.emit_key("key_loaded", key,
                source="file" if args.key_file else f"demo-seed:{args.demo_seed}")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(args.timeout)
        try:
            s.connect((args.host, args.port))
        except OSError as exc:
            print(f"  !! cannot reach Alice at {args.host}:{args.port}: {exc}")
            return 2
        print(f"  connected to {args.host}:{args.port}")

        try:
            offer = P.recv_msg(s)
        except (ConnectionError, OSError) as exc:
            print(f"  !! no offer received: {exc}")
            return 2

        print(f"  <- offer: RS(N={offer['N']}, K={offer['K']})  Z={offer['Z']}  "
              f"S={offer['S']}  T={offer['T']}")
        ev.emit("offer_received", **{k: offer.get(k) for k in
                                     ("B", "Z", "K", "S", "N", "T")},
                parity_hex=offer.get("parity_hex"),
                confirm_tag=offer.get("confirm_tag"))

        try:
            r = P.bob_apply(offer, key)
        except P.ReconciliationError as exc:
            print(f"  !! parameter mismatch: {exc}")
            ev.emit("param_mismatch", error=str(exc))
            P.send_msg(s, {"decoded": False, "confirmed": False,
                           "error": str(exc)})
            ev.close(reconciled=False)
            return 3

        print(f"  decoder: decoded={r['decoded']} "
              f"symbols_corrected={r['symbols_corrected']} "
              f"bits_changed={r['bits_changed']}")
        if r["error"]:
            print(f"           {r['error']}")

        # exact positions RS flipped -- the anatomy view highlights these
        flipped = [i for i, (a, b) in enumerate(zip(key, r["key_bits"]))
                   if int(a) != int(b)]
        ev.emit("decode_done", decoded=r["decoded"],
                symbols_corrected=r["symbols_corrected"],
                errata_pos=r["errata_pos"], bits_changed=r["bits_changed"],
                flipped_positions=flipped, error=r["error"])
        if r["decoded"]:
            ev.emit_key("key_corrected", r["key_bits"])
        ev.emit("confirm", confirmed=bool(r["confirmed"]),
                note="tag is the only reliable success signal; RS can "
                     "miscorrect silently past the radius")

        final = P.amplify(r["key_bits"], offer["Z"]) if r["confirmed"] else None
        P.send_msg(s, {
            "decoded": r["decoded"], "confirmed": r["confirmed"],
            "symbols_corrected": r["symbols_corrected"],
            "bits_changed": r["bits_changed"], "error": r["error"],
            "final_key": final,
        })

        if final:
            ev.emit("amplified", digest=final)

        if r["confirmed"]:
            print(f"  == RECONCILED. tag verified against Alice's key.")
            print(f"     corrected {r['bits_changed']} of {r['B']} bits "
                  f"({r['bits_changed']/r['B']:.4f} observed BDR)")
            print(f"     public cost: {r['public_bits']} bits; residual entropy "
                  f"{r['residual_entropy_bits']} bits")
            print(f"     SHA3-512 = {final[:32]}...")
            if args.out:
                save_key(args.out, r["key_bits"])
                print(f"     wrote reconciled key -> {args.out}")
            if args.srtp_out:
                import srtp_bridge
                rep = srtp_bridge.install(r["key_bits"], args.srtp_out,
                                          args.rotate_pid, offer["Z"])
                print(f"     SRTP key -> {rep['path']}  ({rep['key']})")
                print(f"     fingerprint {rep['fingerprint']}  "
                      "<-- must match Alice's")
                if rep["rotate"]:
                    print(f"     {rep['rotate']}")
                ev.emit("srtp_installed", path=rep["path"],
                        fingerprint=rep["fingerprint"], rotate=rep["rotate"])
            ev.emit("outcome", reconciled=True)
            ev.close(reconciled=True)
            return 0

        print("  == FAILED. Bob does not hold Alice's key.")
        print(f"     the code corrects T={r['T']} symbol errors; at Z={r['Z']} "
              f"even a modest BDR exceeds that (see README).")
        ev.emit("outcome", reconciled=False)
        ev.close(reconciled=False)
        return 1


if __name__ == "__main__":
    sys.exit(main())
