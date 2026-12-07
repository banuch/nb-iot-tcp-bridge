// =====================================================================
//  NB-IoT Transparent TCP Bridge for DLMS - ESP32-S3 + Quectel BC65
//  (BC65PBR02A02, IPv6-only APN JioIPIoT). See ../../docs/BRIDGE_PLAN.md
//
//  Recovery when the link will not open (consecutive failures, reset on
//  a successful login):
//    1-2  retry (AT+QICLOSE=0 first, so a stuck connect is dropped)
//    3    re-attach: AT+CFUN=0 / AT+CFUN=1, registration, AT+CGATT=1
//    5    restart: full bring-up (HARD_RESET pulse, PWRKEY if silent),
//         then the count starts again
//  Other bring-ups (after "not registered") keep the modem's search going:
//  only boot and the restart step pulse HARD_RESET. Registration may take
//  up to REG_WAIT_MS (180 s).
//  +QIURC: "pdpdeact" (network dropped the data context) re-attaches at
//  the next attempt. The BC65 has no AT+QIACT / AT+QIDEACT.
//
//  Watchdog: the task watchdog restarts the ESP32 when loop() makes no
//  progress for WDT_TIMEOUT_MS (every modem wait feeds it, so slow but
//  working steps never trip it). The USB log never blocks (TX timeout 0:
//  lines are dropped when nobody reads). While the link is up and quiet the
//  socket state is asked every LINK_CHECK_MS (AT+QISTATE); a socket the
//  modem no longer has is reopened at once. The reset reason and counters
//  go to the broker in the HELLO ("boot"), so the server sees restarts.
//
//  Device dials OUT to the bridge broker (server/bridge_broker.js):
//    broker -> {"type":"CHALLENGE","nonce":"<hex>"}\n
//    device -> {"type":"BRIDGE_HELLO","deviceId":"..","signature":"<hmac>",
//               "boot":{"reason":"task_watchdog","uptime_s":40,"login":1,
//                       "open_fails":0,"reattaches":0,"modem_restarts":0},
//               "modem":{"imei":"86..","ip":"2405:..","iccid":"8991.."}}\n
//              signature = HMAC-SHA256(secret, deviceId + "|" + nonce), hex
//              boot: why the ESP32 last started, seconds since, logins since
//              (1 = first after the restart) and recovery counts since boot
//              modem: IMEI (AT+CGSN=1), IP (AT+CGPADDR / AT+CGCONTRDP, read again after
//              every attach) and SIM ICCID (AT+QCCID); a value not read is ""
//    broker -> {"status":"ok"}\n
//  After that the socket is raw bytes: TCP -> meter, meter -> TCP
//  (meter bytes sent after BRIDGE_SILENCE_MS of UART silence).
//
//  Board: ESP32S3 Dev Module, USB CDC On Boot = Enabled
//    arduino-cli compile --fqbn "esp32:esp32:esp32s3:CDCOnBoot=cdc,FlashSize=16M" -u -p COM22 firmware/nb_iot_bridge
//    or: firmware\build.bat nb_iot_bridge COM22
//
//  USB serial (115200) shows a log.
//  Identity: the device ID is the modem's IMEI (read at every bring-up), so
//  each board is registered on the server under its IMEI. NVS "amr_cfg"
//  device_id overrides it (fallback for a board that must keep an old ID);
//  BRIDGE_DEVICE_ID is used only while the IMEI cannot be read.
//  Secret: NVS "amr_cfg" shared_secret, else BRIDGE_SHARED_SECRET.
// =====================================================================

#include <Arduino.h>
#include <Preferences.h>
#include <mbedtls/md.h>
#include <esp_system.h>
#include <esp_task_wdt.h>

// ---------------- Bridge broker --------------------------------------
#define BRIDGE_HOST "2401:c080:2400:1480:5400:6ff:fe3d:7402"   // banuch (Vultr), IPv4 65.20.77.137
#ifndef BRIDGE_PORT     // test builds: --build-property compiler.cpp.extra_flags=-DBRIDGE_PORT=5009
#define BRIDGE_PORT 5000   // broker DEVICE_PORT; open in Vultr firewall for IPv6
#endif

