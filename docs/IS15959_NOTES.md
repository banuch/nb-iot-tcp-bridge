# IS 15959 study notes

Source: `docs/IS 15959  2011.pdf` (76 pp, scanned), `IS 15959 (Part 2) 2016` (33 pp), `(Part 3) 2017` (25 pp).
Read page-by-page from rendered images (no text layer). Working notes — summarised at the end.

## IS 15959:2011 — Data exchange for electricity meter reading, tariff and load control — Companion specification

(Reaffirmed 2016.) Companion to IS/IEC 62056 parts 21, 42, 46, 47, 53, 61, 62 (DLMS/COSEM).
Based on Blue Book 9th ed (2009), Green Book 7th ed (2009). CEA + CPRI drove the parameter list.

### Scope / architecture (cl. 1-4)
- Defines: which COSEM ICs/instances/attributes/methods, event + status tables, DLMS services, media, stacks;
  HHU (MRI) local exchange + remote exchange with HOST; India-specific codes in Annex A.
- Out of scope: HOST connectivity, modem, secret key values/distribution.
- Meter ports: P1 = RS232/RS485 electrical (remote via DCE modem / DC), P2 = optical (IEC 62056-21 hardware, HHU).
  Both: 3-layer connection-oriented COSEM/HDLC profile, default 9600 baud, 1-byte and 4-byte addressing.
  Optical port: direct HDLC only (no mode-E negotiation).
- Only one association open at a time required. Optical has priority: optical connect drops electrical with DM;
  electrical attempts during optical use get DM ("meter busy").

### Logical structure (cl. 5)
- One physical device, one logical device = management LD, SAP 1. Lower HDLC (physical) address default **256**,
  real address programmed at install.
- **LN referencing only**; SN not required.
- Three associations (Table 3):

| | Public Client (PC) | Meter Reader (MR) | Utility Settings (US) |
|---|---|---|---|
| SAP (client, server) | (16,1) | (32,1) | (48,1) |
| Basic security context | LN no ciphering | LN no ciphering | LN no ciphering |
| Advanced security context | n/a | LN-ciphered | LN-ciphered |
| Authentication | Lowest (none) | LLS (password) | HLS |
| Services | Get, Get-block, selective access, Set, Action, block Set | same | same |
| Association object OBIS | 0.0.40.0.1.255 | 0.0.40.0.2.255 | 0.0.40.0.3.255 |

- Mandatory objects (Table 2): Logical device name 0.0.42.0.0.255 IC1 octet-string <=16, first 3 chars = FLAG
  manufacturer ID; Current association 0.0.40.0.0.255 IC15.
- PC must include: real-time clock, meter serial number.
- MR: profile objects for bulk collection (Annex C,D,E,F,G) + simple objects for instantaneous ad-hoc; ad-hoc access to profiles.
- US: everything MR has + tariff/config objects (cl. 9).
- Object lists/access rights identical on P1 and P2.
- Attribute_0 (conformance bit 10) not required. Unsupported attribute = absent from list or present with no access.
- Country-specific OBIS: **a.b.94.91.e.f** (C=94 country specific, D=91 India).

### Security (cl. 7)
- Basic security: no encryption/authentication in data phase; only LLS/HLS at sign-on. Mandatory for all.
- Advanced: ciphered PDUs, discretionary; per NIST SP 800-38D (AES-GCM).
- Security setup IC64 v0: OBIS 0.b.43.0.e.255; E=1 MR, E=2 US. Only for advanced security.
- Association LN IC15 **version 1** (adds attr 9 security_setup_reference); v1 not required for basic security.
- LLS: password. MR's LLS_secret (attr 7 of 0.0.40.0.2.255) writeable only via US association.
- HLS: 4-pass challenge, AES-128 (FIPS 197). US HLS secret changed via method 2 (change_HLS_secret) of 0.0.40.0.3.255.

### Events (cl. 8)
- Event code object IC1, 0.b.96.11.e.255, value long-unsigned (16-bit) = id of most recent event (Annex G tables).
- 7 categories (E): 0 voltage, 1 current, 2 power failure, 3 transaction, 4 other, 5 non-rollover, 6 control (connect/disconnect; only if remote load control).
- Event log IC7 profile generic 0.b.99.98.e.255, capture objects per Annex G (event code, timestamp, V/I/energy snapshot...).

### TOU (cl. 9)
- Activity calendar IC20 0.b.13.0.0.255. Tariffication script table IC9 0.b.10.0.100.255.
- Register Activation (IC6) NOT required. Script ids 1-16 = activate tariff rate registers 1-16 (TZ1..);
  17-32 = MD tariffs 1-16. Scripts point to a dummy OBIS/attr — the id itself carries the meaning.
- Update calendar by writing **passive** attributes, then write activation date -> all switch together.
- Special days table not used.

### Billing (cl. 10-11)
- Billing profile IC7 **1.0.98.1.0.255** (each entry = one billing period). Single action schedule IC22
  0.b.15.0.0.255 (MDI reset/end of billing dates) -> billing script table IC9 0.b.10.0.1.255 -> capture on 1.0.98.1.0.255.
- Historic data via profile generic only (not VZ/F-group historic values).
- Billing period counter IC1 0.b.0.1.0.255 double-long-unsigned, cumulative since install.
- Available billing periods IC1 0.b.0.1.1.255 unsigned.
- Selective access: **by range** required for block load profile + daily load profile (restricting object = clock
  IC8 attr 2); **by entry** required for billing profile + event logs. Column filtering not required.
- Config change in capture objects -> IEC 62056-62 5.6 (buffer cleared).

### Comms (cl. 12-14)
- Minimum: 3-layer serial CO profile (COSEM / LLC / HDLC); can be tunneled over PSTN/GSM/GPRS/Radio/Zigbee.
- IEC HDLC setup IC23 0.b.22.0.0.255. Disconnect control IC70 0.b.96.3.10.255 (only if remote connect/disconnect).

### Annex A/B — meter categories
- **Cat A**: substation feeders / DT centres — energy accounting & audit (Annex C).
- **Cat B**: boundary / bank / ring / ABT (import+export) (Annex D).
- **Cat C**: HV (VT/CT) and LV (CT) consumers, import only; use Cat B if export (Annex E).
- Parameter classes: instantaneous, block load profile, daily profile, billing, name plate, programmable, events.
- Block load: capture 15 or 30 min (Cat B: 15 min fixed); averages stored at end of block, energies = consumption
  in block. Retain 22 days @15min / 45 days @30min, assuming 5 parameters.
  **Days with full power-down are not stored nor zero-padded**; if powered at all that day, the whole 24 h is stored.
