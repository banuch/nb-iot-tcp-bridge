#!/usr/bin/env python3
"""Simulated NB-IoT boards with meters behind them, for load tests of the HES.

Each board dials in to the broker's device port, passes the HMAC login like a real
board and then answers DLMS (HDLC, LLS) as a Gurux server. The meter is built from
sim/avon3p.json: the object list, instantaneous profile + scaler profile and block
load profile of a real AVON 3-phase meter. Values move with time: energy counters
grow, block load rows exist up to the last 30-minute boundary, the clock runs. Its
power event log (0.0.99.98.2.255) has a power failure and restoration every night,
read whole like the AVON's logs.

The link is made slow on purpose: every reply waits --rtt seconds (5.1 s measured on
the live meter) and a visit's first reply --first-delay more (live: 7.4 s), so a visit
takes as many seconds as on the real link.

  python sim/meter_sim.py --devices devices.json --broker 127.0.0.1:5100 --rtt 5.1

Device ids are also the meter serials. Faults, per visit (a visit starts with SNRM):
  --drop-rate 0.05   the board drops its link after a few frames and dials in again
  --mute-rate 0.05   the meter stops answering until the next visit
  --offline 0.05     that share of the boards never dials in

This module also holds the fake meter of the offline tests (FakeMeter, FakeProfile,
answer, serve_conn); dlms_worker/test_*.py and hes/test_hes_service.py import it.
"""
import argparse
import hashlib
import hmac
import json
import logging
import math
import os
import random
import signal
import socket
import sys
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from gurux_dlms import GXDateTime, GXDLMSClient, GXDLMSServer, GXServerReply, GXTime
from gurux_dlms.enums import (AccessMode, DataType, DateTimeSkips, InterfaceType, MethodAccessMode, SourceDiagnostic,
                              Unit)
from gurux_dlms.objects import (GXDLMSActionSchedule, GXDLMSActivityCalendar, GXDLMSAssociationLogicalName,
                                GXDLMSDayProfile, GXDLMSDayProfileAction, GXDLMSScriptTable, GXDLMSSeasonProfile,
                                GXDLMSWeekProfile,
                                GXDLMSCaptureObject, GXDLMSClock, GXDLMSData, GXDLMSExtendedRegister,
                                GXDLMSHdlcSetup, GXDLMSProfileGeneric, GXDLMSRegister, GXDLMSSapAssignment)
from gurux_dlms.ValueEventArgs import ValueEventArgs

# Gurux Python server 1.0.x reads e.isSkipMaxPduSize, but the field is skipMaxPduSize.
if not hasattr(ValueEventArgs, "isSkipMaxPduSize"):
    ValueEventArgs.isSkipMaxPduSize = property(lambda self: self.skipMaxPduSize)

HERE = os.path.dirname(os.path.abspath(__file__))
PASSWORD = "Hello"
FIXTURE = os.path.join(HERE, "avon3p.json")
POWER_LOG = "0.0.99.98.2.255"
log = logging.getLogger("sim")

# --- time-of-day tariff (IS 15959): one season, every day the same zones
#   00:00 zone 1, 06:00 zone 2, 09:00 zone 3 (peak), 12:00 zone 2, 18:00 zone 4 (peak), 22:00 zone 1
TOD_SWITCHES = (("00:00", 1), ("06:00", 2), ("09:00", 3), ("12:00", 2), ("18:00", 4), ("22:00", 1))
TARIFF_SCRIPT = "0.0.10.0.100.255"
BILLING_SCRIPT = "0.0.10.0.1.255"
_WILD_DATE = DateTimeSkips.YEAR | DateTimeSkips.DAY_OF_WEEK | DateTimeSkips.SECOND | DateTimeSkips.MILLISECOND


def _at(hhmm):          # a 4-byte DLMS time (a GXDateTime would go out as 12 bytes)
    return GXTime(datetime(2000, 1, 1, *map(int, hhmm.split(":"))))


