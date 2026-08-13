#!/usr/bin/env python3
"""Append one exchange's summary to history.jsonl. Called by run_exchange.sh.

Run by the DRIVER, not by Alice or Bob. The driver holds both event logs, so it
can compute the true BDR -- neither participant can, because neither holds the
other's key. Having a participant write that number would misrepresent who knows
what, which is the whole property the demo exists to show.

    ./record_exchange.py --alice A.jsonl --bob B.jsonl \
                         --history /tmp/plkg_history.jsonl --exchange 7
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from events import append_history, read_history  # noqa: E402
from state import build_state, summarize, rolling_stats  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--alice", required=True)
    ap.add_argument("--bob", required=True)
    ap.add_argument("--history", required=True)
    ap.add_argument("--exchange", type=int, default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    st = build_state(args.alice, args.bob)
    if st.get("streams_mismatched"):
        print("  [record] logs are from different exchanges -- NOT recorded",
              file=sys.stderr)
        return 2

    rec = summarize(st, args.exchange)
    append_history(args.history, rec)

    if args.quiet:
        return 0

    hist = read_history(args.history)
    r = rolling_stats(hist)
    ok = "ok " if rec["reconciled"] else "FAIL"
    bdr = f"{rec['bdr']:.4f}" if rec["bdr"] is not None else "  ?   "
    print(f"  [{rec['exchange']:>3}] {ok}  BDR {bdr}  "
          f"sym {rec['symbol_errors']}/{rec['K']} (T={rec['T']})  "
          f"key {(rec['srtp'] or '-')[:12]}")
    print(f"        rolling: RR {r['rr']:.2f} ({r['reconciled']}/{r['n']})  "
          f"BDR mean {r['bdr_mean']}  "
          f"distinct keys {r['keys_distinct']}/{r['keys_seen']}")
    # loud, because a rotation that reinstalls the same key is not a rotation
    if r.get("keys_all_distinct") is False:
        print("        \033[1;31mWARNING: repeated SRTP key across exchanges "
              "-- the stream is not actually rotating\033[0m", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
