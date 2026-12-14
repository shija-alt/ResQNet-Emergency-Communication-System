// Host simulation runtime for the ResQNet sketches (Linux, POSIX sockets).
//
//  * ESP-NOW  -> UDP datagrams through an "air" hub run by the test harness
//                (SIM_BUS_PORT). The hub decides which frames arrive, so a
//                test can unplug Node 2, drop frames or restart a board.
//  * WebServer -> a real single-threaded HTTP server on SIM_HTTP_PORT, so
//                the app/bridge/sender talk real HTTP to the real sketch.
//  * The ESP-NOW receive callback runs on its own thread, like the Wi-Fi
//    task on the ESP32.
//  * SIM_STA_MAC is this board's STA MAC address.
#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <random>
#include <set>
#include <thread>
#include <vector>

#include "Arduino.h"
#include "WebServer.h"
#include "WiFi.h"
#include "esp_now.h"
#include "esp_wifi.h"
#include "freertos/queue.h"

SimSerial Serial;
SimWiFi WiFi;

static std::mutex g_out_mutex;
static const auto g_start = std::chrono::steady_clock::now();
static uint8_t g_mac[6];
static int g_bus_fd = -1;
static sockaddr_in g_hub{};
static esp_now_recv_cb_t g_cb = nullptr;
static std::mutex g_peer_mutex;
static std::set<std::vector<uint8_t>> g_peers;

// ---------------------------------------------------------------- basics

void SimSerial::out(const char* t) {
  std::lock_guard<std::mutex> l(g_out_mutex);
  fputs(t, stdout);
  fflush(stdout);
}

int SimSerial::printf(const char* f, ...) {
  char buf[512];
  va_list ap;
  va_start(ap, f);
  int n = vsnprintf(buf, sizeof buf, f, ap);
  va_end(ap);
  out(buf);
  return n;
}

unsigned long millis() {
  return (unsigned long)std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::steady_clock::now() - g_start).count();
}

void delay(unsigned long ms) { std::this_thread::sleep_for(std::chrono::milliseconds(ms)); }

uint32_t esp_random() {
  static std::random_device rd;
  static std::mt19937 gen(rd());
  static std::mutex m;
  std::lock_guard<std::mutex> l(m);
  return (uint32_t)gen();
}

String SimWiFi::macAddress() {
  char b[18];
  snprintf(b, sizeof b, "%02X:%02X:%02X:%02X:%02X:%02X", g_mac[0], g_mac[1], g_mac[2],
           g_mac[3], g_mac[4], g_mac[5]);
  return String(b);
}

esp_err_t esp_wifi_set_channel(uint8_t, int) { return ESP_OK; }

// ---------------------------------------------------------------- ESP-NOW over UDP

static void rx_thread() {
  uint8_t buf[512];
  while (true) {
    ssize_t n = recv(g_bus_fd, buf, sizeof buf, 0);
    if (n < 7 || buf[0] != 'R') continue;
    uint8_t src[6];
    memcpy(src, buf + 1, 6);
    esp_now_recv_info_t info{src, g_mac, nullptr};
    if (g_cb) g_cb(&info, buf + 7, (int)(n - 7));
  }
}

