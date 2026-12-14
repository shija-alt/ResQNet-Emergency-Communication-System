#!/bin/sh
# Builds the four sketches for the host simulation (Linux / WSL, g++ >= 9).
set -e
cd "$(dirname "$0")"
mkdir -p build
for n in node1_gateway node2_main_relay node3_alt_relay node4_receiver; do
  # Arduino IDE style: prototypes for all functions above the first function
  python3 arduino_preprocess.py ../$n/$n.ino build/$n.ino.cpp
  g++ -std=gnu++17 -O1 -g -pthread -Wall -Wextra -Wno-unused-parameter \
      -Iinclude -DSKETCH_PATH="\"build/$n.ino.cpp\"" \
      -include Arduino.h -x c++ sketch_main.cpp -x c++ sim_core.cpp -o build/$n
  echo "built build/$n"
done
