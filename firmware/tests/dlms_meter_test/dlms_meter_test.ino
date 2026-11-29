// =====================================================================
//  DLMS Meter RS-232 Test - ESP32-S3 AMR board (bridge test step 2 + 3)
//
//  Talks raw HDLC/DLMS to the meter (no Gurux library) so the meter side
//  of the transparent TCP bridge can be checked on its own.
//
//  Meter port (same as client/firmware/firmware.ino):
//    UART1  RX = GPIO5, TX = GPIO4, 9600 8N1
//    DTR    = GPIO6, LOW = asserted (MAX3232 inverts), held LOW while linked
//    HDLC   client 0x20 (byte 0x41), server logical 1 (byte 0x03), LLS
//
//  Board: ESP32S3 Dev Module, USB CDC On Boot = Enabled
//    arduino-cli compile --fqbn "esp32:esp32:esp32s3:CDCOnBoot=cdc,FlashSize=16M" -u -p COM22 firmware/tests/dlms_meter_test
//    or: firmware\build.bat tests\dlms_meter_test COM22
//
//  Serial monitor 115200, line ending "Newline". Commands:
//    1  full read: SNRM -> AARQ (LLS) -> GET registers -> DISC
//    2  link test: SNRM -> UA -> DISC only
//    3  raw hex: type a full frame in hex (7E ... 7E), reply printed
//    4  loopback test (short RS-232 pins 2-3 on the meter connector)
//    p  set LLS password (current is shown in help)
//    t  toggle frame hex trace
//    b  USB transparent bridge: USB <-> meter, raw bytes, until reset.
//       Close the monitor, then point Gurux Director (or the DLMS worker)
//       at this COM port, 9600 8N1, HDLC, client 32, server 1.
//    h  help
// =====================================================================

#include <Arduino.h>

// ---------------- Pins / link settings -------------------------------
#define METER_RX_PIN   5
#define METER_TX_PIN   4
#define METER_DTR_PIN  6
#define DTR_ACTIVE     LOW
#define DTR_WAKE_MS    100
#define METER_BAUD     9600

#define CLIENT_ADDR    0x41   // (0x20 << 1) | 1
#define SERVER_ADDR    0x03   // (logical 1 << 1) | 1

#define FRAME_TIMEOUT_MS 3000
#define BRIDGE_SILENCE_MS 200  // same rule as the EC200U bridge

HardwareSerial Meter(1);

struct Reg { const char *name; uint16_t cls; uint8_t obis[6]; };

String  password = "Hello";  // accepted by the Avon test meter (S/N 9120944)
bool    trace    = true;
uint8_t sendSeq  = 0, recvSeq = 0;

// ---------------- Hex helpers ----------------------------------------
void printHex(const char *tag, const uint8_t *d, size_t n) {
  Serial.printf("%s (%u): ", tag, (unsigned)n);
  for (size_t i = 0; i < n; i++) Serial.printf("%02X ", d[i]);
  Serial.println();
}

int parseHex(const String &s, uint8_t *out, int max) {
  int n = 0, nib = -1;
  for (size_t i = 0; i < s.length() && n < max; i++) {
    char c = s[i];
    int v = (c >= '0' && c <= '9') ? c - '0' :
            (c >= 'a' && c <= 'f') ? c - 'a' + 10 :
            (c >= 'A' && c <= 'F') ? c - 'A' + 10 : -1;
    if (v < 0) continue;
    if (nib < 0) nib = v;
    else { out[n++] = (nib << 4) | v; nib = -1; }
  }
  return n;
}

String readLine() {
  String s;
  while (true) {
    while (Serial.available()) {
      char c = Serial.read();
      if (c == '\r') continue;
      if (c == '\n') {
        if (s.length() == 0) continue;     // ignore the newline left after a menu key
        Serial.println();
        return s;
      }
      s += c;
      Serial.print(c);
    }
    delay(1);
  }
}

// ---------------- HDLC -----------------------------------------------
uint16_t fcs16(const uint8_t *d, size_t n) {
  uint16_t f = 0xFFFF;
  while (n--) {
    f ^= *d++;
    for (int i = 0; i < 8; i++) f = (f & 1) ? (f >> 1) ^ 0x8408 : (f >> 1);
  }
  return ~f;
}

