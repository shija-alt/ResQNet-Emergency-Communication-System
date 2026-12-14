// ResQNet Node 1 - Gateway  (protocol v3, Phase 3)
// Changes from the previous version (all four boards must run v3):
//  * optional app message ID "mid" for /api/sos and /api/chat (retries reuse
//    it, so Node 4 drops the duplicate), optional "session" for an SOS retry
//  * /api/sos returns sessionId and messageId also when NOT delivered
//  * route memory: after the main relay fails, the alternative relay is
//    tried first for 60 s, then the main relay again
//  * REPLY_ACK (type 6) is sent back for every CHAT_REPLY received, so the
//    Rescue Centre knows the reply reached this Gateway
//  * GET /api/version
//  * v3.1: chat lock - ONE message per SOS session until the Rescue Centre's
//    approval line ("#SOSID STn APPROVED") has passed through this Gateway
//  * v3.1: heartbeat to Node 4 (REPLY_ACK type with session 0, which the
//    relays already forward: Nodes 2 and 3 need no change)
// Unchanged: packet struct, MAC addresses, Wi-Fi channel/SSID/password, IP.

#include <WiFi.h>
#include <WebServer.h>
#include <esp_now.h>
#include <esp_wifi.h>

// ---------------- WIFI SETTINGS ----------------

const char* ssid = "ResQNet_Gateway";
const char* password = "CHANGE_ME_8plus_chars";   // PLACEHOLDER - set your own WPA2 password (8-63 characters) for ResQNet_Gateway (the phone joins it)

#define WIFI_CHANNEL 6

WebServer server(80);

// ---------------- NODE MAC ADDRESSES ----------------

// Node 2: Main Relay
// ============================================================================
// PLACEHOLDER MAC ADDRESSES (02:00:00:00:00:0X) - NOT REAL DEVICES.
// Replace every one with the actual STA MAC of that ESP32 board before flashing:
// flash any sketch, open the Serial Monitor (115200 baud) and copy the printed
// MAC, or run WiFi.mode(WIFI_STA); Serial.println(WiFi.macAddress());
// All four sketches must use the same addresses, otherwise ESP-NOW peers fail.
// ============================================================================
uint8_t mainRelay[] = { 0x02, 0x00, 0x00, 0x00, 0x00, 0x02 };   // PLACEHOLDER - real MAC of Node 2 (Main relay)

// Node 3: Alternative Relay
uint8_t alternateRelay[] = { 0x02, 0x00, 0x00, 0x00, 0x00, 0x03 };   // PLACEHOLDER - real MAC of Node 3 (Alternative relay)

// ---------------- PACKET TYPES ----------------

#define PACKET_SOS 1
#define PACKET_ACK 2
#define PACKET_CHAT 3
#define PACKET_CHAT_REPLY 4
#define PACKET_LOCATION 5
#define PACKET_REPLY_ACK 6   // Gateway -> relay -> Node 4: "reply stored here"

#define PROTOCOL_VERSION 3
#ifndef MAIN_ROUTE_AVOID_MS
#define MAIN_ROUTE_AVOID_MS 60000UL   // 60 s (tests may override)
#endif

// Must match all four ESP32 programs
typedef struct __attribute__((packed)) {
  uint8_t type;
  uint32_t sessionId;
  uint32_t messageId;
  char userId[24];
  char message[64];
} ResQPacket;

// ---------------- ACK / SESSION STATE ----------------

volatile bool ackReceived = false;
volatile uint32_t ackMessageId = 0;
volatile uint32_t ackSessionId = 0;

uint32_t activeSessionId = 0;
uint32_t nextMessageId = 1;

uint8_t* expectedRelay = nullptr;

// ---------------- DELIVERY RESULT ----------------
// Defined before any function: the Arduino IDE inserts declarations of all
// functions above the first function, and some of them return this type.