def _calendar_part(name, switches):
    start = GXDateTime(datetime(2000, 1, 1))
    start.skip = _WILD_DATE | DateTimeSkips.HOUR | DateTimeSkips.MINUTE
    week = GXDLMSWeekProfile()
    week.name = b"W1"
    week.monday = week.tuesday = week.wednesday = week.thursday = week.friday = week.saturday = week.sunday = 1
    day = GXDLMSDayProfile(1, [GXDLMSDayProfileAction(_at(at), TARIFF_SCRIPT, z) for at, z in switches])
    return name, [GXDLMSSeasonProfile(b"S1", start, b"W1")], [week], [day]


def fill_calendar(obj, switches=TOD_SWITCHES, passive=None, activate_at=None):
    """Active calendar 'TOD1' with `switches`; `passive` switches (with activate_at, a
    datetime) put a second calendar 'TOD2' in the passive part."""
    (obj.calendarNameActive, obj.seasonProfileActive, obj.weekProfileTableActive,
     obj.dayProfileTableActive) = _calendar_part("TOD1", switches)
    if passive:
        (obj.calendarNamePassive, obj.seasonProfilePassive, obj.weekProfileTablePassive,
         obj.dayProfileTablePassive) = _calendar_part("TOD2", passive)
        obj.time = GXDateTime(activate_at)
    return obj


def fill_billing_schedule(obj, day=1):
    """Billing (MD reset) on `day` of every month at 00:00."""
    obj.target = GXDLMSScriptTable(BILLING_SCRIPT)
    obj.executedScriptSelector = 1
    t = GXDateTime(datetime(2000, 1, day))
    t.skip = _WILD_DATE | DateTimeSkips.MONTH
    obj.executionTime = [t]
    return obj


# ------------------------------------------------------------------ fake meter
class Reply(GXServerReply):
    """GXServerReply with the accessors GXDLMSServer 1.0.x calls but does not define."""
    def setReply(self, value): self.reply = value
    def getConnectionInfo(self): return self.connectionInfo
    def getCount(self): return self.count
    def setCount(self, value): self.count = value


class FakeMeter(GXDLMSServer):
    """Gurux server meter, LLS with PASSWORD, client 32 / server 1. With base=True it has
    the serial 9120944, a clock and 30 energy registers 1.0.1.8.<i>.255 (the offline tests)."""

    def __init__(self, extra=(), base=True, password=PASSWORD):
        super().__init__(True, InterfaceType.HDLC)
        assoc = GXDLMSAssociationLogicalName()
        assoc.authenticationMechanismName.mechanismId = 1      # LLS
        assoc.secret = password.encode()
        self.password = password.encode()
        self.items.append(assoc)
        if base:
            sn = GXDLMSData("0.0.96.1.0.255")
            sn.value = "9120944"
            self.items.append(sn)
            self.items.append(GXDLMSClock("0.0.1.0.0.255"))
            for i in range(1, 31):                             # 1.0.1.8.<i>.255 energy registers
                r = GXDLMSRegister(f"1.0.1.8.{i}.255")
                r.scaler, r.unit, r.value = 1, Unit.ACTIVE_ENERGY, 1000 * i
                self.items.append(r)
        for it in extra:                                       # objects added by other tests
            self.items.append(it)
        for it in self.items:           # fill it here: Gurux initialize() appends the whole list as one item
            assoc.objectList.append(it)
        self.initialize()

    def onValidateAuthentication(self, authentication, password):
        return SourceDiagnostic.NONE if bytes(password or b"") == self.password \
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


def row_time(cell):
    """Time of a profile row: a clock cell (GXDateTime) or a billing date octet string."""
    if isinstance(cell, GXDateTime):
        return cell.value.replace(tzinfo=None)
    b = bytes(cell) if isinstance(cell, (bytes, bytearray)) else b""
    if len(b) == 12:
        return datetime((b[0] << 8) | b[1], b[2], b[3], b[5], b[6], b[7])
    return None


