// Compiles one Arduino sketch for the host simulation:
//   g++ ... -DSKETCH_PATH='"../node1_gateway/node1_gateway.ino"' sketch_main.cpp
#include "Arduino.h"
#include SKETCH_PATH