struct DeliveryResult {
  bool delivered;
  uint32_t sessionId;
  uint32_t messageId;
  const char* route;   // "main", "alt" or "none"
};

// ---------------- CHAT LOCK (one message before approval) ----------------
// Sessions started on this Gateway since boot. A session this board does not
// know (after a reboot) is not blocked here; the Rescue Centre backend still
// applies the same rule, so the rule holds either way.

#define MAX_LOCKS 16
#define LOCK_PENDING 0   // waiting for approval: one message allowed
#define LOCK_OPEN 1      // approved: chat allowed
#define LOCK_CLOSED 2    // rejected / finished: chat not allowed

struct SessionLock {
  bool used;
  uint32_t sessionId;
  uint8_t state;
  unsigned int version;      // newest status version seen
  bool initialUsed;
  uint32_t initialMid;       // a retry carries the same ID and is allowed
  unsigned long startedAt;
};

SessionLock sessionLocks[MAX_LOCKS];
portMUX_TYPE lockMux = portMUX_INITIALIZER_UNLOCKED;

int findLock(uint32_t sessionId) {
  for (int i = 0; i < MAX_LOCKS; i++) {
    if (sessionLocks[i].used && sessionLocks[i].sessionId == sessionId) return i;
  }
  return -1;
}

void startLock(uint32_t sessionId) {
  portENTER_CRITICAL(&lockMux);
  if (findLock(sessionId) < 0) {
    int slot = 0;
    for (int i = 0; i < MAX_LOCKS; i++) {
      if (!sessionLocks[i].used) { slot = i; break; }
      if ((long)(sessionLocks[i].startedAt - sessionLocks[slot].startedAt) < 0) slot = i;
    }
    memset(&sessionLocks[slot], 0, sizeof(SessionLock));
    sessionLocks[slot].used = true;
    sessionLocks[slot].sessionId = sessionId;
    sessionLocks[slot].startedAt = millis();
  }
  portEXIT_CRITICAL(&lockMux);
}

// Reads "#A1B2C3D4 ST2 APPROVED ..." (a Rescue Centre status line).
void applyStatusLine(uint32_t sessionId, const char* text) {
  char id[9] = {0};
  char status[24] = {0};
  unsigned int version = 0;
  if (text[0] != '#' ||
      sscanf(text, "#%8[0-9A-F] ST%4u %23[A-Z_]", id, &version, status) != 3 ||
      strlen(id) != 8) {
    return;
  }

  uint8_t state;
  if (strcmp(status, "PENDING") == 0) state = LOCK_PENDING;
  else if (strcmp(status, "REJECTED") == 0 || strcmp(status, "RESOLVED") == 0 ||
           strcmp(status, "CANCELLED") == 0) state = LOCK_CLOSED;
  else if (strcmp(status, "APPROVED") == 0 || strcmp(status, "TEAM_ASSIGNED") == 0 ||
           strcmp(status, "RESCUE_DISPATCHED") == 0 ||
           strcmp(status, "REACHED_LOCATION") == 0 ||
           strcmp(status, "RESCUE_IN_PROGRESS") == 0) state = LOCK_OPEN;
  else return;

  portENTER_CRITICAL(&lockMux);
  int i = findLock(sessionId);
  if (i >= 0 && version > sessionLocks[i].version) {
    sessionLocks[i].version = version;
    sessionLocks[i].state = state;
  }
  portEXIT_CRITICAL(&lockMux);
}

// Returns nullptr if the chat may be sent, else the reason it may not.
const char* chatBlockReason(uint32_t sessionId, uint32_t mid) {
  const char* reason = nullptr;
  portENTER_CRITICAL(&lockMux);
  int i = findLock(sessionId);
  if (i >= 0) {
    SessionLock &l = sessionLocks[i];
    if (l.state == LOCK_CLOSED) {
      reason = "CLOSED";
    } else if (l.state == LOCK_PENDING) {
      if (!l.initialUsed) {
        l.initialUsed = true;
        l.initialMid = mid;
      } else if (mid == 0 || mid != l.initialMid) {
        reason = "WAITING_APPROVAL";
      }
    }
  }
  portEXIT_CRITICAL(&lockMux);
  return reason;
}

