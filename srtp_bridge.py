#!/usr/bin/env python3
"""Bridge from a reconciled key to the SRTP video demo's key file.

Target: /home/caai/sionna-rk/plkg_video_demo/
  srtp_key.bin   46 bytes = 32-byte AES-256 key + 14-byte salt (AES-256-ICM,
                 GstSrtpCipherType=2, auth HMAC_SHA1_80)
  SIGUSR1        srtp_sender.py / srtp_receiver.py reload the key file and
                 restart the pipeline (~1.5 s gap in the stream)

WHAT THIS CHANGES ABOUT THE DEMO
--------------------------------
rotate.sh currently generates one key centrally and ships it to the UE:

    scp -q srtp_key.bin "${REMOTE}:${REMOTE_DIR}/srtp_key.bin"

That scp is the placeholder, and it is exactly what physical-layer key
generation is supposed to remove -- the key itself travels over the network, so
anyone with the SSH path has it. With reconciliation in place:

    each side derives its OWN key from its OWN channel observation
    only public RS parity crosses the link
    both sides independently arrive at the same 46 bytes
    each signals only its OWN local process

No key material is ever transmitted. Drop step 2 of rotate.sh, and drop the
remote-signal step too -- Bob signals his own sender.

DERIVATION
----------
The reconciled bits go through privacy amplification (SHA3-512, the paper's
Section V) giving 64 bytes; the first 46 become the SRTP master key and salt.
Domain-separated from rs_protocol.confirm_tag(), so the tag published during
reconciliation says nothing about the SRTP key.

Both parties MUST derive identically or the stream will not decrypt -- that is
the end-to-end check, and it is stricter than the confirmation tag because it
exercises the actual byte layout.
"""
from __future__ import annotations

import hashlib
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rs_protocol as P  # noqa: E402

SRTP_KEY_LEN = 46        # must match gen_key.py / srtp_sender.py KEY_LEN
AES256_KEY_LEN = 32
SALT_LEN = 14


def derive_srtp_key(key_bits, Z: int = P.DEFAULT_Z) -> bytes:
    """Reconciled key bits -> 46 bytes of SRTP master key material.

    Uses the privacy-amplification digest rather than the raw reconciled bits,
    so residual non-uniformity in the quantizer output is smoothed and any
    information leaked by the public parity is compressed away. This is the
    role privacy amplification plays in the protocol, and it is why the key fed
    to SRTP is the hash and never the channel bits themselves.
    """
    digest = bytes.fromhex(P.amplify(key_bits, Z))       # 64 bytes, SHA3-512
    if len(digest) < SRTP_KEY_LEN:
        raise ValueError(f"digest too short: {len(digest)} < {SRTP_KEY_LEN}")
    return digest[:SRTP_KEY_LEN]


def describe_srtp_key(key: bytes) -> str:
    return (f"{len(key)} bytes  master={key[:AES256_KEY_LEN][:4].hex()}..."
            f"  salt={key[AES256_KEY_LEN:][:4].hex()}...")


def write_srtp_key(path: str, key: bytes) -> None:
    """Write atomically. srtp_sender.py hard-fails on a short read, so a torn
    write during rotation would kill the stream rather than degrade it."""
    if len(key) != SRTP_KEY_LEN:
        raise ValueError(f"SRTP key must be exactly {SRTP_KEY_LEN} bytes, "
                         f"got {len(key)}")
    tmp = f"{path}.tmp"
    with open(tmp, "wb") as fh:
        fh.write(key)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def signal_rotate(pid_file: str) -> str:
    """SIGUSR1 the local GStreamer process so it reloads the key file.

    Only ever the LOCAL process -- the remote side signals itself after its own
    reconciliation, which is the point.
    """
    if not os.path.exists(pid_file):
        return f"pid file not found: {pid_file} (is the pipeline running?)"
    try:
        with open(pid_file) as fh:
            pid = int(fh.read().strip())
    except (ValueError, OSError) as exc:
        return f"unreadable pid file {pid_file}: {exc}"
    try:
        os.kill(pid, signal.SIGUSR1)
    except ProcessLookupError:
        return f"pid {pid} not running (stale pid file?)"
    except PermissionError:
        return f"not permitted to signal pid {pid}"
    return f"signalled pid {pid} (SIGUSR1) -- expect ~1.5 s gap in the stream"


def install(key_bits, srtp_key_path: str, pid_file: str | None = None,
            Z: int = P.DEFAULT_Z) -> dict:
    """Full hand-off: derive, write, optionally rotate. Returns a report."""
    key = derive_srtp_key(key_bits, Z)
    write_srtp_key(srtp_key_path, key)
    out = {"path": srtp_key_path, "key": describe_srtp_key(key),
           "fingerprint": hashlib.sha256(key).hexdigest()[:16], "rotate": None}
    if pid_file:
        out["rotate"] = signal_rotate(pid_file)
    return out


if __name__ == "__main__":
    import argparse
    from keyio import load_key

    ap = argparse.ArgumentParser(
        description="Derive an SRTP key from a reconciled key file.",
        epilog="Both sides run this on their own reconciled key; the resulting "
               "fingerprints must match or the stream will not decrypt.")
    ap.add_argument("key_file", help="reconciled key (0/1 bits)")
    ap.add_argument("--srtp-out",
                    default="/home/caai/sionna-rk/plkg_video_demo/srtp_key.bin")
    ap.add_argument("--rotate-pid",
                    help="pid file to SIGUSR1, e.g. .../plkg_video_demo/receiver.pid")
    ap.add_argument("-Z", type=int, default=P.DEFAULT_Z)
    ap.add_argument("--dry-run", action="store_true",
                    help="derive and print, write nothing")
    a = ap.parse_args()

    bits = load_key(a.key_file)
    key = derive_srtp_key(bits, a.Z)
    print(f"  reconciled key: {len(bits)} bits")
    print(f"  SRTP key:       {describe_srtp_key(key)}")
    print(f"  fingerprint:    {hashlib.sha256(key).hexdigest()[:16]}"
          "   <-- must match the peer's")
    if a.dry_run:
        print("  (dry run, nothing written)")
    else:
        r = install(bits, a.srtp_out, a.rotate_pid, a.Z)
        print(f"  wrote:          {r['path']}")
        if r["rotate"]:
            print(f"  rotate:         {r['rotate']}")