// Build 7E A0 LL dst src ctrl [HCS info] FCS 7E. Returns total bytes.
size_t buildFrame(uint8_t *out, uint8_t ctrl, const uint8_t *info, size_t infoLen) {
  size_t len = 2 + 1 + 1 + 1 + (infoLen ? 2 + infoLen : 0) + 2;
  size_t p = 0;
  out[p++] = 0x7E;
  out[p++] = 0xA0 | ((len >> 8) & 0x07);
  out[p++] = len & 0xFF;
  out[p++] = SERVER_ADDR;
  out[p++] = CLIENT_ADDR;
  out[p++] = ctrl;
  if (infoLen) {
    uint16_t hcs = fcs16(out + 1, p - 1);
    out[p++] = hcs & 0xFF;
    out[p++] = hcs >> 8;
    memcpy(out + p, info, infoLen);
    p += infoLen;
  }
  uint16_t fcs = fcs16(out + 1, p - 1);
  out[p++] = fcs & 0xFF;
  out[p++] = fcs >> 8;
  out[p++] = 0x7E;
  return p;
}

void sendRaw(const uint8_t *d, size_t n) {
  while (Meter.available()) Meter.read();
  if (trace) printHex("TX", d, n);
  Meter.write(d, n);
  Meter.flush();
}

// Read one HDLC frame. Returns total length incl. both flags, 0 on timeout,
// -1 on bad FCS. buf[0] = 7E.
int readFrame(uint8_t *buf, size_t max, uint32_t timeoutMs = FRAME_TIMEOUT_MS) {
  uint32_t t0 = millis();
  auto getb = [&](int &b) -> bool {
    while (millis() - t0 < timeoutMs) {
      if (Meter.available()) { b = Meter.read(); return true; }
    }
    return false;
  };
  int b;
  do { if (!getb(b)) return 0; } while (b != 0x7E);
  do { if (!getb(b)) return 0; } while (b == 0x7E);   // skip repeated flags
  buf[0] = 0x7E;
  buf[1] = b;
  if (!getb(b)) return 0;
  buf[2] = b;
  size_t len = ((buf[1] & 0x07) << 8) | buf[2];
  if (len < 7 || len + 2 > max) { Serial.println("[ERR] bad frame length"); return -1; }
  for (size_t i = 3; i <= len; i++) { if (!getb(b)) return 0; buf[i] = b; }
  if (!getb(b) || b != 0x7E) { Serial.println("[ERR] no closing flag"); return -1; }
  buf[len + 1] = 0x7E;
  size_t total = len + 2;
  if (trace) printHex("RX", buf, total);
  uint16_t fcs = fcs16(buf + 1, len - 2);
  if (fcs != (buf[len - 1] | (buf[len] << 8))) { Serial.println("[ERR] FCS mismatch"); return -1; }
  return total;
}

bool snrm() {
  // Max info TX/RX 128, window 1
  const uint8_t params[] = { 0x81, 0x80, 0x12,
                             0x05, 0x01, 0x80, 0x06, 0x01, 0x80,
                             0x07, 0x04, 0x00, 0x00, 0x00, 0x01,
                             0x08, 0x04, 0x00, 0x00, 0x00, 0x01 };
  uint8_t f[64], r[256];
  sendRaw(f, buildFrame(f, 0x93, params, sizeof(params)));
  int n = readFrame(r, sizeof(r));
  if (n > 0 && r[5] == 0x73) {
    Serial.println("[OK] UA received - meter HDLC link up");
    sendSeq = recvSeq = 0;
    return true;
  }
  Serial.println(n == 0 ? "[FAIL] no reply to SNRM (check DTR/RX/TX/baud)" : "[FAIL] unexpected reply to SNRM");
  return false;
}

void disc() {
  uint8_t f[16], r[64];
  sendRaw(f, buildFrame(f, 0x53, nullptr, 0));
  int n = readFrame(r, sizeof(r), 1500);
  Serial.println(n > 0 ? "[OK] disconnected" : "[WARN] no reply to DISC");
}

