#!/usr/bin/env python3
"""DLMS worker: read the meter's Association LN object list through the broker.

Connects to the broker's local TCP port for one meter (HDLC is carried
transparently over NB-IoT), opens an LN association with the Gurux library,
reads the object list (0.0.40.0.0.255, class 15, attribute 2) and prints every
object: OBIS code, interface class, version and description.

  python dlms_worker.py [--host 127.0.0.1] [--port 4059 | --device ID] [--client 32] [--server 1]
                        [--auth low] [--password Hello] [--timeout 30] [--first-timeout 90]
                        [--values] [--csv objects.csv] [--trace]

--values also reads the value of simple objects (Data, Register, Extended
register, Demand register, Clock). Every read is one NB-IoT round trip or more,
so it is off by default.

Exit code: 0 ok, 1 DLMS error, 2 connection error.
"""
import argparse
import csv
import json
import socket
import sys
import time

from gurux_dlms import GXByteBuffer, GXDLMSClient, GXDLMSException, GXReplyData
from gurux_dlms.enums import Authentication, ErrorCode, InterfaceType, ObjectType

# Classes whose attribute 2 is a small value worth reading with --values.
# Register-like classes also get attribute 3 (scaler/unit) first so attribute 2 comes back scaled.
VALUE_CLASSES = {
    ObjectType.DATA: (2,),
    ObjectType.REGISTER: (3, 2),
    ObjectType.EXTENDED_REGISTER: (3, 2),
    ObjectType.DEMAND_REGISTER: (4, 2),
    ObjectType.CLOCK: (2,),
}
AUTH = {"none": Authentication.NONE, "low": Authentication.LOW}
UA, DM = 0x63, 0x0F             # HDLC control field (without the poll / final bit 0x10)


def hdlc_control(frame):
    """Control field of a whole HDLC frame (7E, format, addresses ... 7E), or None."""
    i = 3
    for _ in range(2):              # destination, then source address: their last byte has bit 0 set
        while i < len(frame) and not frame[i] & 1:
            i += 1
        i += 1
    return frame[i] if i < len(frame) else None


class LinkError(Exception):
    """TCP link to the broker failed or a frame timed out."""


class SessionLost(LinkError):
    """The meter dropped the HDLC session: it answered DM (disconnected mode), typically
    after a long stall on the radio link. Logging in again on a new session works."""


class DeviceUnavailable(LinkError):
    """Broker router refused the OPEN: reason is unknown / offline / busy / bad_request."""
    def __init__(self, device, reason):
        super().__init__(f"device {device}: {reason}")
        self.device, self.reason = device, reason


ROUTER_PORT = 4100          # broker router port (all devices, OPEN by device ID)
LEGACY_PORT = 4059          # default per-device legacy port


