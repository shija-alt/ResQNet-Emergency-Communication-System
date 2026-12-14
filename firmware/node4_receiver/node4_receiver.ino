// ResQNet Node 4 - Rescue Receiver  (protocol v3, Phase 3)
// Changes from the previous version (all four boards must run v3):
//  * replies (CHAT_REPLY) are kept in a table and re-sent every 3 s until
//    the Gateway confirms with REPLY_ACK (type 6), at most 5 sends
//  * POST /api/reply accepts an optional replyId (re-posting the same one
//    never sends a second copy) and allowUnknownSession=1
//  * GET /api/replies (delivery state), GET /api/version
//  * v3.1: /alerts has "via" (main/alt relay); GET /api/network with real
//    relay probes, forwarded-packet times, RSSI and Gateway heartbeat
// Unchanged: GET /alerts (Phase 2 bridge), packet struct, MAC addresses,
// Wi-Fi channel/SSID/password, IP, ACK behaviour for SOS/CHAT.

#include <WiFi.h>
#include <WebServer.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <string.h>
#include <stdlib.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"

// ---------------- WIFI SETTINGS ----------------

const char* ssid = "ResQNet_Rescue";
const char* password = "CHANGE_ME_8plus_chars";   // PLACEHOLDER - set your own WPA2 password (8-63 characters) for ResQNet_Rescue (the laptop joins it)

#define WIFI_CHANNEL 6

WebServer server(80);

// ---------------- RELAY MAC ADDRESSES ----------------

// ============================================================================
// PLACEHOLDER MAC ADDRESSES (02:00:00:00:00:0X) - NOT REAL DEVICES.
// Replace every one with the actual STA MAC of that ESP32 board before flashing:
// flash any sketch, open the Serial Monitor (115200 baud) and copy the printed
// MAC, or run WiFi.mode(WIFI_STA); Serial.println(WiFi.macAddress());
// All four sketches must use the same addresses, otherwise ESP-NOW peers fail.
// ============================================================================
uint8_t mainRelayMAC[]        = {0x02, 0x00, 0x00, 0x00, 0x00, 0x02};   // PLACEHOLDER - real MAC of Node 2 (Main relay)
uint8_t alternativeRelayMAC[] = {0x02, 0x00, 0x00, 0x00, 0x00, 0x03};   // PLACEHOLDER - real MAC of Node 3 (Alternative relay)

// ---------------- PACKET TYPES ----------------

#define PACKET_SOS 1
#define PACKET_ACK 2
#define PACKET_CHAT 3
#define PACKET_CHAT_REPLY 4
#define PACKET_LOCATION 5
#define PACKET_REPLY_ACK 6

#define PROTOCOL_VERSION 3

// Must match all four ESP32 programs
typedef struct __attribute__((packed)) {
  uint8_t type;
  uint32_t sessionId;
  uint32_t messageId;
  char userId[24];
  char message[64];
} ResQPacket;

// ---------------- RECEIVE QUEUE ----------------
// The ESP-NOW callback only puts packets in this queue.
// loop() processes them, so the callback stays fast.

struct RxItem {
  ResQPacket packet;
  uint8_t relayMAC[6];
  int8_t rssi;
};

QueueHandle_t rxQueue = nullptr;
volatile uint32_t droppedPackets = 0;

// ---------------- ALERT / CHAT LOG ----------------

#define MAX_ALERTS 40

struct AlertItem {
  uint32_t sessionId;
  uint32_t messageId;
  char userId[24];
  char message[64];
  unsigned long receivedAt;
  uint8_t type;
  bool viaMain;
};

AlertItem alerts[MAX_ALERTS];
int alertCount = 0;

// ---------------- SESSION TABLE (one entry per SOS) ----------------

#define MAX_SESSIONS 8

struct SessionInfo {
  bool used;
  uint32_t sessionId;
  char userId[24];
  bool hasLocation;
  double lat;
  double lon;
  unsigned long locationAt;
  unsigned long lastSeen;
};

SessionInfo sessions[MAX_SESSIONS];

uint32_t nextReplyId = 1;

// ---------------- REPLY TABLE (Rescue Centre -> user) ----------------

#define MAX_REPLIES 16
#define REPLY_RESEND_MS 3000UL
#define REPLY_MAX_SENDS 5