// ---------------- HEARTBEAT ----------------

#define HEARTBEAT_MS 5000UL   // one relay every 5 s = each relay every 10 s
unsigned long lastHeartbeatAt = 0;
bool heartbeatViaMain = true;

// ---------------- ROUTE MEMORY ----------------
// After the main relay fails, use the alternative relay first for 60 s.

bool mainRouteAvoided = false;
unsigned long mainRouteAvoidUntil = 0;

bool mainRelayAvoidedNow() {
  return mainRouteAvoided && (long)(millis() - mainRouteAvoidUntil) < 0;
}

// ---------------- CHAT REPLY STORAGE ----------------

#define MAX_CHAT_MESSAGES 20

ResQPacket chatReplies[MAX_CHAT_MESSAGES];
uint32_t replySequence[MAX_CHAT_MESSAGES];
volatile int chatReplyCount = 0;
volatile uint32_t nextReplySequence = 1;

portMUX_TYPE chatMux = portMUX_INITIALIZER_UNLOCKED;

// ---------------- REPLY_ACK QUEUE ----------------
// Filled in the ESP-NOW callback, sent from loop() (never send from the
// callback itself).

#define REPLY_ACK_QUEUE 16

struct ReplyAckItem {
  uint32_t sessionId;
  uint32_t replyId;
  bool viaMain;
};

ReplyAckItem replyAckQueue[REPLY_ACK_QUEUE];
volatile int replyAckHead = 0;
volatile int replyAckCount = 0;

// ---------------- ESP-NOW RECEIVE CALLBACK ----------------

void onDataReceived(
  const esp_now_recv_info_t *info,
  const uint8_t *data,
  int len
) {

  if (len != sizeof(ResQPacket)) {
    return;
  }

  ResQPacket packet;
  memcpy(&packet, data, sizeof(packet));
  packet.userId[sizeof(packet.userId) - 1] = '\0';
  packet.message[sizeof(packet.message) - 1] = '\0';

  // ACK from the currently selected relay
  if (packet.type == PACKET_ACK &&
      expectedRelay != nullptr &&
      memcmp(info->src_addr, expectedRelay, 6) == 0) {

    ackMessageId = packet.messageId;
    ackSessionId = packet.sessionId;
    ackReceived = true;
  }

  // CHAT_REPLY from a relay
  else if (packet.type == PACKET_CHAT_REPLY &&
           (memcmp(info->src_addr, mainRelay, 6) == 0 ||
            memcmp(info->src_addr, alternateRelay, 6) == 0)) {

    portENTER_CRITICAL(&chatMux);

    // Ignore duplicates (same reply arriving via both relays)
    bool duplicate = false;
    for (int i = 0; i < chatReplyCount; i++) {
      if (chatReplies[i].sessionId == packet.sessionId &&
          chatReplies[i].messageId == packet.messageId) {
        duplicate = true;
        break;
      }
    }

    if (!duplicate) {
      int slot;
      uint32_t seq = nextReplySequence++;

      if (chatReplyCount < MAX_CHAT_MESSAGES) {
        slot = chatReplyCount++;
      } else {
        // Keep the newest replies when storage is full
        for (int i = 1; i < MAX_CHAT_MESSAGES; i++) {
          chatReplies[i - 1] = chatReplies[i];
          replySequence[i - 1] = replySequence[i];
        }
        slot = MAX_CHAT_MESSAGES - 1;
      }

      chatReplies[slot] = packet;
      replySequence[slot] = seq;
    }

    // Confirm EVERY copy (also duplicates: Node 4 resends until it hears
    // a REPLY_ACK, so our previous REPLY_ACK may have been lost).
    if (replyAckCount < REPLY_ACK_QUEUE) {
      int slot = (replyAckHead + replyAckCount) % REPLY_ACK_QUEUE;
      replyAckQueue[slot].sessionId = packet.sessionId;
      replyAckQueue[slot].replyId = packet.messageId;
      replyAckQueue[slot].viaMain = memcmp(info->src_addr, mainRelay, 6) == 0;
      replyAckCount++;
    }

    portEXIT_CRITICAL(&chatMux);

    applyStatusLine(packet.sessionId, packet.message);

    if (!duplicate) {
      Serial.println("CHAT_REPLY received from mesh!");
      Serial.println(packet.message);
    }
  }
}

