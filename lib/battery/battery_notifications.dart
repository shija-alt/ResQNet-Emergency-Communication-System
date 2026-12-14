// ResQNet - Android notifications for a LOW (15 %) and CRITICAL (5 %) phone battery.
//
// * Driven only by REAL battery readings (battery_plus), never by typed values.
// * One notification per threshold per discharge cycle. The state is saved on the
//   phone, so reopening the app (or the background check) does not repeat it.
// * Re-armed only after the battery has been charged above 20 % (hysteresis), so a
//   value bouncing around 15 % cannot spam the user.
// * While plugged in: no notification (the phone is already charging).
//
// When does it run?
//   - App open: every battery reading of BatteryMonitor (30 s while visible, plus
//     plug/unplug events and on resume).
//   - App in the background / closed: an Android WorkManager job about every
//     15 minutes (the Android minimum). Android may delay or skip it (Doze, battery
//     saver, "restricted" app setting, some manufacturers stop it entirely), so a
//     background notification is NOT guaranteed.

import 'dart:async';
import 'dart:convert';

import 'package:battery_plus/battery_plus.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:workmanager/workmanager.dart';

enum BatteryNotice { none, low, critical }

/// Pure decision logic (no plugins) - fully unit-tested.
class BatteryNotificationPolicy {
  static const int lowThreshold = 15;
  static const int criticalThreshold = 5;
  static const int rearmAbove = 20;

  bool lowSent;
  bool criticalSent;

  BatteryNotificationPolicy({this.lowSent = false, this.criticalSent = false});

  /// Which notification (if any) a new real reading should produce.
  /// Updates the sent-flags itself, so calling it twice never notifies twice.
  BatteryNotice evaluate(int percent, {required bool charging}) {
    if (percent > rearmAbove) {
      lowSent = false;
      criticalSent = false;
      return BatteryNotice.none;
    }
    if (charging) return BatteryNotice.none;
    if (percent <= criticalThreshold && !criticalSent) {
      criticalSent = true;
      lowSent = true; // jumped straight to 5 %: the 15 % notice is no longer useful
      return BatteryNotice.critical;
    }
    if (percent <= lowThreshold && percent > criticalThreshold && !lowSent) {
      lowSent = true;
      return BatteryNotice.low;
    }
    return BatteryNotice.none;
  }

  Map<String, dynamic> toJson() => {'low': lowSent, 'critical': criticalSent};

  factory BatteryNotificationPolicy.fromJson(Map<String, dynamic>? j) =>
      BatteryNotificationPolicy(
        lowSent: j?['low'] == true,
        criticalSent: j?['critical'] == true,
      );
}

/// Exact texts. The percentage is the real reading (e.g. 15 % or 14 %), never invented.
({String title, String body}) batteryNoticeText(BatteryNotice n, int percent) {
  switch (n) {
    case BatteryNotice.low:
      return (
        title: 'ResQNet: Low Battery',
        body: 'Your phone battery is at $percent%. Charge your device to '
            'remain available for emergencies.',
      );
    case BatteryNotice.critical:
      return (
        title: 'ResQNet: Critical Battery',
        body: 'Your phone battery is at $percent%. Connect your charger '
            'immediately.',
      );
    case BatteryNotice.none:
      throw ArgumentError('no text for BatteryNotice.none');
  }
}

/// Where notifications go (Android in the app, a list in tests).
abstract class NotificationSink {
  Future<void> show(int id, String title, String body);
}

/// Saved notifier state (SharedPreferencesAsync: no per-isolate cache, so the app and
/// the background job always see each other's latest state).
abstract class NoticeStateStore {
  Future<String?> read();
  Future<void> write(String value);
}

class PrefsNoticeStateStore implements NoticeStateStore {
  static const key = 'resqnet_battery_notice_v1';
  final _prefs = SharedPreferencesAsync();
  @override
  Future<String?> read() => _prefs.getString(key);
  @override
  Future<void> write(String value) => _prefs.setString(key, value);
}

class BatteryNotifier {
  BatteryNotifier({required this.sink, required this.store});

  static const int lowId = 1501;
  static const int criticalId = 1502;

  final NotificationSink sink;
  final NoticeStateStore store;
  Future<void> _queue = Future.value();

