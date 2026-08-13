#!/usr/bin/env python3
"""Structured event stream for live views of the reconciliation protocol.

Alice and Bob each append JSONL to their own local file. One schema, many
renderers: term_view.py consumes it now, a web dashboard can consume the same
lines later without re-instrumenting anything.

    {"t": 1786630000.123, "seq": 3, "role": "alice", "event": "parity_made",
     "host": "spark-1d04", "data": {...}}

Lines are flushed on write so `tail -f` and the live viewer see them the moment
they happen.

WHY TWO SEPARATE FILES, NOT ONE SHARED LOG
------------------------------------------
Alice and Bob genuinely do not know each other's keys -- that is the property
being demonstrated. Merging the two streams into a single "observer" picture is
something only a third party standing outside the protocol can do, which is
exactly why term_view.py's observer mode reads two files rather than adding
anything to the wire. Nothing here ever travels over the socket.

KEY MATERIAL ON DISK
--------------------
With include_keys=True the local event file contains that host's own key bits,
so the observer view can show which positions disagreed. That is a real
disclosure: the file is written 0600, but it is still key material at rest. It
is on by default because these are demo/test keys; pass --no-event-keys once
real keys are in play, and the views degrade gracefully to counts and positions
rather than full bit vectors.
"""
from __future__ import annotations

import json
import os
import socket
import time

SCHEMA_VERSION = 1


class EventLog:
    """Append-only JSONL writer. A no-op when path is None, so instrumentation
    can stay unconditional at the call sites."""

    def __init__(self, path: str | None, role: str, include_keys: bool = True):
        self.path = path
        self.role = role
        self.include_keys = include_keys
        self.seq = 0
        self.host = socket.gethostname()
        self._fh = None
        if path:
            # truncate: each run is one exchange, and a stale prefix would make
            # the viewer render a previous run's outcome as if it were current
            self._fh = open(path, "w")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self.emit("session_start", schema=SCHEMA_VERSION, role=role)

    def emit(self, event: str, **data) -> None:
        if not self._fh:
            return
        self.seq += 1
        rec = {"t": time.time(), "seq": self.seq, "role": self.role,
               "event": event, "host": self.host, "data": data}
        self._fh.write(json.dumps(rec) + "\n")
        self._fh.flush()

    def emit_key(self, event: str, key_bits, **data) -> None:
        """Emit an event carrying a bit vector, honouring include_keys."""
        bits = [int(b) for b in key_bits]
        ones = sum(bits)
        payload = dict(nbits=len(bits), ones=ones,
                       balance=round(ones / len(bits), 4) if bits else 0.0,
                       **data)
        if self.include_keys:
            payload["bits"] = "".join(map(str, bits))
        self.emit(event, **payload)

    def close(self, **data) -> None:
        if self._fh:
            self.emit("session_end", **data)
            self._fh.close()
            self._fh = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def append_history(path: str, record: dict) -> None:
    """Append one summary record per exchange, for rolling statistics.

    Deliberately a SEPARATE file from the per-run event streams. Those are
    truncated on each run precisely so a stale prefix cannot merge into the
    anatomy view; history needs the opposite behaviour, so it gets its own file
    rather than compromising either.

    Written by the driver (run_exchange.sh), not by Alice or Bob. The driver is
    an observer with both event logs in hand -- neither party can compute the
    true BDR, since neither holds the other's key, so having a participant
    write it would be a lie about who knows what.
    """
    rec = dict(record)
    rec.setdefault("t", time.time())
    with open(path, "a") as fh:
        fh.write(json.dumps(rec) + "\n")
        fh.flush()
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_history(path: str, limit: int | None = None):
    recs = []
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    recs.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        return []
    return recs[-limit:] if limit else recs


def read_events(path: str):
    """Read a complete event file. Tolerates a torn final line, which happens
    when the viewer reads while the writer is mid-flush."""
    out = []
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        return []
    return out


def follow_events(path: str, poll: float = 0.15, from_start: bool = True):
    """Yield events as they are appended. Handles the file being recreated
    (each run truncates), so the viewer survives across successive exchanges."""
    fh = None
    inode = None
    buf = ""
    while True:
        try:
            st = os.stat(path)
            if fh is None or st.st_ino != inode:
                if fh:
                    fh.close()
                fh = open(path)
                inode = st.st_ino
                buf = ""
                if not from_start:
                    fh.seek(0, os.SEEK_END)
                yield {"event": "_reopened", "data": {}, "role": "", "t": time.time()}
        except FileNotFoundError:
            time.sleep(poll)
            continue

        chunk = fh.read()
        if chunk:
            buf += chunk
            *lines, buf = buf.split("\n")
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
        else:
            time.sleep(poll)