// Send one DLMS APDU in an I-frame and collect the reply APDU
// (handles HDLC segmentation with RR). Returns APDU length, -1 on error.
int dlmsRequest(const uint8_t *apdu, size_t len, uint8_t *out, size_t outMax) {
  uint8_t info[300], f[340], r[600];
  if (len + 3 > sizeof(info)) return -1;
  info[0] = 0xE6; info[1] = 0xE6; info[2] = 0x00;   // LLC request
  memcpy(info + 3, apdu, len);
  uint8_t ctrl = (recvSeq << 5) | 0x10 | (sendSeq << 1);
  sendSeq = (sendSeq + 1) & 7;
  sendRaw(f, buildFrame(f, ctrl, info, len + 3));

  size_t outLen = 0;
  bool first = true;
  while (true) {
    int n = readFrame(r, sizeof(r));
    if (n <= 0) { Serial.println("[FAIL] no / bad reply"); return -1; }
    uint8_t rc = r[5];
    if (rc & 0x01) { Serial.printf("[FAIL] non-I frame ctrl=0x%02X\n", rc); return -1; }
    recvSeq = (recvSeq + 1) & 7;
    int flen = ((r[1] & 0x07) << 8) | r[2];
    const uint8_t *data = r + 8;            // after ctrl + HCS
    int dlen = flen - 9;                    // minus format/addr/ctrl/HCS/FCS
    if (first) {
      if (dlen >= 3 && data[0] == 0xE6 && data[1] == 0xE7) { data += 3; dlen -= 3; }
      first = false;
    }
    if (dlen > 0) {
      if (outLen + dlen > outMax) return -1;
      memcpy(out + outLen, data, dlen);
      outLen += dlen;
    }
    if (!(r[1] & 0x08)) break;              // no more segments
    uint8_t rr[16];
    sendRaw(rr, buildFrame(rr, (recvSeq << 5) | 0x11, nullptr, 0));
  }
  return outLen;
}

bool aarq() {
  uint8_t a[96];
  size_t p = 0;
  a[p++] = 0x60; size_t lenPos = p++;
  const uint8_t ctx[]  = { 0xA1, 0x09, 0x06, 0x07, 0x60, 0x85, 0x74, 0x05, 0x08, 0x01, 0x01 };
  const uint8_t req[]  = { 0x8A, 0x02, 0x07, 0x80 };
  const uint8_t mech[] = { 0x8B, 0x07, 0x60, 0x85, 0x74, 0x05, 0x08, 0x02, 0x01 };
  memcpy(a + p, ctx, sizeof(ctx));   p += sizeof(ctx);
  memcpy(a + p, req, sizeof(req));   p += sizeof(req);
  memcpy(a + p, mech, sizeof(mech)); p += sizeof(mech);
  a[p++] = 0xAC; a[p++] = password.length() + 2;
  a[p++] = 0x80; a[p++] = password.length();
  memcpy(a + p, password.c_str(), password.length()); p += password.length();
  const uint8_t ui[] = { 0xBE, 0x10, 0x04, 0x0E, 0x01, 0x00, 0x00, 0x00, 0x06, 0x5F,
                         0x1F, 0x04, 0x00, 0x00, 0x18, 0x1D, 0xFF, 0xFF };
  memcpy(a + p, ui, sizeof(ui)); p += sizeof(ui);
  a[lenPos] = p - 2;

  uint8_t resp[256];
  int n = dlmsRequest(a, p, resp, sizeof(resp));
  if (n <= 0) return false;
  for (int i = 0; i + 4 < n; i++) {
    if (resp[i] == 0xA2 && resp[i + 1] == 0x03 && resp[i + 2] == 0x02 && resp[i + 3] == 0x01) {
      if (resp[i + 4] == 0) { Serial.println("[OK] AARE: association accepted"); return true; }
      Serial.printf("[FAIL] AARE: rejected (result %d) - wrong password?\n", resp[i + 4]);
      return false;
    }
  }
  Serial.println("[FAIL] AARE not understood");
  return false;
}

// ---------------- COSEM GET ------------------------------------------
// GET.request-normal; returns pointer offset to Data in buf or -1.
int cosemGet(uint16_t classId, const uint8_t obis[6], uint8_t attr, uint8_t *buf, size_t max, int &len) {
  uint8_t g[13] = { 0xC0, 0x01, 0xC1, (uint8_t)(classId >> 8), (uint8_t)classId,
                    obis[0], obis[1], obis[2], obis[3], obis[4], obis[5], attr, 0x00 };
  len = dlmsRequest(g, sizeof(g), buf, max);
  if (len < 4 || buf[0] != 0xC4) { Serial.println("  [FAIL] bad GET response"); return -1; }
  if (buf[3] != 0x00) {
    Serial.printf("  [FAIL] data-access-result %d\n", len > 4 ? buf[4] : -1);
    return -1;
  }
  return 4;
}

