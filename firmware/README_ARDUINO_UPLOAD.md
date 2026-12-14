# ResQNet firmware v3 – Arduino IDE compile & upload

**All four boards must be flashed with v3 together.** A v2 relay silently
drops the new REPLY_ACK packet (type 6), so replies would never be confirmed.
Nothing here uploads automatically – you do every step.

## 0. Files

| Board | Sketch folder (open the `.ino` inside) | Original (backup) |
|---|---|---|
| Node 1 Gateway | `firmware/node1_gateway/node1_gateway.ino` | `backup_before_phase3/firmware_original/node1_gateway/` |
| Node 2 Main Relay | `firmware/node2_main_relay/node2_main_relay.ino` | … `/node2_main_relay/` |
| Node 3 Alt Relay | `firmware/node3_alt_relay/node3_alt_relay.ino` | … `/node3_alt_relay/` |
| Node 4 Receiver | `firmware/node4_receiver/node4_receiver.ino` | … `/node4_receiver/` |

Arduino IDE requires the folder name to equal the `.ino` name – keep them as is.

## 1. Libraries – nothing to install

The sketches use **only libraries that come with the ESP32 board package**:
`WiFi.h`, `WebServer.h`, `esp_now.h`, `esp_wifi.h`, FreeRTOS (`freertos/queue.h`).
Do **not** install any "ESP-NOW" or "WebServer" library from the Library
Manager – a second copy can shadow the built-in one and break the build.

## 2. Board package (check, do not change if it already works)

The code uses the ESP-NOW receive callback with `esp_now_recv_info_t`, which
exists only in **"esp32 by Espressif Systems" version 3.x** (Arduino-ESP32
core 3.0 or newer). Your current firmware already uses it, so your installed
version works.

* Tools → Board → Boards Manager → search **esp32** → note the installed
  version (must be 3.x). Tell me the exact version so I can record it.

## 3. Board settings (Tools menu) – same for all four

Use the settings you already flash these boards with. For a typical ESP32
DevKit (ESP32-WROOM-32):

| Setting | Value |
|---|---|
| Board | **ESP32 Dev Module** (or your exact board, if you used another before) |
| Upload Speed | 921600 (use 115200 if uploads fail) |
| CPU Frequency | 240 MHz (WiFi/BT) |
| Flash Frequency | 80 MHz |
| Flash Mode | QIO (DIO if your board needs it) |
| Flash Size | 4MB (32Mb) |
| Partition Scheme | Default 4MB with spiffs |
| Core Debug Level | None |
| Erase All Flash Before Sketch Upload | Disabled |
| Port | the COM port of the board you are flashing |

Serial Monitor: **115200 baud**.

## 4. Compile first (no board needed)

For each of the four sketches: open it → **Sketch → Verify/Compile** (✓).
Expected: "Done compiling", no errors. Write down "Sketch uses … bytes" for
each board – please send me these four lines.

## 5. Upload – one board at a time

Label the boards first. **MAC addresses are hard-coded** and were not
changed, so each sketch must go to the **same physical board as before**.

For each board:
1. Plug in **only that board** by USB → Tools → Port → its COM port.
2. Open its sketch → **Upload** (→). If it hangs at "Connecting….", hold the
   **BOOT** button until writing starts.
3. Open Serial Monitor (115200) → press **EN/RST** → check the boot lines:

> ⚠️ The MAC addresses shown below (`02:00:00:00:00:0X`) are **placeholders**. Your boards print their real MAC here; put those real values into all four sketches.


| Board | Expected Serial lines |
|---|---|
| Node 2 | `Starting MAIN RELAY - NODE 2`, `Main Relay MAC: 02:00:00:00:00:02`, `... REPLY_ACK -> Receiver ... protocol 3` |
| Node 3 | `Starting ALTERNATIVE RELAY - NODE 3`, `Alternative Relay MAC: 02:00:00:00:00:03`, `... protocol 3` |
| Node 4 | `Starting ResQNet Receiver - Node 4 (protocol v3)`, `Receiver STA MAC: 02:00:00:00:00:04` |
| Node 1 | `Starting ResQNet Gateway... (protocol v3)`, `Gateway STA MAC: 02:00:00:00:00:01` |

If a printed MAC differs from this table, **stop**: the sketch is on the
wrong board (or the board was replaced) – tell me before going on.

Recommended order: Node 2, Node 3, Node 4, Node 1.

## 6. Quick check after flashing all four

* Phone/laptop on `ResQNet_Gateway`: open `http://192.168.4.1/api/version`
  → `{"node":"gateway","protocol":3,...}`
* Laptop on `ResQNet_Rescue`: open `http://192.168.4.1/api/version`
  → `{"node":"receiver","protocol":3}` and `http://192.168.4.1/alerts` works.

## 7. Going back to the previous firmware

Open the sketches in `backup_before_phase3/firmware_original/…` and upload
them the same way (again all four).
