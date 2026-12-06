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
//  Link mode (build flag LINK_MODE, NVS "amr_cfg" key link_mode wins):
//    client (0, default): the device dials OUT to the broker, below.
//    server (1): the BC65 listens on LISTEN_PORT (default 4059, DLMS) and
//         the head end dials IN to the board's IPv6 address (logged at every
//         attach). No handshake: only callers in the allow list (ALLOW_IP /
//         NVS allow_ip, comma separated, "*" = anyone) are kept, one session
//         at a time; the bytes go straight to the meter. A session ends when
//         the caller hangs up or after SESSION_IDLE_MS; the listener stays.
//         The listener is checked every LINK_CHECK_MS and reopened (same
//         recovery ladder) when it is gone. No HELLO / boot report is sent.
//    USB serial commands: show | mode client|server | port <n> |
//         allow <ip,ip|*> | restart   (saved in NVS, the board restarts)
//         ip (print the board address) | debug: hold | run | at <AT command>
//
//  Client mode: device dials OUT to the bridge broker (server/bridge_broker.js):
//    broker -> {"type":"CHALLENGE","nonce":"<hex>"}\n
//    device -> {"type":"BRIDGE_HELLO","deviceId":"..","signature":"<hmac>",
//               "boot":{"reason":"task_watchdog","uptime_s":40,"login":1,
//                       "open_fails":0,"reattaches":0,"modem_restarts":0}}\n
//              signature = HMAC-SHA256(secret, deviceId + "|" + nonce), hex
//              boot: why the ESP32 last started, seconds since, logins since
//              (1 = first after the restart) and recovery counts since boot
//    broker -> {"status":"ok"}\n
//  After that the socket is raw bytes: TCP -> meter, meter -> TCP
//  (meter bytes sent after BRIDGE_SILENCE_MS of UART silence).
//
//  Board: ESP32S3 Dev Module, USB CDC On Boot = Enabled
//    arduino-cli compile --fqbn "esp32:esp32:esp32s3:CDCOnBoot=cdc,FlashSize=16M" -u -p COM22 firmware/nb_iot_bridge
//    or: firmware\build.bat nb_iot_bridge COM22 [all|compile|upload] [client|server]
//
//  USB serial (115200) shows a log. Credentials: NVS "amr_cfg"
//  (device_id / shared_secret, same as the main firmware), else the
//  defaults below.
// =====================================================================

#include <Arduino.h>
#include <Preferences.h>
#include <mbedtls/md.h>
#include <esp_system.h>
#include <esp_task_wdt.h>
#include <lwip/sockets.h>   // inet_pton (allow-list compare)

// ---------------- Bridge broker --------------------------------------
#define BRIDGE_HOST "2401:c080:2400:1480:5400:6ff:fe3d:7402"   // banuch (Vultr), IPv4 65.20.77.137
#ifndef BRIDGE_PORT     // test builds: --build-property compiler.cpp.extra_flags=-DBRIDGE_PORT=5009
#define BRIDGE_PORT 5000   // broker DEVICE_PORT; open in Vultr firewall for IPv6
#endif

// ---------------- Link mode -------------------------------------------
#define MODE_CLIENT 0
#define MODE_SERVER 1
#ifndef LINK_MODE       // server build: --build-property compiler.cpp.extra_flags=-DLINK_MODE=1
#define LINK_MODE MODE_CLIENT
#endif
#ifndef LISTEN_PORT
#define LISTEN_PORT 4059   // server mode: local TCP port (IANA DLMS/COSEM)
#endif
#ifndef ALLOW_IP
#define ALLOW_IP BRIDGE_HOST   // server mode: callers kept (banuch), "*" = anyone
#endif
#define LISTEN_ID 1        // server mode: listener connectID (client mode uses 0)

// Default credentials: secrets.h (git-ignored, copy from secrets.example.h).
// Must match the device entry in server/devices.json.
#if __has_include("secrets.h")
#include "secrets.h"
#else
#include "secrets.example.h"
#endif
String DEVICE_ID     = BRIDGE_DEVICE_ID;
String SHARED_SECRET = BRIDGE_SHARED_SECRET;
uint8_t  linkMode   = LINK_MODE;
uint16_t listenPort = LISTEN_PORT;
String   allowIp    = ALLOW_IP;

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
#define SESSION_IDLE_MS     (5UL * 60UL * 1000UL)  // server mode: drop a quiet caller

