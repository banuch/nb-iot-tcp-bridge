// =====================================================================
//  NB-IoT TCP Bridge - Standalone Test Sketch (ESP32-S3 + Quectel BC65)
//  Board: ESP32S3 Dev Module (FQBN esp32:esp32:esp32s3)
//  Extracted from: 09_general_files/amr_code_s3_test_nbiot/NB_IOT.ino
//
//  What it tests (no DLMS meter / Bluetooth needed):
//    1. Modem power-up / reset sequence (same pins as AMR board)
//    2. Basic AT, SIM, signal, network registration, PDP attach
//    3. Network time (AT+CCLK?) -> ESP32 RTC
//    4. TCP open to server (AT+QIOPEN)
//    5. TIME_SYNC request + response read (AT+QISEND / AT+QIRD)
//    6. METER_DATA upload with sample (random) readings, HMAC-SHA256 signed
//
//  Serial monitor @ 9600 baud, line ending "Newline". Commands:
//    1  -> full test (init + TIME_SYNC + METER_DATA)
//    2  -> modem init + network checks only
//    3  -> TIME_SYNC only
//    4  -> METER_DATA only (sample data)
//    5  -> AT passthrough mode (type AT commands directly, "exit" to leave)
//    h  -> help
// =====================================================================

#include <Arduino.h>
#include <mbedtls/md.h>
#include <time.h>
#include <sys/time.h>
#include <Preferences.h>

// ---------------- Serial ports / pins (same as AMR board) ------------
#define DEBUG_SERIAL Serial
#define MODEM        Serial1

#define MODEM_TX_PIN 17  // ESP32 TX  -> modem RX
#define MODEM_RX_PIN 18  // ESP32 RX  <- modem TX
#define MODEM_PWRKEY 10  // PWRKEY via transistor: HIGH 800 ms = power on/off
#define RXD2 MODEM_RX_PIN
#define TXD2 MODEM_TX_PIN

#if defined(CONFIG_IDF_TARGET_ESP32S3) && (RXD2 == 19 || RXD2 == 20 || TXD2 == 19 || TXD2 == 20)
#error "GPIO19/20 are the ESP32-S3 USB D-/D+ pins. Using them for the modem UART crashes the board (TG1WDT boot loop). Set RXD2/TXD2 to the real modem pins."
#endif

// ESP32-S3 board pin map
#define HARD_RESET 47    // LOW active reset (output)
#define NIC_READY  37    // LOW = ready, HIGH = not ready (input)
#define PUSH_DATA  36    // LOW push mode, HIGH idle (output)
#define WAKE_UP    48    // rising edge LOW->HIGH wake (output)  old 22
#define POWER_FAIL 38    // LOW power fail, HIGH idle (output)

// ---------------- Server config --------------------------------------
const char *SERVER_HOST = "2603:1040:c01:10::6f";   // same as production code
const int   SERVER_PORT = 3004;

// Test credentials. If the device was provisioned via Bluetooth in the
// main firmware, the values stored in NVS ("amr_cfg") are used instead.
String DEVICE_ID     = "TEST_DEVICE_001";
String SHARED_SECRET = "CHANGE_ME_TEST_SECRET";

// ---------------- Helpers --------------------------------------------
bool timeIsSynced = false;

// Send an AT command and print everything the modem says for `wait` ms.
// Returns the captured response.
String sendAT(const char *cmd, uint32_t wait = 1000) {
  DEBUG_SERIAL.print(">> ");
  DEBUG_SERIAL.println(cmd);
  MODEM.println(cmd);

  String resp;
  uint32_t t = millis();
  while (millis() - t < wait) {
    while (MODEM.available()) {
      char c = MODEM.read();
      resp += c;
      DEBUG_SERIAL.write(c);
    }
  }
  DEBUG_SERIAL.println();
  return resp;
}

// Wait until `resp` appears in modem output. Returns true if found.
bool waitFor(const char *resp, uint32_t timeout = 5000) {
  DEBUG_SERIAL.print("Waiting for: ");
  DEBUG_SERIAL.println(resp);

  String buf;
  uint32_t start = millis();
  while (millis() - start < timeout) {
    while (MODEM.available()) {
      char c = MODEM.read();
      DEBUG_SERIAL.write(c);
      buf += c;
      if (buf.indexOf(resp) != -1) {
        DEBUG_SERIAL.println("\n[OK] found");
        return true;
      }
      if (buf.indexOf("ERROR") != -1) {
        DEBUG_SERIAL.println("\n[FAIL] modem returned ERROR");
        return false;
      }
    }
  }
  DEBUG_SERIAL.println("\n[FAIL] timeout");
  return false;
}