class DlmsWorker:
    def __init__(self, args):
        self.args = args
        self.client = GXDLMSClient(
            True, args.client, args.server, AUTH[args.auth],
            args.password if args.auth != "none" else None, InterfaceType.HDLC)
        self.sock = None
        self.pending = bytearray()      # bytes received but not yet handed to Gurux
        self.got_reply = False          # no frame from the meter yet in this session
        self.wait = args.timeout        # current per-frame wait, for error messages
        self.trace_sink = None          # optional callable(tag, bytes) seeing every frame (HES trace)
        self.want_ua = False            # waiting for the UA: drop late frames of an earlier session

    # ---------------------------------------------------------------- transport
    def connect(self):
        """Connect to the broker. With args.device set, use the router port and OPEN that
        device; otherwise the port is the device's legacy port (raw HDLC)."""
        try:
            self.sock = socket.create_connection((self.args.host, self.args.port), timeout=10)
        except OSError as e:
            raise LinkError(f"cannot connect to {self.args.host}:{self.args.port}: {e}") from e
        self.sock.settimeout(1.0)
        self.pending.clear()            # a new session: nothing from the last one counts
        self.got_reply = False          # and its first frame waits for the radio again
        device = getattr(self.args, "device", None)
        if device:
            self.open_device(device)

    def open_device(self, device):
        """Router handshake: OPEN line out, {"status":"ok"} line back. With args.epoch (the
        HES lease epoch) a newer lease takes the device over from an older session."""
        msg = {"type": "OPEN", "deviceId": device}
        epoch = getattr(self.args, "epoch", None)
        if epoch:
            msg["epoch"] = int(epoch)
        self.sock.sendall((json.dumps(msg) + "\n").encode())
        self.wait = 15
        deadline = time.monotonic() + self.wait
        buf = bytearray()
        while b"\n" not in buf:
            if len(buf) > 1024:
                raise LinkError("bad router reply")
            buf += self.recv(deadline)
        line, rest = bytes(buf).split(b"\n", 1)
        try:
            msg = json.loads(line)
        except ValueError:
            raise LinkError(f"bad router reply {line[:80]!r}") from None
        if msg.get("status") != "ok":
            self.close()
            raise DeviceUnavailable(device, msg.get("reason", "error"))
        self.pending += rest            # bytes after the reply line belong to the meter

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def trace(self, tag, data):
        if self.trace_sink is not None:
            self.trace_sink(tag, bytes(data))
        if self.args.trace:
            print(f"  {tag} {bytes(data).hex(' ')}", file=sys.stderr)

    def read_dlms_packet(self, data, reply):
        """Send one HDLC frame and feed replies to Gurux until it has a complete frame."""
        if not data:
            return
        data = bytes(data)
        self.trace("TX", data)
        self.sock.sendall(data)
        # The first frame after silence waits for the idle NB-IoT radio to be paged
        # (seen live: up to ~31 s), so it gets its own, longer timeout.
        self.wait = self.args.timeout
        first = getattr(self.args, "first_timeout", None)
        if not self.got_reply and first:
            self.wait = max(self.wait, first)
        deadline = time.monotonic() + self.wait
        echo = data                     # the line may echo our own request back first
        rd = GXByteBuffer()
        notify = GXReplyData()
        reply.error = 0
        while True:
            if self.pending:
                if echo and echo.startswith(bytes(self.pending[:len(echo)])):
                    if len(self.pending) < len(echo):
                        self.pending += self.recv(deadline)
                        continue
                    self.trace("ECHO", self.pending[:len(echo)])
                    del self.pending[:len(echo)]
                    echo = None
                    continue
                echo = None
                if self.want_ua and self.drop_stale():
                    self.pending += self.recv(deadline)     # only part of a frame yet
                    continue
                if not self.pending:
                    continue
                self.trace("RX", self.pending)
                rd.set(bytes(self.pending))
                self.pending.clear()
                if self.client.getData(rd, reply, notify):
                    self.got_reply = True
                    leftover = rd.size - rd.position      # bytes after the frame Gurux consumed
                    if leftover > 0:
                        self.pending += bytes(rd.subArray(rd.position, leftover))
                    break
            self.pending += self.recv(deadline)
        if reply.error == ErrorCode.DISCONNECT_MODE:
            raise SessionLost("the meter dropped the session (DM)")
        if reply.error != 0:
            raise GXDLMSException(reply.error)

    def drop_stale(self):
        """Before the UA: drop whole frames that are neither UA nor DM. They are late
        replies of a lost session that the broker hands to this one. Returns True when
        the next frame is still incomplete."""
        while len(self.pending) >= 3 and self.pending[0] == 0x7E:
            n = ((self.pending[1] & 0x07) << 8 | self.pending[2]) + 2
            if len(self.pending) < n:
                return True
            ctrl = hdlc_control(self.pending[:n])
            if ctrl is not None and ctrl & ~0x10 in (UA, DM):
                return False
            self.trace("RX", self.pending[:n])      # received, then dropped
            del self.pending[:n]
        return False

    def recv(self, deadline):
        while True:
            if time.monotonic() > deadline:
                raise LinkError(f"no reply within {self.wait:g} s")
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError as e:
                raise LinkError(f"socket error: {e}") from e
            if not chunk:
                raise LinkError("connection closed by broker")
            return chunk

    def read_data_block(self, data, reply):
        """Send request frame(s) and follow HDLC segmentation / DLMS block transfer."""
        if isinstance(data, list):
            for frame in data:
                reply.clear()
                self.read_data_block(frame, reply)
            return
        self.read_dlms_packet(data, reply)
        while reply.isMoreData():
            data = None if reply.isStreaming() else self.client.receiverReady(reply)
            self.read_dlms_packet(data, reply)

    # ---------------------------------------------------------------- DLMS steps
    def open_association(self):
        reply = GXReplyData()
        # a new session: after a lost one (DM) Gurux keeps the old frame counters and
        # would ignore the UA without this
        self.client.settings.resetFrameSequence()
        self.want_ua = True
        try:
            self.read_dlms_packet(self.client.snrmRequest(), reply)
        finally:
            self.want_ua = False
        self.client.parseUAResponse(reply.data)
        reply.clear()
        self.read_data_block(self.client.aarqRequest(), reply)
        self.client.parseAareResponse(reply.data)

    def read_object_list(self):
        reply = GXReplyData()
        self.read_data_block(self.client.getObjectsRequest(), reply)
        return self.client.parseObjects(reply.data, False)

    def read_attribute(self, obj, index):
        reply = GXReplyData()
        self.read_data_block(self.client.read(obj, index), reply)
        return self.client.updateValue(obj, index, reply.value)

    def release(self):
        try:
            reply = GXReplyData()
            self.read_dlms_packet(self.client.disconnectRequest(), reply)
        except Exception:
            pass                        # best effort: the meter drops the link on its own anyway