- Billing: last **6** cycles stored + current cycle readable on demand.
- Events: occurrence and restoration are separate events; total storage **200** events across compartments.

### Common profile-object pattern
- Instantaneous snapshot profile 1.0.94.91.0.255 (IC7, attr 2 of each object copied on HOST request).
- Scaler profiles (IC7, single entry, capture attr 3 scaler_unit):
  1.0.94.91.3.255 instantaneous, 1.0.94.91.4.255 block load, 1.0.94.91.5.255 daily load, 1.0.94.91.6.255 billing.
  IC1 objects without scaler excluded.
- Block load profile 1.0.99.1.0.255; capture period set by 1.0.0.8.4.255 (recording interval 1, seconds).
- Daily load profile 1.0.99.2.0.255; capture period 1.0.0.8.5.255 (fixed 24 h); logged at midnight.
- Access (typical): PC = clock read only (+serial no.), MR = read all, US = read all + write clock/programmables.

### Annex C Cat A instantaneous (Table 22) — also basis for Cat B/C
| Parameter | OBIS | IC |
|---|---|---|
| Clock | 0.0.1.0.0.255 | 8 |
| I R/Y/B | 1.0.31/51/71.7.0.255 | 3 |
| V RN/YN/BN | 1.0.32/52/72.7.0.255 | 3 |
| V RY / BY (3P3W, Y ref) | 1.0.32.7.0.255 / 1.0.52.7.0.255 | 3 |
| Signed PF R/Y/B | 1.0.33/53/73.7.0.255 | 3 |
| 3-phase PF | 1.0.13.7.0.255 | 3 |
| Frequency | 1.0.14.7.0.255 | 3 |
| Apparent power kVA | 1.0.9.7.0.255 | 3 |
| Signed active power kW (+fwd/-rev) | 1.0.1.7.0.255 | 3 |
| Signed reactive kvar (+lag/-lead) | 1.0.3.7.0.255 (Cat C: 1.0.37.7.0.255 in Table 27) | 3 |
| Cum kWh | 1.0.1.8.0.255 | 3 |
| Cum kvarh lag / lead | 1.0.5.8.0.255 / 1.0.8.8.0.255 | 3 |
| Cum kVAh | 1.0.9.8.0.255 | 3 |
| Number of power failures | 0.0.96.7.0.255 | 1 |
| Cum power-failure duration | 0.0.94.91.8.255 | 3 |
| Cum tamper count | 0.0.94.91.0.255 | 1 |
| Cum billing count | 0.0.0.1.0.255 | 1 |
| Cum programming count | 0.0.96.2.0.255 | 1 |
| Billing date | 0.0.0.1.2.255 | 3 (Cat C note: data type as clock attr 2) |
| MD kW / kVA | 1.0.1.6.0.255 / 1.0.9.6.0.255 | 4 |
Signed PF: + lag, - lead.

Cat A block load (Table 23, IC/attr 3/2): clock, I R/Y/B (**note: I_R printed as 1.0.31.87 — typo for 31.27**),
V (x.27 = avg), block kWh 1.0.1.29, kvarh lag 1.0.5.29, lead 1.0.8.29, kVAh 1.0.9.29.
3P4W captures (i)-(vii)+(x)-(xiii); 3P3W (i)-(iv)+(viii)-(xiii).

### Annex D Cat B
- Instantaneous (Table 24): like Cat A but kW sign = +import/-export; cum kWh import 1.0.1.8.0, export 1.0.2.8.0,
  kVAh import 1.0.9.8.0, export 1.0.10.8.0; no MD.
- Block load (Table 25, 15 min, 22 days): clock, freq 1.0.14.27, V RN/YN/BN x.27, active import 1.0.1.29,
  **net active 1.0.16.29** (ABT), active export 1.0.2.29, kvarh Q1..Q4 1.0.5/6/7/8.29.
- Daily load (Table 26, midnight, 22 days): clock, kWh imp/exp 1.0.1/2.8.0, kVAh while kW import/export 1.0.9/10.8.0,
  **reactive energy high (V>103%) 1.0.94.91.1.255, low (V<97%) 1.0.94.91.2.255** (ABT), kvarh Q1..Q4 1.0.5..8.8.0.

### Annex E Cat C (HV/LV CT consumers)
- Instantaneous Table 27 (same as Cat A list; reactive power 1.0.37.7.0.255? printed; energies listed as 3/2).
- Block load Table 28 = same as Cat A Table 23.
- Billing profile Table 29 (1.0.98.1.0.255, 6 cycles): billing date 0.0.0.1.2.255, system PF for billing period
  1.0.13.0.0.255, kWh 1.0.1.8.0 + TZ1..TZ8 1.0.1.8.1..8, kvarh lag 1.0.5.8.0, lead 1.0.8.8.0, kVAh 1.0.9.8.0 + TZ1..8,
  MD kW 1.0.1.6.0 + TZ1..8, MD kVA 1.0.9.6.0 + TZ1..8 (IC4 attrs 2 value and 5 capture time).
  Capture period 0 — billing driven by billing dates (cl. 10, Table 31). Current cycle readable on demand
  in addition to last 6 entries.

### Annex F general purpose
- Name plate (Table 30, IC1): serial 0.0.96.1.0.255, manufacturer 0.0.96.1.1.255, firmware 1.0.0.2.0.255,
  meter type 0.0.94.91.9.255 (0=3P3W, 1=3P4W), internal CT ratio 1.0.0.4.2.255, VT ratio 1.0.0.4.3.255,
  year of manufacture 0.0.96.1.4.255. PC: serial only; MR/US read.
- Programmable (Table 31): clock 0.0.1.0.0.255 IC8, demand integration period 1.0.0.8.0.255 IC1 (s),
  profile capture period 1.0.0.8.4.255 IC1 (s), single-action schedule billing dates 0.0.15.0.0.255 IC22,
  activity calendar 0.0.13.0.0.255 IC20. PC: clock only; MR read; US read/write. Any write increments programming count.