// Default credentials: secrets.h (git-ignored, copy from secrets.example.h).
// Must match the device entry in server/devices.json.
#if __has_include("secrets.h")
#include "secrets.h"
#else
#include "secrets.example.h"
#endif
String DEVICE_ID     = BRIDGE_DEVICE_ID;
String SHARED_SECRET = BRIDGE_SHARED_SECRET;
bool   idFromNvs     = false;   // NVS device_id set: keep it, do not use the IMEI

// Modem identity, sent in the HELLO ("modem")
String modemImei, modemIp, modemIccid;

// ---------------- Pins (ESP32-S3 AMR board) ---------------------------
#define MODEM_TX_PIN 17
#define MODEM_RX_PIN 18
#define MODEM_PWRKEY 10    // HIGH 800 ms = power on/off (via transistor)
#define HARD_RESET   47
#define NIC_READY    37
#define PUSH_DATA    36
#define WAKE_UP      48
#define POWER_FAIL   38

#define METER_RX_PIN  5
#define METER_TX_PIN  4
#define METER_DTR_PIN 6
#define DTR_ACTIVE    LOW

#define MODEM_BAUD 9600
#define METER_BAUD 9600

// ---------------- Timing ---------------------------------------------
#define BRIDGE_SILENCE_MS   200           // meter frame end
#define QSEND_MAX           512           // bytes per AT+QISEND
#define QIRD_MAX            512           // bytes per AT+QIRD
#define IDLE_RECONNECT_MS   (5UL * 60UL * 1000UL)  // refresh link (NAT) when idle
#define RETRY_MIN_MS        5000UL
#define RETRY_MAX_MS        120000UL
#define QIOPEN_WAIT_MS      60000UL       // +QIOPEN result (connect timeout on a weak link)
#define REATTACH_AFTER      3             // failed opens in a row -> re-attach
#define RESTART_AFTER       5             // failed opens in a row -> full modem restart
#define REG_WAIT_MS         180000UL      // network registration (NB-IoT search can take > 2 min)
#define WDT_TIMEOUT_MS      120000UL      // no progress this long -> ESP32 restart
#define LINK_CHECK_MS       120000UL      // quiet link: ask the modem for the socket state

#define LOG Serial
HardwareSerial &MODEM = Serial1;
HardwareSerial Meter(2);

bool     linkUp      = false;   // TCP open + authenticated
bool     dataPending = false;   // +QIURC "recv" seen
bool     peerClosed  = false;   // +QIURC "closed" seen
bool     pdpLost     = false;   // +QIURC "pdpdeact" seen: re-attach before the next open
uint8_t  openFails   = 0;       // failed connects in a row
uint32_t lastTraffic = 0;
uint32_t lastCheck   = 0;       // last AT+QISTATE while the link is up
uint32_t txBytes = 0, rxBytes = 0;
// since boot, sent in the HELLO
uint32_t logins = 0, openFailsTotal = 0, reattaches = 0, modemRestarts = 0;
const char *bootReason = "unknown";

inline void feed() { esp_task_wdt_reset(); }

const char *resetReasonText(esp_reset_reason_t r) {
  switch (r) {
    case ESP_RST_POWERON:    return "power_on";        // also the EN / reset button
    case ESP_RST_EXT:        return "reset_pin";
    case ESP_RST_SW:         return "software";
    case ESP_RST_PANIC:      return "panic";
    case ESP_RST_INT_WDT:    return "int_watchdog";
    case ESP_RST_TASK_WDT:   return "task_watchdog";
    case ESP_RST_WDT:        return "watchdog";
    case ESP_RST_DEEPSLEEP:  return "deep_sleep";
    case ESP_RST_BROWNOUT:   return "brownout";
    case ESP_RST_USB:        return "usb";
    case ESP_RST_JTAG:       return "jtag";
    case ESP_RST_PWR_GLITCH: return "power_glitch";
    case ESP_RST_CPU_LOCKUP: return "cpu_lockup";
    default:                 return "unknown";
  }
}