#define REPLY_FREE 0
#define REPLY_PENDING 1   // sent, no REPLY_ACK yet (re-sent every 3 s)
#define REPLY_ACKED 2     // the Gateway confirmed it stored the reply
#define REPLY_FAILED 3    // no REPLY_ACK after 5 sends

struct ReplyItem {
  uint8_t state;
  uint32_t sessionId;
  uint32_t replyId;
  char userId[24];
  char message[64];
  uint8_t sends;
  unsigned long createdAt;
  unsigned long lastSendAt;
  unsigned long ackedAt;
};

ReplyItem replies[MAX_REPLIES];

// ---------------- NETWORK MONITOR ----------------
// Probe: 1 byte to a relay every 10 s. The relay's radio confirms it (ESP-NOW
// delivery status) and its program ignores it, so nothing is forwarded.

#define PROBE_MS 5000UL        // one relay every 5 s = each relay every 10 s
#define PACKET_PROBE 7

struct LinkInfo {
  volatile bool probeSeen;                  // a probe was ever confirmed
  volatile unsigned long probeOkAt;
  volatile uint8_t probeFails;              // failed sends in a row
  bool forwardSeen;                         // a packet ever came through
  unsigned long forwardAt;
  int8_t rssi;                              // of the last packet received
};

LinkInfo mainLink = {};
LinkInfo altLink = {};

bool gatewayHeard = false;
bool gatewayHeardViaMain = false;
unsigned long gatewayHeardAt = 0;
bool heartbeatSeen = false;

unsigned long lastProbeAt = 0;
bool probeMainNext = true;

// Runs in the Wi-Fi task: only remembers the result of a send.
void onDataSent(const esp_now_send_info_t *info, esp_now_send_status_t status) {
  if (info == nullptr || info->des_addr == nullptr) return;
  LinkInfo *l = nullptr;
  if (memcmp(info->des_addr, mainRelayMAC, 6) == 0) l = &mainLink;
  else if (memcmp(info->des_addr, alternativeRelayMAC, 6) == 0) l = &altLink;
  if (l == nullptr) return;

  if (status == ESP_NOW_SEND_SUCCESS) {
    l->probeOkAt = millis();
    l->probeSeen = true;
    l->probeFails = 0;
  } else if (l->probeFails < 255) {
    l->probeFails = l->probeFails + 1;
  }
}

void serviceLinks() {
  if (millis() - lastProbeAt < PROBE_MS) return;
  lastProbeAt = millis();
  uint8_t probe = PACKET_PROBE;
  esp_now_send(probeMainNext ? mainRelayMAC : alternativeRelayMAC, &probe, 1);
  probeMainNext = !probeMainNext;
}

// Any packet here came from the Gateway, through this relay.
void noteForwarded(bool viaMain, int8_t rssi) {
  LinkInfo &l = viaMain ? mainLink : altLink;
  l.forwardSeen = true;
  l.forwardAt = millis();
  l.rssi = rssi;
  gatewayHeard = true;
  gatewayHeardAt = l.forwardAt;
  gatewayHeardViaMain = viaMain;
}

// ---------------- HELPERS ----------------

bool addPeer(uint8_t* mac) {
  if (esp_now_is_peer_exist(mac)) return true;

  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, mac, 6);
  peer.channel = WIFI_CHANNEL;
  peer.ifidx = WIFI_IF_STA;
  peer.encrypt = false;

  return esp_now_add_peer(&peer) == ESP_OK;
}

int findSession(uint32_t id) {
  for (int i = 0; i < MAX_SESSIONS; i++) {
    if (sessions[i].used && sessions[i].sessionId == id) return i;
  }
  return -1;
}

int getOrCreateSession(uint32_t id, const char* user) {
  int idx = findSession(id);
  if (idx >= 0) return idx;

  int slot = -1;
  for (int i = 0; i < MAX_SESSIONS; i++) {
    if (!sessions[i].used) { slot = i; break; }
  }

  // Table full: reuse the session that was seen longest ago
  if (slot < 0) {
    slot = 0;
    for (int i = 1; i < MAX_SESSIONS; i++) {
      if (sessions[i].lastSeen < sessions[slot].lastSeen) slot = i;
    }
  }

  memset(&sessions[slot], 0, sizeof(SessionInfo));
  sessions[slot].used = true;
  sessions[slot].sessionId = id;
  strncpy(sessions[slot].userId, user, sizeof(sessions[slot].userId) - 1);
  sessions[slot].lastSeen = millis();

  return slot;
}