def fmt_value(obj, value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        b = bytes(value)
        return b.decode("ascii") if b and all(32 <= c < 127 for c in b) else b.hex(" ")
    unit = getattr(obj, "unit", None) if obj.objectType in (
        ObjectType.REGISTER, ObjectType.EXTENDED_REGISTER, ObjectType.DEMAND_REGISTER) else None
    text = str(value)
    if unit not in (None, 0, 255):
        text += f" [{getattr(unit, 'name', unit)}]"
    return text


def resolve_port(args):
    if args.port is None:
        args.port = ROUTER_PORT if args.device else LEGACY_PORT


def class_name(obj):
    try:
        name = ObjectType(int(obj.objectType)).name
    except ValueError:
        return str(int(obj.objectType))
    return name.replace("_", " ").title().replace(" ", "")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, help="broker port: the meter's localPort (default 4059), "
                   "or the router port (default 4100) with --device")
    p.add_argument("--device", help="device ID: connect through the broker router port")
    p.add_argument("--client", type=int, default=32, help="client SAP (32 = reading client)")
    p.add_argument("--server", type=int, default=1, help="server logical address")
    p.add_argument("--auth", choices=sorted(AUTH), default="low")
    p.add_argument("--password", default="Hello", help="LLS password")
    p.add_argument("--timeout", type=float, default=30, help="seconds to wait per frame (NB-IoT RTT is 1-10 s)")
    p.add_argument("--first-timeout", type=float, default=90,
                   help="seconds to wait for the meter's first frame: an idle NB-IoT radio is paged (90)")
    p.add_argument("--values", action="store_true", help="also read values of simple objects")
    p.add_argument("--csv", help="write the object list to this CSV file")
    p.add_argument("--trace", action="store_true", help="print TX/RX frames as hex on stderr")
    args = p.parse_args()
    resolve_port(args)

    w = DlmsWorker(args)
    t0 = time.monotonic()
    try:
        w.connect()
        print(f"connected to {args.host}:{args.port}" + (f" device {args.device}" if args.device else "")
              + f"  client {args.client} / server {args.server}  auth {args.auth}")
        w.open_association()
        print(f"association open ({time.monotonic() - t0:.1f} s), reading object list 0.0.40.0.0.255 ...")
        objects = sorted(w.read_object_list(), key=lambda o: tuple(int(x) for x in o.logicalName.split(".")))
        print(f"object list read ({time.monotonic() - t0:.1f} s): {len(objects)} objects\n")

        rows = []
        for o in objects:
            value = ""
            if args.values and o.objectType in VALUE_CLASSES:
                try:
                    for idx in VALUE_CLASSES[o.objectType]:
                        v = w.read_attribute(o, idx)
                    value = fmt_value(o, v)
                except GXDLMSException as e:
                    value = f"<{e}>"
            rows.append((o.logicalName, int(o.objectType), class_name(o), o.version, o.description or "", value))

        print(f"{'OBIS':<18} {'IC':>3} {'ver':>3}  {'class':<22} description" + ("  = value" if args.values else ""))
        print("-" * 100)
        for obis, ic, cname, ver, desc, value in rows:
            line = f"{obis:<18} {ic:>3} {ver:>3}  {cname:<22} {desc}"
            if args.values and value != "":
                line += f"  = {value}"
            print(line)
        print("-" * 100)
        print(f"{len(rows)} objects, {time.monotonic() - t0:.1f} s")

        if args.csv:
            with open(args.csv, "w", newline="", encoding="utf-8") as f:
                cw = csv.writer(f)
                cw.writerow(["obis", "class_id", "class", "version", "description", "value"])
                cw.writerows(rows)
            print(f"csv: {args.csv}")
        return 0
    except LinkError as e:
        print(f"LINK ERROR: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # Gurux raises plain Exception / GXDLMSException for protocol errors
        print(f"DLMS ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        if w.sock:
            w.release()
        w.close()


if __name__ == "__main__":
    sys.exit(main())