String generateSignature(const String &data) {
  byte hmac[32];
  mbedtls_md_context_t ctx;
  mbedtls_md_init(&ctx);
  mbedtls_md_setup(&ctx, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 1);
  mbedtls_md_hmac_starts(&ctx, (const unsigned char *)SHARED_SECRET.c_str(), SHARED_SECRET.length());
  mbedtls_md_hmac_update(&ctx, (const unsigned char *)data.c_str(), data.length());
  mbedtls_md_hmac_finish(&ctx, hmac);
  mbedtls_md_free(&ctx);

  String sig;
  char hex[3];
  for (int i = 0; i < 32; i++) {
    sprintf(hex, "%02x", hmac[i]);
    sig += hex;
  }
  return sig;
}

void loadCredentials() {
  Preferences prefs;
  if (prefs.begin("amr_cfg", true)) {
    String id  = prefs.getString("device_id", "");
    String sec = prefs.getString("shared_secret", "");
    prefs.end();
    if (id.length() && sec.length()) {
      DEVICE_ID = id;
      SHARED_SECRET = sec;
      DEBUG_SERIAL.println("Credentials loaded from NVS");
      return;
    }
  }
  DEBUG_SERIAL.println("[WARN] No NVS credentials - using test values in sketch");
}

// ---------------- Modem ----------------------------------------------
// Same as nic_ini() in DLMS_CODE.ino - production setup() runs this
// before initializeModem(). Leaves WAKE_UP HIGH (LOW->HIGH rising edge).
void nic_ini() {
  digitalWrite(POWER_FAIL, HIGH);
  delay(200);
  digitalWrite(HARD_RESET, HIGH);
  delay(200);
  digitalWrite(HARD_RESET, LOW);
  delay(200);
  digitalWrite(HARD_RESET, HIGH);
  delay(300);
  delay(200);
  digitalWrite(WAKE_UP, LOW);
  delay(200);
  digitalWrite(WAKE_UP, HIGH);
  delay(200);
  digitalWrite(PUSH_DATA, HIGH);
  delay(200);
}

// Same pin sequence as initializeModem() in production NB_IOT.ino
void modemPowerSequence() {
  DEBUG_SERIAL.println("\n--- Modem reset / wake sequence ---");
  nic_ini();

  digitalWrite(POWER_FAIL, HIGH);
  delay(200);

  digitalWrite(HARD_RESET, LOW);
  delay(200);
  digitalWrite(HARD_RESET, HIGH);
  delay(2000);

  digitalWrite(WAKE_UP, HIGH);
  delay(10);
  digitalWrite(WAKE_UP, LOW);

  DEBUG_SERIAL.print("NIC_READY pin = ");
  DEBUG_SERIAL.println(digitalRead(NIC_READY) == LOW ? "LOW (ready)" : "HIGH (not ready)");
}

bool modemAlive() {
  for (int i = 0; i < 5; i++) {
    String r = sendAT("AT", 500);
    if (r.indexOf("OK") != -1) return true;
    delay(500);
  }
  return false;
}

// Poll AT+CEREG? until registered (stat 1 = home, 5 = roaming)
bool waitForNetwork(uint32_t timeoutMs = 60000) {
  uint32_t start = millis();
  while (millis() - start < timeoutMs) {
    String r = sendAT("AT+CEREG?", 1000);
    int p = r.indexOf("+CEREG:");
    if (p != -1) {
      int comma = r.indexOf(',', p);
      if (comma != -1) {
        int stat = r.substring(comma + 1, comma + 2).toInt();
        if (stat == 1 || stat == 5) {
          DEBUG_SERIAL.println("[OK] Registered on network");
          return true;
        }
      }
    }
    delay(2000);
  }
  DEBUG_SERIAL.println("[FAIL] Not registered on network");
  return false;
}

void printSignal() {
  String r = sendAT("AT+CSQ", 500);
  int p = r.indexOf("+CSQ:");
  if (p != -1) {
    int rssi = r.substring(p + 5, r.indexOf(',', p)).toInt();
    DEBUG_SERIAL.print("RSSI index: ");
    DEBUG_SERIAL.print(rssi);
    if (rssi == 99) DEBUG_SERIAL.println(" (unknown / no signal)");
    else {
      DEBUG_SERIAL.print("  ~");
      DEBUG_SERIAL.print(-113 + 2 * rssi);
      DEBUG_SERIAL.println(" dBm");
    }
  }
}