// ---------------- Small helpers --------------------------------------
String hmacHex(const String &key, const String &data) {
  uint8_t h[32];
  mbedtls_md_context_t ctx;
  mbedtls_md_init(&ctx);
  mbedtls_md_setup(&ctx, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 1);
  mbedtls_md_hmac_starts(&ctx, (const uint8_t *)key.c_str(), key.length());
  mbedtls_md_hmac_update(&ctx, (const uint8_t *)data.c_str(), data.length());
  mbedtls_md_hmac_finish(&ctx, h);
  mbedtls_md_free(&ctx);
  String s;
  char b[3];
  for (int i = 0; i < 32; i++) { sprintf(b, "%02x", h[i]); s += b; }
  return s;
}

void loadCredentials() {
  Preferences p;
  if (p.begin("amr_cfg", true)) {
    String id = p.getString("device_id", ""), sec = p.getString("shared_secret", "");
    p.end();
    if (id.length()) { DEVICE_ID = id; idFromNvs = true; LOG.println("Device ID from NVS (IMEI not used)"); }
    if (sec.length()) { SHARED_SECRET = sec; LOG.println("Secret from NVS"); return; }
  }
  LOG.println("[WARN] No NVS secret - using the sketch default");
}

// ---------------- Modem line I/O ------------------------------------
// Every line read from the modem goes through here so URCs are never lost.
void handleUrc(const String &l) {
  if (l.startsWith("+QIURC: \"recv\""))   { dataPending = true; return; }
  if (l.startsWith("+QIURC: \"closed\"")) { peerClosed = true; LOG.println("[TCP] closed by peer"); return; }
  if (l.startsWith("+QIURC: \"pdpdeact\"")) { pdpLost = peerClosed = true; LOG.println("[MDM] data context dropped by the network"); return; }
}

bool readLine(String &out, uint32_t timeoutMs) {
  static String acc;
  uint32_t t = millis();
  while (millis() - t < timeoutMs) {
    while (MODEM.available()) {
      char c = MODEM.read();
      if (c == '\r') continue;
      if (c == '\n') {
        if (acc.length() == 0) continue;
        out = acc; acc = "";
        handleUrc(out);
        return true;
      }
      acc += c;
    }
    feed();
    delay(1);
  }
  return false;
}

// Wait for a line starting with one of the given strings. Returns index or -1.
int waitLine(uint32_t timeoutMs, const char *a, const char *b = nullptr, const char *c = nullptr, String *hit = nullptr) {
  uint32_t t = millis();
  String l;
  while (millis() - t < timeoutMs) {
    if (!readLine(l, timeoutMs - (millis() - t))) break;
    if (a && l.startsWith(a)) { if (hit) *hit = l; return 0; }
    if (b && l.startsWith(b)) { if (hit) *hit = l; return 1; }
    if (c && l.startsWith(c)) { if (hit) *hit = l; return 2; }
  }
  return -1;
}

bool at(const char *cmd, uint32_t timeoutMs = 2000, String *hit = nullptr, const char *want = nullptr) {
  MODEM.print(cmd);
  MODEM.print("\r\n");
  if (want) {
    if (waitLine(timeoutMs, want, "ERROR", nullptr, hit) != 0) return false;
  }
  return waitLine(timeoutMs, "OK", "ERROR") == 0;
}

// ---------------- Modem bring-up ------------------------------------
// resetModem: pulse HARD_RESET (the modem restarts and searches the network
// from scratch). Only at boot and at the restart step: a pulse on every retry
// would restart a slow registration again and again.
void nicPins(bool resetModem) {
  digitalWrite(POWER_FAIL, HIGH); delay(200);
  digitalWrite(HARD_RESET, HIGH); delay(200);
  if (resetModem) {
    LOG.println("[MDM] HARD_RESET pulse");
    digitalWrite(HARD_RESET, LOW);  delay(200);
    digitalWrite(HARD_RESET, HIGH); delay(500);
  }
  digitalWrite(WAKE_UP, LOW);     delay(200);
  digitalWrite(WAKE_UP, HIGH);    delay(200);
  digitalWrite(PUSH_DATA, HIGH);  delay(200);
}

