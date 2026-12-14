// ResQNet - low / critical battery notification logic.
//
// SIMULATED: battery readings are numbers given by the test and notifications go to a
// list. No phone, no Android notification service, no background job is involved.

import 'package:flutter_test/flutter_test.dart';

import 'package:rescue_mesh/battery/battery_notifications.dart';

class ListSink implements NotificationSink {
  final List<(int, String, String)> shown = [];
  @override
  Future<void> show(int id, String title, String body) async =>
      shown.add((id, title, body));
}

class MemoryStore implements NoticeStateStore {
  String? value;
  int writes = 0;
  @override
  Future<String?> read() async => value;
  @override
  Future<void> write(String v) async {
    value = v;
    writes++;
  }
}

void main() {
  group('BatteryNotificationPolicy', () {
    List<BatteryNotice> run(List<int> readings, {bool charging = false}) {
      final p = BatteryNotificationPolicy();
      return [for (final r in readings) p.evaluate(r, charging: charging)];
    }

    test('15 % -> low once; staying low never repeats', () {
      expect(run([40, 16, 15, 15, 14, 10, 6]), [
        BatteryNotice.none, BatteryNotice.none, BatteryNotice.low,
        BatteryNotice.none, BatteryNotice.none, BatteryNotice.none, BatteryNotice.none,
      ]);
    });

    test('5 % -> critical once, also after the low notice', () {
      expect(run([15, 9, 5, 4, 1, 5]), [
        BatteryNotice.low, BatteryNotice.none, BatteryNotice.critical,
        BatteryNotice.none, BatteryNotice.none, BatteryNotice.none,
      ]);
    });

    test('jumping straight to 4 % gives only the critical notice', () {
      expect(run([50, 4, 10, 12]),
          [BatteryNotice.none, BatteryNotice.critical, BatteryNotice.none, BatteryNotice.none]);
    });

    test('re-armed only after charging ABOVE 20 % (no spam around 15 %)', () {
      expect(run([15, 18, 15, 20, 15, 21, 15, 5, 30, 5]), [
        BatteryNotice.low, BatteryNotice.none, BatteryNotice.none, BatteryNotice.none,
        BatteryNotice.none, BatteryNotice.none, BatteryNotice.low, BatteryNotice.critical,
        BatteryNotice.none, BatteryNotice.critical,
      ]);
    });

    test('no notice while charging; unplugged while still low -> notice', () {
      final p = BatteryNotificationPolicy();
      expect(p.evaluate(10, charging: true), BatteryNotice.none);
      expect(p.evaluate(10, charging: false), BatteryNotice.low);
      expect(p.evaluate(10, charging: false), BatteryNotice.none);
    });

    test('state survives a restart (JSON round trip)', () {
      final p = BatteryNotificationPolicy()..evaluate(12, charging: false);
      final q = BatteryNotificationPolicy.fromJson(p.toJson());
      expect(q.evaluate(11, charging: false), BatteryNotice.none);
      expect(q.evaluate(5, charging: false), BatteryNotice.critical);
    });
  });

  group('BatteryNotifier', () {
    test('exact titles and texts at 15 % and 5 %', () async {
      final sink = ListSink();
      final n = BatteryNotifier(sink: sink, store: MemoryStore());
      await n.onReading(15, charging: false);
      await n.onReading(5, charging: false);
      expect(sink.shown, [
        (
          BatteryNotifier.lowId,
          'ResQNet: Low Battery',
          'Your phone battery is at 15%. Charge your device to remain available for emergencies.',
        ),
        (
          BatteryNotifier.criticalId,
          'ResQNet: Critical Battery',
          'Your phone battery is at 5%. Connect your charger immediately.',
        ),
      ]);
    });

    test('the text uses the real reading, never a rounded-up value', () async {
      final sink = ListSink();
      await BatteryNotifier(sink: sink, store: MemoryStore()).onReading(13, charging: false);
      expect(sink.shown.single.$3, startsWith('Your phone battery is at 13%.'));
    });

    test('no duplicate after an app restart or from the background job', () async {
      final store = MemoryStore();
      final appSink = ListSink(), backgroundSink = ListSink();
      await BatteryNotifier(sink: appSink, store: store).onReading(15, charging: false);
      // the background job (or the app after a restart) shares the saved state
      await BatteryNotifier(sink: backgroundSink, store: store).onReading(14, charging: false);
      await BatteryNotifier(sink: appSink, store: store).onReading(12, charging: false);
      expect(appSink.shown.length, 1);
      expect(backgroundSink.shown, isEmpty);
    });

    test('re-armed after charging: notifies again in the next cycle', () async {
      final store = MemoryStore();
      final sink = ListSink();
      final n = BatteryNotifier(sink: sink, store: store);
      for (final r in [15, 12, 60, 15]) {
        await n.onReading(r, charging: false);
      }
      expect(sink.shown.map((s) => s.$2), ['ResQNet: Low Battery', 'ResQNet: Low Battery']);
    });

    test('two readings at the same moment still notify only once', () async {
      final sink = ListSink();
      final n = BatteryNotifier(sink: sink, store: MemoryStore());
      await Future.wait([n.onReading(15, charging: false), n.onReading(15, charging: false)]);
      expect(sink.shown.length, 1);
    });

    test('unavailable or impossible readings never notify or change state', () async {
      final store = MemoryStore();
      final sink = ListSink();
      final n = BatteryNotifier(sink: sink, store: store);
      for (final r in [null, -1, 101]) {
        expect(await n.onReading(r, charging: false), BatteryNotice.none);
      }
      expect(sink.shown, isEmpty);
      expect(store.writes, 0);
    });

    test('a damaged saved state is treated as a fresh cycle', () async {
      final store = MemoryStore()..value = '{not json';
      final sink = ListSink();
      await BatteryNotifier(sink: sink, store: store).onReading(15, charging: false);
      expect(sink.shown.length, 1);
    });
  });
}