// Decode a simple COSEM value. Returns true if numeric (stored in v).
bool decodeValue(const uint8_t *d, int n, double &v, String &text) {
  if (n < 1) return false;
  switch (d[0]) {
    case 0x09: case 0x0A: {                       // octet / visible string
      int l = d[1];
      text = "";
      bool printable = true;
      for (int i = 0; i < l && 2 + i < n; i++) if (d[2 + i] < 32 || d[2 + i] > 126) printable = false;
      if (l == 12 && !printable) {                // COSEM date-time
        char b[32];
        snprintf(b, sizeof(b), "%04d-%02d-%02d %02d:%02d:%02d",
                 (d[2] << 8) | d[3], d[4], d[5], d[7], d[8], d[9]);
        text = b;
      } else {
        for (int i = 0; i < l && 2 + i < n; i++) {
          if (printable) text += (char)d[2 + i];
          else { char h[4]; snprintf(h, sizeof(h), "%02X", d[2 + i]); text += h; }
        }
      }
      return false;
    }
    case 0x06: v = (uint32_t)((d[1] << 24) | (d[2] << 16) | (d[3] << 8) | d[4]); return true;
    case 0x05: v = (int32_t)((d[1] << 24) | (d[2] << 16) | (d[3] << 8) | d[4]); return true;
    case 0x12: v = (uint16_t)((d[1] << 8) | d[2]); return true;
    case 0x10: v = (int16_t)((d[1] << 8) | d[2]); return true;
    case 0x11: v = d[1]; return true;
    case 0x0F: v = (int8_t)d[1]; return true;
    case 0x15: { uint64_t x = 0; for (int i = 1; i <= 8; i++) x = (x << 8) | d[i]; v = (double)x; return true; }
    case 0x14: { int64_t x = 0;  for (int i = 1; i <= 8; i++) x = (x << 8) | d[i]; v = (double)x; return true; }
    case 0x17: { uint32_t x = (d[1] << 24) | (d[2] << 16) | (d[3] << 8) | d[4]; float f; memcpy(&f, &x, 4); v = f; return true; }
    default: text = "type 0x" + String(d[0], HEX); return false;
  }
}

const Reg REGS[] = {
  { "Serial number", 1, { 0, 0, 96, 1, 0, 255 } },
  { "Manufacturer",  1, { 0, 0, 96, 1, 1, 255 } },
  { "Clock",         8, { 0, 0, 1, 0, 0, 255 } },
  { "kWh import",    3, { 1, 0, 1, 8, 0, 255 } },
  { "kVAh import",   3, { 1, 0, 9, 8, 0, 255 } },
  { "Voltage R",     3, { 1, 0, 32, 7, 0, 255 } },
  { "Current R",     3, { 1, 0, 31, 7, 0, 255 } },
  { "Power factor",  3, { 1, 0, 13, 7, 0, 255 } },
  { "Frequency",     3, { 1, 0, 14, 7, 0, 255 } },
};

void readRegister(const Reg &r) {
  uint8_t buf[512];
  int len;
  Serial.printf("\n-- %s  %d.%d.%d.%d.%d.%d (class %d)\n", r.name,
                r.obis[0], r.obis[1], r.obis[2], r.obis[3], r.obis[4], r.obis[5], r.cls);
  int s = cosemGet(r.cls, r.obis, 2, buf, sizeof(buf), len);
  if (s < 0) return;
  double v = 0;
  String text;
  bool numeric = decodeValue(buf + s, len - s, v, text);
  if (!numeric) { Serial.println("  = " + text); return; }

  int scaler = 0, unit = 0;
  if (r.cls == 3) {                                // scaler_unit: 02 02 0F sc 16 unit
    int s2 = cosemGet(r.cls, r.obis, 3, buf, sizeof(buf), len);
    if (s2 >= 0 && buf[s2] == 0x02 && len - s2 >= 6) { scaler = (int8_t)buf[s2 + 3]; unit = buf[s2 + 5]; }
  }
  double val = v * pow(10, scaler);
  const char *u = unitName(unit);
  if (unit >= 27 && unit <= 32) { val /= 1000.0; }   // W/VA/var/Wh/VAh/varh -> k-units
  Serial.printf("  = %.3f %s  (raw %.0f, scaler %d, unit %d)\n", val, u, v, scaler, unit);
}

// DLMS unit enum (IEC 62056-62) -> text. Energy/power shown in k-units.
const char *unitName(int unit) {
  switch (unit) {
    case 27: return "kW";
    case 28: return "kVA";
    case 29: return "kvar";
    case 30: return "kWh";
    case 31: return "kVAh";
    case 32: return "kvarh";
    case 33: return "A";
    case 35: return "V";
    case 44: return "Hz";
    default: return "";
  }
}

