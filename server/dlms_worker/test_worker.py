#!/usr/bin/env python3
"""Offline test for dlms_worker.py: a fake meter built on Gurux GXDLMSServer.

The fake meter listens on a local TCP port, speaks HDLC with LLS "Hello",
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

from gurux_dlms import GXDLMSServer, GXServerReply
from gurux_dlms.enums import AccessMode, InterfaceType, MethodAccessMode, SourceDiagnostic, Unit
from gurux_dlms.objects import (GXDLMSAssociationLogicalName, GXDLMSClock, GXDLMSData,
                                GXDLMSRegister)

from gurux_dlms.ValueEventArgs import ValueEventArgs

# Gurux Python server 1.0.x reads e.isSkipMaxPduSize, but the field is skipMaxPduSize.
if not hasattr(ValueEventArgs, "isSkipMaxPduSize"):
    ValueEventArgs.isSkipMaxPduSize = property(lambda self: self.skipMaxPduSize)

PASSWORD = "Hello"
HERE = os.path.dirname(os.path.abspath(__file__))


class Reply(GXServerReply):
    """GXServerReply with the accessors GXDLMSServer 1.0.x calls but does not define."""
    def setReply(self, value): self.reply = value
    def getConnectionInfo(self): return self.connectionInfo
    def getCount(self): return self.count
    def setCount(self, value): self.count = value


class FakeMeter(GXDLMSServer):
    def __init__(self, extra=()):
        super().__init__(True, InterfaceType.HDLC)
        assoc = GXDLMSAssociationLogicalName()
        assoc.authenticationMechanismName.mechanismId = 1      # LLS
        assoc.secret = PASSWORD.encode()
        self.items.append(assoc)
        sn = GXDLMSData("0.0.96.1.0.255")
        sn.value = "9120944"
        self.items.append(sn)
        self.items.append(GXDLMSClock("0.0.1.0.0.255"))
        for i in range(1, 31):                                 # 1.0.1.8.<i>.255 energy registers
            r = GXDLMSRegister(f"1.0.1.8.{i}.255")
            r.scaler, r.unit, r.value = 1, Unit.ACTIVE_ENERGY, 1000 * i
            self.items.append(r)
        for it in extra:                                       # objects added by other tests
            self.items.append(it)
        for it in self.items:           # fill it here: Gurux initialize() appends the whole list as one item
            assoc.objectList.append(it)
        self.initialize()

    def onValidateAuthentication(self, authentication, password):
        return SourceDiagnostic.NONE if bytes(password or b"") == PASSWORD.encode() \
            else SourceDiagnostic.AUTHENTICATION_FAILURE

    def isTarget(self, serverAddress, clientAddress):
        return serverAddress == 1 and clientAddress == 32

    def onGetAttributeAccess(self, arg):
        return AccessMode.READ

    def onGetMethodAccess(self, arg):
        return MethodAccessMode.NO_ACCESS

    def onFindObject(self, objectType, sn, ln):
        return None

    # Unused hooks.
    def onPreGet(self, args): pass
    def onPostGet(self, args): pass
    def onPreRead(self, args): pass
    def onPostRead(self, args=None): pass   # Gurux calls it with and without args
    def notifyRead(self, args=None): pass   # called by Gurux GET handler, not defined by GXDLMSServer
    def onPreWrite(self, args): pass
    def onPostWrite(self, args): pass
    def onPreAction(self, args): pass
    def onPostAction(self, args): pass
    def onConnected(self, connectionInfo): pass
    def onInvalidConnection(self, connectionInfo): pass
    def onDisconnected(self, connectionInfo): pass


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


def serve_conn(conn, echo, make_meter=FakeMeter, first=b"", first_delay=0.0):
    """Act as the meter on conn. first_delay: hold the first reply that long, like an idle
    NB-IoT radio that has to be paged before the request reaches the board."""
    meter = make_meter()
    with conn:
        while True:
            data, first = (first or conn.recv(4096)), b""
            if not data:
                return
            if first_delay:
                time.sleep(first_delay)
                first_delay = 0.0
            if echo:
                conn.sendall(data)
            sr = Reply(data)
            meter.handleRequest(sr)
            if len(data) > 5 and data[5] == 0x93:
                # Gurux Python server 1.0.x sends the UA as an I-frame; answer the SNRM
                # with a plain UA (no parameters = 128-byte defaults, like the Avon meter).
                # It also advances its send counter while doing so: reset it.
                meter.settings.resetFrameSequence()
                meter.replyData.clear()
                conn.sendall(hdlc_ua(data[4], data[3]))
            elif sr.reply:
                conn.sendall(bytes(sr.reply))


def fcs16(buf):
    f = 0xFFFF
    for b in buf:
        f ^= b
        for _ in range(8):
            f = (f >> 1) ^ 0x8408 if f & 1 else f >> 1
    return ~f & 0xFFFF


def hdlc_ua(dst, src):
    body = bytes([0xA0, 0x07, dst, src, 0x73])
    f = fcs16(body)
    return b"\x7e" + body + bytes([f & 0xFF, f >> 8]) + b"\x7e"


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