class LastEventRegister(GXDLMSExtendedRegister):
    """IS 15959 0.0.96.11.x: the code register of an event log. Its capture time
    (attribute 5) is the time of the log's newest (last) entry; 2000-01-01 00:00:00 while
    the log is empty, as on the AVON meter. log: the event log profile, set after both exist."""

    log = None

    @property
    def captureTime(self):
        rows = self.log.buffer if self.log is not None else []
        return rows[-1][0] if rows else GXDateTime(datetime(2000, 1, 1))

    @captureTime.setter
    def captureTime(self, value):
        pass                                # follows the log


class FakeProfile(GXDLMSProfileGeneric):
    """Gurux Python server 1.0.x filters by range with `tm >= start >= 0`, which fails on
    datetimes (meter answers "hardware fault"). Do the range filter here instead.
    current_row: a callable giving the open billing period's row, appended to a range
    read that reaches its time (like the AVON billing profile)."""

    current_row = None

    def _GXDLMSProfileGeneric__getProfileGenericData(self, settings, e):
        if e.selector != 1 or e.parameters is None or e.rowEndIndex != 0:
            return self.getData(settings, e, self.buffer, None)
        arr = e.parameters
        start, end = (GXDLMSClient.changeType(arr[i], DataType.DATETIME).value.replace(tzinfo=None)
                      for i in (1, 2))
        table = [r for r in self.buffer if (t := row_time(r[0])) is not None and start <= t <= end]
        cur = self.current_row() if self.current_row else None
        if cur is not None and start <= row_time(cur[0]) <= end:
            table.append(cur)
        return self.getData(settings, e, table, None)        # all columns


def fcs16(buf):
    f = 0xFFFF
    for b in buf:
        f ^= b
        for _ in range(8):
            f = (f >> 1) ^ 0x8408 if f & 1 else f >> 1
    return ~f & 0xFFFF


def hdlc_frame(dst, src, control):
    """A frame without information field (UA, DM, DISC ...)."""
    body = bytes([0xA0, 0x07, dst, src, control])
    f = fcs16(body)
    return b"~" + body + bytes([f & 0xFF, f >> 8]) + b"~"


def hdlc_ua(dst, src, info=b""):
    """UA frame; info = HDLC parameters (none: 128-byte defaults)."""
    if not info:
        body = bytes([0xA0, 0x07, dst, src, 0x73])
        f = fcs16(body)
        return b"\x7e" + body + bytes([f & 0xFF, f >> 8]) + b"\x7e"
    head = bytes([0xA0, 7 + 2 + len(info), dst, src, 0x73])
    h = fcs16(head)
    body = head + bytes([h & 0xFF, h >> 8]) + info
    f = fcs16(body)
    return b"\x7e" + body + bytes([f & 0xFF, f >> 8]) + b"\x7e"


# The AVON meter's UA: max info TX 512, RX 130, window 1 / 1 (live trace 2026-12-01)
AVON_UA_INFO = bytes.fromhex("8180140502020006020082070400000001080400000001")


def fix_long_frame(frame):
    """Gurux Python server 1.0.x writes a wrong length into HDLC frames over 255 bytes.
    Rewrite the 11-bit length and both checksums (1-byte addresses, as here)."""
    if len(frame) <= 257 or frame[0] != 0x7E or frame[-1] != 0x7E:
        return frame
    n = len(frame) - 2
    head = bytes([0xA0 | (frame[1] & 0x08) | (n >> 8) & 0x07, n & 0xFF]) + frame[3:6]
    h = fcs16(head)
    body = head + bytes([h & 0xFF, h >> 8]) + frame[8:-3]
    f = fcs16(body)
    return b"\x7e" + body + bytes([f & 0xFF, f >> 8]) + b"\x7e"


def is_snrm(data):
    return len(data) > 5 and data[5] == 0x93


def is_disc(data):
    return len(data) > 5 and data[5] == 0x53