### Annex G events (2011 IDs)
- Voltage (T32): 1/2 R VT missing occ/rest, 3/4 Y, 5/6 B, 7/8 over-voltage, 9/10 low voltage, 11/12 V unbalance.
- Current (T33): 51-56 R/Y/B CT reverse occ/rest, 57-62 R/Y/B CT open, 63/64 I unbalance, 65/66 CT bypass, 67/68 over-current.
- Power (T34): 101/102 3-phase power failure (no capture parameters).
- Transaction (T35): 151 RTC, 152 demand integration period, 153 profile capture period, 154 billing dates SAS,
  155 activity calendar.
- Others (T36): 201/202 magnet, 203/204 neutral disturbance HF & DC, 205/206 very low PF.
- Non-rollover (T37): 251 meter cover opening (occurrence only).
- Each tamper event increments cumulative tamper count.

### Annex G capture parameters (Table 39) + Annex H-N
- Event capture: clock 0.0.1.0.0.255, event code 0.0.96.11.0.255, I R/Y/B x.7, V RN/YN/BN (3P4W) or RY/BY (3P3W) x.7,
  PF R/Y/B 1.0.33/53/73.7, cum kWh 1.0.1.8.0. Event scaler profile **1.0.94.91.7.255**.
- Control events (T38): 301 load disconnected, 302 load connected (no capture params).
- Annex J (HHU): HHU uses MR association only; acts as DLMS server to BCS, one logical device per meter.
- Annex K conformance: DLMS UA CTT + CPRI (or accredited lab) for IS 15959 specifics.
- Annex L: selective access by entry = {from_entry, to_entry, from_value(col), to_value(col)} (1-based; 0 = all);
  by range = {restricting object (8, 0.0.1.0.0.255, attr 2, data_index 0), from datetime, to datetime, selected_values[] (empty = all cols)}.

## Amendment 1 (July 2014) to IS 15959:2011
- Current association OBIS = 0.0.40.0.e.255 with e=1 PC, 2 MR, 3 US (fixes Table 2).
- **RS485 physical address**: object 0.0.22.0.0.255 IC23; change effective after current association ends; 1-byte addressing.
  Added to programmable table as Sl (vi) and as transaction event **156 RS485 device address** (MR & US).
- Table 3 services: PC = Get; MR = Get, Set, Get-block, selective access; US = Get, Set, Action, Get & Set block, selective access.
- Category C extended to **3-phase 4-wire whole-current/direct-connected** meters.
- Sliding-window MD: sub-interval = 1/3 of demand integration period.
- Notes added: default billing date = **1st of month 00:00**; I_Y and Y-phase PF n/a for 3P3W; RTC format hh:mm:ss
  (profiles hh:mm); signed PF verified at 0.5 lag/0.8 lead; MD (xxviii, xxix) attr 2+5 in instantaneous profile,
  attr 3 in scaler profile; signed kW reverse not mandatory; Cat C reactive power fixed to 1.0.3.7.0.255 (was 9 -> 3).
- Cat A block load I_R fixed to 1.0.31.27.0.255. Cat B block-load V fields = VRN/VRY etc (3P4W or 3P3W).
- Cat C E-4.2 access: MR read, US read (typo fix).
- Billing profile: billing date = current date/time; year of manufacture mandatory, format yyyy.
- Events: **only occurrence counted as an event** for tamper count; power/transaction/non-rollover/control events
  capture just date-time + event ID. Neutral disturbance renamed "HF or DC or alternate method".
- Programmable params iv/v (billing SAS, activity calendar) only for Cat C.
- Annex K: compliance test lists Tables 40 (Cat A), 41 (Cat B), 42 (Cat C).

## Amendment 2 (March 2015) — Category **C3 = single-phase whole-current consumer** meter (Annex E-6)
- Tables 43 instantaneous, 44 block load, 45 daily load, 46 billing, 47 name plate, 48 programmable, 49-54 events.
- Instantaneous access: PC clock only, MR read, US read. Snapshot 1.0.94.91.0.255, scaler 1.0.94.91.3.255.
- C3 block load (T44, 1.0.99.1.0.255, default **1800 s**, keep **35 days**, max 4 params): clock, avg voltage
  1.0.12.27.0.255, block kWh 1.0.1.29.0.255, block kVAh 1.0.9.29.0.255. **Timestamp = end of interval**
  (first entry 00:15/00:30, last entry 00:00 next day). Same note added to 3-phase Tables 23/25/28.
- C3 instantaneous (T43): clock, voltage 1.0.12.7.0, phase current 1.0.11.7.0, **neutral current 1.0.91.7.0**,
  signed PF 1.0.13.7.0, freq 1.0.14.7.0, kVA 1.0.9.7.0, kW 1.0.1.7.0, kWh 1.0.1.8.0, kVAh 1.0.9.8.0, MD kW 1.0.1.6.0 (4/2,5),
  MD kVA 1.0.9.6.0 (4/2,5), **cum power ON duration (min) 0.0.94.91.14.255**, tamper count 0.0.94.91.0.255,
  billing count 0.0.0.1.0.255, programming count 0.0.96.2.0.255.
- C3 daily load (T45, midnight, same retention as block): clock, kWh 1.0.1.8.0, kVAh 1.0.9.8.0.
- C3 billing (T46, 1.0.98.1.0.255, 6 cycles): billing date 0.0.0.1.2.255, avg PF 1.0.13.0.0.255, kWh + **TZ1-TZ4**
  1.0.1.8.1..4, kVAh + TZ1-4 1.0.9.8.1..4, MD kW 1.0.1.6.0, MD kVA 1.0.9.6.0 (4/2,5), **total power ON duration (min)
  0.0.94.91.13.255**. Billing scaler 1.0.94.91.6.255.
- **Name plate modelled as profile generic 0.0.94.91.10.255 (IC7, attr 2)**. C3 name plate (T47): serial, manufacturer,
  firmware 1.0.0.2.0.255, meter type 0.0.94.91.9.255 (**5 = 1P-2W**), **category 0.0.94.91.11.255** (e.g. "C3"),
  **current rating 0.0.94.91.12.255** ("Ib-Imax"), year of manufacture 0.0.96.1.4.255 (yyyy).
- C3 programmable (T48): clock, demand integration period 1.0.0.8.0.255 (**default 1800 s, programmable 900**),
  profile capture period 1.0.0.8.4.255 (default 1800, programmable 900/3600), SAS billing dates 0.0.15.0.0.255,
  activity calendar 0.0.13.0.0.255. **Changing TOD zones closes the running billing cycle and starts a new one.**
  All days same day profile for 1-phase.