bool initializeModem() {
  DEBUG_SERIAL.println("\n=== Initializing Modem ===");
  modemPowerSequence();

  if (!modemAlive()) {
    // Modem is off: press PWRKEY (GPIO10, via transistor, same as
    // client/firmware modem.ino). Only when silent - a press on a running
    // modem turns it OFF.
    DEBUG_SERIAL.println("No AT response - PWRKEY pulse on GPIO" + String(MODEM_PWRKEY));
    digitalWrite(MODEM_PWRKEY, HIGH);
    delay(800);
    digitalWrite(MODEM_PWRKEY, LOW);
    delay(5000);
    if (!modemAlive()) {
      DEBUG_SERIAL.println("[FAIL] Modem not responding to AT");
      return false;
    }
  }
  sendAT("ATE0");          // echo off (cleaner parsing)
  sendAT("AT+CGMR");       // firmware version
  sendAT("AT+CIMI");       // IMSI
  sendAT("AT+CPIN?");      // SIM status
  sendAT("AT+CFUN=1", 2000);
  printSignal();

  if (!waitForNetwork()) return false;

  sendAT("AT+CGDCONT?");
  sendAT("AT+CGATT=1", 2000);
  sendAT("AT+CGATT?");
  sendAT("AT+CGPADDR");    // assigned IP
  sendAT("AT+CTZU=1");     // auto time-zone update (NITZ)

  setESP32TimeFromModem();
  DEBUG_SERIAL.println("[OK] Modem initialized");
  return true;
}

// ---------------- Time -----------------------------------------------
String getNetworkTime() {
  String r = sendAT("AT+CCLK?", 500);   // +CCLK: "26/02/24,20:15:06+22"
  int s = r.indexOf('"');
  int e = r.indexOf('"', s + 1);
  if (s != -1 && e != -1) return r.substring(s + 1, e);
  return "";
}

void setESP32TimeFromModem() {
  String t = getNetworkTime();
  if (t.length() < 17 || t.startsWith("00/") || t.startsWith("70/")) {
    DEBUG_SERIAL.println("[WARN] Network time not available yet");
    return;
  }
  struct tm ti = {};
  ti.tm_year = t.substring(0, 2).toInt() + 2000 - 1900;
  ti.tm_mon  = t.substring(3, 5).toInt() - 1;
  ti.tm_mday = t.substring(6, 8).toInt();
  ti.tm_hour = t.substring(9, 11).toInt();
  ti.tm_min  = t.substring(12, 14).toInt();
  ti.tm_sec  = t.substring(15, 17).toInt();

  struct timeval tv = { mktime(&ti), 0 };
  settimeofday(&tv, NULL);
  timeIsSynced = true;

  DEBUG_SERIAL.println("[OK] ESP32 time set from modem: " + t);
}

String getCurrentTime() {
  if (!timeIsSynced) return "Time not synced";
  time_t now;
  time(&now);
  struct tm ti;
  localtime_r(&now, &ti);
  char buf[32];
  strftime(buf, sizeof(buf), "%d/%m/%Y %H:%M:%S", &ti);
  return String(buf);
}

// ---------------- TCP ------------------------------------------------
bool connectToServer() {
  DEBUG_SERIAL.println("\n=== Connecting to Server ===");
  sendAT("AT+QICLOSE=0", 1000);   // make sure socket 0 is free

  char cmd[128];
  snprintf(cmd, sizeof(cmd), "AT+QIOPEN=1,0,\"TCP\",\"%s\",%d,0,0,1", SERVER_HOST, SERVER_PORT);
  MODEM.println(cmd);
  DEBUG_SERIAL.print(">> ");
  DEBUG_SERIAL.println(cmd);

  if (!waitFor("+QIOPEN: 0,0", 15000)) {
    DEBUG_SERIAL.println("[FAIL] TCP connect failed");
    return false;
  }
  DEBUG_SERIAL.println("[OK] Connected to server");
  return true;
}

void closeSocket() {
  sendAT("AT+QICLOSE=0", 3000);
}