// Keep only the characters a value may have (also keeps the HELLO valid JSON).
String keepChars(const String &v, const char *allowed, size_t maxLen) {
  String o;
  for (size_t i = 0; i < v.length() && o.length() < maxLen; i++)
    if (strchr(allowed, v[i])) o += v[i];
  return o;
}

// "+CGSN: 861234567890123" -> "861234567890123" (quotes removed).
String afterColon(const String &l) {
  int c = l.indexOf(':');
  String v = c >= 0 ? l.substring(c + 1) : l;
  v.trim();
  v.replace("\"", "");
  return v;
}

// IMEI and SIM ICCID: fixed for the modem / SIM, readable before registration.
// The IMEI becomes the device ID unless NVS sets one.
void readModemIds() {
  String l;
  if (at("AT+CGSN=1", 2000, &l, "+CGSN:")) {
    String imei = keepChars(afterColon(l), "0123456789", 15);
    if (imei.length() == 15) modemImei = imei;
  }
  if (at("AT+QCCID", 2000, &l, "+QCCID:"))
    modemIccid = keepChars(afterColon(l), "0123456789ABCDEFabcdef", 22);
  LOG.printf("[MDM] IMEI %s, ICCID %s\n", modemImei.length() ? modemImei.c_str() : "?",
             modemIccid.length() ? modemIccid.c_str() : "?");
  if (!idFromNvs && modemImei.length() && DEVICE_ID != modemImei) {
    DEVICE_ID = modemImei;
    LOG.printf("[MDM] device ID = IMEI %s\n", DEVICE_ID.c_str());
  }
}

// Send cmd and collect the lines that start with prefix until OK / ERROR.
int atLines(const char *cmd, const char *prefix, String *out, int maxOut, uint32_t timeoutMs = 3000) {
  MODEM.print(cmd); MODEM.print("\r\n");
  int n = 0;
  uint32_t t = millis();
  String l;
  while (millis() - t < timeoutMs) {
    if (!readLine(l, timeoutMs - (millis() - t))) break;
    if (l == "OK" || l.startsWith("ERROR") || l.startsWith("+CME ERROR")) break;
    if (l.startsWith(prefix) && n < maxOut) out[n++] = l;
  }
  return n;
}

// Field i (0-based) of a comma list, quotes removed.
String field(const String &v, int i) {
  int s = 0;
  for (int k = 0; k < i; k++) { s = v.indexOf(',', s); if (s < 0) return ""; s++; }
  int e = v.indexOf(',', s);
  String f = e < 0 ? v.substring(s) : v.substring(s, e);
  f.trim();
  f.replace("\"", "");
  return f;
}

// An address as the modem prints it -> text: "2405:..." / "10.1.2.3" as they are;
// "a.b.c.d.m.m.m.m" (IPv4 + mask) -> the first 4; 16 or 32 dotted bytes (IPv6 [+ mask])
// -> hex groups. Space-separated "addr mask" -> addr. "" when it is none of these.
String addrText(String v) {
  int sp = v.indexOf(' ');
  if (sp > 0) v = v.substring(0, sp);
  v = keepChars(v, "0123456789abcdefABCDEF:.", 140);
  if (v.indexOf(':') >= 0) return v.length() <= 45 ? v : "";
  int b[32], n = 0, s = 0;
  while (n < 32) {
    int e = v.indexOf('.', s);
    String p = e < 0 ? v.substring(s) : v.substring(s, e);
    if (!p.length()) break;
    b[n++] = p.toInt();
    if (e < 0) break;
    s = e + 1;
  }
  if ((n == 4 || n == 8) && (b[0] | b[1] | b[2] | b[3])) return String(b[0]) + "." + b[1] + "." + b[2] + "." + b[3];
  if (n == 16 || n == 32) {
    char o[40]; int k = 0;
    for (int i = 0; i < 16; i += 2) k += snprintf(o + k, sizeof(o) - k, i ? ":%x" : "%x", (b[i] << 8) | b[i + 1]);
    return String(o);
  }
  return "";
}

