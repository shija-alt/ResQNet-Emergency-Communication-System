#pragma once
#include "Arduino.h"
#define WIFI_STA 1
#define WIFI_AP 2
#define WIFI_AP_STA 3
class SimWiFi {
 public:
  bool mode(int) { return true; }
  void setSleep(bool) {}
  bool softAP(const char*, const char*, int = 1) { return true; }
  IPAddress softAPIP() { return IPAddress(); }
  String macAddress();
};
extern SimWiFi WiFi;
