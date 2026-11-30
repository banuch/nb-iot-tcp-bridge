#!/usr/bin/env python3
"""Offline test for obis_reader.py against the fake Gurux meter of test_worker.py.

The fake meter gets a voltage register (scaler -1) and a small profile generic
(clock + voltage, 3 rows) on top of its serial number, clock and energy registers.

  python test_obis_reader.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta

from gurux_dlms import GXDateTime, GXDLMSClient
from gurux_dlms.enums import DataType, Unit
from gurux_dlms.objects import GXDLMSCaptureObject, GXDLMSClock, GXDLMSProfileGeneric, GXDLMSRegister

from test_worker import FakeMeter, check, serve

HERE = os.path.dirname(os.path.abspath(__file__))
T0 = datetime(2026, 11, 29, 10, 0)


class FakeProfile(GXDLMSProfileGeneric):
    """Gurux Python server 1.0.x filters by range with `tm >= start >= 0`, which fails on
    datetimes (meter answers "hardware fault"). Do the range filter here instead."""

    def _GXDLMSProfileGeneric__getProfileGenericData(self, settings, e):
        if e.selector != 1 or e.parameters is None or e.rowEndIndex != 0:
            return self.getData(settings, e, self.buffer, None)
        arr = e.parameters
        start, end = (GXDLMSClient.changeType(arr[i], DataType.DATETIME).value.replace(tzinfo=None)
                      for i in (1, 2))
        table = [r for r in self.buffer if start <= r[0].value.replace(tzinfo=None) <= end]
        return self.getData(settings, e, table, None)        # all columns


def make_meter():
    volt = GXDLMSRegister("1.0.32.7.0.255")
    volt.scaler, volt.unit, volt.value = 0.1, Unit.VOLTAGE, 2305       # 230.5 V
    clock = GXDLMSClock("0.0.1.0.0.255")
    pg = FakeProfile("1.0.94.91.0.255")
    pg.captureObjects.append((clock, GXDLMSCaptureObject(2, 0)))
    pg.captureObjects.append((volt, GXDLMSCaptureObject(2, 0)))
    pg.capturePeriod = 900
    pg.profileEntries = 10
    for i in range(3):
        pg.buffer.append([GXDateTime(T0 + timedelta(minutes=15 * i)), 2300 + i])
    pg.entriesInUse = len(pg.buffer)
    return FakeMeter(extra=[volt, pg])


def run(echo, *extra):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    threading.Thread(target=serve, args=(listener, echo, make_meter), daemon=True).start()
    p = subprocess.run([sys.executable, os.path.join(HERE, "obis_reader.py"), "--port", str(port),
                        "--timeout", "5", *extra], capture_output=True, text=True, timeout=120)
    listener.close()
    return p


def main():
    ok = True
    tmp = tempfile.mkdtemp()
    lst = os.path.join(tmp, "list.json")
    with open(lst, "w") as f:
        json.dump([{"obis": "0.0.96.1.0.255", "class": 1, "name": "Serial"},
                   {"obis": "0.0.1.0.0.255", "class": 8, "name": "Clock"},
                   {"obis": "1.0.32.7.0.255", "class": 3, "name": "Voltage R"},
                   {"obis": "1.0.1.8.5.255", "class": 3, "name": "Energy 5"},
                   {"obis": "1.0.94.91.0.255", "class": 7, "name": "Profile", "enabled": False}], f)
    out_csv, out_json = os.path.join(tmp, "v.csv"), os.path.join(tmp, "v.json")

    p = run(False, "--list", lst, "--csv", out_csv, "--json", out_json)
    ok &= check("list read, no echo", p.returncode == 0 and "4/4 read" in p.stdout
                and "9120944" in p.stdout and "230.5" in p.stdout and "5000" in p.stdout,
                p.stdout + p.stderr)
    if p.returncode == 0:
        print("\n" + p.stdout)
        doc = json.load(open(out_json))
        rows = list(open(out_csv))
        ok &= check("csv + json written", len(rows) == 5 and doc["objects"][0]["value"] == "9120944",
                    "".join(rows) + json.dumps(doc))

    p = run(True, "--obis", "1.0.32.7.0.255:3:Voltage R", "--obis", "1.0.94.91.0.255:7:Profile")
    ok &= check("profile read + scaled column, with line echo", p.returncode == 0 and "3 rows" in p.stdout
                and "230.2" in p.stdout and "1.0.32.7.0.255:2" in p.stdout, p.stdout + p.stderr)
    if p.returncode == 0:
        print("\n" + p.stdout)

    p = run(False, "--obis", "1.0.94.91.0.255:7", "--from", "2026-11-29 10:10", "--to", "2026-11-29 11:00")
    ok &= check("profile read by range", p.returncode == 0 and "2 rows" in p.stdout, p.stdout + p.stderr)

    p = run(False, "--obis", "1.0.32.7.0.255", "--obis", "1.0.99.99.0.255")
    ok &= check("missing object -> error row, exit 3", p.returncode == 3 and "1/2 read" in p.stdout,
                p.stdout + p.stderr)

    p = run(False, "--obis", "1.0.32.7.0.255", "--password", "wrong")
    ok &= check("wrong password -> exit 1", p.returncode == 1, p.stdout + p.stderr)

    p = subprocess.run([sys.executable, os.path.join(HERE, "obis_reader.py"), "--port", "1",
                        "--timeout", "2", "--obis", "1.0.32.7.0.255"], capture_output=True, text=True, timeout=60)
    ok &= check("no listener -> exit 2", p.returncode == 2, p.stdout + p.stderr)

    p = subprocess.run([sys.executable, os.path.join(HERE, "obis_reader.py"), "--obis", "1.0.32.7"],
                       capture_output=True, text=True, timeout=60)
    ok &= check("bad OBIS -> exit 1, no connect", p.returncode == 1 and "bad OBIS" in p.stderr, p.stdout + p.stderr)

    print("\nOBIS READER TEST PASSED" if ok else "\nOBIS READER TEST FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