def answer(meter, data):
    """The meter's reply to one request frame (b"" for none)."""
    sr = Reply(data)
    meter.handleRequest(sr)
    if is_snrm(data) or is_disc(data):
        # Gurux Python server 1.0.x sends the UA as an I-frame; answer SNRM and DISC
        # with a plain UA (no parameters = 128-byte defaults) or the meter's ua_info.
        # It also advances its send counter while doing so: reset it.
        meter.settings.resetFrameSequence()
        meter.replyData.clear()
        info = getattr(meter, "ua_info", b"") if is_snrm(data) else b""
        if info:
            meter.settings.hdlc.maxInfoTX, meter.settings.hdlc.maxInfoRX = meter.ua_max_tx, meter.ua_max_rx
        return hdlc_ua(data[4], data[3], info)
    return fix_long_frame(bytes(sr.reply)) if sr.reply else b""


def lenient_types(obj):
    """Real meters put attributes the class does not have in profiles (the AVON scaler
    profile has Data objects with attribute 3); Gurux raises on their data type. Let
    it take the type from the value instead."""
    strict = obj.getDataType

    def get_data_type(index):
        try:
            return strict(index)
        except ValueError:
            return DataType.NONE
    obj.getDataType = get_data_type
    return obj


class Faults:
    """Link faults for tests, as seen live on a stalling NB-IoT link. A rule fires on a
    request frame that contains `match` (bytes), `times` times (-1: always):
      ("dm", match, times)          the meter has dropped the session: DM instead of the reply
      ("stall", match, times, s)    the reply comes s seconds late, then the session is dropped
    After either, every request but SNRM gets DM until the next SNRM."""

    def __init__(self, *rules):
        self.rules = [list(r) for r in rules]

    def set(self, *rules):
        self.rules = [list(r) for r in rules]

    def hit(self, data):
        for r in self.rules:
            if r[1] in data and r[2] != 0:
                if r[2] > 0:
                    r[2] -= 1
                return r
        return None


def serve_conn(conn, echo, make_meter=FakeMeter, first=b"", first_delay=0.0, faults=None):
    """Act as the meter on conn. first_delay: hold the first reply that long, like an idle
    NB-IoT radio that has to be paged before the request reaches the board. faults: a
    Faults object (tests)."""
    meter = make_meter()
    dropped = False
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
            if faults is not None and len(data) > 5:
                if is_snrm(data):
                    dropped = False
                elif dropped:
                    conn.sendall(hdlc_frame(data[4], data[3], 0x1F))
                    continue
                else:
                    rule = faults.hit(data)
                    if rule is not None:
                        late = answer(meter, data) if rule[0] == "stall" else b""
                        answer(meter, hdlc_frame(data[3], data[4], 0x53))     # the meter's side is closed
                        dropped = True
                        if late:
                            time.sleep(rule[3])
                            conn.sendall(late)
                        else:
                            conn.sendall(hdlc_frame(data[4], data[3], 0x1F))
                        continue
            reply = answer(meter, data)
            if reply:
                conn.sendall(reply)


# ------------------------------------------------------------------ AVON-like meter
def load_fixture(path=FIXTURE):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def cumulative(obis):
    """Energy counters (C 1,2,5-10 with D 8 or 29) only grow."""
    p = [int(x) for x in obis.split(".")]
    return p[0] == 1 and p[2] in (1, 2, 5, 6, 7, 8, 9, 10) and p[3] in (8, 9, 29)


