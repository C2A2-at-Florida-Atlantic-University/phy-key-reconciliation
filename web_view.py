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
import re
import signal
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
API_URL = "http://127.0.0.1:9997"

# ---------------------------------------------------------------- control plane
# The dashboard can trigger demo actions. Every action is a FIXED command from
# the allowlist below -- nothing from the request is ever interpolated into a
# shell command, and the server binds to localhost by default, so this does not
# expose command execution to the network. Keep both of those properties if you
# extend it.
_ACTIONS = {
    "rotate":   ["./launch_demo.sh", "--rotate"],
    "bad-key":  ["./launch_demo.sh", "--bad-key"],
    "fail-reconcile": ["./launch_demo.sh", "--fail-reconcile"],
    "launch":   ["./launch_demo.sh"],
    "stop":     ["./launch_demo.sh", "--stop"],
}
_job = {"action": None, "running": False, "rc": None, "started": 0.0,
        "lines": [], "finished": 0.0, "pgid": None}
_job_lock = threading.Lock()
ACTION_TIMEOUT = 240   # no demo action legitimately takes this long


def _run_action(name):
    cmd = _ACTIONS[name]
    with _job_lock:
        _job.update(action=name, running=True, rc=None, started=time.time(),
                    lines=[], finished=0.0)
    # Capture to a temp file and poll, rather than reading proc.stdout to EOF.
    # Backgrounded children (the relay, alice) inherit the stdout pipe, so the
    # pipe can stay open long after the script itself exits -- reading to EOF
    # would leave the job "running" forever and the buttons disabled.
    # Completion is therefore decided by proc.poll(), never by the pipe.
    # stdin=DEVNULL for the same class of reason: ssh without it blocks on an
    # inherited stdin when run from a daemon.
    rc = -1
    try:
        import tempfile
        with tempfile.TemporaryFile("w+") as out:
            # own session so abort can signal the whole tree -- these scripts
            # spawn ssh and background children, and killing only the parent
            # would leave those running
            proc = subprocess.Popen(cmd, cwd=HERE, stdout=out,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True,
                                    start_new_session=True)
            with _job_lock:
                _job["pgid"] = os.getpgid(proc.pid)
            pos, deadline = 0, time.time() + ACTION_TIMEOUT
            while True:
                done = proc.poll() is not None
                out.seek(pos)
                chunk = out.read()
                pos = out.tell()
                if chunk:
                    with _job_lock:
                        for line in chunk.splitlines():
                            clean = re.sub(r"\x1b\[[0-9;]*m", "", line.rstrip())
                            if clean:
                                _job["lines"].append(clean)
                        del _job["lines"][:-40]
                if done:
                    rc = proc.returncode
                    break
                if time.time() > deadline:
                    proc.kill()
                    with _job_lock:
                        _job["lines"].append(
                            f"[timed out after {ACTION_TIMEOUT}s -- killed]")
                    rc = -2
                    break
                time.sleep(0.3)
    except Exception as exc:
        with _job_lock:
            _job["lines"].append(f"{type(exc).__name__}: {exc}")
    with _job_lock:
        _job.update(running=False, rc=rc, finished=time.time(), pgid=None)


def abort_action():
    """Kill a running action and hand control back.

    Signals the whole process group: these scripts spawn ssh and background
    children, so killing the parent alone would orphan them. SIGTERM first,
    SIGKILL after a grace period.

    An aborted launch can leave a half-started demo -- relay up but no sender,
    say. That is recoverable and visible: --status reports whether video is
    actually flowing, and --stop clears everything. Say so in the reply rather
    than pretending abort is clean.
    """
    with _job_lock:
        if not _job["running"]:
            return False, "nothing running"
        pgid, name = _job.get("pgid"), _job.get("action")
    if not pgid:
        return False, "no process group to signal"
    try:
        os.killpg(pgid, signal.SIGTERM)
        for _ in range(20):
            time.sleep(0.1)
            with _job_lock:
                if not _job["running"]:
                    break
        else:
            os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    with _job_lock:
        _job["lines"].append(f"[aborted by user -- '{name}' killed]")
        _job["lines"].append("[state may be half-applied: check status, or Stop demo]")
    return True, f"aborted {name}"


def start_action(name):
    """Returns (ok, message). Refuses to overlap actions -- two rotations at
    once would fight over the key file and the relay pid."""
    if name not in _ACTIONS:
        return False, f"unknown action: {name}"
    with _job_lock:
        if _job["running"]:
            return False, f"'{_job['action']}' still running"
    threading.Thread(target=_run_action, args=(name,), daemon=True).start()
    return True, f"started {name}"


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


# mediamtx throughput, sampled by a background thread. Liveness is judged ONLY
# by bytes moving -- process lists and the relay log both lie (the relay reports
# "pipeline PLAYING" while holding a wrong key, and a dead sender leaves a
# draining buffer that reads as a healthy stream).
_video = {"flowing": False, "kbps": 0, "readers": 0, "path": None, "ready": False}