// ---------------- ADD ESP-NOW PEER ----------------

bool addPeer(uint8_t* mac) {

  if (esp_now_is_peer_exist(mac)) {
    return true;
  }

  esp_now_peer_info_t peer = {};

  memcpy(peer.peer_addr, mac, 6);
  peer.channel = WIFI_CHANNEL;
  peer.ifidx = WIFI_IF_STA;
  peer.encrypt = false;

  return esp_now_add_peer(&peer) == ESP_OK;
}

// ---------------- SEND REPLY_ACKs ----------------

void serviceReplyAcks() {
  while (true) {
    ReplyAckItem item;
    bool have = false;

    portENTER_CRITICAL(&chatMux);
    if (replyAckCount > 0) {
      item = replyAckQueue[replyAckHead];
      replyAckHead = (replyAckHead + 1) % REPLY_ACK_QUEUE;
      replyAckCount--;
      have = true;
    }
    portEXIT_CRITICAL(&chatMux);

    if (!have) return;

    ResQPacket ack = {};
    ack.type = PACKET_REPLY_ACK;
    ack.sessionId = item.sessionId;
    ack.messageId = item.replyId;
    strcpy(ack.userId, "GATEWAY");
    strcpy(ack.message, "RACK");

    esp_now_send(item.viaMain ? mainRelay : alternateRelay,
                 (uint8_t*)&ack, sizeof(ack));
    Serial.printf("REPLY_ACK sent for reply %lu (session %lu)\n",
                  (unsigned long)item.replyId, (unsigned long)item.sessionId);
  }
}

// ---------------- SEND HEARTBEAT ----------------

void serviceHeartbeat() {
  if (millis() - lastHeartbeatAt < HEARTBEAT_MS) return;
  lastHeartbeatAt = millis();

  ResQPacket hb = {};
  hb.type = PACKET_REPLY_ACK;   // forwarded by the relays as it is
  hb.sessionId = 0;             // 0 = heartbeat, never a real reply
  strcpy(hb.userId, "GATEWAY");
  strcpy(hb.message, "HB");

  esp_now_send(heartbeatViaMain ? mainRelay : alternateRelay, (uint8_t*)&hb, sizeof(hb));
  heartbeatViaMain = !heartbeatViaMain;
}

// ---------------- SEND AND WAIT FOR ACK ----------------

bool sendThroughRelay(uint8_t* relayMAC, ResQPacket packet) {

  expectedRelay = relayMAC;

  for (int attempt = 1; attempt <= 2; attempt++) {

    ackReceived = false;
    ackMessageId = 0;
    ackSessionId = 0;

    Serial.print("Sending attempt: ");
    Serial.println(attempt);

    esp_err_t result = esp_now_send(
      relayMAC,
      (uint8_t*)&packet,
      sizeof(packet)
    );

    if (result != ESP_OK) {
      Serial.println("ESP-NOW send error");
      delay(100);
      continue;
    }

    unsigned long startTime = millis();

    while (millis() - startTime < 2000) {

      if (ackReceived &&
          ackMessageId == packet.messageId &&
          ackSessionId == packet.sessionId) {

        Serial.println("End-to-end ACK received!");

        expectedRelay = nullptr;
        return true;
      }

      serviceReplyAcks();   // keep confirming replies while we wait
      delay(5);
    }

    Serial.println("ACK timeout");
  }

  expectedRelay = nullptr;
  return false;
}