// ---------------- Tests ----------------------------------------------
void dtrOn()  { digitalWrite(METER_DTR_PIN, DTR_ACTIVE);  delay(DTR_WAKE_MS); }
void dtrOff() { digitalWrite(METER_DTR_PIN, !DTR_ACTIVE); }

void fullRead() {
  Serial.println("\n=== DLMS full read ===");
  dtrOn();
  if (snrm()) {
    if (aarq()) {
      for (const Reg &r : REGS) readRegister(r);
    }
    disc();
  }
  dtrOff();
}

void linkTest() {
  Serial.println("\n=== HDLC link test ===");
  dtrOn();
  if (snrm()) disc();
  dtrOff();
}

void rawHex() {
  Serial.println("\nEnter frame hex (e.g. 7E A0 07 03 41 93 5A 64 7E):");
  String line = readLine();
  uint8_t f[512], r[600];
  int n = parseHex(line, f, sizeof(f));
  if (n == 0) return;
  dtrOn();
  bool t = trace; trace = true;
  sendRaw(f, n);
  while (readFrame(r, sizeof(r), 2000) != 0) {}
  trace = t;
}

void loopback() {
  Serial.println("\n=== Loopback (short RS-232 pins 2-3) ===");
  dtrOn();
  const uint8_t pat[] = { 0x7E, 0x55, 0xAA, 0x00, 0xFF, 0x0D, 0x0A, 0x1A, 0x7E };
  while (Meter.available()) Meter.read();
  Meter.write(pat, sizeof(pat));
  Meter.flush();
  uint8_t r[32];
  size_t n = 0;
  uint32_t t = millis();
  while (millis() - t < 500 && n < sizeof(r)) if (Meter.available()) r[n++] = Meter.read();
  printHex("Sent", pat, sizeof(pat));
  printHex("Got ", r, n);
  Serial.println(n == sizeof(pat) && !memcmp(r, pat, n) ? "[PASS] loopback OK" : "[FAIL] loopback mismatch");
  dtrOff();
}

// Transparent bridge USB <-> meter. Meter bytes are sent after
// BRIDGE_SILENCE_MS of quiet, like the NB-IoT bridge will do.
void usbBridge() {
  Serial.println("\n=== USB transparent bridge - close the monitor and connect your DLMS tool. Reset to exit. ===");
  Serial.flush();
  delay(200);
  dtrOn();
  uint8_t buf[2048];
  size_t n = 0;
  uint32_t last = 0;
  while (true) {
    while (Serial.available()) Meter.write(Serial.read());
    while (Meter.available() && n < sizeof(buf)) { buf[n++] = Meter.read(); last = millis(); }
    if (n && (millis() - last >= BRIDGE_SILENCE_MS || n == sizeof(buf))) {
      Serial.write(buf, n);
      n = 0;
    }
    delay(1);
  }
}

void printHelp() {
  Serial.println("\nDLMS meter test (UART1 RX5 TX4 DTR6, 9600 8N1, client 0x20, server 1)");
  Serial.println("  1 - full read (SNRM, AARQ, GET registers, DISC)");
  Serial.println("  2 - HDLC link test (SNRM/UA/DISC)");
  Serial.println("  3 - send raw hex frame");
  Serial.println("  4 - loopback test (short pins 2-3)");
  Serial.println("  p - set password   (now: \"" + password + "\")");
  Serial.println(String("  t - toggle trace   (now: ") + (trace ? "on" : "off") + ")");
  Serial.println("  b - USB transparent bridge (until reset)");
  Serial.println("  h - help");
}

void setup() {
  Serial.begin(115200);
  uint32_t t = millis();
  while (!Serial && millis() - t < 3000) delay(10);

  pinMode(METER_DTR_PIN, OUTPUT);
  dtrOff();
  Meter.setRxBufferSize(2048);
  Meter.begin(METER_BAUD, SERIAL_8N1, METER_RX_PIN, METER_TX_PIN);

  Serial.println("\n##### DLMS Meter RS-232 Test #####");
  printHelp();
}

void loop() {
  if (!Serial.available()) return;
  char c = Serial.read();
  switch (c) {
    case '1': fullRead(); break;
    case '2': linkTest(); break;
    case '3': rawHex(); break;
    case '4': loopback(); break;
    case 'p': case 'P':
      Serial.print("New password: ");
      password = readLine();
      Serial.println("Password set to \"" + password + "\"");
      break;
    case 't': case 'T': trace = !trace; Serial.println(trace ? "Trace on" : "Trace off"); break;
    case 'b': case 'B': usbBridge(); break;
    case 'h': case 'H': printHelp(); break;
    default: break;
  }
}
