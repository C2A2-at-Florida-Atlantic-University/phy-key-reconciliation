#!/usr/bin/env python3
"""Reed-Solomon information reconciliation, split into Alice's and Bob's halves.

Implements the reconciliation stage of

    J. A. Sanchez Viloria, G. Sklivanitis, D. Pados, E. S. Bentley,
    "AI-Assisted Physical Layer Key Generation for Secure Wireless
    Communications," Asilomar 2025, DOI 10.1109/IEEECONF67917.2025.11443725

Section IV of that paper specifies: Alice transmits RS parity symbols to Bob,
Bob uses them to correct his quantized sequence, and the protocol "operates
without any interactive feedback between the parties." The paper assumes the
parity arrives reliably and notes this "would be ensured through an automatic
repeat-request mechanism" -- TCP is that mechanism, and supplying it is the
point of this module.

WHY THIS EXISTS ALONGSIDE vendor/reconciliation.py
--------------------------------------------------
Jose's `ReedSolomonReconciliation.reconcile(A, B)` holds BOTH keys in one
process. It computes the parity (vendor/reconciliation.py:92-94) and then
immediately consumes it as Bob (:95-101), so the parity is never returned and
the two roles cannot be placed on different hosts. This module performs the
identical computation, split at the only point where a network can exist:

    Alice:  make_parity(keyA, S)          -> parity bytes   (PUBLIC, sent)
    Bob:    correct(keyB, parity, tag)    -> Alice's key, recovered

Nothing about *which* bits differ is ever transmitted; the parity is a function
of Alice's key alone. This is the syndrome / secure-sketch construction.

Two things added because a real link needs them and a single process does not:

  KEY CONFIRMATION. reconcile() returns `A_str == Breconciled`, computable only
  while holding both keys. Bob has no such option, so Alice sends a truncated,
  domain-separated hash tag.

  MISCORRECTION DETECTION. When the error count exceeds the code's radius, RS
  does not always fail loudly -- it can decode to the WRONG codeword and report
  success. vendor/reconciliation.py:99-101 catches only the loud failure. The
  confirmation tag is the sole reliable success signal, and it matters here
  because measured BDR on the n77 captures sits far past the radius.

DEPENDENCIES: standard library plus the vendored single-file reedsolo. No numpy,
no tqdm -- deliberately, so bob.py runs on a bare Python 3 on the UE host. The
symbol mapping is reimplemented here rather than imported for the same reason;
selftest.py asserts byte-for-byte equivalence with Jose's
BitToSymbolTransformation whenever his module is importable.
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))

import reedsolo as rs  # noqa: E402  vendored; see vendor/README.md

GF256_MAX_N = 255      # RS over GF(256): codeword length N cannot exceed this
TAG_BYTES = 8          # 64-bit confirmation tag
PROTOCOL_VERSION = 1
DEFAULT_Z = 8          # bits per symbol. Table I of the paper uses Z=8.

# Table I of the paper: (B, N, K, S, T)
PAPER_CODES = {
    128: dict(N=31, K=16, S=15, T=7),
    256: dict(N=63, K=32, S=31, T=15),
    512: dict(N=127, K=64, S=63, T=31),
}


class ReconciliationError(Exception):
    pass


# --------------------------------------------------------------------------
# symbol mapping (mirrors vendor/reconciliation.py BitToSymbolTransformation)
# --------------------------------------------------------------------------
def to_symbols(key_bits, Z: int = DEFAULT_Z) -> bytes:
    """Key bits -> RS symbol bytes.

    Z=8 reproduces bin_to_bytes(): 8 bits big-endian per byte.
    Z=2 reproduces bin_to_2bps():  2 bits -> one of b'1234'.
    Z=1 reproduces arr2str():      1 bit  -> b'0' or b'1'.

    Z=4 is refused. bin_to_hex() routes through hex(int(bits, 2)), which drops
    leading zeros and returns a variable-length string, silently desynchronising
    Alice and Bob whenever a key starts with 0.
    """
    bits = [int(b) for b in key_bits]
    if any(b not in (0, 1) for b in bits):
        raise ReconciliationError("key must be a sequence of 0/1")
    n = len(bits)
    if Z == 8:
        if n % 8:
            raise ReconciliationError(
                f"Z=8 needs a key length divisible by 8, got {n}")
        return bytes(int("".join(map(str, bits[i:i + 8])), 2)
                     for i in range(0, n, 8))
    if Z == 2:
        if n % 2:
            raise ReconciliationError(f"Z=2 needs an even key length, got {n}")
        return bytes(ord('1') + (bits[i] << 1 | bits[i + 1])
                     for i in range(0, n, 2))
    if Z == 1:
        return bytes(ord('0') + b for b in bits)
    if Z == 4:
        raise ReconciliationError(
            "Z=4 is unsafe: vendor/reconciliation.py bin_to_hex() drops leading "
            "zeros, giving variable-length symbol strings. Use Z=8 (the paper's "
            "value) or Z=2.")
    raise ReconciliationError(f"unsupported Z: {Z}")


def from_symbols(sym: bytes, Z: int = DEFAULT_Z) -> list:
    """Inverse of to_symbols, so Bob recovers actual key BITS after decoding."""
    if Z == 8:
        out = []
        for v in sym:
            out.extend((v >> i) & 1 for i in range(7, -1, -1))
        return out
    if Z == 2:
        out = []
        for v in sym:
            d = v - ord('1')
            if not 0 <= d <= 3:
                raise ReconciliationError(
                    f"symbol {v} outside b'1'..b'4'; wrong Z or corrupt decode")
            out.extend(((d >> 1) & 1, d & 1))
        return out
    if Z == 1:
        return [v - ord('0') for v in sym]
    raise ReconciliationError(f"unsupported Z: {Z}")


# --------------------------------------------------------------------------
# parameters, leakage
# --------------------------------------------------------------------------
def plan(key_len_bits: int, Z: int = DEFAULT_Z, S: int | None = None) -> dict:
    """Validate parameters; report the resulting code, radius and leakage.

    If S is omitted and the key length matches a row of the paper's Table I,
    that row's S is used.
    """
    if S is None:
        if key_len_bits not in PAPER_CODES:
            raise ReconciliationError(
                f"no default S for a {key_len_bits}-bit key; pass S explicitly. "
                f"Paper's Table I covers {sorted(PAPER_CODES)}")
        S = PAPER_CODES[key_len_bits]["S"]
    if key_len_bits % Z:
        raise ReconciliationError(
            f"key length {key_len_bits} not divisible by Z={Z}")
    K = key_len_bits // Z
    if K < 1:
        raise ReconciliationError("key too short for this Z")
    if S < 1:
        raise ReconciliationError("S (parity symbols) must be >= 1")
    if K + S > GF256_MAX_N:
        raise ReconciliationError(
            f"N = K+S = {K+S} exceeds the GF(256) limit of {GF256_MAX_N}. "
            f"Reduce S or split the key into blocks.")
    return {
        "B": key_len_bits, "Z": Z, "K": K, "S": S, "N": K + S,
        "T": S // 2,                       # correctable symbol errors
        "parity_bits": S * Z,
        "tag_bits": TAG_BYTES * 8,
        "public_bits": S * Z + TAG_BYTES * 8,
        # Residual entropy given the public parity. Publishing S parity symbols
        # of a systematic code constrains the message to an affine subspace of
        # dimension K-S symbols. NOTE: the paper's selection rule is stated as
        # Z(K-T) >= 80; by this reading it should be Z(K-S). Flagged, not
        # silently "corrected" -- see README.md.
        "residual_entropy_bits": max(0, (K - S)) * Z,
        "paper_rule_Z_K_minus_T": Z * (K - S // 2),
    }


def symbol_error_rate(bdr: float, Z: int = DEFAULT_Z) -> float:
    """A symbol is wrong if ANY of its Z bits flipped.

    This is why scattered bit errors are expensive for RS: at Z=8 a BDR of just
    0.03 corrupts 1-(0.97**8) = 22% of symbols.
    """
    return 1.0 - (1.0 - bdr) ** Z


def suggest_S(key_len_bits: int, bdr: float, Z: int = DEFAULT_Z,
              safety: float = 1.5) -> int:
    """Smallest even S expected to cover a channel at the given BDR.

    `safety` inflates the expected symbol-error count to cover the upper tail;
    1.5 is a working default, not a calculated confidence bound.
    """
    K = key_len_bits // Z
    t = max(1, int(round(K * symbol_error_rate(bdr, Z) * safety)))
    S = min(2 * t, GF256_MAX_N - K)
    return S


def amplify(key_bits, Z: int = DEFAULT_Z) -> str:
    """Privacy amplification: SHA3-512 over the reconciled symbols -> final key.

    Reproduces vendor/privacy_amplification.py PrivacyAmplification.
    privacyAmplification(), which hashes the symbol string with SHA3-512 and
    returns the hex digest -- the paper's Section V, 512-bit key. Implemented
    here with hashlib so alice.py/bob.py stay stdlib-only; selftest.py asserts
    it matches Jose's method when his module is importable.

    Both parties call this on their OWN copy of the reconciled bits. If
    reconciliation succeeded the two digests are identical, which is what makes
    it a shared secret.
    """
    return hashlib.sha3_512(to_symbols(key_bits, Z)).hexdigest()


def confirm_tag(key_bits, Z: int = DEFAULT_Z) -> str:
    """Domain-separated confirmation tag over the key bits.

    Deliberately NOT a prefix of what privacy_amplification.py produces. That
    stage derives the final secret with SHA3-512 over the same bits; publishing
    part of it would hand Eve part of the output. The b"reconcile-confirm"
    prefix keeps the two in separate hash domains, so this tag constrains the
    key only through its own TAG_BYTES*8 bits, which plan() counts as public.
    """
    payload = to_symbols(key_bits, Z)
    return hashlib.sha3_512(b"reconcile-confirm" + payload).digest()[:TAG_BYTES].hex()


# --------------------------------------------------------------------------
# Alice
# --------------------------------------------------------------------------
def make_parity(key_bits, Z: int = DEFAULT_Z, S: int | None = None) -> bytes:
    """ALICE. Compute the public parity for her key.

    Identical to vendor/reconciliation.py:92-94, but returned instead of
    consumed locally.
    """
    info = plan(len(key_bits), Z, S)
    data = to_symbols(key_bits, Z)
    rsc = rs.RSCodec(info["S"], nsize=info["N"])
    encoded = rsc.encode(data)
    parity = bytes(encoded[len(data):])
    if len(parity) != info["S"]:
        raise ReconciliationError(
            f"expected {info['S']} parity symbols, got {len(parity)}")
    return parity


# --------------------------------------------------------------------------
# Bob
# --------------------------------------------------------------------------
def correct(key_bits, parity: bytes, Z: int = DEFAULT_Z,
            expected_tag: str | None = None) -> dict:
    """BOB. Use Alice's parity to walk his own key back to hers.

    Same computation as vendor/reconciliation.py:95-101, but reports decoder
    failure explicitly instead of silently returning the uncorrected key, and
    verifies the result against Alice's tag so miscorrection is caught.
    """
    S = len(parity)
    info = plan(len(key_bits), Z, S)
    data = to_symbols(key_bits, Z)
    rsc = rs.RSCodec(S, nsize=info["N"])

    out = {
        "decoded": False, "confirmed": None, "error": None,
        "symbols_corrected": None, "errata_pos": [],
        "key_bits": list(int(b) for b in key_bits), "bits_changed": 0,
        **{k: info[k] for k in ("B", "Z", "K", "S", "N", "T",
                                "public_bits", "residual_entropy_bits")},
    }

    try:
        rmes, _ecc, errata_pos = rsc.decode(data + parity)
    except Exception as exc:            # reedsolo raises when beyond radius
        out["error"] = f"{type(exc).__name__}: {exc}"
        if expected_tag is not None:
            out["confirmed"] = False
        return out

    out["decoded"] = True
    out["errata_pos"] = sorted(p for p in errata_pos if p < len(data))
    out["symbols_corrected"] = len(out["errata_pos"])
    try:
        bits = from_symbols(bytes(rmes), Z)
    except ReconciliationError as exc:
        out["decoded"] = False
        out["error"] = f"decoded to invalid symbols: {exc}"
        if expected_tag is not None:
            out["confirmed"] = False
        return out

    out["key_bits"] = bits
    out["bits_changed"] = sum(int(a) != int(b) for a, b in zip(key_bits, bits))
    if expected_tag is not None:
        out["confirmed"] = (confirm_tag(bits, Z) == expected_tag)
    return out


# --------------------------------------------------------------------------
# wire framing: 4-byte big-endian length + UTF-8 JSON. Plain text on purpose,
# so the exchange is readable in tcpdump/Wireshark during a demo.
# --------------------------------------------------------------------------
MAX_FRAME = 8 << 20


def send_msg(sock, obj: dict) -> int:
    body = json.dumps(obj).encode("utf-8")
    sock.sendall(struct.pack(">I", len(body)) + body)
    return len(body)


def _recv_exact(sock, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError(f"peer closed after {len(buf)} of {n} bytes")
        buf += chunk
    return bytes(buf)


def recv_msg(sock) -> dict:
    (n,) = struct.unpack(">I", _recv_exact(sock, 4))
    if n > MAX_FRAME:
        raise ConnectionError(f"refusing absurd frame length {n}")
    return json.loads(_recv_exact(sock, n).decode("utf-8"))


def alice_offer(key_bits, Z: int = DEFAULT_Z, S: int | None = None) -> dict:
    """The single message Alice sends. Carries the parameters Bob needs so he
    cannot silently decode against a mismatched code."""
    info = plan(len(key_bits), Z, S)
    return {
        "version": PROTOCOL_VERSION,
        "B": info["B"], "Z": info["Z"], "K": info["K"], "S": info["S"],
        "N": info["N"], "T": info["T"],
        "parity_hex": make_parity(key_bits, Z, info["S"]).hex(),
        "confirm_tag": confirm_tag(key_bits, Z),
    }


def bob_apply(offer: dict, key_bits) -> dict:
    """Bob's side of alice_offer(): validate parameters, then correct."""
    if offer.get("version") != PROTOCOL_VERSION:
        raise ReconciliationError(
            f"protocol version {offer.get('version')} != {PROTOCOL_VERSION}")
    if offer["B"] != len(key_bits):
        raise ReconciliationError(
            f"Alice's key is {offer['B']} bits, Bob's is {len(key_bits)}. "
            "Both sides must quantize to the same length.")
    parity = bytes.fromhex(offer["parity_hex"])
    if len(parity) != offer["S"]:
        raise ReconciliationError(
            f"header says S={offer['S']} but {len(parity)} parity bytes arrived")
    return correct(key_bits, parity, offer["Z"], offer["confirm_tag"])
