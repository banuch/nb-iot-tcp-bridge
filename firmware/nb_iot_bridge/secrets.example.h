// Copy to secrets.h and set the device ID / secret from server/devices.json.
// NVS "amr_cfg" (device_id / shared_secret) overrides these at runtime.
// The secret signs the HELLO (client mode) and the UDP announce (server mode).
// Optional overrides (else the sketch defaults):
//   #define LINK_MODE   1                 // 0 client (default), 1 server (UDP)
//   #define LISTEN_PORT 4059              // server: the board's UDP port
//   #define PEER_IP     "2401:c080:2400:1480:5400:6ff:fe3d:7402"   // server: the broker
//   #define PEER_PORT   5000              // server: broker UDP port
#pragma once
#define BRIDGE_DEVICE_ID     "TEST_DEVICE_001"
#define BRIDGE_SHARED_SECRET "CHANGE_ME_TEST_SECRET"
