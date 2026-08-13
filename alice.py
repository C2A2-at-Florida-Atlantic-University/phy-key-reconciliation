#!/usr/bin/env python3
"""ALICE -- gNB side. Sends RS parity over TCP; never sends her key.

Alice binds and listens because the gNB host is the stable endpoint; migue gets
rebooted between UE runs, so Bob is the one who reconnects.

What crosses the wire (one message, no interactive feedback, per the paper's
Section IV):
    S parity symbols  + confirmation tag + code parameters
What never crosses the wire:
    Alice's key, and any indication of which bit positions differ.

    # real keys, from the quantizer
    ./alice.py --key-file keyA.bits

    # synthetic matched pair for a transport/plumbing test: Bob derives the
    # SAME key from the same seed, then flips bits to hit a target BDR
    ./alice.py --demo-seed 1234 --bits 512

Stdlib only -- see rs_protocol.py.
"""
from __future__ import annotations

import argparse
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rs_protocol as P                                        # noqa: E402
from keyio import load_key, demo_key, describe                 # noqa: E402
from events import EventLog                                    # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="0.0.0.0", help="bind address")
    ap.add_argument("--port", type=int, default=54321)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--key-file", help="file of 0/1 bits (whitespace ignored)")
    src.add_argument("--demo-seed", type=int,
                     help="derive a synthetic key from this seed (TEST ONLY)")
    ap.add_argument("--bits", type=int, default=512,
                    help="key length for --demo-seed (128/256/512)")
    ap.add_argument("-Z", type=int, default=P.DEFAULT_Z,
                    help="bits per symbol (paper Table I uses 8)")
    ap.add_argument("-S", type=int, default=None,
                    help="parity symbols; default = paper's Table I for this B")
    ap.add_argument("--once", action="store_true",
                    help="serve a single Bob then exit")
    ap.add_argument("--srtp-out",
                    help="on success, install the 46-byte SRTP key here, e.g. "
                         "/home/caai/sionna-rk/plkg_video_demo/srtp_key.bin")
    ap.add_argument("--rotate-pid",
                    help="SIGUSR1 this pid file after installing (the LOCAL "
                         "receiver; no key is ever sent to the peer)")
    ap.add_argument("--events", help="write a JSONL event stream here for "
                                     "term_view.py / the web dashboard")
    ap.add_argument("--no-event-keys", action="store_true",
                    help="keep key bits out of the event file (use with real keys)")
    args = ap.parse_args()

    key = (load_key(args.key_file) if args.key_file
           else demo_key(args.demo_seed, args.bits))
    info = P.plan(len(key), args.Z, args.S)

    print(f"ALICE  key: {describe(key)}")
    print(f"       code: RS(N={info['N']}, K={info['K']})  Z={info['Z']}  "
          f"S={info['S']}  corrects T={info['T']} symbol errors")
    print(f"       public: {info['parity_bits']} parity + {info['tag_bits']} tag "
          f"= {info['public_bits']} bits for a {info['B']}-bit key")
    print(f"       residual entropy given parity: "
          f"{info['residual_entropy_bits']} bits  "
          f"(paper's Z(K-T) rule would report {info['paper_rule_Z_K_minus_T']} "
          f"-- see README)")

    ev = EventLog(args.events, "alice", include_keys=not args.no_event_keys)
    ev.emit("params", **{k: info[k] for k in
                         ("B", "Z", "K", "S", "N", "T", "parity_bits",
                          "tag_bits", "public_bits", "residual_entropy_bits",
                          "paper_rule_Z_K_minus_T")})
    ev.emit_key("key_loaded", key,
                source="file" if args.key_file else f"demo-seed:{args.demo_seed}")

    if not args.once:
        # The offer is built once, below, and reused for every peer -- so in
        # loop mode every Bob receives the SAME key. That is fine for testing
        # the transport and fatal for a rotation demo, where it would install
        # an identical key each round while looking like it worked. Rolling
        # mode therefore uses one --once process per exchange (see
        # run_exchange.sh --repeat), which also varies the key per round.
        print("  [warn] without --once the same key is served to every peer; "
              "use run_exchange.sh --repeat for rotation")

    offer = P.alice_offer(key, args.Z, args.S)
    my_final = P.amplify(key, args.Z)
    parity = bytes.fromhex(offer["parity_hex"])
    ev.emit("parity_made", symbols=len(parity), bits=len(parity) * 8,
            parity_hex=offer["parity_hex"], confirm_tag=offer["confirm_tag"],
            note="public; a function of Alice's key alone")

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(1)
    print(f"\n       listening on {args.host}:{args.port} ...")
    ev.emit("listening", host=args.host, port=args.port)

    try:
        while True:
            conn, peer = srv.accept()
            with conn:
                print(f"\n  [{peer[0]}:{peer[1]}] connected")
                # over the 5G path the UE arrives SNAT-ed by oai-ext-dn, so the
                # peer address is never the UE's 12.1.1.x. Say so only when it
                # is actually true, rather than asserting it on every link.
                note = ("SNAT-ed by the core; not the UE's real 12.1.1.x address"
                        if peer[0].startswith("192.168.72.") else "")
                ev.emit("peer_connected", peer_ip=peer[0], peer_port=peer[1],
                        note=note)
                try:
                    nbytes = P.send_msg(conn, offer)
                    print(f"  -> sent parity offer ({nbytes} bytes on the wire)")
                    ev.emit("offer_sent", wire_bytes=nbytes,
                            contains_key=False)
                    report = P.recv_msg(conn)
                except (ConnectionError, OSError) as exc:
                    print(f"  !! transport error: {exc}")
                    ev.emit("transport_error", error=str(exc))
                    continue

                ok = bool(report.get("confirmed"))
                print(f"  <- Bob: decoded={report.get('decoded')} "
                      f"confirmed={ok} "
                      f"symbols_corrected={report.get('symbols_corrected')}")
                if report.get("error"):
                    print(f"     Bob reported: {report['error']}")
                ev.emit("report_received", **{
                    k: report.get(k) for k in
                    ("decoded", "confirmed", "symbols_corrected",
                     "bits_changed", "error")})

                if ok:
                    # Bob echoes his amplified digest so both sides can confirm
                    # they hold the SAME final key. Comparing digests is safe:
                    # if they match, he already had the key; if not, we abort.
                    same = report.get("final_key") == my_final
                    print(f"  == RECONCILED. final keys match: {same}")
                    print(f"     SHA3-512 = {my_final[:32]}...")
                    ev.emit("amplified", digest=my_final, peer_digest_match=same)
                    if not same:
                        print("     !! digests differ despite tag pass -- "
                              "check that both sides use the same Z")
                    elif args.srtp_out:
                        import srtp_bridge
                        rep = srtp_bridge.install(key, args.srtp_out,
                                                  args.rotate_pid, args.Z)
                        print(f"     SRTP key -> {rep['path']}  ({rep['key']})")
                        print(f"     fingerprint {rep['fingerprint']}  "
                              "<-- must match Bob's")
                        if rep["rotate"]:
                            print(f"     {rep['rotate']}")
                        ev.emit("srtp_installed", path=rep["path"],
                                fingerprint=rep["fingerprint"],
                                rotate=rep["rotate"])
                else:
                    print("  == FAILED. BDR exceeded the code radius "
                          f"(T={info['T']} symbols). Raise S or lower BDR.")
                ev.emit("outcome", reconciled=ok)
            if args.once:
                ev.close(reconciled=ok)
                return 0 if ok else 1
    except KeyboardInterrupt:
        print("\n  interrupted")
        ev.close(interrupted=True)
        return 130
    finally:
        srv.close()


if __name__ == "__main__":
    sys.exit(main())
