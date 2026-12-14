#pragma once
#include <functional>
#include <map>
#include <vector>
#include "Arduino.h"
enum HTTPMethod { HTTP_ANY, HTTP_GET, HTTP_POST, HTTP_PUT, HTTP_DELETE, HTTP_OPTIONS };
class WebServer {
 public:
  explicit WebServer(int port);
  void on(const char* uri, HTTPMethod m, std::function<void()> fn);
  void begin();
  void handleClient();
  String arg(const char* name);
  String arg(const String& name) { return arg(name.c_str()); }
  bool hasArg(const char* name);
  void sendHeader(const String& name, const String& value, bool first = false);
  void send(int code, const char* contentType = nullptr, const String& content = String());
 private:
  struct Route { std::string uri; HTTPMethod m; std::function<void()> fn; };
  std::vector<Route> routes_;
  std::map<std::string, std::string> args_;
  std::vector<std::pair<std::string, std::string>> headers_;
  int listen_fd_ = -1, client_fd_ = -1;
  bool responded_ = false;
};
