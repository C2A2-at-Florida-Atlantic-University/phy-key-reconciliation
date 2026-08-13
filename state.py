#!/usr/bin/env python3
"""Aggregate Alice's and Bob's event streams into one structured state object.

Consumed by web_view.py (and available to any other renderer). Deliberately
separate from the renderers: the event schema is the contract, this turns it
into the derived quantities a view wants, and nothing here knows about HTML or
terminals.

The two streams stay separate right up to this point because Alice and Bob
genuinely cannot see each other's keys -- merging them is an observer's
privilege, not a protocol step, and nothing here touches the socket.
"""
from __future__ import annotations

import time

from events import read_events, read_history


def _by_event(events):
    """Last occurrence wins, so a re-run's events supersede earlier ones."""
    out = {}
    for e in events:
        out[e.get("event")] = e.get("data", {})
    return out


def _host(events):
    return next((e.get("host") for e in events if e.get("host")), None)


def _bits(data):
    b = (data or {}).get("bits")
    return b if isinstance(b, str) and b else None


def build_state(alice_path, bob_path):
    a_ev = read_events(alice_path) if alice_path else []
    b_ev = read_events(bob_path) if bob_path else []
    A, B = _by_event(a_ev), _by_event(b_ev)

    params = A.get("params") or B.get("offer_received") or {}
    Z = params.get("Z") or 8

    st = {
        "updated": time.time(),
        "alice_present": bool(a_ev),
        "bob_present": bool(b_ev),
        "alice_host": _host(a_ev),
        "bob_host": _host(b_ev),
        "params": params,
        "peer": A.get("peer_connected") or {},
        "listening": A.get("listening") or {},
        "observer": bool(a_ev and b_ev),
    }

    # ---- stage 1: the keys, and the true disagreement
    ka, kb = _bits(A.get("key_loaded")), _bits(B.get("key_loaded"))
    kc = _bits(B.get("key_corrected"))
    keys = {"a": ka, "b": kb, "corrected": kc,
            "nbits": (A.get("key_loaded") or B.get("key_loaded") or {}).get("nbits"),
            "a_balance": (A.get("key_loaded") or {}).get("balance"),
            "b_balance": (B.get("key_loaded") or {}).get("balance"),
            "diff": None, "bdr": None, "symbol_errors": None,
            "keys_withheld": bool((A.get("key_loaded") or B.get("key_loaded"))
                                  and not (ka or kb))}
    st["keys"] = keys

    # ---- stage 2: what actually crossed the wire
    pm = A.get("parity_made") or {}
    off = B.get("offer_received") or {}
    sent = A.get("offer_sent") or {}
    parity_hex = pm.get("parity_hex") or off.get("parity_hex")

    # Are these two logs even from the SAME exchange? Alice's confirm_tag and
    # the one Bob received must agree. Without this check a stale file from a
    # previous run merges silently with a current one and the view shows a
    # confident, wrong picture -- diffs against the wrong key, an outcome from
    # a different exchange. Cheap to detect, so detect it.
    tag_a, tag_b = pm.get("confirm_tag"), off.get("confirm_tag")
    st["streams_mismatched"] = bool(tag_a and tag_b and tag_a != tag_b)
    st["exchange_id"] = tag_a or tag_b
    st["wire"] = {
        "parity_hex": parity_hex,
        "symbols": pm.get("symbols") or (len(parity_hex) // 2 if parity_hex else None),
        "parity_bits": pm.get("bits") or params.get("parity_bits"),
        "tag": pm.get("confirm_tag") or off.get("confirm_tag"),
        "wire_bytes": sent.get("wire_bytes"),
        "contains_key": False,
        "public_bits": params.get("public_bits"),
        "residual_entropy_bits": params.get("residual_entropy_bits"),
        "paper_rule": params.get("paper_rule_Z_K_minus_T"),
    }

    # cross-stream comparisons are only meaningful once the logs are known to
    # describe the same exchange
    if ka and kb and len(ka) == len(kb) and not st["streams_mismatched"]:
        diff = [i for i, (x, y) in enumerate(zip(ka, kb)) if x != y]
        keys["diff"] = diff
        keys["bdr"] = round(len(diff) / len(ka), 6)
        keys["symbol_errors"] = len({i // Z for i in diff})
        keys["nbits"] = len(ka)

    # ---- stage 3: decode. flipped positions vs the truth only the observer knows
    dec = B.get("decode_done") or {}
    flipped = dec.get("flipped_positions")
    exact = None
    if flipped is not None and keys["diff"] is not None:
        exact = set(flipped) == set(keys["diff"])
    st["decode"] = {
        "decoded": dec.get("decoded"),
        "symbols_corrected": dec.get("symbols_corrected"),
        "bits_changed": dec.get("bits_changed"),
        "flipped": flipped,
        "errata_pos": dec.get("errata_pos"),
        "error": dec.get("error"),
        "exact_match": exact,
    }

    # ---- stage 4: confirmation and amplification
    conf = B.get("confirm") or {}
    ampA = (A.get("amplified") or {}).get("digest")
    ampB = (B.get("amplified") or {}).get("digest")
    st["confirm"] = {"confirmed": conf.get("confirmed"), "note": conf.get("note")}
    st["amplify"] = {"alice": ampA, "bob": ampB,
                     "match": (ampA == ampB) if (ampA and ampB) else None}

    # ---- stage 5: SRTP
    sA, sB = A.get("srtp_installed") or {}, B.get("srtp_installed") or {}
    st["srtp"] = {
        "alice": sA.get("fingerprint"), "bob": sB.get("fingerprint"),
        "alice_path": sA.get("path"), "bob_path": sB.get("path"),
        "rotate_alice": sA.get("rotate"), "rotate_bob": sB.get("rotate"),
        "match": (sA.get("fingerprint") == sB.get("fingerprint")
                  if (sA.get("fingerprint") and sB.get("fingerprint")) else None),
    }

    oa = (A.get("outcome") or {}).get("reconciled")
    ob = (B.get("outcome") or {}).get("reconciled")
    st["outcome"] = oa if oa is not None else ob
    st["error"] = (A.get("transport_error") or B.get("param_mismatch") or {}).get("error")

    # how far the protocol has visibly progressed, for the stepper in the UI
    stage = 0
    if ka or kb:                                stage = 1
    if parity_hex:                              stage = 2
    if dec:                                     stage = 3
    if conf:                                    stage = 4
    if sA or sB:                                stage = 5
    if st["outcome"] is not None:                stage = max(stage, 5)
    st["stage"] = stage
    return st


def summarize(st: dict, exchange: int | None = None) -> dict:
    """Compact record of one exchange, for history.jsonl."""
    k, d, w = st.get("keys", {}), st.get("decode", {}), st.get("wire", {})
    a = st.get("amplify") or {}
    srtp = (st.get("srtp") or {}).get("alice") or (st.get("srtp") or {}).get("bob")
    # Identity of the key produced this round. Prefer the SRTP fingerprint, but
    # fall back to the amplified digest: without --srtp-out there is no
    # fingerprint, and the "did the key actually change?" guard would silently
    # do nothing -- which is exactly the failure it exists to catch.
    key_id = srtp or ((a.get("alice") or a.get("bob") or "")[:16] or None)
    return {
        "exchange": exchange,
        "reconciled": st.get("outcome"),
        "bdr": k.get("bdr"),
        "diff_bits": len(k["diff"]) if k.get("diff") is not None else None,
        "symbol_errors": k.get("symbol_errors"),
        "symbols_corrected": d.get("symbols_corrected"),
        "decoded": d.get("decoded"),
        "exact_match": d.get("exact_match"),
        "wire_bytes": w.get("wire_bytes"),
        "srtp": key_id,
        "key_id_source": "srtp" if srtp else ("digest" if key_id else None),
        "srtp_match": (st.get("srtp") or {}).get("match"),
        "exchange_id": st.get("exchange_id"),
        "error": (d.get("error") or st.get("error")),
        "T": (st.get("params") or {}).get("T"),
        "K": (st.get("params") or {}).get("K"),
    }


def rolling_stats(history: list) -> dict:
    """Reconciliation rate and BDR distribution across exchanges.

    RR here is defined as the paper's RRij: the fraction of exchanges in which
    both parties end up holding the same key.
    """
    n = len(history)
    if not n:
        return {"n": 0}
    ok = [h for h in history if h.get("reconciled") is True]
    bdrs = [h["bdr"] for h in history if isinstance(h.get("bdr"), (int, float))]
    fps = [h.get("srtp") for h in history if h.get("srtp")]
    # a rotation that installs the same key every round is not a rotation --
    # this is the guard against a convincing-looking fake
    distinct = len(set(fps))
    return {
        "n": n,
        "reconciled": len(ok),
        "rr": round(len(ok) / n, 4),
        "bdr_mean": round(sum(bdrs) / len(bdrs), 5) if bdrs else None,
        "bdr_min": round(min(bdrs), 5) if bdrs else None,
        "bdr_max": round(max(bdrs), 5) if bdrs else None,
        "keys_seen": len(fps),
        "keys_distinct": distinct,
        "keys_all_distinct": (distinct == len(fps)) if fps else None,
    }


def build_full(alice_path, bob_path, history_path=None, history_limit=200):
    st = build_state(alice_path, bob_path)
    if history_path:
        hist = read_history(history_path, limit=history_limit)
        st["history"] = hist
        st["rolling"] = rolling_stats(hist)
    else:
        st["history"], st["rolling"] = [], {"n": 0}
    return st