// The modem's address, read after every attach (the network can hand out a new one).
// AT+CGPADDR (all contexts): the first address; else AT+CGCONTRDP: the local address
// (4th field). Raw answers are logged, so a modem that answers differently shows why.
void readModemIp() {
  String lines[4], ip;
  int n = atLines("AT+CGPADDR", "+CGPADDR:", lines, 4);
  for (int i = 0; i < n && !ip.length(); i++) {
    LOG.println("[MDM] " + lines[i]);
    String v = afterColon(lines[i]);            // cid,addr[,addr2]
    ip = addrText(field(v, 1));
    if (!ip.length()) ip = addrText(field(v, 2));
  }
  if (!ip.length()) {
    n = atLines("AT+CGCONTRDP", "+CGCONTRDP:", lines, 4);
    for (int i = 0; i < n && !ip.length(); i++) {
      LOG.println("[MDM] " + lines[i]);
      ip = addrText(field(afterColon(lines[i]), 3));
    }
  }
  if (!ip.length()) { LOG.println("[MDM] no address from the modem"); return; }
  if (ip != modemIp) LOG.printf("[MDM] address %s\n", ip.c_str());
  modemIp = ip;
}

bool modemAlive() {
  for (int i = 0; i < 5; i++) if (at("AT", 600)) return true;
  return false;
}

bool hardReset = true;          // next bring-up pulses HARD_RESET (boot, restart step)

bool modemUp() {
  LOG.println("\n[MDM] bring-up");
  nicPins(hardReset);
  hardReset = false;
  if (!modemAlive()) {
    LOG.println("[MDM] silent - PWRKEY pulse");
    digitalWrite(MODEM_PWRKEY, HIGH); delay(800); digitalWrite(MODEM_PWRKEY, LOW);
    delay(5000);
    if (!modemAlive()) { LOG.println("[MDM] no AT response"); return false; }
  }
  at("ATE0");
  at("AT+CFUN=1", 5000);
  readModemIds();
  return attach();
}

// Wait for registration, attach, log signal, cell and address.
bool attach() {
  String l;
  uint32_t t = millis();
  bool reg = false;
  while (millis() - t < REG_WAIT_MS) {
    if (at("AT+CEREG?", 1000, &l, "+CEREG:")) {
      int comma = l.indexOf(',');
      int st = comma > 0 ? l.substring(comma + 1).toInt() : 0;
      if (st == 1 || st == 5) { reg = true; break; }
    }
    feed();
    delay(2000);
  }
  if (!reg) { LOG.println("[MDM] not registered"); return false; }
  at("AT+CGATT=1", 10000);
  if (at("AT+CSQ", 1000, &l, "+CSQ:")) LOG.println("[MDM] " + l);
  if (at("AT+QENG=0", 2000, &l, "+QENG:")) LOG.println("[MDM] cell " + l);
  readModemIp();
  LOG.println("[MDM] registered + attached");
  pdpLost = false;
  return true;
}

// Detach and attach again: a new data context (and radio connection) without
// a modem restart.
bool reattach() {
  LOG.println("[MDM] re-attach (CFUN 0/1)");
  reattaches++;
  at("AT+QICLOSE=0", 5000);
  at("AT+CFUN=0", 15000);
  delay(2000);
  at("AT+CFUN=1", 15000);
  return attach();
}

// ---------------- TCP ------------------------------------------------
void tcpClose() {
  at("AT+QICLOSE=0", 5000);
  linkUp = false;
}

