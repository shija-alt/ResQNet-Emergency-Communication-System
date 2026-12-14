// ResQNet - real phone battery shown as icon + percentage (app bar) and one status line.
//
// Levels: normal (> 15 %), low (6-15 %, amber), critical (<= 5 %, red).
// No reading -> "Battery unavailable" with a grey icon; nothing is ever guessed.

import 'package:flutter/material.dart';

import 'battery_monitor.dart';

enum BatteryBand { normal, low, critical, unknown }

BatteryBand batteryBand(int? percent) {
  if (percent == null) return BatteryBand.unknown;
  if (percent <= 5) return BatteryBand.critical;
  if (percent <= 15) return BatteryBand.low;
  return BatteryBand.normal;
}

Color batteryBandColor(BatteryBand b) {
  switch (b) {
    case BatteryBand.critical:
      return const Color(0xFFB3261E);
    case BatteryBand.low:
      return const Color(0xFFE08A00);
    case BatteryBand.normal:
      return const Color(0xFF2E7D32);
    case BatteryBand.unknown:
      return Colors.black38;
  }
}

IconData batteryLevelIcon(int? percent, {bool charging = false}) {
  if (percent == null) return Icons.battery_unknown;
  if (charging) return Icons.battery_charging_full;
  if (percent <= 5) return Icons.battery_alert;
  if (percent <= 15) return Icons.battery_1_bar;
  if (percent <= 30) return Icons.battery_2_bar;
  if (percent <= 45) return Icons.battery_3_bar;
  if (percent <= 60) return Icons.battery_4_bar;
  if (percent <= 75) return Icons.battery_5_bar;
  if (percent <= 90) return Icons.battery_6_bar;
  return Icons.battery_full;
}

/// One line under the SOS status, e.g. "Battery: 82% · On battery".
String batteryStatusText(BatteryMonitor? m) {
  final level = m?.level;
  if (level == null) return 'Battery: unavailable';
  final band = batteryBand(level);
  final tag = band == BatteryBand.critical
      ? ' · Critical'
      : band == BatteryBand.low
          ? ' · Low'
          : '';
  return 'Battery: $level%$tag · ${m!.stateLabel}';
}

/// Compact app-bar indicator: battery icon + percentage.
class BatteryIndicator extends StatelessWidget {
  const BatteryIndicator({super.key, required this.monitor, this.onDark = false});

  final BatteryMonitor? monitor;

  /// On the black app bar: the "unavailable" grey must stay visible.
  final bool onDark;

  @override
  Widget build(BuildContext context) {
    final level = monitor?.level;
    final charging = monitor?.isCharging ?? false;
    final band = batteryBand(level);
    final color = band == BatteryBand.unknown && onDark
        ? Colors.white70
        : band == BatteryBand.normal && onDark
            ? const Color(0xFF66BB6A)
            : batteryBandColor(band);
    return Tooltip(
      message: level == null
          ? 'Phone battery: unavailable'
          : 'Phone battery: $level% (${monitor!.stateLabel})',
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 8),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(batteryLevelIcon(level, charging: charging),
                color: color, key: const Key('batteryIcon')),
            const SizedBox(width: 2),
            Text(
              level == null ? '--' : '$level%',
              key: const Key('batteryPercent'),
              style: TextStyle(
                color: color,
                fontWeight: FontWeight.w600,
                fontSize: 13,
              ),
            ),
          ],
        ),
      ),
    );
  }
}
