# Host simulation of the ResQNet firmware (testing only)

Compiles the **real, unmodified** `.ino` sketches for Linux/WSL against small
stand-in headers (`include/`) so the firmware logic can be tested end to end
without ESP32 boards. **Never** used on the boards themselves.

* ESP-NOW → UDP through an "air hub" controlled by the tests
  (`backend/tests/firmware_sim/harness.py`): take a board off the air, drop
  frames, count frames.
* `WebServer` → a real single-threaded HTTP server on a local port.
* The ESP-NOW receive callback runs on its own thread (like the Wi-Fi task).

Build by hand: `./build.sh` (needs g++ ≥ 9). The Python tests build
automatically: `cd backend && python -m unittest tests.test_e2e_firmware_sim -v`.

What it proves: the four sketches' protocol logic (routing, ACKs, retries,
duplicates, REPLY_ACK, HTTP APIs) works together, and with the bridge, the
mesh sender and the app protocol. What it does **not** prove: radio range,
interference, real timing, ESP32 memory limits, Wi-Fi/Android behaviour,
or that the Arduino-ESP32 core compiles it (use Arduino IDE → Verify).
