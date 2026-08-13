#!/usr/bin/env python3
"""Web dashboard for PLKG reconciliation -- second consumer of the same events.

    ./web_view.py                       # defaults; open http://localhost:8778
    ./web_view.py --port 9000 --bob-remote 192.168.1.52:/tmp/plkg_bob_events.jsonl

Serves a self-contained page (no CDN, no external fonts -- it works offline and
on an air-gapped demo machine) that polls /api/state and renders the anatomy of
the current exchange.

Standard library only. Bob's remote event file is refreshed on a background
timer rather than per request, so a slow or dead SSH connection degrades the
freshness of the view instead of hanging the browser.

MONITORING ONLY. This reads event logs. It is not a participant, it holds no
key material of its own, and nothing it does touches the socket the parity
travels on. It binds to localhost by default for that reason -- the event files
contain key bits unless --no-event-keys was used when running alice/bob.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from state import build_full  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "web", "dashboard.html")

_cfg = {}
_lock = threading.Lock()
_last_pull = {"t": 0.0, "ok": None, "err": None}


def pull_bob():
    """Copy Bob's event file off the UE host. scp rather than a long-lived
    `ssh tail -f` because each run truncates the file, so a tail would sit on a
    stale inode and silently show the previous exchange forever."""
    spec = _cfg.get("bob_remote")
    if not spec:
        return
    try:
        subprocess.run(
            ["scp", "-q", "-o", "ConnectTimeout=4", "-o", "BatchMode=yes",
             spec, _cfg["bob_local"]],
            check=True, capture_output=True, timeout=15)
        _last_pull.update(t=time.time(), ok=True, err=None)
    except subprocess.CalledProcessError as exc:
        # a missing remote file is normal before the first exchange
        _last_pull.update(t=time.time(), ok=False,
                          err=(exc.stderr or b"").decode()[:200] or "scp failed")
    except (subprocess.TimeoutExpired, OSError) as exc:
        _last_pull.update(t=time.time(), ok=False, err=str(exc)[:200])


def refresher(interval):
    while True:
        pull_bob()
        time.sleep(interval)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body: bytes, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(PAGE, "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            except FileNotFoundError:
                return self._send(500, b"web/dashboard.html missing", "text/plain")

        if path == "/api/state":
            with _lock:
                try:
                    st = build_full(_cfg["alice"], _cfg["bob_local"],
                                    _cfg.get("history"))
                except Exception as exc:                    # never 500 the poller
                    st = {"error": f"{type(exc).__name__}: {exc}",
                          "updated": time.time(), "stage": 0}
            st["feed"] = {
                "alice_path": _cfg["alice"],
                "bob_path": _cfg.get("bob_remote") or _cfg["bob_local"],
                "bob_remote": bool(_cfg.get("bob_remote")),
                "last_pull_ok": _last_pull["ok"],
                "last_pull_age": (round(time.time() - _last_pull["t"], 1)
                                  if _last_pull["t"] else None),
                "last_pull_err": _last_pull["err"],
            }
            return self._send(200, json.dumps(st).encode(),
                              "application/json; charset=utf-8")

        self._send(404, b"not found", "text/plain")

    def log_message(self, *a):
        pass            # the poller would otherwise flood the console


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--alice", default="/tmp/plkg_alice_events.jsonl")
    ap.add_argument("--bob", default=None, help="Bob's events, if local")
    ap.add_argument("--bob-remote",
                    default="192.168.1.52:/tmp/plkg_bob_events.jsonl",
                    help="pull Bob's events from the UE host (set empty to disable)")
    ap.add_argument("--bob-local-cache", default="/tmp/.plkg_bob_events_web.jsonl")
    ap.add_argument("--history", default="/tmp/plkg_history.jsonl",
                    help="rolling history written by run_exchange.sh")
    ap.add_argument("--port", type=int, default=8778)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address; localhost by default because the event "
                         "files may contain key bits")
    ap.add_argument("--pull-interval", type=float, default=1.0)
    args = ap.parse_args()

    _cfg["alice"] = args.alice
    _cfg["history"] = args.history
    if args.bob:
        _cfg["bob_local"] = args.bob
        _cfg["bob_remote"] = None
    else:
        _cfg["bob_local"] = args.bob_local_cache
        _cfg["bob_remote"] = args.bob_remote or None

    if _cfg.get("bob_remote"):
        threading.Thread(target=refresher, args=(args.pull_interval,),
                         daemon=True).start()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"  PLKG dashboard  ->  http://{args.host}:{args.port}")
    print(f"    alice events : {_cfg['alice']}")
    print(f"    bob events   : {_cfg.get('bob_remote') or _cfg['bob_local']}"
          f"{'  (pulled every %.1fs)' % args.pull_interval if _cfg.get('bob_remote') else ''}")
    print(f"    history      : {_cfg['history']}")
    print(f"    monitoring only -- takes no part in the protocol")
    print(f"    ctrl-c to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped")
        return 0
    finally:
        srv.server_close()


if __name__ == "__main__":
    sys.exit(main())
