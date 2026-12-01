#!/usr/bin/env python3
"""DLMS worker: read a chosen list of OBIS codes from the meter through the broker.

Uses the transport of dlms_worker.py (HDLC over the broker's local TCP port,
line echo skipped, segmentation / block transfer followed) and the Gurux
library. The OBIS codes come from a JSON list and/or --obis on the command line:

  python obis_reader.py [--list obis_list.json] [--obis 1.0.32.7.0.255:3 ...]
                        [--host 127.0.0.1] [--port 4059 | --device ID] [--client 32] [--server 1]
                        [--auth low] [--password Hello] [--timeout 30] [--first-timeout 90]
                        [--from "2026-11-29 00:00"] [--to "2026-11-30 00:00"]
                        [--csv values.csv] [--json values.json] [--loop SECONDS] [--trace]

List file: [{"obis": "1.0.32.7.0.255", "class": 3, "name": "Voltage R"}, ...]
  "class" is the interface class id (1 Data, 3 Register, 4 Extended register,
  5 Demand register, 7 Profile generic, 8 Clock). "enabled": false skips an entry.
  --obis takes OBIS[:CLASS[:NAME]]; class defaults to 3 (Register).

Per class: Data / Clock read attribute 2; Register-like classes read the
scaler/unit first so the value comes back scaled; Profile generic reads the
capture objects (attribute 3), then the buffer (attribute 2), by date range
with --from/--to. Profile columns are scaled when the same register is also in
the list (its scaler is read first).

Every attribute is one NB-IoT round trip or more (~1 s); the meter has no
multiple-reference GET, so reads are one by one.

Exit code: 0 all read, 1 DLMS / association error, 2 link error, 3 some objects failed.
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime

from gurux_dlms import GXDateTime, GXDLMSClient, GXDLMSException, GXReplyData
from gurux_dlms.enums import ObjectType

from dlms_worker import AUTH, DlmsWorker, LinkError, class_name, fmt_value, resolve_port

# Attributes read per class, in order; the last one is the value.
READ_PLAN = {
    ObjectType.DATA: (2,),
    ObjectType.REGISTER: (3, 2),
    ObjectType.EXTENDED_REGISTER: (3, 2),
    ObjectType.DEMAND_REGISTER: (4, 2),
    ObjectType.CLOCK: (2,),
}
SUPPORTED = set(READ_PLAN) | {ObjectType.PROFILE_GENERIC}


class Entry:
    def __init__(self, obis, class_id, name=""):
        parts = obis.split(".")
        if len(parts) != 6 or not all(p.isdigit() and int(p) < 256 for p in parts):
            raise ValueError(f"bad OBIS code '{obis}' (want a.b.c.d.e.f)")
        try:
            self.type = ObjectType(int(class_id))
        except ValueError:
            raise ValueError(f"{obis}: unknown class {class_id}") from None
        if self.type not in SUPPORTED:
            raise ValueError(f"{obis}: class {int(class_id)} ({self.type.name}) is not supported")
        self.obis, self.name = obis, name
        self.obj = GXDLMSClient.createObject(self.type)
        self.obj.logicalName = obis
        # results
        self.value, self.error, self.columns, self.rows = "", "", [], []


def load_entries(args):
    entries = []
    if args.list:
        with open(args.list, encoding="utf-8") as f:
            items = json.load(f)
        for it in items:
            if it.get("enabled", True):
                entries.append(Entry(it["obis"], it.get("class", 3), it.get("name", "")))
    for spec in args.obis or []:
        obis, _, rest = spec.partition(":")
        cls, _, name = rest.partition(":")
        entries.append(Entry(obis, cls or 3, name))
    if not entries:
        raise ValueError("nothing to read: give --list and/or --obis")
    return entries


def parse_time(text):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"bad time '{text}' (use YYYY-MM-DD[ HH:MM[:SS]])")


def cell(obj, value):
    if isinstance(value, GXDateTime):
        return str(value)
    if isinstance(value, float):
        value = round(value, 6)         # scaler math: 2301 * 0.1 = 230.10000000000002
    return fmt_value(obj, value)


class ObisReader(DlmsWorker):
    def read_entry(self, e, start, end):
        if e.type == ObjectType.PROFILE_GENERIC:
            self.read_attribute(e.obj, 3)                     # capture objects
            if start or end:
                reply = GXReplyData()
                self.read_data_block(self.client.readRowsByRange(
                    e.obj, start or datetime(2000, 1, 1), end or datetime.now()), reply)
                self.client.updateValue(e.obj, 2, reply.value)
            else:
                self.read_attribute(e.obj, 2)
            e.columns = [f"{o.logicalName}:{a.attributeIndex}" for o, a in e.obj.captureObjects]
            e.rows = [[cell(o, v) for (o, _), v in zip(e.obj.captureObjects, row)]
                      for row in e.obj.buffer]
            e.value = f"{len(e.rows)} rows"
        else:
            v = None
            for idx in READ_PLAN[e.type]:
                v = self.read_attribute(e.obj, idx)
            e.value = cell(e.obj, v)

    def read_all(self, entries, start, end):
        # Plain objects first, so their scalers are known when profile columns are parsed.
        self.client.objects.clear()
        for e in entries:
            if e.type != ObjectType.PROFILE_GENERIC:
                self.client.objects.append(e.obj)
        for e in sorted(entries, key=lambda x: x.type == ObjectType.PROFILE_GENERIC):
            e.value, e.error, e.columns, e.rows = "", "", [], []
            t = time.monotonic()
            try:
                self.read_entry(e, start, end)
            except GXDLMSException as ex:       # per-object error (no access, undefined object...)
                e.error = str(ex)
            except LinkError:
                raise
            except Exception as ex:             # parse error on one object: keep going
                e.error = f"{type(ex).__name__}: {ex}"
            if self.args.verbose:
                print(f"  {e.obis} {time.monotonic() - t:.1f} s", file=sys.stderr)


def print_results(entries):
    print(f"{'OBIS':<18} {'IC':>3}  {'class':<18} {'name':<24} value")
    print("-" * 100)
    for e in entries:
        val = f"<{e.error}>" if e.error else e.value
        print(f"{e.obis:<18} {int(e.type):>3}  {class_name(e.obj):<18} {e.name:<24} {val}")
    print("-" * 100)
    for e in entries:
        if e.columns and not e.error:
            print(f"\nprofile {e.obis} {e.name}: {len(e.rows)} rows")
            print("  " + " | ".join(e.columns))
            for row in e.rows:
                print("  " + " | ".join(row))


def write_csv(path, stamp, entries):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "obis", "class_id", "name", "value", "error"])
        for e in entries:
            if e.rows:
                for row in e.rows:
                    w.writerow([stamp, e.obis, int(e.type), e.name,
                                "; ".join(f"{c}={v}" for c, v in zip(e.columns, row)), ""])
            else:
                w.writerow([stamp, e.obis, int(e.type), e.name, e.value, e.error])


def write_json(path, stamp, entries):
    doc = {"time": stamp, "objects": [
        {"obis": e.obis, "class_id": int(e.type), "name": e.name, "value": e.value,
         "error": e.error or None,
         **({"columns": e.columns, "rows": e.rows} if e.columns else {})}
        for e in entries]}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)


def run_once(args, entries):
    """One association: connect, read everything, release. Returns the exit code."""
    w = ObisReader(args)
    t0 = time.monotonic()
    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        w.connect()
        print(f"[{stamp}] connected to {args.host}:{args.port}"
              + (f" device {args.device}" if args.device else "") + f"  client {args.client} / server {args.server}")
        w.open_association()
        print(f"association open ({time.monotonic() - t0:.1f} s), reading {len(entries)} objects ...\n")
        w.read_all(entries, args.start, args.end)
        print_results(entries)
        failed = sum(1 for e in entries if e.error)
        print(f"\n{len(entries) - failed}/{len(entries)} read, {time.monotonic() - t0:.1f} s")
        if args.csv:
            write_csv(args.csv, stamp, entries)
            print(f"csv: {args.csv}")
        if args.json:
            write_json(args.json, stamp, entries)
            print(f"json: {args.json}")
        return 3 if failed else 0
    except LinkError as e:
        print(f"LINK ERROR: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # association failed (wrong password, rejected AARQ, ...)
        print(f"DLMS ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        if w.sock:
            w.release()
        w.close()


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--list", help="JSON file with the OBIS codes to read")
    p.add_argument("--obis", action="append", metavar="OBIS[:CLASS[:NAME]]",
                   help="extra OBIS code to read (repeatable), class defaults to 3")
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
    p.add_argument("--from", dest="start", type=parse_time, help="profile range start (local time)")
    p.add_argument("--to", dest="end", type=parse_time, help="profile range end (local time)")
    p.add_argument("--csv", help="append results to this CSV file")
    p.add_argument("--json", help="write the last results to this JSON file")
    p.add_argument("--loop", type=float, metavar="SECONDS", help="read again every SECONDS (Ctrl+C to stop)")
    p.add_argument("--verbose", action="store_true", help="print time per object on stderr")
    p.add_argument("--trace", action="store_true", help="print TX/RX frames as hex on stderr")
    args = p.parse_args()
    resolve_port(args)

    try:
        entries = load_entries(args)
    except (OSError, ValueError, KeyError) as e:
        print(f"LIST ERROR: {e}", file=sys.stderr)
        return 1

    if not args.loop:
        return run_once(args, entries)
    rc = 0
    try:
        while True:
            t = time.monotonic()
            rc = run_once(args, entries)
            print(f"next read in {args.loop:.0f} s\n")
            time.sleep(max(0.0, args.loop - (time.monotonic() - t)))
    except KeyboardInterrupt:
        return rc


if __name__ == "__main__":
    sys.exit(main())