#define LOG Serial
HardwareSerial &MODEM = Serial1;
HardwareSerial Meter(2);

bool     held        = false;   // "hold" command: bridge paused, modem left alone (debug)
String   myIp        = "";      // board's IP address (AT+CGPADDR), the one to dial in server mode
bool     linkUp      = false;   // client: TCP open + authenticated; server: a caller is connected
int      sockId      = 0;       // data socket (connectID) for QIRD / QISEND / QICLOSE
bool     listening   = false;   // server mode: listener open
bool     listenLost  = false;   // server mode: listener closed / data context dropped
int      incoming[4] = { -1, -1, -1, -1 };   // server mode: callers waiting for accept()
String   incomingIp[4];
bool     dataPending = false;   // +QIURC "recv" seen
bool     peerClosed  = false;   // +QIURC "closed" seen
bool     pdpLost     = false;   // +QIURC "pdpdeact" seen: re-attach before the next open
uint8_t  openFails   = 0;       // failed connects in a row
uint32_t lastTraffic = 0;
uint32_t lastCheck   = 0;       // last AT+QISTATE while the link is up
uint32_t txBytes = 0, rxBytes = 0;
// since boot, sent in the HELLO
uint32_t sessions = 0, rejected = 0;     // server mode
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
    if (id.length() && sec.length()) { DEVICE_ID = id; SHARED_SECRET = sec; LOG.println("Credentials from NVS"); return; }
  }
  LOG.println("[WARN] No NVS credentials - using sketch defaults");
}

// Link mode, listen port and allow list: NVS wins over the build flags.
void loadLinkConfig() {
  Preferences p;
  if (!p.begin("amr_cfg", true)) return;
  String m = p.getString("link_mode", "");
  if (m == "server") linkMode = MODE_SERVER;
  else if (m == "client") linkMode = MODE_CLIENT;
  uint16_t port = p.getUShort("listen_port", 0);
  if (port) listenPort = port;
  String a = p.getString("allow_ip", "");
  if (a.length()) allowIp = a;
  p.end();
}

void showConfig() {
  LOG.printf("[NET] IP address: %s\n", myIp.length() ? myIp.c_str() : "none yet (not attached)");
  LOG.printf("[CFG] mode %s, device %s\n", linkMode == MODE_SERVER ? "server" : "client", DEVICE_ID.c_str());
  if (linkMode == MODE_SERVER) LOG.printf("[CFG] listen port %u, allow %s\n", listenPort, allowIp.c_str());
  else LOG.printf("[CFG] broker [%s]:%d\n", BRIDGE_HOST, BRIDGE_PORT);
}

// USB serial commands (one per line). Settings go to NVS, then a restart.
void serialCommands() {
  static String cmd;
  while (LOG.available()) {
    char c = LOG.read();
    if (c == '\r') continue;
    if (c != '\n') { if (cmd.length() < 200) cmd += c; continue; }
    String l = cmd; cmd = "";
    l.trim();
    if (!l.length()) continue;
    String arg = l.indexOf(' ') > 0 ? l.substring(l.indexOf(' ') + 1) : "";
    arg.trim();
    Preferences p;
    bool saved = false;
    if (l == "show") { showConfig(); continue; }
    if (l == "ip") { readIp(); LOG.printf("[NET] IP address: %s\n", myIp.length() ? myIp.c_str() : "none (not attached)"); continue; }
    if (l == "hold") { held = true; LOG.println("[CFG] bridge on hold - \"run\" resumes"); continue; }
    if (l == "run")  { held = false; LOG.println("[CFG] bridge running"); continue; }
    if (l.startsWith("at ") || l.startsWith("AT")) {   // modem passthrough (debug): print every line for 5 s
      String c = l.startsWith("at ") ? arg : l;
      LOG.println("[AT] > " + c);
      MODEM.print(c); MODEM.print("\r\n");
      String r;
      uint32_t t0 = millis();
      while (millis() - t0 < 5000) if (readLine(r, 5000 - (millis() - t0))) LOG.println("[AT] < " + r);
      continue;
    }
    if (l == "restart") { LOG.println("[CFG] restarting"); delay(200); ESP.restart(); }
    if (l.startsWith("mode ") && (arg == "client" || arg == "server")) {
      if (p.begin("amr_cfg", false)) { saved = p.putString("link_mode", arg) > 0; p.end(); }
    } else if (l.startsWith("port ") && arg.toInt() > 0 && arg.toInt() < 65536) {
      if (p.begin("amr_cfg", false)) { saved = p.putUShort("listen_port", (uint16_t)arg.toInt()) > 0; p.end(); }
    } else if (l.startsWith("allow ") && arg.length()) {
      if (p.begin("amr_cfg", false)) { saved = p.putString("allow_ip", arg) > 0; p.end(); }
    } else {
      LOG.println("[CFG] commands: show | mode client|server | port <n> | allow <ip,ip|*> | restart | ip | hold | run | at <AT command>");
      continue;
    }
    if (!saved) { LOG.println("[CFG] NVS write failed"); continue; }
    LOG.printf("[CFG] saved \"%s\" - restarting\n", l.c_str());
    delay(200);
    ESP.restart();
  }
}