bool tcpSend(const String &payload) {
  String cmd = "AT+QISEND=0," + String(payload.length());
  MODEM.println(cmd);
  DEBUG_SERIAL.println(">> " + cmd);

  if (!waitFor(">", 3000)) return false;
  MODEM.print(payload);
  DEBUG_SERIAL.println(">> [payload sent]");
  return waitFor("SEND OK", 10000);
}

String tcpReceive(uint32_t waitUrcMs = 10000) {
  DEBUG_SERIAL.println("Waiting for server response...");
  if (!waitFor("+QIURC: \"recv\"", waitUrcMs)) return "";

  delay(200);
  MODEM.println("AT+QIRD=0,1000");
  DEBUG_SERIAL.println(">> AT+QIRD=0,1000");

  String resp;
  uint32_t t = millis();
  while (millis() - t < 3000) {
    while (MODEM.available()) {
      char c = MODEM.read();
      resp += c;
      DEBUG_SERIAL.write(c);
      t = millis();
    }
  }
  DEBUG_SERIAL.println();
  return resp;
}

// ---------------- Messages -------------------------------------------
String buildMessage(const char *type, const char *bodyKey, const String &body) {
  String sig = generateSignature(body);
  String m = "{";
  m += "\"type\":\"" + String(type) + "\",";
  m += "\"deviceId\":\"" + DEVICE_ID + "\",";
  m += "\"signature\":\"" + sig + "\",";
  m += "\"" + String(bodyKey) + "\":" + body;
  m += "}\n";                       // newline = message delimiter
  return m;
}

// Sample compact payload in the same "|"-separated format as
// buildDLMSCompactPayload() in the production firmware.
String buildSampleCompactPayload() {
  String s;
  s.reserve(900);
  float kwh = random(10000, 500000) / 10.0;
  s += "MTR" + String(random(100000, 999999)) + "|";   // meter SNO
  s += "TestMeter_v2.0|";                              // make
  s += String(1.0, 3) + "|";                           // MF
  s += String(kwh, 3) + "|";                           // KWH
  s += String(0.0, 3) + "|";                           // KWHE
  s += String(kwh * 1.08, 3) + "|";                    // KVAH
  s += String(0.0, 3) + "|";                           // KVAHE
  s += String(12.5, 3) + "/241123103000|";             // MDKW / dt
  s += String(0.0, 3) + "/241123103000|";              // MDKWE / dt
  s += String(13.4, 3) + "/241123103000|";             // MDKVA / dt
  s += String(0.0, 3) + "/241123103000|";              // MDKVAE / dt
  s += String(321.5, 3) + "|";                         // KVARH lag
  s += String(45.2, 3) + "|";                          // KVARH lead
  s += String(random(2070, 2530) / 10.0, 1) + "|";     // R vol
  s += String(random(2070, 2530) / 10.0, 1) + "|";     // Y vol
  s += String(random(2070, 2530) / 10.0, 1) + "|";     // B vol
  s += String(random(50, 1000) / 10.0, 3) + "|";       // R cur
  s += String(random(50, 1000) / 10.0, 3) + "|";       // Y cur
  s += String(random(50, 1000) / 10.0, 3) + "|";       // B cur
  s += String(random(70, 100) / 100.0, 3) + "|";       // PF
  s += String(random(495, 505) / 10.0, 2) + "|";       // FRQ
  for (int blk = 0; blk < 4; blk++)                    // KWH/KVAH/KW/KVA TOD x8
    for (int i = 0; i < 8; i++)
      s += String(kwh / 8.0, 3) + "/241123000000|";
  return s;
}

bool testTimeSync() {
  DEBUG_SERIAL.println("\n=== TEST: TIME_SYNC ===");
  if (!connectToServer()) return false;

  String msg = buildMessage("TIME_SYNC", "payload", "{}");
  DEBUG_SERIAL.print("Message: ");
  DEBUG_SERIAL.print(msg);

  bool ok = tcpSend(msg);
  String resp = ok ? tcpReceive() : "";
  closeSocket();

  if (resp.indexOf("\"status\":\"success\"") != -1) {
    int p = resp.indexOf("\"utc\":\"");
    if (p != -1) {
      String utc = resp.substring(p + 7, resp.indexOf('"', p + 7));
      DEBUG_SERIAL.println("[PASS] Server UTC time: " + utc);
    } else {
      DEBUG_SERIAL.println("[PASS] TIME_SYNC success");
    }
    return true;
  }
  DEBUG_SERIAL.println("[FAIL] TIME_SYNC - no success response");
  return false;
}