- C3 events: E=0..4 categories (0.0.96.11.e / 0.0.99.98.e); storage **20 power on/off + max 50 each other**.
  - Current (T49): **69/70 earth loading**.
  - Power (T50): 101/102 power failure (date+code only).
  - Transaction (T51): 151-155.
  - Others (T52): 201/202 magnet, 203/204 **DC injection / neutral disturbance HF**, **207/208 single wire operation (neutral missing)** (date+code only).
  - Non-rollover (T53): 251 cover open.
  - Capture (T54): clock, event code, **current 1.0.94.91.14.255** (instantaneous current used for energy),
    voltage 1.0.12.7.0, PF 1.0.13.7.0, kWh 1.0.1.8.0. Event scaler 1.0.94.91.7.255. Time HH:MM.
- Test list Table 55 for C3.
- 3-phase changes in Amd 2: **Cat A is subset of Cat C** (Cat C compliant => Cat A compliant); Table 29 billing also for Cat A;
  Cat B billing = Table 56. Cat C instantaneous adds MD kW/kVA (4, attrs 2+5). Billing table adds
  **total power ON duration 0.0.94.91.13.255 IC3**. Cat B daily profile -> Table 57.
- Name plate (3-phase T30) adds **category 0.0.94.91.11.255** and **current rating 0.0.94.91.12.255**; meter type values:
  0 = 3P-3W HT CT/PT, 1 = 3P-4W (legacy), 2 = 3P-4W HT PT/CT, 3 = 3P-4W LT CT, 4 = 3P-4W whole current.
  Category: C1 = HT PT/CT & LT CT consumer, C2 = 3P4W whole current/direct, A = category A.
- Programmable: demand integration period n/a for Cat B; billing SAS applicable to Cat B too.
- Cat B billing profile (T56, 1.0.98.1.0.255): billing date, kWh imp/exp 1.0.1/2.8.0, kVAh imp/exp 1.0.9/10.8.0,
  kvarh Q1..Q4 1.0.5..8.8.0, billing power ON duration 0.0.94.91.13.255. Cat B daily (T57): clock, kWh, kVAh.

## Amendment 3 (Jan 2016) — renamed **IS 15959 (Part 1):2011 Static Energy Meter**; Part 2 = smart meters
- MR association may Set only on meters with RS485 (to program device address).
- Server categories: **C1** = HT PT/CT + LT CT consumer, **C2** = 3P4W whole current, **C3** = 1-phase whole current, A, B.
- 0.0.94.91.13.255 renamed "Billing power ON duration in minutes (during billing period)".
- Event capture event code = 0.0.96.11.e.255 (e = category). C3 event categories e = 1..5 (not 0..4).
- RTC hh:mm:ss in instantaneous; hh:mm in profiles/billing/events.

## Amendment 4 (Apr 2017)
- Current rating OBIS fixed to **0.0.94.91.12.255** (Amd 3 typo 11).
- C3 meter needs only **one port (P2 optical)**; other categories need P1 + P2.
- C3 minimum mandatory params: instantaneous (T43) i,ii,iii,iv,v,vi,viii,ix,xi,xiii,xiv,xv,xvi; block load (T44) i,iii
  (clock + block kWh); daily (T45) i,ii; billing (T46) i,iii,xiii,xv. Rest optional.

## Amendment 5 (Jan 2021)
- RTC default **24 h** format. All categories need at least P2 port. Simultaneous op test only if P1+P2.
- Security setup OBIS: MR = 0.b.43.0.**2**.255, US = 0.b.43.0.**3**.255 (aligned to association e).
- **HLS authentication mechanism id 2** (HLS with manufacturer-specific? — id 2 = HLS) must be implemented.
- Billing counter = cumulative since manufacturing.
- **11.3.6 Null data / compact-array** in profiles allowed (e.g. timestamp derivable from previous + period) —
  optional, mutually agreed between manufacturer and MRS implementer.
- **Changing block-load capture period clears earlier load survey data**; new period data from that day's first entry.
- Tables 22/24/27 consolidated (all IC3/attr 2 etc.). Powered with voltage only -> PFs stored as UPF (1.0).
- Name plate: firmware/meter type not mandatory on face plate; CT/VT ratio fixed 1 for whole-current.
- Activity calendar time format HH:MM with MM aligned to demand integration period.
- On activation of new TOD zones, running billing cycle is closed and a new one starts.
- Daily load profile capture period statically fixed 24 h (no 1.0.0.8.5.255 reference).

## Amendment 6 (Oct 2025)
- Editorial: "DLMS/COSEM" -> "IS/IEC 62056" everywhere; Blue/Green/Yellow/White book refs deleted.
- Event code E group 0..9 (up to 10 categories).
- Annex K: conformance by any validated verification tool + accredited lab; technical guide under development.

---------------------------------------------------------------------------------------------------
## IS 15959 (Part 2):2016 — Smart Meter (reaffirmed 2021)
For a.c. static **direct-connected smart meters class 1 & 2 per IS 16444:2015** (CEA June 2013 functional specs).
Refs: IEC 62056-5-3:2013, 62056-6-2:2013, Blue Book ed 12.
Features: associations, IHD, push, advanced security, comms profile, firmware upgrade, connect/disconnect, parameter lists.
Definitions: Import = grid->load (forward); Export = premises->grid (reverse); **Last Gasp** = notification on loss of
supply; **First Breath** = notification on supply restore.

### Associations (Table 2) — note smart meters use ciphered contexts
| | PC | MR | US | PUSH | Firmware Upgrade | IHD |
|---|---|---|---|---|---|---|
| SAP (client,server) | (16,1) | (32,1) | (48,1) | (64,1) | (80,1) | (96,1) |
| Basic security context | n/a | n/a | n/a | n/a | n/a | n/a |
| Advanced context | LN no ciphering | LN-ciphered (encrypted data) | LN-ciphered (auth+enc) | LN-ciphered (enc) | LN-ciphered (auth+enc) | LN-ciphered (enc) |
| Auth | lowest | LLS | HLS | n/a (pre-established) | HLS | LLS |
| Services | Get | Get, block, selective | Get, Set, Action, block Get/Set, selective, **Data notification**, general block transfer | Data notification, general block transfer | Get, Set, Action, Set-block | Get, Set, Get-block |
| Association OBIS | 0.0.40.0.1.255 | .2 | .3 | .4 | .5 | .6 |
| Security setup | n/a | 0.0.43.0.2.255 | 0.0.43.0.3.255 | 0.0.43.0.4.255 | 0.0.43.0.5.255 | 0.0.43.0.6.255 |
(i.e. **basic security not applicable** for smart meters — everything except PC is ciphered.)

