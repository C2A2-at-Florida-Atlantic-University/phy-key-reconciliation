#!/usr/bin/env python3
"""Validate the pipeline end to end, including over a real TCP socket.

Four things get checked:

  1. EQUIVALENCE. rs_protocol.to_symbols() is a stdlib reimplementation of
     Jose's BitToSymbolTransformation (so bob.py needs no numpy/tqdm). This
     asserts the two produce byte-identical output, rather than assuming it.
     Skipped if vendor/reconciliation.py cannot import.

  2. ROUND TRIP. from_symbols(to_symbols(k)) == k for every supported Z.

  3. TRANSPORT. Alice and Bob actually exchange the offer over a loopback
     socket, exercising the framing, the JSON header and the parameter checks.

  4. RECONCILIATION RATE vs BDR, for the three codes in Table I of the paper.
     Reproduces the shape of that table and marks where each code stops working.

    /home/caai/sionna-rk/env/bin/python selftest.py          # all of it
    python3 selftest.py --quick                              # skip the sweep
"""
from __future__ import annotations

import argparse
import os
import random
import socket
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rs_protocol as P                                    # noqa: E402
import keyio                                               # noqa: E402

PASS = "  \033[32mPASS\033[0m"
FAIL = "  \033[31mFAIL\033[0m"
SKIP = "  \033[33mSKIP\033[0m"
_failures = []


def check(name, ok, detail=""):
    print(f"{PASS if ok else FAIL}  {name}" + (f"  -- {detail}" if detail else ""))
    if not ok:
        _failures.append(name)
    return ok


def test_equivalence():
    """rs_protocol.to_symbols must match Jose's mapping byte for byte."""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "vendor"))
        from vendor.reconciliation import BitToSymbolTransformation
    except Exception as exc:
        print(f"{SKIP}  symbol mapping vs vendor/reconciliation.py ({exc})")
        return
    b2s = BitToSymbolTransformation()
    rng = random.Random(11)
    cases = {1: b2s.arr2str, 2: b2s.bin_to_2bps, 8: b2s.bin_to_bytes}
    for Z, fn in cases.items():
        ok = True
        for _ in range(60):
            n = rng.choice([8, 16, 64, 128, 256, 512])
            k = [rng.randint(0, 1) for _ in range(n)]
            mine = P.to_symbols(k, Z)
            theirs = fn(k).encode("latin-1")
            if mine != theirs:
                ok = False
                check(f"symbol mapping Z={Z}", False,
                      f"n={n} mine={mine[:12]!r} theirs={theirs[:12]!r}")
                break
        if ok:
            check(f"symbol mapping Z={Z} matches BitToSymbolTransformation", True)


def test_roundtrip():
    rng = random.Random(12)
    for Z in (1, 2, 8):
        ok = all(
            P.from_symbols(P.to_symbols(k, Z), Z) == k
            for k in ([rng.randint(0, 1) for _ in range(rng.choice([8, 64, 512]))]
                      for _ in range(50)))
        check(f"round trip Z={Z}", ok)


def test_rejects_Z4():
    try:
        P.to_symbols([0, 1] * 64, 4)
        check("Z=4 refused (bin_to_hex drops leading zeros)", False)
    except P.ReconciliationError:
        check("Z=4 refused (bin_to_hex drops leading zeros)", True)


def test_length_mismatch_caught():
    a = keyio.demo_key(1, 512)
    offer = P.alice_offer(a)
    try:
        P.bob_apply(offer, keyio.demo_key(2, 256))
        check("mismatched key length rejected", False)
    except P.ReconciliationError:
        check("mismatched key length rejected", True)


def test_tcp_loopback():
    """Exercise the real socket path, not just the primitives."""
    a = keyio.demo_key(4242, 512)
    b = keyio.flip_to_bdr(a, 0.03, seed=99)
    offer = P.alice_offer(a)
    got = {}

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    def alice_thread():
        conn, _ = srv.accept()
        with conn:
            P.send_msg(conn, offer)
            got["report"] = P.recv_msg(conn)

    t = threading.Thread(target=alice_thread, daemon=True)
    t.start()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(("127.0.0.1", port))
        recv = P.recv_msg(s)
        r = P.bob_apply(recv, b)
        P.send_msg(s, {"confirmed": r["confirmed"],
                       "final_key": P.amplify(r["key_bits"], recv["Z"])})
    t.join(10)
    srv.close()

    ok = (got.get("report", {}).get("confirmed") is True
          and got["report"]["final_key"] == P.amplify(a))
    check("TCP loopback: offer -> correct -> confirm -> matching SHA3-512", ok,
          f"port {port}, BDR 0.03")