bool tcpOpen() {
  dataPending = peerClosed = false;
  at("AT+QICLOSE=0", 3000);
  char cmd[128];
  snprintf(cmd, sizeof(cmd), "AT+QIOPEN=1,0,\"TCP\",\"%s\",%d,0,0,1", BRIDGE_HOST, BRIDGE_PORT);
  LOG.printf("[TCP] %s\n", cmd);
  MODEM.print(cmd); MODEM.print("\r\n");
  if (waitLine(5000, "OK", "ERROR") != 0) return false;
  String hit;
  if (waitLine(QIOPEN_WAIT_MS, "+QIOPEN:", nullptr, nullptr, &hit) != 0) {
    LOG.println("[TCP] no +QIOPEN - closing the attempt");
    at("AT+QICLOSE=0", 5000);                  // else the modem keeps retrying the same connect
    return false;
  }
  if (!hit.startsWith("+QIOPEN: 0,0")) { LOG.println("[TCP] open failed: " + hit); at("AT+QICLOSE=0", 5000); return false; }
  LOG.println("[TCP] connected");
  return true;
}

// One AT+QIRD. Returns bytes read (0 = buffer empty), -1 on error.
int tcpRead(uint8_t *out, int maxLen) {
  char cmd[32];
  snprintf(cmd, sizeof(cmd), "AT+QIRD=0,%d", maxLen);
  MODEM.print(cmd); MODEM.print("\r\n");
  String hit;
  int r = waitLine(3000, "+QIRD:", "ERROR", nullptr, &hit);
  if (r != 0) return -1;
  int len = hit.substring(7).toInt();
  if (len > maxLen) len = maxLen;
  int n = 0;
  uint32_t t = millis();
  while (n < len && millis() - t < 3000) {
    if (MODEM.available()) { out[n++] = MODEM.read(); t = millis(); }
    else feed();
  }
  waitLine(2000, "OK", "ERROR");
  return n == len ? n : -1;
}

bool tcpSend(const uint8_t *d, size_t n) {
  while (n) {
    size_t chunk = n > QSEND_MAX ? QSEND_MAX : n;
    char cmd[32];
    snprintf(cmd, sizeof(cmd), "AT+QISEND=0,%u", (unsigned)chunk);
    MODEM.print(cmd); MODEM.print("\r\n");
    // '>' prompt has no line end: scan chars, still route full lines to URCs
    uint32_t t = millis();
    bool prompt = false;
    String acc;
    while (millis() - t < 5000 && !prompt) {
      feed();
      while (MODEM.available()) {
        char c = MODEM.read();
        if (c == '>') { prompt = true; break; }
        if (c == '\n') { acc.trim(); if (acc.length()) handleUrc(acc); if (acc.startsWith("ERROR")) return false; acc = ""; }
        else if (c != '\r') acc += c;
      }
    }
    if (!prompt) { LOG.println("[TCP] no '>' prompt"); return false; }
    MODEM.write(d, chunk);
    if (waitLine(15000, "SEND OK", "SEND FAIL", "ERROR") != 0) { LOG.println("[TCP] send failed"); return false; }
    d += chunk; n -= chunk;
  }
  return true;
}

// Challenge / HELLO handshake.
bool authenticate() {
  uint8_t buf[256];
  int n = 0;
  uint32_t t = millis();
  while (millis() - t < 20000) {           // wait for the challenge line
    String l;
    if (!dataPending) readLine(l, 200);
    if (dataPending) {
      dataPending = false;
      int r = tcpRead(buf + n, sizeof(buf) - 1 - n);
      if (r > 0) n += r;
      buf[n] = 0;
      if (memchr(buf, '\n', n)) break;
    }
  }
  String ch = String((char *)buf);
  int p = ch.indexOf("\"nonce\":\"");
  if (p < 0) { LOG.println("[AUTH] no challenge: " + ch); return false; }
  String nonce = ch.substring(p + 9, ch.indexOf('"', p + 9));

  char boot[200];
  snprintf(boot, sizeof(boot), "{\"reason\":\"%s\",\"uptime_s\":%lu,\"login\":%lu,\"open_fails\":%lu,"
           "\"reattaches\":%lu,\"modem_restarts\":%lu}", bootReason, (unsigned long)(millis() / 1000),
           (unsigned long)(logins + 1), (unsigned long)openFailsTotal, (unsigned long)reattaches,
           (unsigned long)modemRestarts);
  String modem = "{\"imei\":\"" + modemImei + "\",\"ip\":\"" + modemIp +
                 "\",\"iccid\":\"" + modemIccid + "\"}";
  String hello = "{\"type\":\"BRIDGE_HELLO\",\"deviceId\":\"" + DEVICE_ID +
                 "\",\"signature\":\"" + hmacHex(SHARED_SECRET, DEVICE_ID + "|" + nonce) +
                 "\",\"boot\":" + boot + ",\"modem\":" + modem + "}\n";
  if (!tcpSend((const uint8_t *)hello.c_str(), hello.length())) return false;

  n = 0;
  t = millis();
  while (millis() - t < 20000) {
    String l;
    if (!dataPending) readLine(l, 200);
    if (peerClosed) break;
    if (dataPending) {
      dataPending = false;
      int r = tcpRead(buf + n, sizeof(buf) - 1 - n);
      if (r > 0) n += r;
      buf[n] = 0;
      if (memchr(buf, '\n', n)) break;
    }
  }
  if (strstr((char *)buf, "\"status\":\"ok\"")) { LOG.println("[AUTH] accepted"); return true; }
  LOG.printf("[AUTH] rejected: %s\n", (char *)buf);
  return false;
}