### Push (cl. 6) — Push setup IC40, controlled by push script table IC9 **0.0.10.0.108.255** (5 scripts)
| Push | Setup OBIS | Script | Trigger |
|---|---|---|---|
| SM -> HES periodic data | 0.0.25.9.1.255 | 1 | SAS IC22 0.0.15.0.4.255 |
| HES -> IHD message | 0.0.25.9.2.255 | 2 | register monitor IC21 0.0.16.0.1.255 (monitors SMO1) |
| IHD -> HES message | 0.0.25.9.3.255 | 3 | register monitor IC21 0.0.16.0.2.255 (monitors SMO2) |
| SM -> IHD periodic | 0.0.25.9.4.255 | 4 | SAS IC22 0.0.15.1.4.255 |
| SM -> HES event | 0.0.25.9.5.255 | 5 | internal on event |
- Push setup attrs (Fig. 2): push_object_list, send_destination_and_method (TCP, destination IP, A-XDR),
  communication_window, randomisation_start_interval, number_of_retries, repeat_delay.
- Periodic push to HES (T4): **Device ID 0.0.96.1.2.255** (= 3-letter FLAG id + serial), push setup id (IC40 attr 1),
  clock, + up to **10 instantaneous params** chosen by buyer.
- SM->IHD (T7): clock, push setup id 0.0.25.9.3.255(sic), cum kWh import **from start of current billing period
  1.0.1.9.0.255**, + up to 5 params.
- **Event push** (T8): device ID, push setup id, clock, **Event Status Word ESW1 0.0.94.91.18.255** (IC1, 128 bits).
  Push sent on any change of a mapped event bit.
- ESW bit map (T10): 0 R V missing(1/2), 1 Y V missing(3/4), 2 B(5/6), 3 over-V(7/8), 4 low-V(9/10), 5 V unbalance(11/12),
  6-8 R/Y/B current reverse (51-56), 9 I unbalance(63/64), 10 CT bypass(65/66), 11 over-current(67/68), 12 very low PF(205/206);
  51 earth loading(69/70) [1-ph]; common: 81 magnet(201/202), 82 neutral disturbance(203/204), 83 cover open(251),
  84 load disconnect/connect(301/302), **85 last gasp (occ)**, **86 first breath (restoration)**, **87 billing counter
  increment (manual/MRI reset)**. Unused bits = 0. Odd id = occurrence, even = restoration.
- SMO (IC1 octet-string <=128 bytes): SMO1 0.0.96.13.1.255 HES->IHD, SMO2 0.0.96.13.2.255 IHD->HES.

### Advanced security (cl. 7)
- Context LN-with-ciphering at AA; security_policy (attr 2 of IC64) per association; security_suite 0 =
  **AES-GCM-128 + AES-128 key wrap**; associations are IC15 v1 with attr 9 security_setup_reference.
- **System title** (64 bit) = 3-char manufacturer FLAG code + 5-byte unique serial.
- Master key pre-installed per meter, HES keeps a record; never transmitted; utility changes it after install.

### Comms profile (cl. 8)
- **TCP-UDP/IP profile mandatory** for NAN/WAN/IHD (RF mesh 6LoWPAN, PLC, cellular). 3-layer HDLC only for optical port.
- Setup objects: IEC HDLC setup IC23 0.0.22.0.0.255, **TCP-UDP setup IC41 0.0.25.0.0.255**, **IPv6 setup IC48 0.0.25.7.0.255**.

### Firmware upgrade (cl. 9) — communication firmware only (per Part 2 2016)
- Image transfer IC18 **0.0.44.0.1.255** (IEC 62056-6-2 5.3.4.3); image_activate directly/broadcast or timed via
  SAS IC22 **0.0.15.0.2.255** -> script table IC9 **0.0.10.0.107.255** (single script = image_activate).

### Connect/disconnect (cl. 10): Disconnect control IC70 0.0.96.3.10.255 (remote + local, IS 16444 cl. 11).

### Categories: **D1** = 1-phase direct smart meter, **D2** = 3-phase direct smart meter.
Access common: PC clock only; MR read; US read (programmables R/W); **PUSH read only for identified objects**.

### D1 (1-phase) lists
- Instantaneous A1: clock, V 1.0.12.7, I 1.0.11.7, neutral I 1.0.91.7, signed PF 1.0.13.7, freq, kVA 1.0.9.7, kW 1.0.1.7,
  kWh imp 1.0.1.8.0, kVAh imp 1.0.9.8.0, MD kW/kVA (4/2,5), cum power ON 0.0.94.91.14.255, tamper/billing/programming
  counts, **kWh export 1.0.2.8.0, kVAh export 1.0.10.8.0** (only if bidirectional),
  **load limit function status 0.0.96.3.10.255 IC70 attr 2 (1=ON/connected, 0=OFF)**, **load limit value kW 0.0.17.0.0.255 IC71**.
- Block load A2 (1.0.99.1.0.255, keep **35 power-on days @1800 s**, min 4 params): clock, avg V 1.0.12.27, block kWh imp
  1.0.1.29, kVAh imp 1.0.9.29, kWh exp 1.0.2.29, kVAh exp 1.0.10.29. Timestamp = end of interval.
- Daily A3 (midnight): clock, kWh exp, kVAh exp, kWh imp, kVAh imp.
- Billing A4 (6 cycles): billing date, avg PF, kWh imp + TZ1-4, kVAh imp + TZ1-4, MD kW, MD kVA, billing power ON
  duration 0.0.94.91.13.255, kWh exp, kVAh exp.
