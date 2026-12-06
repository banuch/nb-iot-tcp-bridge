// Copy to secrets.h and set the device ID / secret from server/devices.json.
// NVS "amr_cfg" (device_id / shared_secret) overrides these at runtime.
// The credentials are used in client mode (HELLO to the broker). Server mode
// (LINK_MODE=1) needs no secret: callers are kept only if in ALLOW_IP.
// Optional overrides (else the sketch defaults):
//   #define LINK_MODE   1                 // 0 client (default), 1 server
//   #define LISTEN_PORT 4059
//   #define ALLOW_IP    "2401:c080:2400:1480:5400:6ff:fe3d:7402"   // comma list, "*" = anyone
#pragma once
#define BRIDGE_DEVICE_ID     "TEST_DEVICE_001"
#define BRIDGE_SHARED_SECRET "CHANGE_ME_TEST_SECRET"