bool linkConnect() {
  if (!tcpOpen()) return false;
  if (!authenticate()) { tcpClose(); return false; }
  linkUp = true;
  logins++;
  lastTraffic = lastCheck = millis();
  digitalWrite(METER_DTR_PIN, DTR_ACTIVE);       // meter port awake while linked
  LOG.println("[BRIDGE] up - transparent mode");
  return true;
}

// ---------------- Bridge loop ---------------------------------------
uint8_t  mbuf[2048];
size_t   mlen = 0;
uint32_t mlast = 0;

void pumpTcpToMeter() {
  uint8_t b[QIRD_MAX];
  while (true) {
    int n = tcpRead(b, sizeof(b));
    if (n <= 0) break;
    Meter.write(b, n);
    rxBytes += n;
    lastTraffic = millis();
    LOG.printf("[BRIDGE] TCP->meter %d B\n", n);
  }
}

void pumpMeterToTcp() {
  while (Meter.available() && mlen < sizeof(mbuf)) { mbuf[mlen++] = Meter.read(); mlast = millis(); }
  if (mlen && (millis() - mlast >= BRIDGE_SILENCE_MS || mlen == sizeof(mbuf))) {
    LOG.printf("[BRIDGE] meter->TCP %u B\n", (unsigned)mlen);
    if (!tcpSend(mbuf, mlen)) peerClosed = true;
    txBytes += mlen;
    mlen = 0;
    lastTraffic = millis();
  }
}

// ---------------- Arduino --------------------------------------------
uint32_t retryAt = 0, retryGap = RETRY_MIN_MS;
bool modemReady = false;

void setup() {
  LOG.setTxBufferSize(4096);
  LOG.begin(115200);
  LOG.setTxTimeoutMs(0);                       // a host that stops reading must never stall the bridge
  uint32_t t = millis();
  while (!LOG && millis() - t < 3000) delay(10);
  bootReason = resetReasonText(esp_reset_reason());

  esp_task_wdt_config_t wdt = { .timeout_ms = WDT_TIMEOUT_MS, .idle_core_mask = 1 << 0, .trigger_panic = true };
  if (esp_task_wdt_reconfigure(&wdt) != ESP_OK) esp_task_wdt_init(&wdt);
  esp_task_wdt_add(NULL);                      // this (loop) task

  pinMode(MODEM_PWRKEY, OUTPUT); digitalWrite(MODEM_PWRKEY, LOW);
  pinMode(HARD_RESET, OUTPUT);
  pinMode(NIC_READY, INPUT);
  pinMode(PUSH_DATA, OUTPUT);
  pinMode(WAKE_UP, OUTPUT);
  pinMode(POWER_FAIL, OUTPUT);
  pinMode(METER_DTR_PIN, OUTPUT); digitalWrite(METER_DTR_PIN, !DTR_ACTIVE);

  MODEM.setRxBufferSize(2048);
  MODEM.begin(MODEM_BAUD, SERIAL_8N1, MODEM_RX_PIN, MODEM_TX_PIN);
  Meter.setRxBufferSize(2048);
  Meter.begin(METER_BAUD, SERIAL_8N1, METER_RX_PIN, METER_TX_PIN);

  LOG.println("\n##### NB-IoT DLMS transparent bridge #####");
  LOG.printf("[BOOT] reset reason: %s, watchdog %lu s\n", bootReason, WDT_TIMEOUT_MS / 1000);
  loadCredentials();
  LOG.printf("Device %s -> [%s]:%d\n", idFromNvs ? DEVICE_ID.c_str() : "<IMEI>", BRIDGE_HOST, BRIDGE_PORT);
}