- Events e=1..6 for D1; total storage 20 power on/off + max 50 other.
  - A5 current: 69/70 earth loading. A6 power: 101/102. A7 transaction: 151-155, **157 new firmware activated,
    158 load limit (kW) set, 159 load-limit function enabled, 160 disabled** (156 reserved for RS485 meters).
  - A8 others: 201/202 abnormal magnetic influence, 203/204 neutral disturbance, 207/208 single wire (neutral missing).
  - A9 non-rollover: 251 cover open. A10 control: 301 load switch disconnected, 302 connected (date+id only).
  - A11 capture: clock, event code 0.0.96.11.e.255, current 1.0.94.91.14.255, V 1.0.12.7, PF 1.0.13.7, kWh 1.0.1.8.0.
- Name plate A12 (profile 0.0.94.91.10.255): serial 0.0.96.1.0.255, **device ID 0.0.96.1.2.255**, manufacturer,
  firmware 1.0.0.2.0.255, meter type (**6 = 1-phase smart**), category ("D1"), current rating, year (yyyy).
- Programmable A13: clock, demand int period (1800 default/900), profile capture period (1800 default / 900 / 3600),
  billing SAS 0.0.15.0.0.255, activity calendar 0.0.13.0.0.255, **load limit kW 0.0.17.0.0.255 IC71**,
  **enable/disable load limit 0.0.96.3.10.255 IC70**, **image transfer 0.0.44.0.0.255 IC18** (note: 0.0.44.0.0 here vs
  0.0.44.0.1 in cl. 9 table 13).

### D2 (3-phase) lists
- Instantaneous A14: = Part 1 Cat A/C list (I/V/PF per phase, freq, kVA, kW, kvar 1.0.3.7), power-fail count 0.0.96.7.0,
  **cumulative power-OFF duration 0.0.94.91.8.255**, counters, billing date, kWh/kVAh import+export, MD kW/kVA,
  load limit status 0.0.96.3.10.255 (printed 0.0.96.31.0.255 in one row, typo), load limit value 0.0.17.0.0.255.
- Block load A15: clock, I R/Y/B x.27, V RN/YN/BN x.27, block kWh imp 1.0.1.29, kvarh lag 1.0.5.29, kvarh lead 1.0.8.29,
  kVAh imp 1.0.9.29, kWh exp 1.0.2.29, kVAh exp 1.0.10.29.
- Daily A16: clock, kWh imp/exp, kVAh imp/exp.
- Billing A17: billing date, system PF 1.0.13.0.0, kWh + TZ1-8, kVAh + TZ1-8, MD kW + TZ1-8, MD kVA + TZ1-8 (4/2,5),
  billing power ON duration, kWh exp, kVAh exp.
- Events (e = 0..6): A18 voltage 1-12 (R/Y/B **voltage missing**, over/low V, V unbalance), A19 current 51-56 reverse,
  63/64 unbalance, 65/66 bypass, 67/68 over-current, A20 power 101/102 (3-phase), ...
  A21 transaction 151-155, 157-160; A22 others 201/202 magnetic, 203/204 neutral disturbance, 205/206 low PF;
  A23 251 cover open; A24 301/302 load switch. A25 capture: clock, event code, I R/Y/B (I_R printed 1.0.3.7 typo for 31.7),
  V RN/YN/BN, PF R/Y/B, kWh imp 1.0.1.8.0, kWh exp 1.0.2.8.0. Event scaler 1.0.94.91.7.255.
- Name plate A26: meter type **7 = 3-phase smart**, category "D2". Programmable A27 same as A13 (minus image transfer).
- Testing: optical port conformance (Tables A28 D1 / A29 D2); communicability via NAN module + white box (Fig 4)
  or WAN module (Fig 5) with CTT / SM test software; functional tests A30 (association, read, profile, programming,
  event push, connect/disconnect, firmware upgrade) — optional by agreement.

## Part 2 Amendment 1 (April 2017) — important corrections
- "Last Gasp" spelling. IHD auth = not applicable. PUSH services add General protection, Get, Get-block; IHD adds
  Data notification + General protection; FW upgrade drops Set-block. Client may read push_object_list in PUSH association.
- **Push setup OBIS renumbered to 0.b.25.9.0.255 (b = 0..4)**:
  0.0.25.9.0.255 periodic SM->HES (trigger SAS 0.0.15.0.4.255), 0.1.25.9.0.255 HES->IHD, 0.2.25.9.0.255 IHD->HES,
  0.3.25.9.0.255 SM->IHD (trigger SAS **0.3.15.0.4.255**), **0.4.25.9.0.255 event push SM->HES**.
- Over-voltage (7/8), low-voltage (9/10), over-current (67/68) ESW bits moved to "common 1-phase & 3-phase".
- **ESW Filter (ESWF) 0.0.94.91.26.255** — 128-bit; MR read, US read/write; 1 = event supported/enabled for push.
- Association LN = IC15 **version 3** (not 1). MR, US, FW use **service-specific dedicated key ciphering**;
  PUSH & IHD use **general protection**.
- Global key change via security setup 0.0.43.0.e.255 (e=2,3,4,5): new global key wrapped with master key
  (AES key wrap), key_transfer in US association, active immediately; **one global key shared by MR, US, FW, PUSH**;
  IHD has its own factory-set global key. Utility manages global key (not master).
- Image transfer OBIS = **0.0.44.0.0.255**. Load limit value IC71 attr 3. D1 daily clock fixed 0.0.1.0.0.255.
  D1 block load adds **avg current 1.0.11.27.0.255**. Scaler profiles exclude IC1 objects.
- New transaction events: **161 LLS secret (MR) change, 162 HLS key (US) change, 163 HLS key (FW) change,
  164 global key change, 165 ESWF change, 166 MD reset**.
- New others: **209/210 plug-in communication module removal occ/rest, 211 config -> post-paid, 212 -> pre-paid,
  213 -> "forwarded only" mode, 214 -> "import and export" mode, 215/216 overload occ/rest**.
- D1 voltage table B1: 7/8 over-voltage, 9/10 low voltage. D1 current A5 = 51/52 current reverse (forwarded-only mode),
  67/68 over current, 69/70 earth loading. Event capture adds cum tamper count 0.0.94.91.0.255.
- D1 programmable A13 additions: **metering mode 0.0.94.96.19.255** (0 = forwarded only, 1 = net metering),
  **payment mode 0.0.94.96.20.255** (0 post-paid, 1 pre-paid), last token recharge amount 0.0.94.96.21.255,
  last token recharge time .22, total amount at last recharge .23, current balance amount .24, current balance time .25
  (prepayment done by HES; US R/W, MR & IHD read; times = 12-byte DLMS date-time), LLS secret 0.0.40.0.2.255 IC15,
  HLS key 0.0.40.0.e.255 (e=3,5), global key change 0.0.43.0.e.255 IC64 (execute), image activation SAS 0.0.15.0.2.255
  (set in FW assoc), ESWF 0.0.94.91.26.255, **MD reset = script table 0.0.10.0.1.255 IC9 method 1**.