bool testMeterData() {
  DEBUG_SERIAL.println("\n=== TEST: METER_DATA (sample) ===");
  if (!connectToServer()) return false;

  String readings = "{\"readings\":{\"raw_data\":\"" + buildSampleCompactPayload() + "\"}}";
  String msg = buildMessage("METER_DATA", "readings", readings);
  DEBUG_SERIAL.print("Message: ");
  DEBUG_SERIAL.print(msg);
  DEBUG_SERIAL.println("Length: " + String(msg.length()));

  bool ok = tcpSend(msg);
  closeSocket();
  DEBUG_SERIAL.println(ok ? "[PASS] METER_DATA sent" : "[FAIL] METER_DATA send failed");
  return ok;
}

void runFullTest() {
  bool init = initializeModem();
  bool ts   = init && testTimeSync();
  bool md   = init && testMeterData();

  DEBUG_SERIAL.println("\n========== TEST SUMMARY ==========");
  DEBUG_SERIAL.println(String("Modem init : ") + (init ? "PASS" : "FAIL"));
  DEBUG_SERIAL.println(String("TIME_SYNC  : ") + (ts ? "PASS" : "FAIL"));
  DEBUG_SERIAL.println(String("METER_DATA : ") + (md ? "PASS" : "FAIL"));
  DEBUG_SERIAL.println("ESP32 time : " + getCurrentTime());
  DEBUG_SERIAL.println("==================================");
}

// AT passthrough: whatever you type goes to the modem, modem output is echoed
void atPassthrough() {
  DEBUG_SERIAL.println("\n=== AT passthrough (type 'exit' to leave) ===");
  String line;
  while (true) {
    while (MODEM.available()) DEBUG_SERIAL.write(MODEM.read());
    while (DEBUG_SERIAL.available()) {
      char c = DEBUG_SERIAL.read();
      if (c == '\r') continue;
      if (c == '\n') {
        line.trim();
        if (line.equalsIgnoreCase("exit")) {
          DEBUG_SERIAL.println("Leaving passthrough");
          return;
        }
        if (line.length()) {
          DEBUG_SERIAL.println(">> " + line);
          MODEM.println(line);
        }
        line = "";
      } else {
        line += c;
      }
    }
  }
}

void printHelp() {
  DEBUG_SERIAL.println("\nNB-IoT test commands:");
  DEBUG_SERIAL.println("  1 - full test (init + TIME_SYNC + METER_DATA)");
  DEBUG_SERIAL.println("  2 - modem init + network checks only");
  DEBUG_SERIAL.println("  3 - TIME_SYNC only");
  DEBUG_SERIAL.println("  4 - METER_DATA only (sample data)");
  DEBUG_SERIAL.println("  5 - AT passthrough");
  DEBUG_SERIAL.println("  h - help");
}

// ---------------- Arduino --------------------------------------------
void setup() {
  pinMode(MODEM_PWRKEY, OUTPUT);
  digitalWrite(MODEM_PWRKEY, LOW);
  pinMode(HARD_RESET, OUTPUT);
  pinMode(NIC_READY, INPUT);
  pinMode(PUSH_DATA, OUTPUT);
  pinMode(WAKE_UP, OUTPUT);
  pinMode(POWER_FAIL, OUTPUT);

  DEBUG_SERIAL.begin(9600);
  MODEM.begin(9600, SERIAL_8N1, RXD2, TXD2);
  delay(500);
  randomSeed(esp_random());

  DEBUG_SERIAL.println("\n##### NB-IoT TCP Bridge Test #####");
  loadCredentials();
  DEBUG_SERIAL.println("Device ID : " + DEVICE_ID);
  DEBUG_SERIAL.println("Server    : [" + String(SERVER_HOST) + "]:" + String(SERVER_PORT));
  printHelp();
}

void loop() {
  if (DEBUG_SERIAL.available()) {
    char c = DEBUG_SERIAL.read();
    switch (c) {
      case '1': runFullTest(); break;
      case '2': initializeModem(); break;
      case '3': testTimeSync(); break;
      case '4': testMeterData(); break;
      case '5': atPassthrough(); break;
      case 'h': case 'H': printHelp(); break;
      default: break;
    }
  }
  // forward any unsolicited modem URCs to the monitor
  while (MODEM.available()) DEBUG_SERIAL.write(MODEM.read());
}
