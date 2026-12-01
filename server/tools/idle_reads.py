#!/usr/bin/env python3
"""Live experiment: how fast does a board answer after N seconds of silence?

Waits until the device is online, reads one register (voltage R) at once, then
again after each delay of silence, and prints the time to the meter's first
reply (SNRM -> UA) and the total. Read-only DLMS (GET only).

  .venv/bin/python -u tools/idle_reads.py [--device TEST_DEVICE_001] [--delays 60 120 240]

Stop the HES service first, or the reads compete with it ("busy").
"""
import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dlms_worker"))
from gurux_dlms import GXReplyData  # noqa: E402

from dlms_worker import DlmsWorker  # noqa: E402
from obis_reader import Entry  # noqa: E402


def stamp():
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--device", default="TEST_DEVICE_001")
    p.add_argument("--delays", type=int, nargs="+", default=[60, 120, 240], help="seconds of silence before each read")
    p.add_argument("--status", default="http://127.0.0.1:4101", help="broker status URL")
    p.add_argument("--router", default="127.0.0.1:4100")
    p.add_argument("--password", default="Hello")
    p.add_argument("--timeout", type=float, default=90, help="seconds to wait per frame")
    a = p.parse_args()
    host, port = a.router.rsplit(":", 1)

    def status():
        for d in json.load(urllib.request.urlopen(a.status + "/devices")):
            if d["deviceId"] == a.device:
                return d
        raise SystemExit(f"device {a.device} not in the broker")

    def read(label):
        w = DlmsWorker(SimpleNamespace(host=host, port=int(port), device=a.device, client=32, server=1,
                                       auth="low", password=a.password, timeout=a.timeout, trace=False))
        t0 = time.monotonic()
        try:
            w.connect()
            r = GXReplyData()
            t1 = time.monotonic()
            w.read_dlms_packet(w.client.snrmRequest(), r)          # first downlink after the silence
            first = time.monotonic() - t1
            w.client.parseUAResponse(r.data)
            r.clear()
            w.read_data_block(w.client.aarqRequest(), r)
            w.client.parseAareResponse(r.data)
            e = Entry("1.0.32.7.0.255", 3)
            w.read_attribute(e.obj, 3)
            v = w.read_attribute(e.obj, 2)
            w.release()
            print(f"{stamp()} {label}: OK  first reply {first:.1f} s, total {time.monotonic() - t0:.1f} s, V_R={v}",
                  flush=True)
        except Exception as ex:
            print(f"{stamp()} {label}: FAIL after {time.monotonic() - t0:.1f} s: {type(ex).__name__}: {ex}", flush=True)
        finally:
            w.close()

    print(stamp(), f"waiting for {a.device} ...", flush=True)
    while not status()["online"]:
        time.sleep(1)
    print(stamp(), "online since", status()["since"], flush=True)
    read("idle ~0 s")
    for idle in a.delays:
        time.sleep(idle)
        st = status()
        print(f"{stamp()} after {idle} s silence: online={st['online']} since={st['since']}", flush=True)
        read(f"idle {idle} s")
    print(stamp(), "done:", status(), flush=True)


if __name__ == "__main__":
    main()