static void bus_init() {
  const char* mac = getenv("SIM_STA_MAC");
  const char* port = getenv("SIM_BUS_PORT");
  if (!mac || !port) {
    fprintf(stderr, "SIM_STA_MAC and SIM_BUS_PORT must be set\n");
    exit(2);
  }
  unsigned v[6];
  sscanf(mac, "%x:%x:%x:%x:%x:%x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]);
  for (int i = 0; i < 6; i++) g_mac[i] = (uint8_t)v[i];
  g_bus_fd = socket(AF_INET, SOCK_DGRAM, 0);
  sockaddr_in me{};
  me.sin_family = AF_INET;
  me.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  bind(g_bus_fd, (sockaddr*)&me, sizeof me);
  g_hub.sin_family = AF_INET;
  g_hub.sin_port = htons((uint16_t)atoi(port));
  g_hub.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  uint8_t hello[7] = {'H'};
  memcpy(hello + 1, g_mac, 6);
  sendto(g_bus_fd, hello, sizeof hello, 0, (sockaddr*)&g_hub, sizeof g_hub);
}

esp_err_t esp_now_init() {
  static bool started = false;
  if (!started) {
    std::thread(rx_thread).detach();
    started = true;
  }
  return ESP_OK;
}

esp_err_t esp_now_register_recv_cb(esp_now_recv_cb_t cb) {
  g_cb = cb;
  return ESP_OK;
}

esp_err_t esp_now_add_peer(const esp_now_peer_info_t* peer) {
  std::lock_guard<std::mutex> l(g_peer_mutex);
  g_peers.insert(std::vector<uint8_t>(peer->peer_addr, peer->peer_addr + 6));
  return ESP_OK;
}

bool esp_now_is_peer_exist(const uint8_t* mac) {
  std::lock_guard<std::mutex> l(g_peer_mutex);
  return g_peers.count(std::vector<uint8_t>(mac, mac + 6)) > 0;
}

esp_err_t esp_now_send(const uint8_t* mac, const uint8_t* data, size_t len) {
  if (len > 250) return ESP_FAIL;          // real ESP-NOW limit
  if (!esp_now_is_peer_exist(mac)) return ESP_ERR_ESPNOW_NOT_FOUND;
  std::vector<uint8_t> f(13 + len);
  f[0] = 'S';
  memcpy(&f[1], mac, 6);
  memcpy(&f[7], g_mac, 6);
  memcpy(&f[13], data, len);
  sendto(g_bus_fd, f.data(), f.size(), 0, (sockaddr*)&g_hub, sizeof g_hub);
  return ESP_OK;                             // like the ESP32: queued, not delivered
}

// ---------------------------------------------------------------- FreeRTOS queue

struct SimQueue {
  unsigned len, size;
  std::deque<std::vector<uint8_t>> items;
  std::mutex m;
};

QueueHandle_t xQueueCreate(unsigned length, unsigned itemSize) {
  auto* q = new SimQueue();
  q->len = length;
  q->size = itemSize;
  return q;
}

BaseType_t xQueueSend(QueueHandle_t h, const void* item, TickType_t) {
  auto* q = (SimQueue*)h;
  std::lock_guard<std::mutex> l(q->m);
  if (q->items.size() >= q->len) return pdFALSE;
  q->items.emplace_back((const uint8_t*)item, (const uint8_t*)item + q->size);
  return pdTRUE;
}

BaseType_t xQueueReceive(QueueHandle_t h, void* item, TickType_t) {
  auto* q = (SimQueue*)h;
  std::lock_guard<std::mutex> l(q->m);
  if (q->items.empty()) return pdFALSE;
  memcpy(item, q->items.front().data(), q->size);
  q->items.pop_front();
  return pdTRUE;
}

// ---------------------------------------------------------------- WebServer

static std::string url_decode(const std::string& s) {
  std::string o;
  for (size_t i = 0; i < s.size(); i++) {
    if (s[i] == '+') o += ' ';
    else if (s[i] == '%' && i + 2 < s.size()) {
      o += (char)strtol(s.substr(i + 1, 2).c_str(), nullptr, 16);
      i += 2;
    } else o += s[i];
  }
  return o;
}

static void parse_args(const std::string& q, std::map<std::string, std::string>& out) {
  size_t i = 0;
  while (i <= q.size() && !q.empty()) {
    size_t amp = q.find('&', i);
    std::string kv = q.substr(i, amp == std::string::npos ? std::string::npos : amp - i);
    size_t eq = kv.find('=');
    if (!kv.empty()) {
      out[url_decode(kv.substr(0, eq))] = eq == std::string::npos ? "" : url_decode(kv.substr(eq + 1));
    }
    if (amp == std::string::npos) break;
    i = amp + 1;
  }
}

WebServer::WebServer(int) {}

void WebServer::on(const char* uri, HTTPMethod m, std::function<void()> fn) {
  routes_.push_back({uri, m, fn});
}

void WebServer::begin() {
  const char* port = getenv("SIM_HTTP_PORT");
  listen_fd_ = socket(AF_INET, SOCK_STREAM, 0);
  int one = 1;
  setsockopt(listen_fd_, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
  sockaddr_in a{};
  a.sin_family = AF_INET;
  a.sin_port = htons((uint16_t)atoi(port ? port : "8080"));
  a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  if (bind(listen_fd_, (sockaddr*)&a, sizeof a) != 0 || listen(listen_fd_, 16) != 0) {
    perror("sim WebServer bind/listen");
    exit(3);
  }
}

void WebServer::handleClient() {
  pollfd p{listen_fd_, POLLIN, 0};
  if (poll(&p, 1, 0) <= 0) return;
  client_fd_ = accept(listen_fd_, nullptr, nullptr);
  if (client_fd_ < 0) return;
  timeval tv{2, 0};
  setsockopt(client_fd_, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
  std::string req;
  char buf[2048];
  size_t header_end = std::string::npos;
  while (header_end == std::string::npos) {
    ssize_t n = recv(client_fd_, buf, sizeof buf, 0);
    if (n <= 0) break;
    req.append(buf, n);
    header_end = req.find("\r\n\r\n");
  }
  if (header_end == std::string::npos) { close(client_fd_); client_fd_ = -1; return; }
  size_t cl = 0;
  {
    std::string h = req.substr(0, header_end);
    for (auto& c : h) c = (char)tolower(c);
    size_t k = h.find("content-length:");
    if (k != std::string::npos) cl = (size_t)atol(h.c_str() + k + 15);
  }
  while (req.size() < header_end + 4 + cl) {
    ssize_t n = recv(client_fd_, buf, sizeof buf, 0);
    if (n <= 0) break;
    req.append(buf, n);
  }
  std::string line = req.substr(0, req.find("\r\n"));
  std::string method = line.substr(0, line.find(' '));
  std::string target = line.substr(method.size() + 1);
  target = target.substr(0, target.find(' '));
  std::string path = target.substr(0, target.find('?'));
  args_.clear();
  headers_.clear();
  responded_ = false;
  if (target.find('?') != std::string::npos) parse_args(target.substr(target.find('?') + 1), args_);
  parse_args(req.substr(header_end + 4, cl), args_);
  HTTPMethod m = method == "GET" ? HTTP_GET : method == "POST" ? HTTP_POST
               : method == "OPTIONS" ? HTTP_OPTIONS : HTTP_ANY;
  for (auto& r : routes_) {
    if (r.uri == path && (r.m == m || r.m == HTTP_ANY)) {
      r.fn();
      break;
    }
  }
  if (!responded_) send(404, "text/plain", String(("Not found: " + path).c_str()));
  close(client_fd_);
  client_fd_ = -1;
}

String WebServer::arg(const char* name) {
  auto it = args_.find(name);
  return it == args_.end() ? String() : String(it->second);
}

bool WebServer::hasArg(const char* name) { return args_.count(name) > 0; }

void WebServer::sendHeader(const String& n, const String& v, bool) {
  headers_.push_back({n.s, v.s});
}

void WebServer::send(int code, const char* ct, const String& content) {
  if (client_fd_ < 0 || responded_) return;
  responded_ = true;
  std::string r = "HTTP/1.1 " + std::to_string(code) + " X\r\nConnection: close\r\n";
  if (ct) r += std::string("Content-Type: ") + ct + "\r\n";
  r += "Content-Length: " + std::to_string(content.s.size()) + "\r\n";
  for (auto& h : headers_) r += h.first + ": " + h.second + "\r\n";
  r += "\r\n" + content.s;
  size_t off = 0;
  while (off < r.size()) {
    ssize_t n = ::send(client_fd_, r.data() + off, r.size() - off, MSG_NOSIGNAL);
    if (n <= 0) break;
    off += (size_t)n;
  }
}

// ---------------------------------------------------------------- entry

void setup();
void loop();

int main() {
  setvbuf(stdout, nullptr, _IONBF, 0);
  bus_init();
  setup();
  while (true) loop();
}