void sendACK(const uint8_t* relayMAC, uint32_t sessionId, uint32_t messageId) {
  ResQPacket packet = {};
  packet.type = PACKET_ACK;
  packet.sessionId = sessionId;
  packet.messageId = messageId;
  strcpy(packet.userId, "RESCUE");
  strcpy(packet.message, "ACK");

  esp_now_send(relayMAC, (uint8_t*)&packet, sizeof(packet));
}

// ---------------- ESP-NOW RECEIVE CALLBACK ----------------

void onDataReceived(const esp_now_recv_info_t *info, const uint8_t *data, int len) {
  if (len != sizeof(ResQPacket) || rxQueue == nullptr) return;

  bool fromMain = memcmp(info->src_addr, mainRelayMAC, 6) == 0;
  bool fromAlternative = memcmp(info->src_addr, alternativeRelayMAC, 6) == 0;
  if (!fromMain && !fromAlternative) return;

  RxItem item = {};
  memcpy(&item.packet, data, sizeof(ResQPacket));

  if (item.packet.type != PACKET_SOS &&
      item.packet.type != PACKET_CHAT &&
      item.packet.type != PACKET_LOCATION &&
      item.packet.type != PACKET_REPLY_ACK) {
    return;
  }

  item.packet.userId[sizeof(item.packet.userId) - 1] = '\0';
  item.packet.message[sizeof(item.packet.message) - 1] = '\0';
  memcpy(item.relayMAC, info->src_addr, 6);
  item.rssi = info->rx_ctrl != nullptr ? (int8_t)info->rx_ctrl->rssi : 0;

  if (xQueueSend(rxQueue, &item, 0) != pdTRUE) {
    droppedPackets++;
  }
}

// ---------------- LOCATION PACKETS ----------------

void handleLocationPacket(const ResQPacket &p) {
  // Message format: "lat,lon"  e.g. "12.971599,77.594566"
  char *end = nullptr;
  double lat = strtod(p.message, &end);
  if (end == p.message || *end != ',') return;

  char *lonStart = end + 1;
  double lon = strtod(lonStart, &end);
  if (end == lonStart) return;

  if (lat < -90.0 || lat > 90.0 || lon < -180.0 || lon > 180.0) return;

  int s = getOrCreateSession(p.sessionId, p.userId);
  sessions[s].hasLocation = true;
  sessions[s].lat = lat;
  sessions[s].lon = lon;
  sessions[s].locationAt = millis();
  sessions[s].lastSeen = millis();

  Serial.printf("LOCATION | Session %lu | %s\n",
                (unsigned long)p.sessionId, p.message);
}

// ---------------- SOS / CHAT PACKETS ----------------

void storeAlert(const ResQPacket &p, bool viaMain) {
  // Ignore duplicates (Gateway retries or both relays forwarding)
  for (int i = 0; i < alertCount; i++) {
    if (alerts[i].sessionId == p.sessionId &&
        alerts[i].messageId == p.messageId) {
      return;
    }
  }

  int slot;
  if (alertCount < MAX_ALERTS) {
    slot = alertCount++;
  } else {
    for (int i = 1; i < MAX_ALERTS; i++) alerts[i - 1] = alerts[i];
    slot = MAX_ALERTS - 1;
  }

  AlertItem item = {};
  item.sessionId = p.sessionId;
  item.messageId = p.messageId;
  strncpy(item.userId, p.userId, sizeof(item.userId) - 1);
  strncpy(item.message, p.message, sizeof(item.message) - 1);
  item.receivedAt = millis();
  item.type = p.type;
  item.viaMain = viaMain;

  alerts[slot] = item;
}

// ---------------- REPLIES ----------------

const char* replyStateName(uint8_t st) {
  switch (st) {
    case REPLY_PENDING: return "PENDING";
    case REPLY_ACKED: return "ACKED";
    case REPLY_FAILED: return "FAILED";
    default: return "FREE";
  }
}