// Is this caller in the allow list? IPv6 is compared as an address, so
// "2401:c080::1" matches "2401:C080:0000:...:0001".
bool ipAllowed(String ip) {
  ip.replace("\"", "");
  ip.trim();
  struct in6_addr want6, got6;
  bool got6ok = inet_pton(AF_INET6, ip.c_str(), &got6) == 1;
  int from = 0;
  while (from <= (int)allowIp.length()) {
    int comma = allowIp.indexOf(',', from);
    if (comma < 0) comma = allowIp.length();
    String a = allowIp.substring(from, comma);
    a.trim();
    from = comma + 1;
    if (!a.length()) continue;
    if (a == "*") return true;
    if (got6ok && inet_pton(AF_INET6, a.c_str(), &want6) == 1) {
      if (memcmp(&want6, &got6, sizeof(got6)) == 0) return true;
    } else if (a.equalsIgnoreCase(ip)) return true;
  }
  return false;
}

// ---------------- Modem line I/O ------------------------------------
// Every line read from the modem goes through here so URCs are never lost.
// connectID after the URC name: +QIURC: "recv",<id> / "closed",<id> / "incoming",<id>,...
int urcId(const String &l) {
  int c = l.indexOf(',');
  return c > 0 ? l.substring(c + 1).toInt() : -1;
}

void handleUrc(const String &l) {
  if (l.startsWith("+QIURC: \"recv\""))   { if (urcId(l) == sockId) dataPending = true; return; }
  if (l.startsWith("+QIURC: \"closed\"")) {
    int id = urcId(l);
    if (linkMode == MODE_SERVER && id == LISTEN_ID) { listenLost = true; LOG.println("[TCP] listener closed"); return; }
    if (id == sockId && (linkMode == MODE_CLIENT || linkUp)) { peerClosed = true; LOG.println("[TCP] closed by peer"); }
    return;
  }
  if (l.startsWith("+QIURC: \"pdpdeact\"")) {
    pdpLost = peerClosed = true;
    if (linkMode == MODE_SERVER) listenLost = true;
    LOG.println("[MDM] data context dropped by the network");
    return;
  }
  // +QIURC: "incoming",<connectID>,<serverID>,<remoteIP>,<remote_port>  (server mode)
  if (l.startsWith("+QIURC: \"incoming full\"")) { LOG.println("[TCP] incoming refused: modem has no free socket"); return; }
  if (l.startsWith("+QIURC: \"incoming\"")) {
    int c1 = l.indexOf(','), c2 = l.indexOf(',', c1 + 1), c3 = l.indexOf(',', c2 + 1), c4 = l.lastIndexOf(',');
    if (c1 < 0 || c2 < 0 || c3 < 0) return;
    int id = l.substring(c1 + 1).toInt();
    String ip = c4 > c3 ? l.substring(c3 + 1, c4) : l.substring(c3 + 1);
    for (int i = 0; i < 4; i++) if (incoming[i] < 0) { incoming[i] = id; incomingIp[i] = ip; return; }
    LOG.println("[TCP] incoming queue full - caller left open");   // closed at the next listener check
    return;
  }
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

bool modemAlive() {
  for (int i = 0; i < 5; i++) if (at("AT", 600)) return true;
  return false;
}

bool hardReset = true;          // next bring-up pulses HARD_RESET (boot, restart step)
bool modemReady = false;
uint32_t retryAt = 0, retryGap = RETRY_MIN_MS;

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
  return attach();
}

