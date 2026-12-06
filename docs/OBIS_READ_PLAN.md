# OBIS read plan: what the meter has, what the client read, what the HES reads

Analysis of 2026-12-06. Sources:
- the `client` project (ESP32 firmware, `dlms_server`, dashboard)
- the AVON 3-phase meter 9120944 as the HES sees it: its object list from the objects job, its profile columns, and the stored readings, profiles and logs on banuch.

## 1. The client system end to end

```
meter --RS-232 DLMS/HDLC--> ESP32-S3 + EC200U --TCP 7001 (JSON, HMAC)--> dlms_server (SQLite, web :7002)
                                  \--HTTP 7000--> ota_server (registration, keys, firmware)
```

The client firmware decides everything on the device (`firmware.ino`, `profiles.ino`, `schedule.ino`).

**Once per boot**
- Reads the association view (object list) and every scaler.

**Every cycle**
- Reads the meter clock. The schedule runs on meter time.

**Values cycle** (every 15 min, `READ_INTERVAL_DEFAULT_S`)
- Reads attribute 2 of every Data (1), Register (3), Extended register (4), Demand register (5) and Clock (8) object in the association view, about 50 objects on the AVON.
- Sends each as `{obis, name, v, u}` with value and unit, already scaled into kWh, kW, V, A. Text values are sent as `{obis, name, s}`.

**Profiles cycle** (every 30 min)
- Instantaneous profile, block load, billing and all event logs.
- Block load uses a date-range read from the last row sent (an NVS marker per profile).
- Billing and event logs are read whole; only rows newer than the marker are sent, plus the current billing row every time.

**Daily cycle** (first cycle after midnight)
- Daily load profile.

**Full cycle** (boot, or a BLE "read")
- Everything, including the name plate profile and any other profile.

**What the client stores** (`dlms_server/src/db.js`, SQLite)
- `readings`: one row per cycle (device, boot, seq, read time, result code).
- `reading_values`: obis, name, num, unit or text, for each value of the cycle.
- `profile_columns`: the column list (JSON) per profile.
- `profile_rows`: time, cells (JSON), event name; one row per profile row, duplicates dropped.
- `log_uploads`: the device's serial log files.

