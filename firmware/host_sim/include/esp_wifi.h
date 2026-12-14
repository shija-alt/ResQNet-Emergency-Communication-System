#pragma once
#include <cstdint>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define ESP_ERR_ESPNOW_NOT_FOUND 0x3069
#define WIFI_SECOND_CHAN_NONE 0
esp_err_t esp_wifi_set_channel(uint8_t primary, int second);
