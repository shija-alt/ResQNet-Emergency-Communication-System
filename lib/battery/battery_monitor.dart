// ResQNet - Reads the REAL phone battery using the battery_plus plugin.
//
// Android reports the charging state as events (plugged in / unplugged),
// but the percentage has to be asked for. So we:
//   * listen to charging-state changes,
//   * re-read the percentage every 30 seconds while the app is open,
//   * re-read immediately when the app comes back to the foreground.
//
// This class never stores simulated values. Judge Demo Mode does not use it.

import 'dart:async';

import 'package:battery_plus/battery_plus.dart';
import 'package:flutter/foundation.dart';

class BatteryMonitor extends ChangeNotifier {
  BatteryMonitor({Battery? battery}) : _battery = battery ?? Battery();

  final Battery _battery;

  StreamSubscription<BatteryState>? _stateSub;
  Timer? _pollTimer;
  bool _reading = false;
  bool _disposed = false;

  /// Latest real percentage, or null if not read yet / unavailable.
  int? level;

  /// Latest real charging state, or null if unknown.
  BatteryState? state;

  /// Set when the platform could not provide a battery reading.
  String? error;

  bool get isCharging =>
      state == BatteryState.charging ||
      state == BatteryState.full ||
      state == BatteryState.connectedNotCharging;

  String get stateLabel {
    switch (state) {
      case BatteryState.charging:
        return 'Charging';
      case BatteryState.full:
        return 'Full';
      case BatteryState.connectedNotCharging:
        return 'Plugged in';
      case BatteryState.discharging:
        return 'On battery';
      case BatteryState.unknown:
      case null:
        return 'State unknown';
    }
  }

  void start() {
    _stateSub ??= _battery.onBatteryStateChanged.listen(
      (s) {
        state = s;
        refresh(); // charging state changed -> read the level too
      },
      onError: (Object e) {
        error = 'Battery state unavailable';
        debugPrint('Battery state error: $e');
        _notify();
      },
    );
    resumePolling();
  }

  /// Called when the app goes to the background.
  void pausePolling() {
    _pollTimer?.cancel();
    _pollTimer = null;
  }

  /// Called when the app returns to the foreground.
  void resumePolling() {
    _pollTimer?.cancel();
    _pollTimer = Timer.periodic(const Duration(seconds: 30), (_) => refresh());
    refresh();
  }

  /// Stop listening and polling (the object can be started again later).
  void stop() {
    _pollTimer?.cancel();
    _pollTimer = null;
    _stateSub?.cancel();
    _stateSub = null;
  }

  Future<void> refresh() async {
    if (_reading || _disposed) return;
    _reading = true;
    try {
      final value = await _battery.batteryLevel;
      // Some emulators/devices report -1 or nonsense when unavailable.
      if (value < 0 || value > 100) {
        level = null;
        error = 'Battery level unavailable';
      } else {
        level = value;
        error = null;
      }
      state ??= await _battery.batteryState;
    } catch (e) {
      level = null;
      error = 'Battery level unavailable';
      debugPrint('Battery read error: $e');
    } finally {
      _reading = false;
      _notify();
    }
  }

  void _notify() {
    if (!_disposed) notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    _pollTimer?.cancel();
    _stateSub?.cancel();
    super.dispose();
  }
}