// ---------------- ROUTING (main relay, alternative relay) ----------------

bool deliverWithRouting(const ResQPacket &packet, const char* &route) {
  bool avoidMain = mainRelayAvoidedNow();
  uint8_t* first = avoidMain ? alternateRelay : mainRelay;
  uint8_t* second = avoidMain ? mainRelay : alternateRelay;

  if (avoidMain) {
    Serial.println("Main relay failed recently -> trying ALTERNATIVE ROUTE first");
  } else {
    Serial.println("Trying MAIN ROUTE: Node 1 -> Node 2 -> Node 4");
  }

  if (sendThroughRelay(first, packet)) {
    route = (first == mainRelay) ? "main" : "alt";
    if (first == mainRelay) mainRouteAvoided = false;
    return true;
  }
  if (first == mainRelay) {
    mainRouteAvoided = true;
    mainRouteAvoidUntil = millis() + MAIN_ROUTE_AVOID_MS;
    Serial.println("MAIN ROUTE FAILED! Switching to ALTERNATIVE ROUTE (60 s)");
  }

  if (sendThroughRelay(second, packet)) {
    route = (second == mainRelay) ? "main" : "alt";
    if (second == mainRelay) {
      mainRouteAvoided = false;   // main relay is back: restore primary route
      Serial.println("Main relay answered again -> MAIN ROUTE restored");
    }
    return true;
  }
  if (second == mainRelay) {
    mainRouteAvoided = true;
    mainRouteAvoidUntil = millis() + MAIN_ROUTE_AVOID_MS;
  }
  route = "none";
  Serial.println("BOTH ROUTES FAILED!");
  return false;
}

// Optional uint32 request argument ("mid", "session"); 0 if absent/invalid.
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

// ---------------- SEND SOS ----------------

DeliveryResult deliverSOS(const String &user, const String &message,
                          uint32_t appMessageId, uint32_t reuseSession) {

  ResQPacket packet = {};

  // A new SOS starts a new session; an app retry (same SOS) reuses its
  // first session so replies keep arriving on one session.
  if (reuseSession != 0) {
    activeSessionId = reuseSession;
  } else {
    activeSessionId = esp_random();
    if (activeSessionId == 0) activeSessionId = 1;
  }

  packet.type = PACKET_SOS;
  packet.sessionId = activeSessionId;
  // App-supplied ID: a retry carries the same (session, messageId) and
  // Node 4 recognises the duplicate.
  packet.messageId = appMessageId != 0 ? appMessageId : nextMessageId++;

  strncpy(packet.userId, user.c_str(), sizeof(packet.userId) - 1);
  strncpy(packet.message, message.c_str(), sizeof(packet.message) - 1);

  Serial.println("\n========== SOS RECEIVED ==========");

  Serial.print("User: ");
  Serial.println(packet.userId);

  Serial.print("Message: ");
  Serial.println(packet.message);

  Serial.print("Message ID: ");
  Serial.print(packet.messageId);
  Serial.println(appMessageId != 0 ? " (from app)" : "");

  Serial.print("Session ID: ");
  Serial.print(packet.sessionId);
  Serial.println(reuseSession != 0 ? " (retry, reused)" : "");

  startLock(packet.sessionId);

  DeliveryResult r = {};
  r.sessionId = packet.sessionId;
  r.messageId = packet.messageId;
  r.delivered = deliverWithRouting(packet, r.route);

  Serial.println(r.delivered ? "SOS delivered (Node 4 ACK)" : "SOS NOT confirmed");
  Serial.println("==================================");

  return r;
}

// ---------------- SEND CHAT TO RESCUE CENTRE ----------------