# Live view of the keys actually IN USE, independent of the event stream.
# The event stream only knows about reconciliations; it cannot see a key
# injected by the wrong-key test, nor a relay that failed to reload after a
# rotation. Reading the files and the relay's own log covers both -- and that
# desync (relay one key behind, or holding a stale pid) is a real failure that
# has silently killed the stream more than once.
_keys = {"dgx_file": None, "ue_file": None, "relay_loaded": None,
         "match": None, "relay_synced": None, "note": None, "injected": None,
         "dgx_file16": None}


def _fp(path, n=4):
    try:
        with open(path, "rb") as fh:
            return fh.read(n).hex()
    except Exception:
        return None


def key_poller(dgx_key, ue_host, ue_key, relay_log, interval=4.0):
    import subprocess as sp
    while True:
        d = _fp(dgx_key)
        d16 = _fp(dgx_key, 16)
        u = None
        try:
            r = sp.run(["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
                        ue_host, f"xxd -p -l4 {ue_key}"],
                       capture_output=True, text=True, timeout=12)
            if r.returncode == 0:
                u = r.stdout.strip() or None
        except Exception:
            pass
        loaded = None
        try:
            with open(relay_log) as fh:
                for line in fh:
                    if "] key: " in line:
                        loaded = line.split("] key: ")[1].split("...")[0].strip()
        except Exception:
            pass
        # the wrong-key test drops a breadcrumb; without it the injected key
        # is invisible, because no reconciliation happens and it is restored
        # again before anyone can look
        bad = None
        try:
            with open("/tmp/plkg_badkey.json") as fh:
                bad = json.load(fh)
        except Exception:
            pass

        note = None
        if bad:
            note = (f"WRONG KEY INJECTED at the relay: {bad.get('bad')} "
                    f"(correct key is {bad.get('good')}). Reconciliation is "
                    f"unaffected -- this breaks video DECRYPTION only.")
        elif d and u and d != u:
            note = "UE and gNB key files differ -- reconciliation did not complete"
        elif d and loaded and d != loaded:
            note = ("relay is using a DIFFERENT key than the file -- it never "
                    "reloaded (stale pid, or a rotation it missed)")
        _keys.update(injected=bad, dgx_file=d, dgx_file16=d16,
                     ue_file=u, relay_loaded=loaded,
                     match=(d == u) if (d and u) else None,
                     relay_synced=(d == loaded) if (d and loaded) else None,
                     note=note)
        time.sleep(interval)


def video_poller(api, interval=3.0):
    import urllib.request
    last = None
    while True:
        try:
            with urllib.request.urlopen(f"{api}/v3/paths/list", timeout=3) as r:
                items = json.loads(r.read().decode()).get("items", [])
            if items:
                it = items[0]
                now = (time.time(), it.get("bytesReceived", 0))
                if last and now[0] > last[0]:
                    kb = int((now[1] - last[1]) * 8 / (now[0] - last[0]) / 1000)
                    kb = max(0, kb)
                    _video.update(kbps=kb, flowing=kb > 100)
                last = now
                _video.update(readers=len(it.get("readers", [])),
                              path=it.get("name"), ready=bool(it.get("ready")))
            else:
                _video.update(flowing=False, kbps=0, readers=0,
                              path=None, ready=False)
                last = None
        except Exception:
            _video.update(flowing=False, kbps=0)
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
            with _job_lock:
                st["job"] = {k: (v[:] if isinstance(v, list) else v)
                             for k, v in _job.items()}
            st["actions"] = sorted(_ACTIONS)
            st["video"] = dict(_video)
            st["keys_live"] = dict(_keys)
            return self._send(200, json.dumps(st).encode(),
                              "application/json; charset=utf-8")

        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if self.path.split("?")[0] != "/api/action":
            return self._send(404, b"not found", "text/plain")
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, b'{"ok":false,"msg":"bad json"}',
                              "application/json")
        act = str(body.get("action", ""))
        ok, msg = abort_action() if act == "abort" else start_action(act)
        return self._send(200 if ok else 409,
                          json.dumps({"ok": ok, "msg": msg}).encode(),
                          "application/json")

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
    ap.add_argument("--mediamtx-api", default="http://127.0.0.1:9997",
                    help="mediamtx API, for video liveness")
    ap.add_argument("--dgx-key", default="/home/caai/sionna-rk/plkg_video_demo/srtp_key.bin")
    ap.add_argument("--ue-key", default="~/plkg_video_demo/srtp_key.bin")
    ap.add_argument("--relay-log", default="/tmp/relay.log")
    args = ap.parse_args()
    global API_URL
    API_URL = args.mediamtx_api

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
    threading.Thread(target=video_poller, args=(API_URL,), daemon=True).start()
    ue_host = (args.bob_remote or "192.168.1.52:x").split(":")[0]
    threading.Thread(target=key_poller,
                     args=(args.dgx_key, ue_host, args.ue_key, args.relay_log),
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