// After a failed connect: the next step of the recovery ladder.
void recover() {
  openFails++;
  openFailsTotal++;
  if (openFails >= RESTART_AFTER) {
    LOG.printf("[BRIDGE] open failed %ux - modem restart\n", openFails);
    modemRestarts++;
    modemReady = false;                        // next attempt: full bring-up
    hardReset = true;                          // with a HARD_RESET pulse
    openFails = 0;
  } else if ((openFails == REATTACH_AFTER && modemReady) || pdpLost) {   // not while still registering
    LOG.printf("[BRIDGE] open failed %ux - re-attach\n", openFails);
    if (!reattach()) modemReady = false;
  } else {
    LOG.printf("[BRIDGE] open failed %ux\n", openFails);
    if (!modemAlive()) modemReady = false;
  }
}

// Quiet link: does the modem still have the socket? (+QISTATE ... socket_state 2 = connected;
// no +QISTATE line = no socket.) An ERROR answer proves nothing and is ignored.
void linkCheck() {
  lastCheck = millis();
  String l;
  MODEM.print("AT+QISTATE=1,0\r\n");
  int r = waitLine(3000, "+QISTATE:", "OK", "ERROR", &l);
  if (r == 2 || r < 0) return;
  int state = -1;
  if (r == 0) {
    waitLine(2000, "OK", "ERROR");
    int c = -1;
    for (int i = 0; i < 5 && (c = l.indexOf(',', c + 1)) >= 0; i++) {}
    if (c >= 0) state = l.substring(c + 1).toInt();
  }
  if (state == 2) return;
  LOG.printf("[TCP] link check: socket %s - reopening\n", r == 1 ? "gone" : "not connected");
  peerClosed = true;
}

void loop() {
  feed();
  if (!linkUp) {
    if (millis() < retryAt) return;
    if (!modemReady) modemReady = modemUp();
    else if (pdpLost && !reattach()) modemReady = false;
    if (modemReady && linkConnect()) {
      retryGap = RETRY_MIN_MS;
      openFails = 0;
    } else {
      recover();
      LOG.printf("[BRIDGE] retry in %lu s\n", retryGap / 1000);
      retryAt = millis() + retryGap;
      retryGap = min(retryGap * 2, RETRY_MAX_MS);
    }
    return;
  }

  String l;
  if (MODEM.available()) readLine(l, 20);        // URCs
  if (dataPending) { dataPending = false; pumpTcpToMeter(); }
  pumpMeterToTcp();

  if (peerClosed) {
    LOG.printf("[BRIDGE] link down (tx %lu B, rx %lu B)\n", txBytes, rxBytes);
    tcpClose();
    digitalWrite(METER_DTR_PIN, !DTR_ACTIVE);
    retryAt = millis() + RETRY_MIN_MS;
    return;
  }
  if (millis() - lastTraffic > IDLE_RECONNECT_MS && mlen == 0) {
    LOG.println("[BRIDGE] idle - refreshing link");
    tcpClose();
    return;
  }
  if (mlen == 0 && millis() - lastTraffic > LINK_CHECK_MS && millis() - lastCheck > LINK_CHECK_MS) linkCheck();
#ifdef WDT_TEST_HANG     // test build only: hang 3 min after the first login, the watchdog must restart
  if (logins == 1 && millis() - lastTraffic > 180000UL) { LOG.println("[TEST] hanging"); while (true) delay(1000); }
#endif
}