DeliveryResult sendChatToRescueCentre(
  const String &user,
  const String &message,
  uint32_t sessionId,
  uint32_t appMessageId
) {

  ResQPacket packet = {};

  packet.type = PACKET_CHAT;
  packet.sessionId = sessionId;
  packet.messageId = appMessageId != 0 ? appMessageId : nextMessageId++;

  strncpy(packet.userId, user.c_str(), sizeof(packet.userId) - 1);
  strncpy(packet.message, message.c_str(), sizeof(packet.message) - 1);

  Serial.println("\n========== CHAT MESSAGE ==========");
  Serial.print("Session: ");
  Serial.println(packet.sessionId);
  Serial.println(packet.userId);
  Serial.println(packet.message);

  DeliveryResult r = {};
  r.sessionId = packet.sessionId;
  r.messageId = packet.messageId;
  r.delivered = deliverWithRouting(packet, r.route);

  if (r.delivered) {
    Serial.println("Chat message delivered to mesh!");
  } else {
    Serial.println("Chat delivery not confirmed!");
  }

  Serial.println("================================");

  return r;
}

String resultJson(const DeliveryResult &r) {
  return String("{\"delivered\":") + (r.delivered ? "true" : "false") +
         ",\"sessionId\":" + String((unsigned long)r.sessionId) +
         ",\"messageId\":" + String((unsigned long)r.messageId) +
         ",\"route\":\"" + r.route + "\"" +
         ",\"protocol\":" + String(PROTOCOL_VERSION) + "}";
}

// ---------------- CORS HELPER ----------------

void sendCorsHeaders() {
  server.sendHeader("Access-Control-Allow-Origin", "*");
  server.sendHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
  server.sendHeader("Access-Control-Allow-Headers", "Content-Type");
}

// ---------------- SOS WEBPAGE ----------------

void handleHome() {

  String page = R"rawliteral(
  <!DOCTYPE html>
  <html>
  <head>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>ResQNet</title>
  </head>

  <body>
    <h2>ResQNet Emergency Network</h2>

    <form action="/sos" method="POST">

      User ID:
      <input name="user" value="USER001" required>
      <br><br>

      Emergency Message:
      <input name="message" value="HELP" required>
      <br><br>

      <button type="submit">SEND SOS</button>

    </form>
  </body>
  </html>
  )rawliteral";

  server.send(200, "text/html", page);
}

// ---------------- WEB FORM HANDLER ----------------

void handleSOS() {

  DeliveryResult r = deliverSOS(
    server.arg("user"),
    server.arg("message"),
    0,
    0
  );

  String response;

  if (r.delivered) {
    response = "<h2>SOS delivery confirmed!</h2>";
  } else {
    response = "<h2>Delivery not confirmed. Please retry.</h2>";
  }

  server.send(200, "text/html", response);
}

// ---------------- APP SOS HANDLER ----------------

void handleApiSOS() {

  String user = server.arg("user");
  String message = server.arg("message");

  if (user.length() == 0) user = "USER_APP";
  if (message.length() == 0) message = "SOS";

  // sessionId (and messageId) are returned also when NOT delivered: the
  // packet may still have reached Node 4 (ACK lost), and the app reuses
  // them on Try Again.
  DeliveryResult r = deliverSOS(user, message, argU32("mid"), argU32("session"));

  sendCorsHeaders();
  server.send(200, "application/json", resultJson(r));
}

// ---------------- APP CHAT HANDLER ----------------