const char *regText(int st) {
  switch (st) {
    case 0: return "not searching";
    case 1: return "registered (home)";
    case 2: return "searching";
    case 3: return "DENIED by the network";
    case 4: return "unknown";
    case 5: return "registered (roaming)";
    default: return "?";
  }
}

// Registration state from a +CEREG line. The query answer is "+CEREG: <n>,<stat>,...";
// an unsolicited one is "+CEREG: <stat>,..." (its 2nd field is quoted or absent).
int regStat(const String &l) {
  int c1 = l.indexOf(',');
  String f1 = l.substring(8, c1 < 0 ? l.length() : c1);
  f1.trim();
  if (c1 < 0) return f1.toInt();
  int c2 = l.indexOf(',', c1 + 1);
  String f2 = l.substring(c1 + 1, c2 < 0 ? l.length() : c2);
  f2.trim();
  if (f2.length() && f2[0] != '"') return f2.toInt();   // query form
  return f1.toInt();                                    // unsolicited form
}

// Wait for registration, attach, log signal, cell and address. Every change of the
// registration state is logged with the raw +CEREG line (n=5 adds the reject cause
// when the network refuses the attach). A modem that has stopped searching
// (stat 0) for REG_KICK_MS is pushed with AT+CFUN=0/1.
#define REG_KICK_MS 30000UL
bool attach() {
  String l;
  if (!at("AT+CEREG=5", 1000)) at("AT+CEREG=2", 1000);
  uint32_t t = millis(), idleSince = millis();
  bool reg = false;
  int last = -1;
  while (millis() - t < REG_WAIT_MS) {
    if (at("AT+CEREG?", 1000, &l, "+CEREG:")) {
      int st = regStat(l);
      if (st != last) {
        LOG.printf("[MDM] %lu s: %s (%s)\n", (unsigned long)((millis() - t) / 1000), regText(st), l.c_str());
        last = st;
        idleSince = millis();
      }
      if (st == 1 || st == 5) { reg = true; break; }
      if (st == 0 && millis() - idleSince > REG_KICK_MS) {
        // AT+COPS=0 is not used: on the BC65 it blocked the AT port for minutes.
        LOG.println("[MDM] not searching - AT+CFUN=0/1 (restart the search)");
        at("AT+CFUN=0", 15000); delay(2000); at("AT+CFUN=1", 15000);
        idleSince = millis();
      }
    }
    feed();
    delay(2000);
  }
  if (!reg) {
    if (at("AT+CEER", 1000, &l, "+CEER:")) LOG.println("[MDM] last error " + l);
    if (at("AT+CSQ", 1000, &l, "+CSQ:")) LOG.println("[MDM] " + l);
    LOG.printf("[MDM] not registered after %lu s (last state: %s)\n", REG_WAIT_MS / 1000, regText(last));
    return false;
  }
  at("AT+CGATT=1", 10000);
  if (at("AT+CSQ", 1000, &l, "+CSQ:")) LOG.println("[MDM] " + l);
  if (at("AT+QENG=0", 2000, &l, "+QENG:")) LOG.println("[MDM] cell " + l);
  readIp();
  LOG.printf("[NET] IP address: %s\n", myIp.length() ? myIp.c_str() : "none");
  LOG.println("[MDM] registered + attached");
  pdpLost = false;
  return true;
}

