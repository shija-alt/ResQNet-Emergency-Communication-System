// Host simulation of the small part of the Arduino-ESP32 API used by the
// ResQNet sketches. NOT for the real boards - only for running the firmware
// logic on a PC (see firmware/host_sim/README.md).
#pragma once
#include <algorithm>
#include <cmath>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

// Like the real Arduino-ESP32 core, Arduino.h brings in FreeRTOS.
#include "freertos/FreeRTOS.h"

typedef uint8_t byte;

class String {
 public:
  std::string s;
  String() {}
  String(const char* c) : s(c ? c : "") {}
  String(const std::string& x) : s(x) {}
  String(const String&) = default;
  String& operator=(const String&) = default;
  explicit String(char c) : s(1, c) {}
  explicit String(unsigned char v, unsigned char = 10) : s(std::to_string((unsigned)v)) {}
  explicit String(int v, unsigned char = 10) : s(std::to_string(v)) {}
  explicit String(unsigned int v, unsigned char = 10) : s(std::to_string(v)) {}
  explicit String(long v, unsigned char = 10) : s(std::to_string(v)) {}
  explicit String(unsigned long v, unsigned char = 10) : s(std::to_string(v)) {}
  explicit String(long long v, unsigned char = 10) : s(std::to_string(v)) {}
  explicit String(unsigned long long v, unsigned char = 10) : s(std::to_string(v)) {}
  explicit String(float v, unsigned char dec = 2) { fmt((double)v, dec); }
  explicit String(double v, unsigned char dec = 2) { fmt(v, dec); }

  const char* c_str() const { return s.c_str(); }
  unsigned int length() const { return (unsigned int)s.size(); }
  char operator[](unsigned int i) const { return i < s.size() ? s[i] : 0; }
  String substring(unsigned int from) const { return from < s.size() ? String(s.substr(from)) : String(); }
  String substring(unsigned int from, unsigned int to) const {
    if (from > to) std::swap(from, to);
    if (from >= s.size()) return String();
    return String(s.substr(from, std::min<size_t>(to, s.size()) - from));
  }
  void trim() {
    size_t a = s.find_first_not_of(" \t\r\n"), b = s.find_last_not_of(" \t\r\n");
    s = (a == std::string::npos) ? "" : s.substr(a, b - a + 1);
  }
  long toInt() const { return atol(s.c_str()); }
  String& operator+=(const String& o) { s += o.s; return *this; }
  String& operator+=(const char* o) { s += (o ? o : ""); return *this; }
  String& operator+=(char c) { s += c; return *this; }
  bool operator==(const String& o) const { return s == o.s; }
  bool operator==(const char* o) const { return s == (o ? o : ""); }
  bool operator!=(const String& o) const { return s != o.s; }
  bool operator!=(const char* o) const { return s != (o ? o : ""); }

 private:
  void fmt(double v, unsigned char dec) {
    char b[64];
    snprintf(b, sizeof b, "%.*f", (int)dec, v);
    s = b;
  }
};
inline String operator+(const String& a, const String& b) { return String(a.s + b.s); }
inline String operator+(const String& a, const char* b) { return String(a.s + (b ? b : "")); }
inline String operator+(const char* a, const String& b) { return String(std::string(a ? a : "") + b.s); }
inline String operator+(const String& a, char c) { return String(a.s + c); }

class IPAddress {
 public:
  String toString() const { return String("192.168.4.1"); }
};

class SimSerial {
 public:
  void begin(long) {}
  void print(const char* v) { out(v); }
  void print(const String& v) { out(v.c_str()); }
  void print(char v) { char b[2] = {v, 0}; out(b); }
  void print(int v) { out(std::to_string(v).c_str()); }
  void print(unsigned int v) { out(std::to_string(v).c_str()); }
  void print(long v) { out(std::to_string(v).c_str()); }
  void print(unsigned long v) { out(std::to_string(v).c_str()); }
  void print(double v) { out(String(v).c_str()); }
  void print(const IPAddress& v) { out(v.toString().c_str()); }
  template <typename T> void println(const T& v) { print(v); out("\n"); }
  void println() { out("\n"); }
  int printf(const char* f, ...) __attribute__((format(printf, 2, 3)));
 private:
  void out(const char* t);
};
extern SimSerial Serial;

unsigned long millis();
void delay(unsigned long ms);
uint32_t esp_random();