void handleApiChat() {

  String user = server.arg("user");
  String message = server.arg("message");

  if (user.length() == 0) user = "USER_APP";

  if (message.length() == 0) {
    sendCorsHeaders();
    server.send(400, "application/json",
                "{\"error\":\"Message cannot be empty\"}");
    return;
  }

  // Use the session sent by the app; fall back to the active SOS session
  uint32_t sessionId = activeSessionId;
  if (server.hasArg("session")) {
    sessionId = (uint32_t)strtoul(server.arg("session").c_str(), NULL, 10);
  }

  if (sessionId == 0) {
    sendCorsHeaders();
    server.send(400, "application/json",
                "{\"error\":\"No active session. Send SOS first.\"}");
    return;
  }

  uint32_t mid = argU32("mid");
  const char* blocked = chatBlockReason(sessionId, mid);
  if (blocked != nullptr) {
    Serial.printf("CHAT NOT SENT (session %lu): %s\n", (unsigned long)sessionId, blocked);
    sendCorsHeaders();
    server.send(200, "application/json",
                String("{\"delivered\":false,\"sessionId\":") + String((unsigned long)sessionId) +
                ",\"blocked\":\"" + blocked + "\"}");
    return;
  }

  DeliveryResult r = sendChatToRescueCentre(user, message, sessionId, mid);

  sendCorsHeaders();
  server.send(200, "application/json", resultJson(r));
}

// ---------------- APP LIVE LOCATION HANDLER ----------------
// POST /api/location  (session, user, lat, lon)
// Sent to BOTH relays without waiting for an ACK, because a new
// position arrives every few seconds. The Receiver ignores duplicates.

void handleApiLocation() {

  String user = server.arg("user");
  String lat = server.arg("lat");
  String lon = server.arg("lon");

  if (user.length() == 0) user = "USER_APP";

  uint32_t sessionId = activeSessionId;
  if (server.hasArg("session")) {
    sessionId = (uint32_t)strtoul(server.arg("session").c_str(), NULL, 10);
  }

  String payload = lat + "," + lon;

  if (sessionId == 0 || lat.length() == 0 || lon.length() == 0 ||
      payload.length() > 63) {
    sendCorsHeaders();
    server.send(400, "application/json",
                "{\"error\":\"Need session, lat and lon\"}");
    return;
  }

  ResQPacket packet = {};

  packet.type = PACKET_LOCATION;
  packet.sessionId = sessionId;
  packet.messageId = nextMessageId++;

  strncpy(packet.userId, user.c_str(), sizeof(packet.userId) - 1);
  strncpy(packet.message, payload.c_str(), sizeof(packet.message) - 1);

  esp_err_t r1 = esp_now_send(mainRelay, (uint8_t*)&packet, sizeof(packet));
  delay(10);
  esp_err_t r2 = esp_now_send(alternateRelay, (uint8_t*)&packet, sizeof(packet));

  bool sent = (r1 == ESP_OK) || (r2 == ESP_OK);

  Serial.print("Location sent to mesh: ");
  Serial.print(packet.message);
  Serial.println(sent ? "  [OK]" : "  [FAILED]");

  sendCorsHeaders();

  server.send(
    200,
    "application/json",
    sent ? "{\"sent\":true}" : "{\"sent\":false}"
  );
}

// ---------------- JSON ESCAPING ----------------

String jsonEscape(const char* input) {
  String out;
  while (*input) {
    char c = *input++;
    if (c == '\\' || c == '\"') { out += '\\'; out += c; }
    else if (c == '\n') out += "\\n";
    else if (c == '\r') out += "\\r";
    else if (c == '\t') out += "\\t";
    else if ((uint8_t)c >= 32) out += c;
  }
  return out;
}

// ---------------- GET CHAT REPLIES ----------------
// /api/messages?since=0&session=123456
// 'since' is a cursor, 'session' is optional. Fetching does NOT erase replies.