// Board address from +CGPADDR: <cid>,"<ipv4>","<ipv6>": the last non-empty quoted field.
// Kept as is when the modem does not answer.
void readIp() {
  String l;
  if (!at("AT+CGPADDR", 2000, &l, "+CGPADDR:")) return;
  String ip = "";
  int q = l.indexOf('"');
  while (q >= 0) {
    int e = l.indexOf('"', q + 1);
    if (e < 0) break;
    if (e > q + 1) ip = l.substring(q + 1, e);
    q = l.indexOf('"', e + 1);
  }
  ip.toLowerCase();
  myIp = ip;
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
bool closeSock(int id, uint32_t timeoutMs = 5000) {
  char cmd[24];
  snprintf(cmd, sizeof(cmd), "AT+QICLOSE=%d", id);
  return at(cmd, timeoutMs);
}

void tcpClose() {
  closeSock(sockId);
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
  snprintf(cmd, sizeof(cmd), "AT+QIRD=%d,%d", sockId, maxLen);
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
    snprintf(cmd, sizeof(cmd), "AT+QISEND=%d,%u", sockId, (unsigned)chunk);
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
  String hello = "{\"type\":\"BRIDGE_HELLO\",\"deviceId\":\"" + DEVICE_ID +
                 "\",\"signature\":\"" + hmacHex(SHARED_SECRET, DEVICE_ID + "|" + nonce) +
                 "\",\"boot\":" + boot + "}\n";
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
  loadLinkConfig();
  showConfig();
  if (linkMode == MODE_SERVER) sockId = -1;          // no caller yet
  LOG.println("[CFG] type \"help\" for commands");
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

// Socket state from AT+QISTATE=1,<id>: 2 = connected, 3 = listening, other = not usable,
// SOCK_GONE = no +QISTATE line (no socket), SOCK_UNKNOWN = ERROR / no answer (proves nothing).
#define SOCK_GONE    -1
#define SOCK_UNKNOWN -2
int sockState(int id) {
  char cmd[24];
  snprintf(cmd, sizeof(cmd), "AT+QISTATE=1,%d\r\n", id);
  MODEM.print(cmd);
  String l;
  int r = waitLine(3000, "+QISTATE:", "OK", "ERROR", &l);
  if (r == 2 || r < 0) return SOCK_UNKNOWN;
  if (r == 1) return SOCK_GONE;
  waitLine(2000, "OK", "ERROR");
  int c = -1;
  for (int i = 0; i < 5 && (c = l.indexOf(',', c + 1)) >= 0; i++) {}
  return c >= 0 ? l.substring(c + 1).toInt() : SOCK_UNKNOWN;
}

// Quiet link: does the modem still have the socket? An unknown answer is ignored.
void linkCheck() {
  lastCheck = millis();
  int state = sockState(sockId);
  if (state == 2 || state == SOCK_UNKNOWN) return;
  LOG.printf("[TCP] link check: socket %s - closing\n", state == SOCK_GONE ? "gone" : "not connected");
  peerClosed = true;
}

// ---------------- Server mode ------------------------------------------
// Listener bind address: the BC65 manual's IPv4 example is 127.0.0.1; with
// protocol_type 1 (IPv6) it may want an IPv6 one. Try each, keep what works.
const char *LISTEN_ADDRS[] = { "::", "::1", "127.0.0.1" };
int listenAddr = 0;

bool listenOpen() {
  listenLost = false;
  for (int i = 0; i < 4; i++) incoming[i] = -1;
  closeSock(LISTEN_ID, 3000);
  for (int tries = 0; tries < 3; tries++) {
    char cmd[96];
    snprintf(cmd, sizeof(cmd), "AT+QIOPEN=1,%d,\"TCP LISTENER\",\"%s\",0,%u,0,1", LISTEN_ID, LISTEN_ADDRS[listenAddr], listenPort);
    LOG.printf("[TCP] %s\n", cmd);
    MODEM.print(cmd); MODEM.print("\r\n");
    String hit;
    if (waitLine(5000, "OK", "ERROR") == 0 && waitLine(QIOPEN_WAIT_MS, "+QIOPEN:", nullptr, nullptr, &hit) == 0) {
      if (hit.startsWith("+QIOPEN: 1,0")) {
        listening = true;
        lastCheck = millis();
        LOG.printf("[TCP] listening - dial [%s]:%u\n", myIp.c_str(), listenPort);
        return true;
      }
      LOG.println("[TCP] listener failed: " + hit);
    } else LOG.println("[TCP] listener: no result");
    closeSock(LISTEN_ID, 3000);
    listenAddr = (listenAddr + 1) % 3;                // next bind address
  }
  return false;
}

void sessionEnd(const char *why) {
  LOG.printf("[BRIDGE] session %s (tx %lu B, rx %lu B)\n", why, (unsigned long)txBytes, (unsigned long)rxBytes);
  tcpClose();
  digitalWrite(METER_DTR_PIN, !DTR_ACTIVE);
  peerClosed = dataPending = false;
  sockId = -1;                                        // no caller
}

// Take the callers the listener reported: keep one allowed caller, close the rest.
void acceptCallers() {
  for (int i = 0; i < 4; i++) {
    if (incoming[i] < 0) continue;
    int id = incoming[i];
    String ip = incomingIp[i];
    incoming[i] = -1;
    if (!ipAllowed(ip)) {
      rejected++;
      LOG.printf("[TCP] caller %s not allowed - closed\n", ip.c_str());
      closeSock(id);
      continue;
    }
    if (linkUp) {
      LOG.printf("[TCP] caller %s refused - session busy\n", ip.c_str());
      closeSock(id);
      continue;
    }
    sockId = id;
    linkUp = true;
    peerClosed = false;
    dataPending = true;                               // bytes may have come before the accept
    mlen = 0;
    while (Meter.available()) Meter.read();           // stale meter bytes belong to nobody
    txBytes = rxBytes = 0;
    sessions++;
    lastTraffic = lastCheck = millis();
    digitalWrite(METER_DTR_PIN, DTR_ACTIVE);
    LOG.printf("[BRIDGE] session %lu from %s (socket %d) - transparent mode\n", (unsigned long)sessions, ip.c_str(), id);
  }
}

// Listener health: reopen it when the modem no longer has it. Sockets the
// queue could not hold are closed here too.
void listenCheck() {
  lastCheck = millis();
  int state = sockState(LISTEN_ID);
  if (state != 3 && state != SOCK_UNKNOWN) {
    LOG.printf("[TCP] listener check: %s - reopening\n", state == SOCK_GONE ? "gone" : "not listening");
    listenLost = true;
    return;
  }
  for (int id = 0; id < 5; id++) {                    // BC65 connectIDs 0-4
    if (id == LISTEN_ID || (linkUp && id == sockId)) continue;
    bool queued = false;
    for (int i = 0; i < 4; i++) if (incoming[i] == id) queued = true;
    if (queued) continue;
    int s = sockState(id);
    if (s == 2) { LOG.printf("[TCP] stray socket %d - closed\n", id); closeSock(id); }
  }
}

void serverLoop() {
  if (!listening) {
    if (millis() < retryAt) return;
    if (!modemReady) modemReady = modemUp();
    else if (pdpLost && !reattach()) modemReady = false;
    if (modemReady && listenOpen()) {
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
  if (MODEM.available()) readLine(l, 20);            // URCs
  acceptCallers();

  if (listenLost) {
    if (linkUp) sessionEnd("ended: listener lost");
    closeSock(LISTEN_ID, 3000);
    listening = false;
    retryAt = millis() + RETRY_MIN_MS;
    return;
  }
  if (!linkUp) {
    while (Meter.available()) Meter.read();          // nobody to send meter bytes to
    if (millis() - lastCheck > LINK_CHECK_MS) listenCheck();
    return;
  }

  if (dataPending) { dataPending = false; pumpTcpToMeter(); }
  pumpMeterToTcp();
  if (peerClosed) { sessionEnd("closed"); return; }
  if (millis() - lastTraffic > SESSION_IDLE_MS && mlen == 0) { sessionEnd("idle - closed"); return; }
  if (mlen == 0 && millis() - lastTraffic > LINK_CHECK_MS && millis() - lastCheck > LINK_CHECK_MS) {
    linkCheck();                                      // the caller's socket
    if (!peerClosed) listenCheck();
  }
}

void clientLoop() {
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

void loop() {
  feed();
  serialCommands();
  if (held) { delay(10); return; }
  if (linkMode == MODE_SERVER) serverLoop();
  else clientLoop();
}