int findReply(uint32_t sessionId, uint32_t replyId) {
  for (int i = 0; i < MAX_REPLIES; i++) {
    if (replies[i].state != REPLY_FREE &&
        replies[i].sessionId == sessionId && replies[i].replyId == replyId) {
      return i;
    }
  }
  return -1;
}

// Free slot, else the oldest finished (ACKED/FAILED) one, else the oldest.
int replySlot() {
  int oldestDone = -1, oldest = -1;
  for (int i = 0; i < MAX_REPLIES; i++) {
    if (replies[i].state == REPLY_FREE) return i;
    if (replies[i].state != REPLY_PENDING &&
        (oldestDone < 0 || replies[i].createdAt < replies[oldestDone].createdAt)) {
      oldestDone = i;
    }
    if (oldest < 0 || replies[i].createdAt < replies[oldest].createdAt) oldest = i;
  }
  return oldestDone >= 0 ? oldestDone : oldest;
}

// Sends one CHAT_REPLY copy through BOTH relays (as before).
bool transmitReply(ReplyItem &r) {
  ResQPacket packet = {};
  packet.type = PACKET_CHAT_REPLY;
  packet.sessionId = r.sessionId;
  packet.messageId = r.replyId;
  strncpy(packet.userId, r.userId, sizeof(packet.userId) - 1);
  strncpy(packet.message, r.message, sizeof(packet.message) - 1);

  esp_err_t r1 = esp_now_send(mainRelayMAC, (uint8_t*)&packet, sizeof(packet));
  delay(20);
  esp_err_t r2 = esp_now_send(alternativeRelayMAC, (uint8_t*)&packet, sizeof(packet));

  r.sends++;
  r.lastSendAt = millis();
  return (r1 == ESP_OK) || (r2 == ESP_OK);
}

// Called from loop(): re-send unconfirmed replies, give up after 5 sends.
void serviceReplies() {
  unsigned long now = millis();
  for (int i = 0; i < MAX_REPLIES; i++) {
    ReplyItem &r = replies[i];
    if (r.state != REPLY_PENDING || now - r.lastSendAt < REPLY_RESEND_MS) continue;
    if (r.sends >= REPLY_MAX_SENDS) {
      r.state = REPLY_FAILED;
      Serial.printf("Reply %lu (session %lu): no REPLY_ACK after %u sends -> FAILED\n",
                    (unsigned long)r.replyId, (unsigned long)r.sessionId, r.sends);
      continue;
    }
    transmitReply(r);
    Serial.printf("Reply %lu re-sent (send %u)\n", (unsigned long)r.replyId, r.sends);
  }
}

void handleReplyAck(const ResQPacket &p) {
  int i = findReply(p.sessionId, p.messageId);
  if (i < 0) {
    Serial.printf("REPLY_ACK for unknown reply %lu (session %lu)\n",
                  (unsigned long)p.messageId, (unsigned long)p.sessionId);
    return;
  }
  if (replies[i].state != REPLY_ACKED) {
    replies[i].state = REPLY_ACKED;
    replies[i].ackedAt = millis();
    Serial.printf("REPLY_ACK: reply %lu reached the Gateway\n",
                  (unsigned long)p.messageId);
  }
}

void processPacket(const ResQPacket &p, const uint8_t *relayMAC, int8_t rssi) {

  bool viaMain = memcmp(relayMAC, mainRelayMAC, 6) == 0;
  noteForwarded(viaMain, rssi);

  if (p.type == PACKET_REPLY_ACK && p.sessionId == 0) {
    heartbeatSeen = true;   // Gateway heartbeat, not a reply confirmation
    return;
  }

  if (p.type == PACKET_REPLY_ACK) {
    handleReplyAck(p);
    return;   // never ACK an ACK, never stored as an alert
  }

  if (p.type == PACKET_LOCATION) {
    handleLocationPacket(p);
    return;   // no ACK for location updates
  }

  Serial.println("\n========== PACKET RECEIVED ==========");
  Serial.printf("Type: %u | Session: %lu | Message ID: %lu\nUser: %s\nMessage: %s\n",
                p.type,
                (unsigned long)p.sessionId,
                (unsigned long)p.messageId,
                p.userId,
                p.message);

  int s = getOrCreateSession(p.sessionId, p.userId);
  sessions[s].lastSeen = millis();

  storeAlert(p, viaMain);

  sendACK(relayMAC, p.sessionId, p.messageId);
  Serial.println("ACK sent to relay!");
}