- D2 instantaneous A14: load-limit status fixed 0.0.96.3.10.255; adds kvarh Q1..Q4 1.0.5/6/7/8.8.0.
- D2 block load: kvarh lag/lead (1.0.5.29/1.0.8.29) deleted. D2 billing A17 adds kvarh Q1..Q4 1.0.5..8.8.0.
  Event capture A25 I_R fixed 1.0.31.7.0.255; adds tamper count. D2 programmable A27 adds same list as D1
  (image transfer, metering/payment mode, prepay registers, LLS/HLS keys, global key change, image activation SAS,
  ESWF, MD reset 0.0.10.0.1.255 method 1); demand integration default 1800 s.
- Testing: PUSH/FW/IHD associations and prepay programmables not in data-verification test; meter tested in its
  configured metering mode; functional tests via white box + manufacturer SM software (no CTT).

## Part 2 Amendment 2 (May 2017): Association LN back to **IC15 version 1**; PUSH & IHD use **general global ciphering**
(not "general protection").
## Part 2 Amendment 3 (Oct 2025): editorial only ("DLMS" -> "IS/IEC 62056"; Blue Book ref removed).

---------------------------------------------------------------------------------------------------
## IS 15959 (Part 3):2017 — Smart Meter, transformer-operated kWh & kvarh, class 0.2S/0.5S/1.0S
For CT/PT smart meters per IS 16444 (Part 2):2017. **No connect/disconnect**. Clauses 2-9 (associations, IHD, push,
advanced security, IP profile, firmware upgrade) = same as Part 2.
Categories: **D3** = CT-operated HV/LV consumer (3P4W CT, 3P3W / 3P4W CT-PT); **D4** = CT-operated boundary/bank/ring/ABT.

### D3 (CT-operated HV/LV consumer)
- Instantaneous T1: clock, I R/Y/B, V RN|RY 1.0.32.7, V YN 1.0.52.7, V BN|BY 1.0.72.7 (note: 3P3W VBY at 72.7 here, vs
  52.7 in Part 1), PF R/Y/B, 3-ph PF, freq, kVA, signed kW, signed kvar 1.0.3.7, power-fail count, cum power-OFF
  duration 0.0.94.91.8.255, tamper/billing/programming counts, billing date, kWh imp/exp, **kvarh Q1..Q4 1.0.5..8.8.0**,
  kVAh imp/exp, MD kW/kVA (4/2,5). Quadrants per IS 14697 Annex F.
- Block load T2: clock, I R/Y/B x.27, V x.27, block kWh imp 1.0.1.29 / exp 1.0.2.29, kvarh Q1..Q4 1.0.5..8.29, kVAh imp
  1.0.9.29 / exp 1.0.10.29. Timestamp end of interval.
- Daily T3: clock, kWh imp/exp, kVAh imp/exp. Billing T4 = Part 2 A17 (TZ1-8 kWh/kVAh/MD) + kvarh Q1..Q4.
- Events e = 0..5: T5 voltage 1-12; T6 current 51-56 reverse, 63/64, 65/66, 67/68, **57-62 R/Y/B current open**;
  T7 power 101/102; T8 transaction 151-155, 157, **156 RS485 address**, 161-165, 166 **MDI reset**, **167 metering mode**,
  **169 image activation SAS**, **177 config -> forwarded only**, **178 config -> import-export**;
  T9 others 201/202, 203/204 (HF, DC or alternate), 205/206 low PF, 209/210 comm-module removal, 215/216 overload;
  T10 251 cover open. Capture T11: clock, event code, I R/Y/B, V, PF R/Y/B, kWh imp/exp, tamper count.
- Name plate T12: meter type **8 = 3P4W LTCT smart, 9 = 3P3W HTCT smart, 10 = 3P4W HTCT smart**; category "D3".
- Programmable T13: clock, demand int period (1800 / 900), profile capture (1800 default, 900 or 1800), billing SAS,
  activity calendar, **RS485 device address 0.0.22.0.0.255 IC23**, image transfer 0.0.44.0.0.255 (execute, FW assoc),
  metering mode 0.0.94.96.19.255 (0 forwarded only, 1 import & export; write-only in US), LLS secret, HLS key
  (execute US), global key change (execute US), image activation SAS 0.0.15.2.255 (set in FW), ESWF (R/W FW, R US),
  MD reset 0.0.10.0.1.255 method 1 (execute in US).

### D4 (CT-operated boundary/bank/ring/ABT)
- Instantaneous T14 = D3 list; MD labelled import. **Demand integration period fixed 15 min** for interface meters.
- D4 block load T15 (15 min fixed, 22 days): clock, **freq 1.0.14.27**, I R/Y/B x.27, V x.27, kWh imp 1.0.1.29, exp 1.0.2.29,
  **net 1.0.16.29**, kvarh Q1..Q4 x.29, kVAh imp/exp. Daily T16: clock, kWh imp/exp, kVAh imp/exp, **reactive energy high
  (V>103%) 1.0.94.91.1.255 / low (V<97%) 1.0.94.91.2.255** (ABT), kvarh Q1..Q4.
- Billing T17: billing date, kWh/kVAh imp/exp, kvarh Q1..Q4, billing power ON, MD kW/kVA import, system PF (no TOD split).
- Events: T18 voltage 1-12, T19 current (51-56, 63-68, 57-62), T20 101/102, T21 transaction 151, 154, 155, 157, 156, 161-166,
  169 (no 152/153: periods fixed), T22 others 201-206, 209/210, 215/216, T23 251. Capture T24 = D3 T11.
- Name plate T25: meter type 9 = 3P3W HTCT, 10 = 3P4W HTCT; category "D4". Programmable T26 = D3 minus demand/profile
  periods and metering mode.
- Tests: T27 (D3), T28 (D4) conformance on optical port; T29 functional (no connect/disconnect).
## Part 3 Amendment 1 (Oct 2025): editorial only.

