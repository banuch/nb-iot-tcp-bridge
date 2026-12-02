#!/usr/bin/env python3
"""Offline test for dlms_worker.py: a fake meter built on Gurux GXDLMSServer.

The fake meter (sim/meter_sim.py) listens on a local TCP port, speaks HDLC with LLS "Hello",
optionally echoes each request back first (like the RS-232 line does), and
holds enough objects that the object list needs HDLC segmentation at 128
bytes. The worker is run against it as a subprocess.

  python test_worker.py
"""
import json
import os
import socket
import time
import subprocess
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sim"))
from meter_sim import PASSWORD, FakeMeter, Reply, answer, fcs16, hdlc_ua, serve_conn  # noqa: E402,F401

HERE = os.path.dirname(os.path.abspath(__file__))


def serve(listener, echo, make_meter=FakeMeter, first_delay=0.0):
    conn, _ = listener.accept()
    serve_conn(conn, echo, make_meter, first_delay=first_delay)


def serve_router(listener, reply, make_meter=FakeMeter):
    """Fake broker router port: read the OPEN line, answer `reply`, then act as the meter."""
    conn, _ = listener.accept()
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(1024)
        if not chunk:
            return
        buf += chunk
    line, rest = buf.split(b"\n", 1)
    serve_router.last_open = json.loads(line)
    conn.sendall((json.dumps(reply) + "\n").encode())
    if reply.get("status") != "ok":
        conn.close()
        return
    serve_conn(conn, False, make_meter, rest)


def run(echo, *extra):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    t = threading.Thread(target=serve, args=(listener, echo), daemon=True)
    t.start()
    p = subprocess.run([sys.executable, os.path.join(HERE, "dlms_worker.py"), "--port", str(port),
                        "--timeout", "5", *extra], capture_output=True, text=True, timeout=120)
    listener.close()
    return p


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}")
    if not cond and detail:
        print(detail)
    return cond


def main():
    ok = True
    p = run(False)
    ok &= check("object list, no echo", p.returncode == 0 and "33 objects" in p.stdout
                and "0.0.96.1.0.255" in p.stdout and "1.0.1.8.30.255" in p.stdout
                and "0.0.40.0.0.255" in p.stdout, p.stdout + p.stderr)

    p = run(True, "--values")
    ok &= check("object list + values, with line echo", p.returncode == 0 and "33 objects" in p.stdout
                and "= 9120944" in p.stdout and "= 30000" in p.stdout, p.stdout + p.stderr)
    if ok:
        print("\n" + p.stdout)

    p = run(False, "--password", "wrong")
    ok &= check("wrong password -> exit 1", p.returncode == 1, p.stdout + p.stderr)

    p = subprocess.run([sys.executable, os.path.join(HERE, "dlms_worker.py"), "--port", "1",
                        "--timeout", "2"], capture_output=True, text=True, timeout=60)
    ok &= check("no listener -> exit 2", p.returncode == 2, p.stdout + p.stderr)

    for first_timeout, want_rc, name in (("4", 0, "first reply after 2 s: waits for it with --first-timeout 4"),
                                         ("1", 2, "first reply after 2 s: --first-timeout 1 -> exit 2")):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        threading.Thread(target=serve, args=(listener, False, FakeMeter, 2.0), daemon=True).start()
        p = subprocess.run([sys.executable, os.path.join(HERE, "dlms_worker.py"), "--port", str(port),
                            "--timeout", "1", "--first-timeout", first_timeout],
                           capture_output=True, text=True, timeout=120)
        listener.close()
        good = p.returncode == want_rc and ("33 objects" in p.stdout if want_rc == 0
                                            else "no reply within 1 s" in p.stderr)
        ok &= check(name, good, p.stdout + p.stderr)

    for reply, want_rc, name in (({"status": "ok"}, 0, "router mode: OPEN by device ID, then object list"),
                                 ({"status": "error", "reason": "busy"}, 2, "router mode: busy -> exit 2")):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        threading.Thread(target=serve_router, args=(listener, reply), daemon=True).start()
        p = subprocess.run([sys.executable, os.path.join(HERE, "dlms_worker.py"), "--port", str(port),
                            "--device", "DEV1", "--timeout", "5"], capture_output=True, text=True, timeout=120)
        listener.close()
        good = p.returncode == want_rc and serve_router.last_open == {"type": "OPEN", "deviceId": "DEV1"}
        if want_rc == 0:
            good = good and "33 objects" in p.stdout and "device DEV1" in p.stdout
        else:
            good = good and "busy" in p.stderr
        ok &= check(name, good, p.stdout + p.stderr)

    print("\nWORKER TEST PASSED" if ok else "\nWORKER TEST FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