// ---------------- WEB HELPERS ----------------

void sendCorsHeaders() {
  server.sendHeader("Access-Control-Allow-Origin", "*");
  server.sendHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
  server.sendHeader("Access-Control-Allow-Headers", "Content-Type");
}

String jsonEscape(const char* input) {
  String out;
  for (size_t i = 0; input[i] != '\0'; i++) {
    char c = input[i];
    if (c == '\"' || c == '\\') { out += '\\'; out += c; }
    else if (c == '\n') out += "\\n";
    else if (c == '\r') out += "\\r";
    else if (c == '\t') out += "\\t";
    else if ((uint8_t)c >= 0x20) out += c;
  }
  return out;
}

void handleHome() {
  String page = R"rawliteral(
  <!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ResQNet Rescue Centre</title></head><body>
  <h2>ResQNet Rescue Receiver</h2><p>Receiver online.</p>
  <p><a href="/alerts">Open alerts API</a></p></body></html>)rawliteral";

  sendCorsHeaders();
  server.send(200, "text/html", page);
}

// GET /alerts -> { "alerts":[...], "sessions":[...] }
void handleAlerts() {
  unsigned long now = millis();

  String json = "{\"alerts\":[";
  for (int i = 0; i < alertCount; i++) {
    if (i) json += ",";
    json += "{\"sessionId\":" + String((unsigned long)alerts[i].sessionId);
    json += ",\"id\":" + String((unsigned long)alerts[i].messageId);
    json += ",\"messageId\":" + String((unsigned long)alerts[i].messageId);
    json += ",\"user\":\"" + jsonEscape(alerts[i].userId) + "\"";
    json += ",\"message\":\"" + jsonEscape(alerts[i].message) + "\"";
    json += ",\"type\":" + String(alerts[i].type);
    json += ",\"via\":\"" + String(alerts[i].viaMain ? "main" : "alt") + "\"";
    json += ",\"receivedAt\":" + String(alerts[i].receivedAt);
    json += ",\"seconds_ago\":" + String((now - alerts[i].receivedAt) / 1000);
    json += "}";
  }

  json += "],\"sessions\":[";
  bool firstSession = true;
  for (int i = 0; i < MAX_SESSIONS; i++) {
    if (!sessions[i].used) continue;
    if (!firstSession) json += ",";
    firstSession = false;

    json += "{\"sessionId\":" + String((unsigned long)sessions[i].sessionId);
    json += ",\"user\":\"" + jsonEscape(sessions[i].userId) + "\"";
    json += ",\"hasLocation\":" + String(sessions[i].hasLocation ? "true" : "false");
    if (sessions[i].hasLocation) {
      json += ",\"lat\":" + String(sessions[i].lat, 6);
      json += ",\"lon\":" + String(sessions[i].lon, 6);
      json += ",\"locationAgoSeconds\":" + String((now - sessions[i].locationAt) / 1000);
    }
    json += "}";
  }
  json += "]}";

  sendCorsHeaders();
  server.send(200, "application/json", json);
}

// Optional uint32 request argument; 0 if absent/invalid.
uint32_t argU32(const char* name) {
  if (!server.hasArg(name)) return 0;
  String v = server.arg(name);
  if (v.length() == 0 || v.length() > 10) return 0;
  for (size_t i = 0; i < v.length(); i++) {
    if (v[i] < '0' || v[i] > '9') return 0;
  }
  unsigned long long n = strtoull(v.c_str(), NULL, 10);
  if (n > 0xFFFFFFFFULL) return 0;
  return (uint32_t)n;
}

String replyJson(int i, bool duplicate) {
  return String("{\"sent\":true,\"replyId\":") + String((unsigned long)replies[i].replyId) +
         ",\"state\":\"" + replyStateName(replies[i].state) + "\"" +
         ",\"duplicate\":" + (duplicate ? "true" : "false") + "}";
}