===================================================================================================
## Cross-reference: event ID master list (all parts)
| ID | Meaning | Source |
|---|---|---|
| 1-6 | R/Y/B VT link missing / voltage missing occ/rest | P1 T32, P2 A18, P3 T5 |
| 7/8 | Over-voltage | all |
| 9/10 | Low voltage | all |
| 11/12 | Voltage unbalance | 3-ph |
| 51-56 | R/Y/B CT/current reverse | 3-ph; 51/52 1-ph forwarded-only |
| 57-62 | R/Y/B CT open | P1, P3 |
| 63/64 | Current unbalance | 3-ph |
| 65/66 | CT bypass | 3-ph |
| 67/68 | Over current | all (1-ph from P2 Amd1) |
| 69/70 | Earth loading | 1-ph |
| 101/102 | Power failure | all |
| 151 | RTC set | all |
| 152 | Demand integration period | |
| 153 | Profile capture period | |
| 154 | Billing dates (SAS) | |
| 155 | Activity calendar / TOD zones | |
| 156 | RS485 device address | P1 Amd1, P3 |
| 157 | New firmware activated | P2, P3 |
| 158 | Load limit (kW) set | P2 |
| 159/160 | Load limit function enabled/disabled | P2 |
| 161 | LLS secret (MR) change | P2 Amd1, P3 |
| 162 | HLS key (US) change | |
| 163 | HLS key (FW) change | |
| 164 | Global key change | |
| 165 | ESWF change | |
| **166** | **MD reset (MDI reset)** | P2 Amd1, P3 |
| 167 | Metering mode | P3 |
| 169 | Image activation SAS | P3 |
| 177/178 | Config -> forwarded only / import-export | P3 |
| 201/202 | Magnet / abnormal magnetic influence | all |
| 203/204 | Neutral disturbance HF/DC (1-ph: DC injection) | all |
| 205/206 | (Very) low PF | 3-ph |
| 207/208 | Single wire operation (neutral missing) | 1-ph |
| 209/210 | Plug-in comm module removal | P2 Amd1, P3 |
| 211/212 | Config -> post-paid / pre-paid | P2 Amd1 |
| 213/214 | Config -> forwarded only / import-export | P2 Amd1 |
| 215/216 | Overload | P2 Amd1, P3 |
| 251 | Meter cover opening (occurrence only) | all |
| 301/302 | Load disconnected / connected | control |

## Cross-reference: India-specific OBIS (x.x.94.91.x / 94.96.x)
| OBIS | Meaning |
|---|---|
| 0.0.94.91.0.255 | Cumulative tamper count (IC1) |
| 1.0.94.91.0.255 | Instantaneous snapshot profile (IC7) |
| 1.0.94.91.1.255 / .2.255 | Reactive energy high (V>103%) / low (V<97%) (ABT) |
| 1.0.94.91.3.255 | Scaler profile — instantaneous |
| 1.0.94.91.4.255 | Scaler profile — block load |
| 1.0.94.91.5.255 | Scaler profile — daily load |
| 1.0.94.91.6.255 | Scaler profile — billing |
| 1.0.94.91.7.255 | Scaler profile — events |
| 0.0.94.91.8.255 | Cumulative power-failure (power-OFF) duration, min (IC3) |
| 0.0.94.91.9.255 | Meter type (0..10, see above) |
| 0.0.94.91.10.255 | Name plate profile (IC7) |
| 0.0.94.91.11.255 | Category (A, B, C1, C2, C3, D1..D4) |
| 0.0.94.91.12.255 | Current rating "Ib-Imax A" |
| 0.0.94.91.13.255 | Billing power ON duration in period, min (IC3) |
| 0.0.94.91.14.255 | Cumulative power ON duration, min (1-ph instantaneous) |
| 1.0.94.91.14.255 | Current used for energy (1-ph event capture) |
| 0.0.94.91.18.255 | Event Status Word ESW1 (128 bit) |
| 0.0.94.91.26.255 | ESW filter (ESWF) |
| 0.0.94.96.19..25.255 | Metering mode, payment mode, last recharge amt/time, total at recharge, balance amt/time |
| 0.0.96.1.2.255 | Device ID (FLAG + serial) |
| 0.0.96.13.1/2.255 | SMO1 / SMO2 (IHD messages) |
| 0.0.10.0.1.255 | MD reset script table (method 1) / billing script |
| 0.0.10.0.100.255 | Tariffication script table |
| 0.0.10.0.107.255 / 108.255 | Image activation script / push script table |
| 0.0.15.0.0.255 | Billing dates SAS |
| 0.0.15.0.2.255 | Image activation SAS |
| 0.0.15.0.4.255 | Periodic push SAS |
| 0.b.25.9.0.255 | Push setups b=0..4 |

===================================================================================================
## How this maps to our HES (checked against server/hes/schema.sql, 2026-12-09)
- **Event 166 = "MD reset" is confirmed by the standard** (Part 2 Amd 1 Table A7/A21, Part 3 T8 "MDI reset").
  Our label is right.
- Event codes in the standard that `event_codes` does not name yet: 69/70 earth loading, 156 RS485 address,
  163 HLS key (FW), 164 global key, 165 ESWF, 167 metering mode, 169 image activation SAS, 177/178 config mode,
  207/208 single-wire (neutral missing), 209/210 comm-module removal, 211-214 config changes, 215/216 overload.
- 0.0.96.1.2.255 is named "Device type" in our obis_names; the standard calls it **Device ID** (FLAG id + serial).
- AVON-3P is a Part 1 three-phase meter (event logs e=0..5 present, control log 6 absent — matches cl. 8 note:
  log 6 only with remote connect/disconnect). Our MR association (client 32, LLS) matches Table 3.
- Block-load timestamps mark the **end** of the interval (00:15 ... 00:00 next day) — relevant when charting.
- Billing profile holds the last 6 closed cycles; the current cycle is read on demand. A TOD-zone change closes
  the running billing cycle early (Amd 5) — explains an extra billing row after reprogramming.
- Changing the block-load capture period clears the meter's load survey (Amd 5) — never change it casually.
- Smart-meter parts (2 & 3) need TCP/UDP-IP, push (event push via ESW), ciphered associations (AES-GCM-128 with a
  global key wrapped by the master key), firmware upgrade via image transfer — none needed for AVON over the bridge,
  but they are what a 50k-meter HES would have to speak (see hes-scale-plan).
