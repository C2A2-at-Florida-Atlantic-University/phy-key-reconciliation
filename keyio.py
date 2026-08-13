#!/usr/bin/env python3
"""Key loading, saving, and synthetic key generation for the demo modes.

The file format is deliberately trivial -- ASCII '0'/'1', whitespace ignored --
so the quantizer can emit keys with a one-liner and they stay greppable:

    open("keyA.bits","w").write("".join(map(str, quantized_bits)))

Stdlib only. `random` is used for the synthetic modes; it is NOT a CSPRNG and is
only ever used for plumbing tests, never for real key material.
"""
from __future__ import annotations

import random


def load_key(path: str) -> list:
    """Read a key from a file of 0/1 characters. Whitespace is ignored.

    Also accepts a leading '0x' hex form for convenience, in which case each
    hex digit expands to 4 bits, MSB first.
    """
    with open(path) as fh:
        raw = fh.read().strip()
    if raw[:2].lower() == "0x":
        h = "".join(raw[2:].split())
        return [int(b) for c in h for b in format(int(c, 16), "04b")]
    bits = [c for c in raw if not c.isspace()]
    bad = set(bits) - {"0", "1"}
    if bad:
        raise ValueError(f"{path}: expected only 0/1, found {sorted(bad)[:5]}")
    if not bits:
        raise ValueError(f"{path}: empty")
    return [int(c) for c in bits]


def save_key(path: str, key_bits) -> None:
    with open(path, "w") as fh:
        fh.write("".join(str(int(b)) for b in key_bits) + "\n")


def demo_key(seed: int, nbits: int) -> list:
    """Deterministic pseudorandom key. Both parties call this with the SAME seed
    so a synthetic 'matched pair' can be produced on two separate hosts without
    transmitting the key. Test scaffolding only."""
    rng = random.Random(seed)
    return [rng.randint(0, 1) for _ in range(nbits)]


def flip_to_bdr(key_bits, bdr: float, seed: int | None = None) -> list:
    """Flip round(bdr*len) bits at uniformly random positions.

    Scattered, not clustered -- which is the realistic case and the expensive
    one for RS, since each isolated flip corrupts a whole Z-bit symbol.
    """
    if not 0.0 <= bdr <= 1.0:
        raise ValueError(f"bdr must be in [0,1], got {bdr}")
    out = list(int(b) for b in key_bits)
    n = int(round(bdr * len(out)))
    if n:
        rng = random.Random(seed)
        for i in rng.sample(range(len(out)), n):
            out[i] ^= 1
    return out


def flip_quantization_errors(key_bits, b_bits: int, feature_error_rate: float,
                             seed: int | None = None) -> list:
    """Clustered errors, modelling the paper's b-bit fixed-point quantizer.

    Alice and Bob quantize W continuous features to b bits each (B = b*W, the
    paper's Algorithm 1 / Quantization.floating_point_quantization). When a
    feature sits near a quantization boundary the two parties land one level
    apart, so the error is confined to that feature's b-bit group -- it does not
    scatter across the key.

    That distinction decides whether RS can cope. With Z=8 and b=4, one wrong
    feature dirties at most one or two 8-bit symbols; the same number of
    scattered flips would dirty far more. Because plain binary (not Gray) coding
    is used, a one-level error can still flip several bits at once via carry:
    0111 -> 1000 flips all four.

    Returns Bob's key. Use bdr() to measure what BDR this actually produced --
    it is an outcome here, not an input.
    """
    if b_bits < 1:
        raise ValueError("b_bits must be >= 1")
    out = list(int(x) for x in key_bits)
    if len(out) % b_bits:
        raise ValueError(f"key length {len(out)} not divisible by b={b_bits}")
    rng = random.Random(seed)
    hi = (1 << b_bits) - 1
    for start in range(0, len(out), b_bits):
        if rng.random() >= feature_error_rate:
            continue
        grp = out[start:start + b_bits]
        val = int("".join(map(str, grp)), 2)
        step = rng.choice([-1, 1])
        if val + step < 0 or val + step > hi:
            step = -step                       # reflect at the range edges
        new = format(val + step, f"0{b_bits}b")
        out[start:start + b_bits] = [int(c) for c in new]
    return out


def bdr(a, b) -> float:
    """Measured bit disagreement rate -- the paper's Eq. 2."""
    if len(a) != len(b):
        raise ValueError(f"length mismatch: {len(a)} vs {len(b)}")
    return sum(int(x) != int(y) for x, y in zip(a, b)) / len(a)


def describe(key_bits) -> str:
    n = len(key_bits)
    ones = sum(int(b) for b in key_bits)
    return f"{n} bits, {ones} ones ({ones/n:.3f} balance)"