def test_no_silent_miscorrection():
    """Past the radius, RS can return a wrong codeword without raising. Verify
    the confirmation tag never blesses a key that differs from Alice's."""
    rng = random.Random(7)
    bad = 0
    for _ in range(400):
        a = [rng.randint(0, 1) for _ in range(512)]
        b = keyio.flip_to_bdr(a, rng.uniform(0.05, 0.35), seed=rng.randint(0, 10**6))
        r = P.bob_apply(P.alice_offer(a), b)
        if r["confirmed"] and r["key_bits"] != a:
            bad += 1
    check("confirmation tag never passes a wrong key", bad == 0,
          f"{bad} miscorrections blessed in 400 trials")


def sweep():
    """Reconciliation rate vs BDR for the three codes in the paper's Table I."""
    print("\n  Reconciliation rate vs BDR -- codes from Table I of the paper")
    print(f"  {'B':>4} {'RS(N,K)':>10} {'Z':>2} {'T':>3} {'public':>7} {'resid':>6}"
          "   BDR: " + " ".join(f"{p:>5.2f}" for p in BDRS))
    print("  " + "-" * 104)
    for B in (128, 256, 512):
        info = P.plan(B)
        rates = []
        for p in BDRS:
            rng = random.Random(hash((B, p)) & 0xFFFF)
            ok = 0
            for _ in range(TRIALS):
                a = [rng.randint(0, 1) for _ in range(B)]
                b = keyio.flip_to_bdr(a, p, seed=rng.randint(0, 10**6))
                if P.bob_apply(P.alice_offer(a), b)["confirmed"]:
                    ok += 1
            rates.append(ok / TRIALS)
        print(f"  {B:>4} {'RS(%d,%d)'%(info['N'],info['K']):>10} {info['Z']:>2} "
              f"{info['T']:>3} {info['public_bits']:>7} "
              f"{info['residual_entropy_bits']:>6}        "
              + " ".join(f"{r:>5.2f}" for r in rates))
    print(f"\n  {TRIALS} trials per cell. 'public' = parity+tag bits sent in the")
    print("  clear; 'resid' = entropy left given the parity, i.e. Z*(K-S).")
    print("  Errors above are SCATTERED (uniformly random positions) = worst case.")
    print(f"  Symbol error rate at Z=8: BDR 0.03 -> "
          f"{P.symbol_error_rate(0.03):.3f},  0.14 -> {P.symbol_error_rate(0.14):.3f}")

    # The paper reports BDR up to 0.14 with RR 0.82-0.99, which scattered errors
    # cannot achieve at Z=8. Its quantizer produces errors confined to each
    # feature's b-bit group, which is far cheaper for RS. Model that.
    print("\n  Same codes, CLUSTERED errors (paper's b-bit quantizer, B = b*W, W=128)")
    print(f"  {'B':>4} {'RS(N,K)':>10} {'b':>2} {'feat err':>9} "
          f"{'-> BDR':>7} {'RR':>6}")
    print("  " + "-" * 52)
    for B, b_bits in ((128, 1), (256, 2), (512, 4)):
        info = P.plan(B)
        for f in (0.05, 0.10, 0.20, 0.30, 0.40):
            rng = random.Random(hash((B, f, b_bits)) & 0xFFFF)
            ok = 0
            bdrs = []
            for _ in range(TRIALS):
                a = [rng.randint(0, 1) for _ in range(B)]
                b = keyio.flip_quantization_errors(a, b_bits, f,
                                                   seed=rng.randint(0, 10**6))
                bdrs.append(keyio.bdr(a, b))
                if P.bob_apply(P.alice_offer(a), b)["confirmed"]:
                    ok += 1
            print(f"  {B:>4} {'RS(%d,%d)'%(info['N'],info['K']):>10} {b_bits:>2} "
                  f"{f:>9.2f} {sum(bdrs)/len(bdrs):>7.4f} {ok/TRIALS:>6.2f}")
    print("\n  Clustered errors tolerate a much higher BDR at the same code, which")
    print("  is how the paper reaches RR 0.82-0.99 at BDR up to 0.14. The error")
    print("  PATTERN matters as much as the rate -- worth confirming with Jose")
    print("  which regime his quantizer actually produces.")


BDRS = [0.0, 0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.14, 0.20, 0.49]
TRIALS = 60


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="skip the BDR sweep")
    args = ap.parse_args()

    print("=" * 72)
    print("  reconciliation pipeline self-test")
    print("=" * 72)
    test_equivalence()
    test_roundtrip()
    test_rejects_Z4()
    test_length_mismatch_caught()
    test_tcp_loopback()
    test_no_silent_miscorrection()
    if not args.quick:
        sweep()

    print()
    if _failures:
        print(f"  {len(_failures)} FAILED: {', '.join(_failures)}")
        return 1
    print("  all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