**The dashboard** (`public/js`)
- Pages: fleet overview, meter list, meter live view, meter history.
- `obis.js` maps the codes the page knows: name plate, configuration, phase values, energy, MD, counters, time-of-day zones (standard codes or Secure's 1.0.129/137.8.n), event categories.
- Everything else shows as "name (obis)".

The client's local `amr-data.db` holds only two test samples, so the real data below comes from the HES.

## 2. The AVON meter's objects and their meaning

The meter has 75 objects. They are grouped below by where the value can be read from.

**Legend.** "Inst. profile", "Billing" and "Event logs" mean the value is a column of that profile, so one profile read gets it. In the HES and Client columns, "yes" means it is read today and "no" means it is not; "column" means it comes in as a profile column, and "full only" means the client reads it only in a full cycle.

### 2.1 Instantaneous values: columns of the instantaneous profile 1.0.94.91.0.255

The scaler profile is 1.0.94.91.3.255. Its 58 columns are listed here.

| OBIS | Meaning | Unit stored | HES | Client |
|---|---|---|---|---|
| 0.0.1.0.0.255 | Meter clock | time | yes | yes |
| 1.0.31/51/71.7.0.255 | Current R / Y / B | A | yes | yes |
| 1.0.32/52/72.7.0.255 | Voltage R / Y / B | V | yes | yes |
| 1.0.33/53/73.7.0.255 | Power factor R / Y / B | - | yes | yes |
| 1.0.13.7.0.255 | Three-phase power factor | - | yes | yes |
| 1.0.14.7.0.255 | Frequency | Hz | yes | yes |
| 1.0.1.7.0.255 | Active power, import (kW) | W | yes | yes |
| 1.0.3.7.0.255 | Reactive power (kvar) | var | yes | yes |
| 1.0.9.7.0.255 | Apparent power (kVA) | VA | yes | yes |
| 1.0.21/41/61.7.0.255 | Active power R / Y / B | W | yes | yes |
| 1.0.23/43/63.7.0.255 | Reactive power R / Y / B | var | yes | yes |
| 1.0.1.8.0.255 | Cumulative energy kWh, import | Wh | yes | yes |
| 1.0.5.8.0.255 | Cumulative kvarh, lag (Q1) | varh | yes | yes |
| 1.0.8.8.0.255 | Cumulative kvarh, lead (Q4) | varh | yes | yes |
| 1.0.9.8.0.255 | Cumulative kVAh, import | VAh | yes | yes |
| 1.0.1.6.0.255 (+ attribute 5) | MD kW of the current period (+ its time) | W | yes | yes |
| 1.0.9.6.0.255 (+ attribute 5) | MD kVA of the current period (+ its time) | VA | yes | yes |
| 1.0.1.2.0.255 | Cumulative MD kW | W | yes, **see 4.2** | yes |
| 1.0.9.2.0.255 | Cumulative MD kVA | VA | yes, **see 4.2** | yes |
| 0.0.96.7.0.255 | Number of power failures | count | yes | yes |
| 0.0.94.91.8.255 | Cumulative power-off duration | min | yes | yes |
| 0.0.94.91.0.255 | Cumulative tamper count | count | yes | yes |
| 0.0.0.1.0.255 | Billing count (resets so far) | count | yes | yes |
| 0.0.96.2.0.255 | Programming count | count | yes | yes |
| 0.0.0.1.2.255 | Last billing date | time | yes | yes |
| 0.0.94.91.1.255, 0.0.94.91.2.255 | Not named in our IS 15959 list (probably AVON counters, both 0) | ? | stored, no name | stored, no name |
| 1.0.96.5.1.255 | Status word (vendor) | - | stored, no name | stored, no name |
| 1.0.0.140.14…40.255 (18 codes) | AVON-specific (values 0-6: probably tamper or status flags) | ? | stored, no name | stored, no name |

The HES instant job reads this whole profile in one request (`via` instant profile). It reads the model's register list only when the profile fails. So every value above is already stored, but about 21 of them have no name.

### 2.2 Billing: billing profile 1.0.98.1.0.255

The scaler profile is 1.0.94.91.6.255. There are 77 columns and 12 months of history.

| OBIS | Meaning |
|---|---|
| 0.0.0.1.2.255 | Billing date (the row's time) |
| 1.0.13.0.0.255 | Average power factor of the period |
| 1.0.1.8.0.255, 1.0.1.8.1-8.255 | kWh total and time-of-day zones TZ1-TZ8 |
| 1.0.9.8.0.255, 1.0.9.8.1-8.255 | kVAh total and zones TZ1-TZ8 |
| 1.0.5.8.0.255 / 1.0.8.8.0.255 | kvarh lag / lead |
| 1.0.1.6.0-8.255 (+ attribute 5) | MD kW total and per zone, with the time it occurred |
| 1.0.9.6.0-8.255 (+ attribute 5) | MD kVA total and per zone, with the time it occurred |
| 0.0.94.91.13.255 | Power-on duration in the period |
| 0.0.96.99.0-7.255 (class 3), 0.1.96.99.0-7.255 (class 1) | AVON-specific, 8 + 8 values (probably per-zone or tamper durations): confirm in the AVON documentation |

The HES stores every column: closed periods go to `load_profile`, the open one to `billing_current`. Neither the HES nor the client knows which hours belong to which zone (TZ1-8): see 4.4.

### 2.3 Block load profile 1.0.99.1.0.255

The scaler profile is 1.0.94.91.4.255. Capture period: 1.0.0.8.4.255.

| OBIS | Meaning |
|---|---|
| 0.0.1.0.0.255 | End time of the block |
| 1.0.31/51/71.27.0.255 | Average current R / Y / B |
| 1.0.32/52/72.27.0.255 | Average voltage R / Y / B |
| 1.0.1.29.0.255 | kWh in the block |
| 1.0.5.29.0.255 / 1.0.8.29.0.255 | kvarh lag / lead in the block |
| 1.0.9.29.0.255 | kVAh in the block |
| 1.0.13.27.0.255 | Average power factor |

### 2.4 Daily load profile 1.0.99.2.0.255

The scaler profile is 1.0.94.91.5.255. It has three columns: midnight time, cumulative kWh (1.0.1.8.0.255) and cumulative kVAh (1.0.9.8.0.255). It is stored in the HES: 39 days so far.

### 2.5 Event logs 0.0.99.98.0-5.255

The scaler profile is 1.0.94.91.7.255.

| Log | Event code column | Captured values | Rows on the meter |
|---|---|---|---|
| .0 Voltage | 0.0.96.11.0.255 | currents, voltages, PFs, kWh, kVAh | 6 |
| .1 Current | 0.0.96.11.1.255 | same | 26 |
| .2 Power | 0.0.96.11.2.255 | time only | 20 |
| .3 Transaction | 0.0.96.11.3.255 | time only | 11 |
| .4 Other (tamper) | 0.0.96.11.4.255 | currents, voltages ... | 6 |
| .5 Non-rollover | 0.0.96.11.5.255 | time only | 0 |

The meter has no control log (.6) and no disconnect control. The HES reads all six logs every 6 h and names the codes from `event_codes`. The client names them from `obis_names.h`, and both lists come from the same IS 15959 tables.

### 2.6 Objects that are in no profile

| OBIS | Class | Meaning | HES | Client |
|---|---|---|---|---|
| 0.0.94.91.10.255 | 7 | **Name plate profile** | **no** | full only |
| 0.0.96.1.0.255 | 1 | Meter serial number | yes (instant) | yes |
| 0.0.96.1.1.255 | 1 | Manufacturer | no | yes |
| 0.0.96.1.3.255 / .4 | 1 | Hardware version / year of manufacture | no | yes |
| 1.0.0.2.0.255 | 1 | Meter firmware version | no | yes |
| 0.0.94.91.9 / .11 / .12 | 1 | Meter type / category / current rating | no | yes |
| 0.0.42.0.0.255 | 1 | Logical device name | no | yes |
| 1.0.0.4.2.255 / 1.0.0.4.3.255 | 1 | CT ratio / PT ratio | no | yes |
| 1.0.0.8.0.255 | 1 | Demand integration period | no | yes |
| 1.0.0.8.4.255 / 1.0.0.8.5.255 | 1 | Block load / daily profile capture period | no (the HES reads the profile's attribute 4) | yes |
| 0.0.0.1.1.255 | 1 | Available billing periods | no | yes |
| 0.0.96.11.0-5.255 | 4 | Last event code per log | no | yes |
| 0.0.96.52/53/55/56.0.255 | 1 | Manufacturer-specific | no | yes, no name |
| 0.0.13.0.0.255 | 20 | **Activity calendar: time-of-day zones** | **no** | no |
| 0.0.15.0.0.255 | 22 | **Single action schedule: billing date** | **no** | no |
| 0.0.40.0.x, 0.0.41.0.0, 0.0.22.0.0 | 15/17/23 | Associations, SAP assignment, HDLC setup | no (not needed) | no |

## 3. HES compared with the client

| | Client (ESP32) | HES now |
|---|---|---|
| Instantaneous values | every 15 min, one object at a time (about 50 reads) | every 4 h, the instantaneous profile in one read (58 values) |
| Block load | every 30 min, a range read from a marker | daily at 00:30, filling the gap from the last stored row |
| Daily load | daily | daily, with the block load |
| Billing | every 30 min (current row plus new months) | daily (current row plus new months) |
| Event logs | every 30 min | every 6 h, plus meter_alarm events for new rows |
| Name plate | full cycle only | **not read** |
| Configuration (CT/PT, periods) | every 15 min, as values | **not read** |
| TOD calendar, billing date schedule | not read | not read |
| Names for the vendor codes | no | no |
| Units | scaled to kWh, kW | stored in base units Wh, W; the page shows them in k-units |
| Clock | drives the device's schedule | stored drift check every visit; network time stamped on each row |

The HES already reads everything that changes over time (all 4 data profiles, all 6 event logs). The gaps are the static "who is this meter and how is it set up" objects, and names.

## 4. Findings in the live data (2026-12-06)

### 4.1 Block load and billing reads failing since 3 Dec

Profile jobs 29, 31 and 35 failed on 1.0.99.1.0.255 and 1.0.98.1.0.255 with "Access Error : Unknown error". This is the same session drop (DM) as the event logs had, and PR #30 (live since 05:50 UTC today) now handles it. The block load in the HES stops at 2026-12-02 14:30 UTC. The next profile job should fill the gap from the last stored row: run one now and check.

### 4.2 Cumulative MD may be stored 10× too high

The meter's scaler for 1.0.1.2.0.255 and 1.0.9.2.0.255 is +1 (×10). The HES stores 194,020 W (194 kW) of cumulative MD kW. The row stored on 1 Dec, before scalers came from the scaler profile, had 19,402 W. Two checks:
- The current MD is 380 W. Cumulative MD over 47 billing resets would then be closer to 19 kW than 194 kW.
- 1.0.1.6.0.255 also has a ×10 scaler, and 380 W looks right.

Compare with the meter LCD (cumulative MD) before trusting either value.

### 4.3 Codes without names

About 21 instantaneous columns and 16 billing columns are AVON-specific: 1.0.0.140.x, 0.0.94.91.1/2, 1.0.96.5.1, 0.0.96.99.x, 0.1.96.99.x. The IS 15959 PDFs in `client/docs` are scanned images, so they can't be searched. The AVON parameter list or DLMS document is needed to name these.

### 4.4 Time-of-day zones have no times

The billing profile has kWh, kVAh and MD for TZ1-8. Which hours each zone covers is in the activity calendar (0.0.13.0.0.255), which nobody reads.

## 5. Plan for the DLMS worker (each step its own PR, plan first)

0. **Verify (no code).**
   - Run a profile job on 9120944. Expected: block load backfilled since 2 Dec, billing OK, possibly `reconnect` events.
   - Compare cumulative MD and one billing kWh with the LCD (4.2).
1. **Name plate and configuration ("nameplate" read group).**
   - Read the name plate profile 0.0.94.91.10.255. Fall back to the single objects: serial, manufacturer, firmware, type, category, current rating, year, CT/PT ratio, demand period, capture periods, available billing periods.
   - Store it on the meter as JSON with the read time, and keep each change as an info event (for example "firmware changed").
   - A daily schedule, plus once when a meter is added.
   - Show it on the meter page.
   - Done: PR #31 (schema 13).
2. **Names for every code (an `obis_names` table).**
   - Load the standard names from `client/firmware/obis_names.h` (IS 15959) and the AVON codes (from the AVON document, or "AVON 1.0.0.140.22" until confirmed).
   - The API and page show names instead of raw codes. No meter reads.
   - Done (schema 14): 172 IS 15959 names seeded. The AVON codes 1.0.0.140.x stay unnamed until the AVON document names them; they are listed under "Codes without a name" on the OBIS names page, where an admin can name them.
3. **Time-of-day zones.**
   - Read the activity calendar (class 20: the active and passive day profiles and season table) and the single action schedule (class 22: billing date) weekly.
   - Store the zone start times, so the billing page can show "TZ3 = 06:00-10:00".
   - Done (schema 15), coded against the simulator: a `tariff` job (schedule `tariff-weekly`, every 7 days at 02:00, and once when a meter is added) reads both objects attribute by attribute into `meter_tariff`. The Overview tab shows today's zones as a 24-hour bar with a table, the season / week / day tables, the billing date and any passive calendar waiting to take over. Billing zone values carry their hours when every day profile agrees. A changed active calendar or billing time is a `tariff_changed` event, a passive calendar due later a `tariff_pending` event. Live 2026-12-06 (PR #34). The AVON calendar numbers zones by position, not by script selector (selectors 3..6, 255 while TZ1..TZ6 fill up): schema 16 adds a per-model `tod_zones` setting (PR #35).
4. **Fix cumulative MD scaling** if step 0 shows ×10 is wrong: a per-model scaler override in `model_objects`.
5. **Choose read frequency per meter group.** Today: instantaneous every 4 h, profiles daily, events every 6 h, which suits 50k meters. Add a "fast" group (instantaneous every 15 min, block load every 30 min) only for meters that need near-live values. The schedules table already supports this per group.

Not planned:
- Associations, SAP and HDLC setup objects (only needed for configuring a meter).
- The last-event-code registers 0.0.96.11.x (the event logs already hold them).
- Writing to the meter (setting the clock needs a higher-level password).