  /// Handle one real reading. Calls are serialised; returns what was shown.
  Future<BatteryNotice> onReading(int? percent, {required bool charging}) {
    final done = Completer<BatteryNotice>();
    _queue = _queue.then((_) async {
      try {
        done.complete(await _handle(percent, charging));
      } catch (e) {
        debugPrint('Battery notification failed: $e');
        done.complete(BatteryNotice.none);
      }
    });
    return done.future;
  }

  Future<BatteryNotice> _handle(int? percent, bool charging) async {
    if (percent == null || percent < 0 || percent > 100) {
      return BatteryNotice.none; // no reading: never guess
    }
    Map<String, dynamic>? saved;
    try {
      final raw = await store.read();
      saved = raw == null ? null : jsonDecode(raw) as Map<String, dynamic>;
    } catch (_) {
      saved = null;
    }
    final policy = BatteryNotificationPolicy.fromJson(saved);
    final before = jsonEncode(policy.toJson());
    final notice = policy.evaluate(percent, charging: charging);
    final after = jsonEncode(policy.toJson());
    if (after != before) await store.write(after); // save first: never notify twice
    if (notice != BatteryNotice.none) {
      final t = batteryNoticeText(notice, percent);
      await sink.show(
          notice == BatteryNotice.low ? lowId : criticalId, t.title, t.body);
    }
    return notice;
  }

  /// The app's notifier (Android notifications + saved state).
  static BatteryNotifier production() =>
      BatteryNotifier(sink: AndroidNotificationSink.instance, store: PrefsNoticeStateStore());
}

/// flutter_local_notifications on Android.
class AndroidNotificationSink implements NotificationSink {
  AndroidNotificationSink._();
  static final instance = AndroidNotificationSink._();

  static const channelId = 'resqnet_battery';
  final _plugin = FlutterLocalNotificationsPlugin();
  bool _ready = false;

  Future<void> init() async {
    if (_ready) return;
    await _plugin.initialize(
      settings: const InitializationSettings(
        android: AndroidInitializationSettings('@mipmap/ic_launcher'),
      ),
    );
    _ready = true;
  }

  /// Android 13+: shows the system "Allow notifications?" dialog once.
  /// Returns false if the user refused (notifications then stay off).
  Future<bool> requestPermission() async {
    await init();
    final android = _plugin.resolvePlatformSpecificImplementation<
        AndroidFlutterLocalNotificationsPlugin>();
    return await android?.requestNotificationsPermission() ?? false;
  }

  @override
  Future<void> show(int id, String title, String body) async {
    await init();
    await _plugin.show(
      id: id,
      title: title,
      body: body,
      notificationDetails: const NotificationDetails(
        android: AndroidNotificationDetails(
          channelId,
          'Battery warnings',
          channelDescription:
              'Low and critical phone battery, so you stay reachable in an emergency',
          importance: Importance.high,
          priority: Priority.high,
          category: AndroidNotificationCategory.status,
        ),
      ),
    );
  }
}

// ------------------------------------------------------------------ background check

const String batteryTaskName = 'resqnet-battery-check';

/// Runs in a background isolate started by Android WorkManager.
@pragma('vm:entry-point')
void batteryBackgroundDispatcher() {
  Workmanager().executeTask((task, inputData) async {
    WidgetsFlutterBinding.ensureInitialized();
    try {
      final battery = Battery();
      final level = await battery.batteryLevel;
      final state = await battery.batteryState;
      final charging = state == BatteryState.charging ||
          state == BatteryState.full ||
          state == BatteryState.connectedNotCharging;
      await BatteryNotifier.production().onReading(level, charging: charging);
    } catch (e) {
      debugPrint('Background battery check failed: $e');
    }
    return true; // never ask WorkManager to retry: the next period checks again
  });
}

/// Register the periodic check once (kept across app restarts and reboots by Android).
Future<void> scheduleBackgroundBatteryChecks() async {
  try {
    await Workmanager().initialize(batteryBackgroundDispatcher);
    await Workmanager().registerPeriodicTask(
      batteryTaskName,
      batteryTaskName,
      frequency: const Duration(minutes: 15),
      existingWorkPolicy: ExistingPeriodicWorkPolicy.keep,
    );
  } catch (e) {
    debugPrint('Background battery checks not available: $e');
  }
}