class AvonMeter(FakeMeter):
    """A meter built from the fixture. refresh() moves it to the current time: run it at
    the start of each visit; tick() keeps the clock running and runs on every frame."""

    ua_info, ua_max_tx, ua_max_rx = AVON_UA_INFO, 512, 130

    def __init__(self, serial, fx, tz="Asia/Kolkata", drift_s=0.0, backfill_days=3, seed=None):
        self.tz, self.drift = ZoneInfo(tz), timedelta(seconds=drift_s)
        self.rng = random.Random(seed if seed is not None else serial)
        self.scale = 0.6 + 0.8 * self.rng.random()           # this meter's load vs the fixture meter
        self.t0 = time.time()
        self.backfill = timedelta(days=backfill_days)
        self.by_obis, extra = {}, []
        for o in fx["objects"]:
            obj = self._object(o, serial, fx)
            if obj is None:
                continue
            self.by_obis[o["obis"]] = obj
            extra.append(obj)
        self.clock = self.by_obis.get("0.0.1.0.0.255") or GXDLMSClock("0.0.1.0.0.255")
        self.base = {k: (getattr(v, "value", None) if isinstance(getattr(v, "value", None), (int, float)) else None)
                     for k, v in self.by_obis.items()}
        ip, sp, bl = fx["instant_profile"], fx["scaler_profile"], fx["block_load"]
        self.instant = self._profile(ip["obis"], ip["columns"])
        self.scalers = self._profile(sp["obis"], sp["columns"])
        self.block = self._profile(bl["obis"], bl["columns"], fixed_registers=True)
        self.block.capturePeriod = bl["period"]
        self.block_row = bl["row"]
        # meter load scales energies and currents; voltages and power factor stay as they are
        self.block_scale = [self.scale if int(c[0].split(".")[2]) in (1, 5, 8, 9, 31, 51, 71) else 1.0
                            for c in bl["columns"][1:]]
        self.block_pf = [c[0].split(".")[2] == "13" for c in bl["columns"][1:]]
        bsp = bl.get("scaler_profile")
        if bsp:                              # block load channels' scalers (not in the object list)
            self.block_scalers = self._profile(bsp["obis"], bsp["columns"], fixed_registers=True, untyped=True)
            self.block_scalers.buffer[:] = [bsp["row"]]
            self.block_scalers.entriesInUse = 1
        self.block.profileEntries = int(self.backfill.total_seconds() // bl["period"]) + 2
        self.power_log = None
        if POWER_LOG in self.by_obis:      # IS 15959 power event log: clock + event code
            self.power_log = self._profile(POWER_LOG, [["0.0.1.0.0.255", 8, 2], ["0.0.96.11.2.255", 1, 2]],
                                           fixed_registers=True)
            self.power_log.profileEntries = 20
            if isinstance(self.by_obis.get("0.0.96.11.2.255"), LastEventRegister):
                self.by_obis["0.0.96.11.2.255"].log = self.power_log
        self._scaler_row()
        self.next_block = None
        super().__init__(extra=extra, base=False)
        self.refresh()

    # --- building
    def _object(self, o, serial, fx):
        cls, obis = o["class"], o["obis"]
        if cls == 1:
            obj = GXDLMSData(obis)
            obj.value = serial if obis == fx["serial_obis"] else o.get("text", o.get("value", 0))
        elif cls in (3, 4):
            obj = (GXDLMSRegister(obis) if cls == 3 else LastEventRegister(obis) if obis.startswith("0.0.96.11.")
                   else GXDLMSExtendedRegister(obis))
            obj.scaler, obj.unit = 10 ** o.get("scaler", 0), o.get("unit", 255)
            v = o.get("value", 0)
            obj.value = round(v * self.scale) if cumulative(obis) else v
            if cls == 4:
                obj.captureTime = GXDateTime(self.now())
        elif cls == 7:
            obj = FakeProfile(obis)        # columns filled below for the three profiles that are read
        elif cls == 8:
            obj = GXDLMSClock(obis)
            obj.timeZone, obj.deviation = 330, 0
        elif cls == 15:
            return None                     # FakeMeter has the association at 0.0.40.0.0.255
        elif cls == 17:
            obj = GXDLMSSapAssignment(obis)
        elif cls == 20:
            obj = fill_calendar(GXDLMSActivityCalendar(obis))
        elif cls == 22:
            obj = fill_billing_schedule(GXDLMSActionSchedule(obis))
        elif cls == 23:
            obj = GXDLMSHdlcSetup(obis)
        else:
            return None
        return obj

    def _column_object(self, obis, cls, fixed_registers=False, own_clock=False):
        if obis in self.by_obis and not fixed_registers:
            return self.by_obis[obis]
        # not in the object list (e.g. the block load channels): an object of the class
        # the meter reports for the column
        if cls == 8:
            return GXDLMSClock(obis) if own_clock else self.by_obis.get(obis) or GXDLMSClock(obis)
        if cls == 1:
            return GXDLMSData(obis)
        if cls == 4:
            return GXDLMSExtendedRegister(obis)
        return GXDLMSRegister(obis)

    def _profile(self, obis, columns, fixed_registers=False, untyped=False):
        """untyped: cell types come from the values (a scaler profile row with the
        clock's [0, 255]); its column objects are its own, so other reads keep theirs."""
        pg = self.by_obis.get(obis)
        if pg is None:
            pg = FakeProfile(obis)
            self.by_obis[obis] = pg
        pg.captureObjects.clear()
        for c_obis, cls, attr in columns:
            obj = self._column_object(c_obis, cls, fixed_registers, own_clock=untyped)
            if untyped:
                obj.getDataType = lambda index: DataType.NONE
            else:
                obj = lenient_types(obj)
            pg.captureObjects.append((obj, GXDLMSCaptureObject(attr, 0)))
        pg.capturePeriod, pg.profileEntries = 0, 1
        return pg

    def _scaler_row(self):
        row = []
        for obj, co in self.scalers.captureObjects:
            if isinstance(obj, GXDLMSRegister) and co.attributeIndex in (3, 4):
                exp = round(math.log10(obj.scaler)) if obj.scaler else 0
                row.append([exp, int(obj.unit or 255)])
            elif isinstance(obj, GXDLMSClock):
                row.append(330)
            else:
                row.append(0)
        self.scalers.buffer[:] = [row]
        self.scalers.entriesInUse = 1

    # --- time
    def now(self):
        return datetime.now(self.tz).replace(tzinfo=None, microsecond=0) + getattr(self, "drift", timedelta(0))

    def tick(self):
        self.clock.time = GXDateTime(self.now())

    def value(self, obj, attr=2):
        """Current value of a column object, attribute attr."""
        if isinstance(obj, GXDLMSClock):
            return GXDateTime(self.now())
        if attr == 5 and isinstance(obj, GXDLMSExtendedRegister):
            return GXDateTime(self.now() - timedelta(minutes=self.rng.randrange(1, 600)))
        base = self.base.get(obj.logicalName)
        if base is None:
            return obj.value if obj.value is not None else 0
        if cumulative(obj.logicalName):
            hours = (time.time() - self.t0) / 3600
            # about 1 kWh/h at scale 1, in raw units of this register
            return int(base + hours * 1000 * self.scale / (obj.scaler or 1))
        if isinstance(base, int) and base:
            return int(base * (1 + self.rng.uniform(-0.02, 0.02)))
        return base

    def refresh(self):
        """Start of a visit: current values, instant profile row, block load rows."""
        self.tick()
        for obis, obj in self.by_obis.items():
            if self.base.get(obis) is not None:
                obj.value = self.value(obj)
        self.instant.buffer[:] = [[self.value(o, co.attributeIndex) for o, co in self.instant.captureObjects]]
        self.instant.entriesInUse = 1
        period = timedelta(seconds=self.block.capturePeriod)
        now = self.now()
        last = now.replace(second=0) - timedelta(minutes=now.minute % (period.seconds // 60))
        if self.next_block is None:
            self.next_block = last - self.backfill
        while self.next_block <= last:
            ts = self.next_block
            rng = random.Random(f"{ts.isoformat()}")
            row = [int(v * (1 + rng.uniform(-0.05, 0.05)) * f) if v else 0
                   for v, f in zip(self.block_row, self.block_scale)]
            row = [min(v, 1000) if pf else v for v, pf in zip(row, self.block_pf)]   # power factor <= 1
            self.block.buffer.append([GXDateTime(ts)] + row)
            self.next_block += period
        del self.block.buffer[:-self.block.profileEntries]
        self.block.entriesInUse = len(self.block.buffer)
        if self.power_log is not None:
            # a night outage per day, 01:00-01:20, the last 10 days
            day = now.replace(hour=0, minute=0, second=0)
            rows = []
            for k in range(10, -1, -1):
                t = day - timedelta(days=k) + timedelta(hours=1)
                for dt, code in ((t, 101), (t + timedelta(minutes=20), 102)):
                    if dt <= now:
                        rows.append([GXDateTime(dt), code])
            self.power_log.buffer[:] = rows[-self.power_log.profileEntries:]
            self.power_log.entriesInUse = len(self.power_log.buffer)


# ------------------------------------------------------------------ boards
class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.c = {"online": 0, "logins": 0, "visits": 0, "frames": 0, "drops": 0, "mutes": 0, "errors": 0}

    def add(self, k, n=1):
        with self.lock:
            self.c[k] += n

    def snapshot(self):
        with self.lock:
            return dict(self.c)


class Board(threading.Thread):
    """One NB-IoT board: dials in, logs in, then is the meter until the link drops; dials
    in again after reconnect seconds. The meter lives as long as the board (its state
    survives link drops)."""

    def __init__(self, device_id, secret, broker, meter_factory, opts, stats, stop):
        super().__init__(name=device_id, daemon=True)
        self.device_id, self.secret, self.broker = device_id, secret, broker
        self.meter_factory, self.o, self.stats, self.stop = meter_factory, opts, stats, stop
        self.rng = random.Random(f"{opts.seed}:{device_id}")
        self.meter = None
        self.sock = None

    def run(self):
        while not self.stop.is_set():
            try:
                self.session()
            except OSError:
                pass
            except Exception:
                self.stats.add("errors")
                log.exception("board %s crashed", self.device_id)
            if self.stop.wait(self.o.reconnect * (0.5 + self.rng.random())):
                return

    def login(self):
        host, port = self.broker
        s = socket.create_connection((host, port), timeout=30)
        f = s.makefile("rb")
        nonce = json.loads(f.readline())["nonce"]
        sig = hmac.new(self.secret.encode(), f"{self.device_id}|{nonce}".encode(), hashlib.sha256).hexdigest()
        s.sendall((json.dumps({"type": "BRIDGE_HELLO", "deviceId": self.device_id, "signature": sig}) + "\n").encode())
        reply = json.loads(f.readline())
        f.close()
        if reply.get("status") != "ok":
            s.close()
            raise OSError(f"login refused: {reply}")
        s.settimeout(None)
        return s

    def delay(self):
        d = self.o.rtt + (self.rng.uniform(-self.o.jitter, self.o.jitter) if self.o.jitter else 0)
        return max(0.0, d)

    def session(self):
        self.sock = s = self.login()
        self.stats.add("logins")
        self.stats.add("online")
        if self.meter is None:
            self.meter = self.meter_factory(self.device_id)
        drop_after, muted, first = None, False, False
        try:
            while not self.stop.is_set():
                data = s.recv(4096)
                if not data:
                    return
                if is_snrm(data):                  # a new visit: the idle radio is paged first
                    self.stats.add("visits")
                    first = True
                    self.meter.refresh()
                    muted, drop_after = False, None
                    if self.rng.random() < self.o.drop_rate:
                        drop_after = self.rng.randint(2, 8)
                    elif self.rng.random() < self.o.mute_rate:
                        muted = True
                        self.stats.add("mutes")
                        continue
                elif muted:
                    continue
                self.meter.tick()
                reply = answer(self.meter, data)
                wait = self.delay() + (self.o.first_delay if first else 0.0)
                first = False
                if wait and self.stop.wait(wait):
                    return
                if reply:
                    s.sendall(reply)
                    self.stats.add("frames")
                if drop_after is not None:
                    drop_after -= 1
                    if drop_after <= 0:
                        self.stats.add("drops")
                        return
        finally:
            self.stats.add("online", -1)
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()


def parse_hostport(s):
    host, _, port = s.rpartition(":")
    return host or "127.0.0.1", int(port)


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--devices", required=True, help="broker devices.json (device id -> secret); ids = meter serials")
    p.add_argument("--broker", default="127.0.0.1:5000", help="broker device port host:port (127.0.0.1:5000)")
    p.add_argument("--prefix", default="", help="only devices whose id starts with this")
    p.add_argument("--fixture", default=FIXTURE, help="meter layout (sim/avon3p.json)")
    p.add_argument("--rtt", type=float, default=5.1, help="seconds before each reply (5.1, the live link)")
    p.add_argument("--jitter", type=float, default=0.3, help="+/- seconds on each reply (0.3)")
    p.add_argument("--first-delay", type=float, default=0.0,
                   help="extra seconds on each visit's first reply (paging an idle radio; 2.3 live)")
    p.add_argument("--drop-rate", type=float, default=0.0, help="share of visits where the link drops")
    p.add_argument("--mute-rate", type=float, default=0.0, help="share of visits where the meter stays silent")
    p.add_argument("--offline", type=float, default=0.0, help="share of boards that never dial in")
    p.add_argument("--reconnect", type=float, default=3.0, help="seconds before dialling in again (3, +/-50%%)")
    p.add_argument("--ramp", type=float, default=10.0, help="seconds over which the boards dial in (10)")
    p.add_argument("--meter-tz", default="Asia/Kolkata")
    p.add_argument("--max-drift", type=float, default=20.0, help="meter clocks off by up to this many seconds")
    p.add_argument("--backfill-days", type=float, default=3, help="block load history each meter holds (3)")
    p.add_argument("--seed", default="1")
    p.add_argument("--stats-every", type=float, default=30, help="seconds between stats lines (0 = off)")
    p.add_argument("--log-level", default="INFO")
    return p


def main(argv=None):
    o = build_parser().parse_args(argv)
    logging.basicConfig(level=o.log_level, format="%(asctime)s %(levelname)s %(message)s")
    with open(o.devices, encoding="utf-8") as f:
        devices = {k: v["secret"] for k, v in json.load(f).items() if k.startswith(o.prefix)}
    fx = load_fixture(o.fixture)
    rng = random.Random(o.seed)
    ids = sorted(devices)
    offline = set(rng.sample(ids, round(len(ids) * o.offline))) if o.offline else set()
    broker = parse_hostport(o.broker)
    stats, stop = Stats(), threading.Event()

    def factory(dev):
        r = random.Random(f"{o.seed}:{dev}")
        return AvonMeter(dev, fx, o.meter_tz, r.uniform(-o.max_drift, o.max_drift), o.backfill_days, seed=dev)

    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    boards = [Board(d, devices[d], broker, factory, o, stats, stop) for d in ids if d not in offline]
    log.info("%d boards (%d kept offline), rtt %.1f s +/- %.1f, drop %.0f%%, mute %.0f%%", len(boards),
             len(offline), o.rtt, o.jitter, o.drop_rate * 100, o.mute_rate * 100)
    for i, b in enumerate(boards):
        b.start()
        if o.ramp and len(boards) > 1:
            time.sleep(o.ramp / len(boards))
    try:
        while not stop.wait(o.stats_every or 3600):
            if o.stats_every:
                log.info("stats %s", json.dumps(stats.snapshot()))
    except KeyboardInterrupt:
        stop.set()
    log.info("final stats %s", json.dumps(stats.snapshot()))
    for b in boards:
        if b.sock:
            try:
                b.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