void handleApiMessages() {

  uint32_t since = 0;
  uint32_t sessionFilter = 0;

  if (server.hasArg("since")) {
    since = (uint32_t)strtoul(server.arg("since").c_str(), NULL, 10);
  }
  if (server.hasArg("session")) {
    sessionFilter = (uint32_t)strtoul(server.arg("session").c_str(), NULL, 10);
  }

  ResQPacket localMessages[MAX_CHAT_MESSAGES];
  uint32_t localSeq[MAX_CHAT_MESSAGES];
  int localCount = 0;

  portENTER_CRITICAL(&chatMux);
  for (int i = 0; i < chatReplyCount; i++) {
    if (replySequence[i] > since &&
        (sessionFilter == 0 || chatReplies[i].sessionId == sessionFilter)) {
      localMessages[localCount] = chatReplies[i];
      localSeq[localCount] = replySequence[i];
      localCount++;
    }
  }
  portEXIT_CRITICAL(&chatMux);

  String json = "{\"messages\":[";
  for (int i = 0; i < localCount; i++) {
    if (i > 0) json += ",";
    json += "{\"sequence\":" + String((unsigned long)localSeq[i]) + ",";
    json += "\"sessionId\":" + String((unsigned long)localMessages[i].sessionId) + ",";
    json += "\"messageId\":" + String((unsigned long)localMessages[i].messageId) + ",";
    json += "\"user\":\"" + jsonEscape(localMessages[i].userId) + "\",";
    json += "\"message\":\"" + jsonEscape(localMessages[i].message) + "\"}";
  }
  json += "]}";

  sendCorsHeaders();
  server.send(200, "application/json", json);
}

// ---------------- VERSION ----------------

void handleVersion() {
  unsigned long avoidSeconds = 0;
  if (mainRelayAvoidedNow()) {
    avoidSeconds = (mainRouteAvoidUntil - millis()) / 1000;
  }
  sendCorsHeaders();
  server.send(200, "application/json",
              String("{\"node\":\"gateway\",\"protocol\":") + String(PROTOCOL_VERSION) +
              ",\"mainRelayAvoidedForSeconds\":" + String(avoidSeconds) + "}");
}

// ---------------- OPTIONS ----------------

void handleOptions() {
  sendCorsHeaders();
  server.send(204);
}

// ---------------- SETUP ----------------

void setup() {

  Serial.begin(115200);

  Serial.println("\nStarting ResQNet Gateway... (protocol v3)");

  nextMessageId = esp_random();

  WiFi.mode(WIFI_AP_STA);
  WiFi.setSleep(false);

  if (!WiFi.softAP(ssid, password, WIFI_CHANNEL)) {
    Serial.println("Hotspot creation failed!");
    return;
  }

  Serial.println("Hotspot started!");

  Serial.print("Wi-Fi Name: ");
  Serial.println(ssid);

  Serial.print("Gateway IP: ");
  Serial.println(WiFi.softAPIP());

  Serial.print("Gateway STA MAC: ");
  Serial.println(WiFi.macAddress());

  if (esp_now_init() != ESP_OK) {
    Serial.println("ESP-NOW initialization failed!");
    return;
  }

  esp_now_register_recv_cb(onDataReceived);

  if (!addPeer(mainRelay)) {
    Serial.println("Main relay registration failed!");
  }

  if (!addPeer(alternateRelay)) {
    Serial.println("Alternative relay registration failed!");
  }

  Serial.println("ESP-NOW initialized!");

  server.on("/", HTTP_GET, handleHome);

  server.on("/sos", HTTP_POST, handleSOS);
  server.on("/api/sos", HTTP_POST, handleApiSOS);
  server.on("/api/sos", HTTP_OPTIONS, handleOptions);

  server.on("/api/chat", HTTP_POST, handleApiChat);
  server.on("/api/chat", HTTP_OPTIONS, handleOptions);

  server.on("/api/location", HTTP_POST, handleApiLocation);
  server.on("/api/location", HTTP_OPTIONS, handleOptions);

  server.on("/api/messages", HTTP_GET, handleApiMessages);
  server.on("/api/messages", HTTP_OPTIONS, handleOptions);

  server.on("/api/version", HTTP_GET, handleVersion);

  server.begin();

  Serial.println("Gateway is ready!");
}

// ---------------- MAIN LOOP ----------------

void loop() {
  server.handleClient();
  serviceReplyAcks();
  serviceHeartbeat();
  delay(1);
}