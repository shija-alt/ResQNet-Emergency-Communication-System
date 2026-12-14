// ResQNet Node 3 - Alternative Relay  (protocol v3, Phase 3)
// Only change from the previous version: forwards the new REPLY_ACK
// (type 6) from the Gateway to the Receiver. All four boards must run v3.
// Duplicate packets are forwarded on purpose: the Gateway's retries must
// get through, and Node 4 drops duplicates itself.

#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <string.h>
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"

#define WIFI_CHANNEL 6

// Gateway STA MAC and Receiver STA MAC
// ============================================================================
// PLACEHOLDER MAC ADDRESSES (02:00:00:00:00:0X) - NOT REAL DEVICES.
// Replace every one with the actual STA MAC of that ESP32 board before flashing:
// flash any sketch, open the Serial Monitor (115200 baud) and copy the printed
// MAC, or run WiFi.mode(WIFI_STA); Serial.println(WiFi.macAddress());
// All four sketches must use the same addresses, otherwise ESP-NOW peers fail.
// ============================================================================
uint8_t gatewayMAC[]  = {0x02, 0x00, 0x00, 0x00, 0x00, 0x01};   // PLACEHOLDER - real MAC of Node 1 (Gateway)
uint8_t receiverMAC[] = {0x02, 0x00, 0x00, 0x00, 0x00, 0x04};   // PLACEHOLDER - real MAC of Node 4 (Receiver)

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

struct RelayQueueItem {
  ResQPacket packet;
  bool forwardToReceiver;
};

QueueHandle_t packetQueue = nullptr;
volatile uint32_t droppedPackets = 0;

void onDataReceived(const esp_now_recv_info_t *info, const uint8_t *data, int len) {
  if (len != sizeof(ResQPacket) || packetQueue == nullptr) return;

  ResQPacket packet;
  memcpy(&packet, data, sizeof(packet));

  RelayQueueItem item = {};
  item.packet = packet;

  bool fromGateway = memcmp(info->src_addr, gatewayMAC, 6) == 0;
  bool fromReceiver = memcmp(info->src_addr, receiverMAC, 6) == 0;

  if (fromGateway &&
      (packet.type == PACKET_SOS ||
       packet.type == PACKET_CHAT ||
       packet.type == PACKET_LOCATION ||
       packet.type == PACKET_REPLY_ACK)) {
    item.forwardToReceiver = true;
  } else if (fromReceiver &&
             (packet.type == PACKET_ACK || packet.type == PACKET_CHAT_REPLY)) {
    item.forwardToReceiver = false;
  } else {
    return;
  }

  if (xQueueSend(packetQueue, &item, 0) != pdTRUE) {
    droppedPackets++;
  }
}

bool addPeer(uint8_t *mac) {
  if (esp_now_is_peer_exist(mac)) return true;

  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, mac, 6);
  peer.channel = WIFI_CHANNEL;
  peer.ifidx = WIFI_IF_STA;
  peer.encrypt = false;

  return esp_now_add_peer(&peer) == ESP_OK;
}

void setup() {
  Serial.begin(115200);
  Serial.println();
  Serial.println("Starting ALTERNATIVE RELAY - NODE 3");

  packetQueue = xQueueCreate(12, sizeof(RelayQueueItem));
  if (packetQueue == nullptr) {
    Serial.println("Queue creation failed!");
    return;
  }

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);

  if (esp_wifi_set_channel(WIFI_CHANNEL, WIFI_SECOND_CHAN_NONE) != ESP_OK) {
    Serial.println("Channel setting failed!");
    return;
  }

  Serial.print("Alternative Relay MAC: ");
  Serial.println(WiFi.macAddress());

  // ---- DIAGNOSTIC (temporary): MAC as reported by the Wi-Fi driver ----
  // ESP-NOW frames carry this MAC. Node 1 and Node 4 only accept Node 3
  // if it equals 02:00:00:00:00:03 (the address in their peer lists).
  {
    const uint8_t expectedMac[6] = {0x02, 0x00, 0x00, 0x00, 0x00, 0x03};   // PLACEHOLDER - real MAC of Node 3 (Alternative relay)
    uint8_t staMac[6] = {0};
    esp_err_t macErr = esp_wifi_get_mac(WIFI_IF_STA, staMac);
    Serial.printf("esp_wifi_get_mac(WIFI_IF_STA) returned %d (%s)\n",
                  (int)macErr, esp_err_to_name(macErr));
    Serial.printf("Driver STA MAC: %02X:%02X:%02X:%02X:%02X:%02X\n",
                  staMac[0], staMac[1], staMac[2], staMac[3], staMac[4], staMac[5]);
    Serial.println(memcmp(staMac, expectedMac, 6) == 0
                     ? "MAC CHECK: MATCH (02:00:00:00:00:03)"
                     : "MAC CHECK: MISMATCH - expected 02:00:00:00:00:03");
  }
  // ---- end diagnostic ----

  if (esp_now_init() != ESP_OK) {
    Serial.println("ESP-NOW initialization failed!");
    return;
  }

  esp_now_register_recv_cb(onDataReceived);

  if (!addPeer(gatewayMAC)) {
    Serial.println("Gateway registration failed!");
    return;
  }
  if (!addPeer(receiverMAC)) {
    Serial.println("Receiver registration failed!");
    return;
  }

  Serial.println("Alternative Relay ready!");
  Serial.println("Forwarding SOS, CHAT, LOCATION, REPLY_ACK -> Receiver and "
                 "ACK, CHAT_REPLY -> Gateway. protocol 3");
}

void loop() {
  RelayQueueItem item;

  if (packetQueue != nullptr && xQueueReceive(packetQueue, &item, 0) == pdTRUE) {
    ResQPacket packet = item.packet;

    const uint8_t *target = item.forwardToReceiver ? receiverMAC : gatewayMAC;

    if (item.forwardToReceiver) {
      Serial.println("\nPacket from Gateway -> Receiver");
    } else {
      Serial.println("\nPacket from Receiver -> Gateway");
    }

    Serial.printf("Type: %u | Session: %lu | Message ID: %lu | User: %s | Message: %s\n",
                  packet.type,
                  (unsigned long)packet.sessionId,
                  (unsigned long)packet.messageId,
                  packet.userId,
                  packet.message);

    esp_err_t result = esp_now_send(target, (uint8_t*)&packet, sizeof(packet));

    if (result == ESP_OK) {
      Serial.println("Forwarding request accepted.");
    } else {
      Serial.println("Forwarding failed!");
    }
  }

  if (droppedPackets > 0) {
    uint32_t count = droppedPackets;
    droppedPackets = 0;
    Serial.printf("Warning: %lu packet(s) dropped because the relay queue was full.\n",
                  (unsigned long)count);
  }

  delay(2);
}