// POST /api/reply  (sessionId, message, [replyId], [allowUnknownSession=1])
// Sent through BOTH relays, re-sent until the Gateway's REPLY_ACK.
// {"sent":true} keeps its old meaning ("Node 4 accepted it for sending").
void handleReply() {
  uint32_t sessionId = (uint32_t)strtoul(server.arg("sessionId").c_str(), NULL, 10);
  String reply = server.arg("message");
  reply.trim();

  if (sessionId == 0 || reply.length() == 0) {
    sendCorsHeaders();
    server.send(400, "application/json",
                "{\"error\":\"Missing sessionId or empty message\"}");
    return;
  }

  int s = findSession(sessionId);
  if (s < 0) {
    if (server.arg("allowUnknownSession") != "1") {
      sendCorsHeaders();
      server.send(404, "application/json", "{\"error\":\"Session not found\"}");
      return;
    }
    // The laptop mesh sender knows this session from Firestore (e.g. this
    // board restarted and forgot it).
    s = getOrCreateSession(sessionId, "");
  }

  if (reply.length() > 63) reply = reply.substring(0, 63);

  uint32_t replyId = argU32("replyId");
  if (replyId != 0) {
    int existing = findReply(sessionId, replyId);
    if (existing >= 0) {
      if (replies[existing].state == REPLY_FAILED) {
        // Asked again after giving up: start a new round of sends.
        replies[existing].state = REPLY_PENDING;
        replies[existing].sends = 0;
        transmitReply(replies[existing]);
      }
      sendCorsHeaders();
      server.send(200, "application/json", replyJson(existing, true));
      return;
    }
  } else {
    replyId = nextReplyId++;            // dashboard.py: every reply gets its own ID
    if (replyId == 0) replyId = nextReplyId++;
  }

  int i = replySlot();
  ReplyItem &r = replies[i];
  memset(&r, 0, sizeof(ReplyItem));
  r.state = REPLY_PENDING;
  r.sessionId = sessionId;
  r.replyId = replyId;
  strncpy(r.userId, sessions[s].userId, sizeof(r.userId) - 1);
  strncpy(r.message, reply.c_str(), sizeof(r.message) - 1);
  r.createdAt = millis();

  bool sent = transmitReply(r);

  sendCorsHeaders();

  if (sent) {
    server.send(200, "application/json", replyJson(i, false));
    Serial.printf("Reply sent for session %lu (id %lu), waiting for REPLY_ACK\n",
                  (unsigned long)sessionId, (unsigned long)replyId);
  } else {
    r.state = REPLY_FREE;
    server.send(500, "application/json",
                "{\"sent\":false,\"error\":\"ESP-NOW send failed\"}");
    Serial.println("Reply transmission failed!");
  }
}

// GET /api/replies[?session=N] -> delivery state of the last 16 replies
void handleReplies() {
  uint32_t filter = argU32("session");
  unsigned long now = millis();
  String json = "{\"replies\":[";
  bool first = true;
  for (int i = 0; i < MAX_REPLIES; i++) {
    ReplyItem &r = replies[i];
    if (r.state == REPLY_FREE || (filter != 0 && r.sessionId != filter)) continue;
    if (!first) json += ",";
    first = false;
    json += "{\"replyId\":" + String((unsigned long)r.replyId);
    json += ",\"sessionId\":" + String((unsigned long)r.sessionId);
    json += ",\"state\":\"" + String(replyStateName(r.state)) + "\"";
    json += ",\"sends\":" + String(r.sends);
    json += ",\"ageSeconds\":" + String((now - r.createdAt) / 1000);
    if (r.state == REPLY_ACKED) {
      json += ",\"ackedAgoSeconds\":" + String((now - r.ackedAt) / 1000);
    } else {
      json += ",\"ackedAgoSeconds\":null";
    }
    json += "}";
  }
  json += "]}";
  sendCorsHeaders();
  server.send(200, "application/json", json);
}

String agoJson(bool seen, unsigned long at) {
  return seen ? String((millis() - at) / 1000) : String("null");
}

String linkJson(LinkInfo &l) {
  return String("{\"probeOkAgo\":") + agoJson(l.probeSeen, l.probeOkAt) +
         ",\"probeFails\":" + String(l.probeFails) +
         ",\"forwardedAgo\":" + agoJson(l.forwardSeen, l.forwardAt) +
         ",\"rssi\":" + (l.forwardSeen && l.rssi != 0 ? String(l.rssi) : String("null")) + "}";
}

