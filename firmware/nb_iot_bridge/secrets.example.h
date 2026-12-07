// Copy to secrets.h and set the secret from server/devices.json.
// The board logs in with its modem's IMEI as the device ID (register it on the
// server under that IMEI); BRIDGE_DEVICE_ID is used only while the IMEI cannot be
// read. NVS "amr_cfg" device_id / shared_secret override these at runtime.
#pragma once
#define BRIDGE_DEVICE_ID     "TEST_DEVICE_001"
#define BRIDGE_SHARED_SECRET "CHANGE_ME_TEST_SECRET"