// GET /api/network -> only what this board really measured
void handleNetwork() {
  String json = String("{\"node\":\"receiver\",\"protocol\":") + String(PROTOCOL_VERSION);
  json += ",\"uptimeSeconds\":" + String(millis() / 1000);
  json += ",\"gateway\":{\"heardAgo\":" + agoJson(gatewayHeard, gatewayHeardAt);
  json += ",\"heartbeat\":" + String(heartbeatSeen ? "true" : "false");
  json += ",\"via\":" + String(!gatewayHeard ? "null" : gatewayHeardViaMain ? "\"main\"" : "\"alt\"") + "}";
  json += ",\"main\":" + linkJson(mainLink);
  json += ",\"alt\":" + linkJson(altLink) + "}";
  sendCorsHeaders();
  server.send(200, "application/json", json);
}

void handleVersion() {
  sendCorsHeaders();
  server.send(200, "application/json",
              String("{\"node\":\"receiver\",\"protocol\":") + String(PROTOCOL_VERSION) + "}");
}

void handleOptions() {
  sendCorsHeaders();
  server.send(204);
}

// ---------------- SETUP ----------------

void setup() {
  Serial.begin(115200);
  Serial.println("\nStarting ResQNet Receiver - Node 4 (protocol v3)");

  nextReplyId = esp_random();
  if (nextReplyId == 0) nextReplyId = 1;

  rxQueue = xQueueCreate(10, sizeof(RxItem));
  if (rxQueue == nullptr) {
    Serial.println("Queue creation failed!");
    return;
  }

  WiFi.mode(WIFI_AP_STA);
  WiFi.setSleep(false);

  if (!WiFi.softAP(ssid, password, WIFI_CHANNEL)) {
    Serial.println("Rescue hotspot failed!");
    return;
  }

  Serial.print("Rescue Wi-Fi: ");
  Serial.println(ssid);
  Serial.print("Receiver IP: ");
  Serial.println(WiFi.softAPIP());
  Serial.print("Receiver STA MAC: ");
  Serial.println(WiFi.macAddress());

  if (esp_wifi_set_channel(WIFI_CHANNEL, WIFI_SECOND_CHAN_NONE) != ESP_OK) {
    Serial.println("Channel setting failed!");
    return;
  }

  if (esp_now_init() != ESP_OK) {
    Serial.println("ESP-NOW initialization failed!");
    return;
  }

  esp_now_register_recv_cb(onDataReceived);
  esp_now_register_send_cb(onDataSent);

  if (!addPeer(mainRelayMAC)) Serial.println("Main relay peer registration failed!");
  if (!addPeer(alternativeRelayMAC)) Serial.println("Alternative relay peer registration failed!");

  Serial.println("ESP-NOW ready!");

  server.on("/", HTTP_GET, handleHome);
  server.on("/", HTTP_OPTIONS, handleOptions);
  server.on("/alerts", HTTP_GET, handleAlerts);
  server.on("/alerts", HTTP_OPTIONS, handleOptions);
  server.on("/api/reply", HTTP_POST, handleReply);
  server.on("/api/reply", HTTP_OPTIONS, handleOptions);
  server.on("/api/replies", HTTP_GET, handleReplies);
  server.on("/api/version", HTTP_GET, handleVersion);
  server.on("/api/network", HTTP_GET, handleNetwork);
  server.begin();

  Serial.println("Receiver web server started!");
  Serial.println("Waiting for SOS, CHAT and LOCATION packets...");
}

// ---------------- MAIN LOOP ----------------

void loop() {
  server.handleClient();

  RxItem item;
  int processed = 0;

  while (processed < 5 && xQueueReceive(rxQueue, &item, 0) == pdTRUE) {
    processPacket(item.packet, item.relayMAC, item.rssi);
    processed++;
  }

  serviceReplies();
  serviceLinks();

  if (droppedPackets > 0) {
    uint32_t count = droppedPackets;
    droppedPackets = 0;
    Serial.printf("Warning: %lu packet(s) dropped because the receive queue was full.\n",
                  (unsigned long)count);
  }

  delay(2);
}