// ResQNet automated tests. Run with:  flutter test
//
// These are SIMULATED tests: no phone battery, GPS or ESP32 is involved.
// The Gateway is replaced by a fake HTTP client where needed.

import 'dart:async';
import 'dart:convert';

import 'package:battery_plus/battery_plus.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

import 'package:rescue_mesh/battery/battery_alert_policy.dart';
import 'package:rescue_mesh/battery/battery_monitor.dart';
import 'package:rescue_mesh/battery/battery_notifications.dart';
import 'package:rescue_mesh/battery/battery_warning_ui.dart';
import 'package:rescue_mesh/battery/judge_demo_screen.dart';
import 'package:rescue_mesh/main.dart' show SosScreen;
import 'package:rescue_mesh/sos/mesh_inbox.dart';
import 'package:rescue_mesh/sos/resq_connect_screen.dart';
import 'package:rescue_mesh/sos/sos_flow.dart';
import 'package:rescue_mesh/sos/sos_models.dart';

const lowText =
    'Your battery is running low. Do you need emergency assistance?';
const criticalText = 'Your battery is critically low! Your phone may shut '
    'down soon. Do you need emergency assistance?';

/// Fake phone battery (battery_plus interface) for the real-battery tests.
class FakeBattery implements Battery {
  FakeBattery(this.level);
  int level;
  bool fail = false;
  BatteryState state = BatteryState.discharging;
  final _states = StreamController<BatteryState>.broadcast();

  void plug(BatteryState s) {
    state = s;
    _states.add(s);
  }

  @override
  Future<int> get batteryLevel async {
    if (fail) throw Exception('battery not available');
    return level;
  }

  @override
  Future<BatteryState> get batteryState async => state;

  @override
  Stream<BatteryState> get onBatteryStateChanged => _states.stream;

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

class NoticeList implements NotificationSink {
  final List<(int, String, String)> shown = [];
  List<String> get titles => [for (final s in shown) s.$2];
  @override
  Future<void> show(int id, String title, String body) async =>
      shown.add((id, title, body));
}

class MemoryNoticeStore implements NoticeStateStore {
  String? value;
  @override
  Future<String?> read() async => value;
  @override
  Future<void> write(String v) async => value = v;
}

void useTallScreen(WidgetTester tester) {
  tester.view.physicalSize = const Size(1080, 2400);
  tester.view.devicePixelRatio = 2.0;
  addTearDown(tester.view.reset);
}

void main() {
  // ===================== BATTERY POLICY =====================
  group('BatteryAlertPolicy', () {
    test('normal discharge: 15% once, then 5% once', () {
      final p = BatteryAlertPolicy();
      expect(p.evaluate(100, charging: false), BatteryAlertLevel.none);
      expect(p.evaluate(15, charging: false), BatteryAlertLevel.low);
      p.markShown(BatteryAlertLevel.low);
      expect(p.evaluate(14, charging: false), BatteryAlertLevel.none);
      expect(p.evaluate(5, charging: false), BatteryAlertLevel.critical);
      p.markShown(BatteryAlertLevel.critical);
      expect(p.evaluate(3, charging: false), BatteryAlertLevel.none);
    });

    test('jumping straight to 4% shows only the critical prompt', () {
      final p = BatteryAlertPolicy();
      expect(p.evaluate(4, charging: false), BatteryAlertLevel.critical);
      p.markShown(BatteryAlertLevel.critical);
      expect(p.evaluate(10, charging: false), BatteryAlertLevel.none);
    });

    test('delivered SOS at 15% suppresses the 5% prompt', () {
      final p = BatteryAlertPolicy();
      p.markShown(p.evaluate(15, charging: false));
      p.markSosDelivered();
      expect(p.evaluate(5, charging: false), BatteryAlertLevel.none);
    });

    test('failed SOS at 15% still allows the 5% prompt', () {
      final p = BatteryAlertPolicy();
      p.markShown(p.evaluate(15, charging: false));
      expect(p.evaluate(5, charging: false), BatteryAlertLevel.critical);
    });

    test('charging suppresses prompts without resetting the cycle', () {
      final p = BatteryAlertPolicy();
      p.markShown(p.evaluate(15, charging: false));
      expect(p.evaluate(12, charging: true), BatteryAlertLevel.none);
      expect(p.lowPrompted, isTrue);
      expect(p.evaluate(14, charging: false), BatteryAlertLevel.none);
    });

    test('rising above 20% resets the cycle', () {
      final p = BatteryAlertPolicy();
      p.markShown(p.evaluate(15, charging: false));
      p.markSosDelivered();
      expect(p.evaluate(21, charging: true), BatteryAlertLevel.none);
      expect(p.evaluate(15, charging: false), BatteryAlertLevel.low);
    });
  });

  // ===================== SOS MESSAGE =====================
  group('SOS message packing', () {
    test('worst case still fits the 63-char ESP-NOW field', () {
      for (final c in EmergencyCategory.values) {
        final m = buildSosMessage(
          category: c,
          sosId: 'FFFFFFFF',
          timestamp: DateTime.utc(2099, 12, 31, 23, 59, 59),
          lat: -89.123456,
          lon: -179.123456,
          batteryPercent: 100,
          simulated: true,
        );
        expect(m.length, lessThanOrEqualTo(meshMessageMaxChars), reason: m);
      }
    });

    test('contains category, SOS ID, GPS, timestamp and battery', () {
      final m = buildSosMessage(
        category: EmergencyCategory.medical,
        sosId: 'A1B2C3D4',
        timestamp: DateTime.fromMillisecondsSinceEpoch(1764590000000,
            isUtc: true),
        lat: 12.9715987,
        lon: 77.5945627,
        batteryPercent: 15,
      );
      expect(m, 'MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%');
    });

    test('missing GPS is sent as NOGPS, never fake coordinates', () {
      final m = buildSosMessage(
        category: EmergencyCategory.fire,
        sosId: 'A1B2C3D4',
        timestamp: DateTime.now(),
      );
      expect(m, contains('@NOGPS'));
    });

    test('demo messages say DEMO instead of SOS', () {
      final m = buildSosMessage(
        category: EmergencyCategory.other,
        sosId: 'A1B2C3D4',
        timestamp: DateTime.now(),
        simulated: true,
      );
      expect(m, startsWith('OTHER DEMO #'));
      expect(m, isNot(contains(' SOS ')));
    });

    test('manual (test) battery value is marked with T', () {
      final m = buildSosMessage(
        category: EmergencyCategory.medical,
        sosId: 'A1B2C3D4',
        timestamp: DateTime.fromMillisecondsSinceEpoch(1764590000000,
            isUtc: true),
        lat: 12.9715987,
        lon: 77.5945627,
        batteryPercent: 15,
        batteryIsTest: true,
      );
      expect(
          m, 'MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%T');
    });

    test('worst case real SOS with a test battery value still fits', () {
      for (final c in EmergencyCategory.values) {
        final m = buildSosMessage(
          category: c,
          sosId: 'FFFFFFFF',
          timestamp: DateTime.utc(2099, 12, 31, 23, 59, 59),
          lat: -89.123456,
          lon: -179.123456,
          batteryPercent: 100,
          batteryIsTest: true,
        );
        expect(m.length, lessThanOrEqualTo(meshMessageMaxChars), reason: m);
        expect(m, endsWith('B100%T'), reason: m);
      }
    });

    test('a test battery value is never sent without its T marker', () {
      // DEMO is one character longer than SOS, so here the marked battery
      // field may not fit. It must then be left out, not sent unmarked.
      for (final c in EmergencyCategory.values) {
        final m = buildSosMessage(
          category: c,
          sosId: 'FFFFFFFF',
          timestamp: DateTime.utc(2099, 12, 31, 23, 59, 59),
          lat: -89.123456,
          lon: -179.123456,
          batteryPercent: 100,
          simulated: true,
          batteryIsTest: true,
        );
        expect(m.length, lessThanOrEqualTo(meshMessageMaxChars), reason: m);
        expect(m.endsWith('%T') || !m.contains(' B'), isTrue, reason: m);
      }
    });

    test('SOS IDs are 8 hex characters and unique', () {
      final ids = List.generate(1000, (_) => generateSosId());
      expect(ids.every((id) => RegExp(r'^[0-9A-F]{8}$').hasMatch(id)), isTrue);
      expect(ids.toSet().length, 1000);
    });
  });

  // ===================== CATEGORY + CONFIRM =====================
  group('Emergency category flow', () {
    testWidgets('Continue is disabled until a category is chosen; Back '
        'returns to change it', (tester) async {
      useTallScreen(tester);
      final sent = <String>[];
      await tester.pumpWidget(MaterialApp(
        home: EmergencyCategoryScreen(sendSos: (m) async {
          sent.add(m);
          return null;
        }),
      ));

      for (final label in [
        'Medical Emergency',
        'Fire',
        'Accident',
        'Other Emergency',
      ]) {
        expect(find.text(label), findsOneWidget);
      }

      final continueBtn = find.widgetWithText(FilledButton, 'Continue');
      expect(tester.widget<FilledButton>(continueBtn).onPressed, isNull);

      await tester.tap(find.text('Fire'));
      await tester.pump();
      expect(tester.widget<FilledButton>(continueBtn).onPressed, isNotNull);

      await tester.tap(continueBtn);
      await tester.pumpAndSettle();
      expect(find.text('Selected emergency'), findsOneWidget);
      expect(find.text('Confirm and Send'), findsOneWidget);

      await tester.tap(find.text('Back'));
      await tester.pumpAndSettle();
      expect(find.text('What kind of emergency?'), findsOneWidget);
      expect(sent, isEmpty);
    });

    testWidgets('failed delivery shows NOT delivered and does not open chat',
        (tester) async {
      useTallScreen(tester);
      final sent = <String>[];
      await tester.pumpWidget(MaterialApp(
        home: EmergencyCategoryScreen(sendSos: (m) async {
          sent.add(m);
          return null; // no ACK
        }),
      ));
      await tester.tap(find.text('Accident'));
      await tester.pump();
      await tester.tap(find.text('Continue'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Confirm and Send'));
      await tester.pumpAndSettle();

      expect(sent.length, 1);
      // No GPS plugin in tests -> sent honestly without coordinates.
      expect(sent.single, startsWith('ACCIDENT SOS #'));
      expect(sent.single, contains('@NOGPS'));
      expect(find.text('SOS NOT delivered'), findsOneWidget);
      expect(find.text('Try Again'), findsOneWidget);

      // Retry reuses the same SOS ID.
      await tester.tap(find.text('Try Again'));
      await tester.pumpAndSettle();
      expect(sent.length, 2);
      expect(sent[1].split(' ')[2], sent[0].split(' ')[2]);
    });
  });

  // ===================== RESQ CONNECT =====================
  group('ResQ Connect', () {
    SosRecord makeRecord() => SosRecord(
          sosId: 'A1B2C3D4',
          category: EmergencyCategory.medical,
          createdAt: DateTime(2026, 12, 1, 10, 30),
          sessionId: 4242,
          meshMessage: 'MEDICAL SOS #A1B2C3D4 @NOGPS T1',
        );

    /// Fake Gateway. [deliverChat] decides the /api/chat answer.
    MockClient fakeGateway({
      required bool deliverChat,
      List<Map<String, dynamic>> replies = const [],
      List<http.Request>? log,
    }) {
      return MockClient((request) async {
        log?.add(request);
        if (request.url.path == '/api/chat') {
          return http.Response(
            jsonEncode(deliverChat
                ? {'delivered': true, 'sessionId': 4242}
                : {'delivered': false}),
            200,
          );
        }
        if (request.url.path == '/api/messages') {
          final since =
              int.tryParse(request.url.queryParameters['since'] ?? '0') ?? 0;
          return http.Response(
            jsonEncode({
              'messages':
                  replies.where((r) => (r['sequence'] as int) > since).toList()
            }),
            200,
          );
        }
        return http.Response('not found', 404);
      });
    }

    testWidgets('shows header, sends with ACK status, receives replies once',
        (tester) async {
      useTallScreen(tester);
      final record = makeRecord();
      final log = <http.Request>[];
      await tester.pumpWidget(MaterialApp(
        home: ResQConnectScreen(
          userId: 'USER_01',
          record: record,
          client: fakeGateway(deliverChat: true, log: log, replies: [
            {
              'sequence': 1,
              'messageId': 77,
              'sessionId': 4242,
              'user': 'USER_01',
              'message': 'Help is on the way',
            },
          ]),
        ),
      ));
      await tester.pump();

      expect(find.text('ResQ Connect'), findsOneWidget);
      expect(find.text('Medical Emergency'), findsOneWidget);
      expect(find.textContaining('acknowledged by the rescue receiver'),
          findsOneWidget);
      expect(find.text('Help is on the way'), findsOneWidget);
      expect(find.text('Rescue Centre'), findsOneWidget);

      await tester.enterText(find.byType(TextField), 'I am injured');
      await tester.tap(find.byIcon(Icons.send));
      await tester.pump();
      await tester.pump();
      expect(find.text('I am injured'), findsOneWidget);
      expect(find.textContaining('Delivered'), findsWidgets);

      final chat = log.firstWhere((r) => r.url.path == '/api/chat');
      expect(chat.bodyFields['session'], '4242');
      // Protocol v3: "[TAG] text" plus the app's own mesh message ID.
      expect(chat.bodyFields['message'],
          matches(RegExp(r'^\[[0-9A-Z]{4}\] I am injured$')));
      expect(int.parse(chat.bodyFields['mid']!), greaterThan(0));

      // Another poll: the same reply must not appear twice.
      await tester.pump(const Duration(seconds: 3));
      expect(find.text('Help is on the way'), findsOneWidget);
      await tester.pumpWidget(const SizedBox()); // stop polling
    });

    testWidgets('undelivered message is marked and can be retried',
        (tester) async {
      useTallScreen(tester);
      await tester.pumpWidget(MaterialApp(
        home: ResQConnectScreen(
          userId: 'USER_01',
          record: makeRecord(),
          client: fakeGateway(deliverChat: false),
        ),
      ));
      await tester.enterText(find.byType(TextField), 'Are you there?');
      await tester.tap(find.byIcon(Icons.send));
      await tester.pump();
      await tester.pump();
      expect(find.textContaining('Not delivered - tap to retry'),
          findsOneWidget);
      await tester.pumpWidget(const SizedBox());
    });

    testWidgets('Close Chat asks first and keeps the SOS and history',
        (tester) async {
      useTallScreen(tester);
      final record = makeRecord();
      SosStore.instance.add(record);
      record.messages.add(ChatEntry(
        text: 'earlier message',
        mine: true,
        time: DateTime.now(),
        status: ChatStatus.delivered,
      ));

      await tester.pumpWidget(MaterialApp(
        home: Builder(
          builder: (context) => Scaffold(
            body: Center(
              child: TextButton(
                onPressed: () => Navigator.of(context).push(
                  MaterialPageRoute(
                    builder: (_) => ResQConnectScreen(
                      userId: 'USER_01',
                      record: record,
                      client: fakeGateway(deliverChat: true),
                    ),
                  ),
                ),
                child: const Text('MAIN SCREEN'),
              ),
            ),
          ),
        ),
      ));
      await tester.tap(find.text('MAIN SCREEN'));
      await tester.pumpAndSettle();

      await tester.tap(find.text('Close Chat'));
      await tester.pumpAndSettle();
      expect(
          find.text('Are you sure you want to close this emergency chat?'),
          findsOneWidget);

      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();
      expect(find.text('ResQ Connect'), findsOneWidget);

      await tester.tap(find.text('Close Chat'));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, 'Close Chat'));
      await tester.pumpAndSettle();

      expect(find.text('MAIN SCREEN'), findsOneWidget);
      expect(SosStore.instance.active, same(record));
      expect(record.messages.single.text, 'earlier message');
    });
  });

  // ===================== JUDGE DEMO =====================
  group('Judge Demo Mode', () {
    late List<String> sent;
    late int? deliverSession;

    Future<void> pumpDemo(WidgetTester tester) async {
      useTallScreen(tester);
      sent = [];
      deliverSession = 4242;
      await tester.pumpWidget(MaterialApp(
        home: JudgeDemoScreen(
          realBattery: BatteryMonitor(), // not started: no plugin calls
          userId: 'USER_01',
          sendSos: (msg) async {
            sent.add(msg);
            return deliverSession;
          },
        ),
      ));
    }

    Future<void> chooseMedicalAndConfirm(WidgetTester tester) async {
      await tester.tap(find.text('Medical Emergency'));
      await tester.pump();
      await tester.tap(find.text('Continue'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Confirm and Send'));
      await tester.pumpAndSettle();
    }

    testWidgets('15% shows the low-battery prompt, labelled SIMULATED; '
        'Dismiss closes it and it does not repeat', (tester) async {
      await pumpDemo(tester);
      await tester.tap(find.text('15% – Low warning'));
      await tester.pumpAndSettle();

      expect(find.text(lowText), findsOneWidget);
      expect(find.text('Dismiss'), findsOneWidget);
      expect(find.text('Send SOS'), findsOneWidget);
      expect(find.byType(SimulatedBadge), findsWidgets);

      await tester.tap(find.text('Dismiss'));
      await tester.pumpAndSettle();
      expect(find.text(lowText), findsNothing);
      expect(sent, isEmpty);

      await tester.tap(find.text('15% – Low warning'));
      await tester.pumpAndSettle();
      expect(find.text(lowText), findsNothing);
      expect(find.textContaining('already shown'), findsOneWidget);
    });

    testWidgets('Send SOS goes to category selection; dry run sends nothing',
        (tester) async {
      await pumpDemo(tester);
      await tester.tap(find.text('5% – Critical'));
      await tester.pumpAndSettle();
      expect(find.text(criticalText), findsOneWidget);

      await tester.tap(find.text('Send SOS Now'));
      await tester.pumpAndSettle();
      expect(find.text('What kind of emergency?'), findsOneWidget);

      await chooseMedicalAndConfirm(tester);
      expect(find.text('Dry run complete'), findsOneWidget);
      expect(sent, isEmpty);
    });

    testWidgets('mesh delivery ON: one DEMO packet, then ResQ Connect opens',
        (tester) async {
      await pumpDemo(tester);
      await tester.tap(find.text('Deliver demo SOS over the mesh'));
      await tester.pumpAndSettle();

      await tester.tap(find.text('15% – Low warning'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Send SOS'));
      await tester.pumpAndSettle();
      expect(sent, isEmpty);

      await chooseMedicalAndConfirm(tester);
      expect(sent.length, 1);
      expect(sent.single, startsWith('MEDICAL DEMO #'));
      expect(sent.single, endsWith('B15%'));
      expect(find.text('ResQ Connect'), findsOneWidget);
      expect(find.text('Medical Emergency  (DEMO)'), findsOneWidget);
      await tester.pumpWidget(const SizedBox()); // stop chat polling
    });
  });

  // ===================== MANUAL BATTERY (MAIN SCREEN) =====================
  group('Real phone battery on the main SOS screen', () {
    late List<String> sent;
    late FakeBattery fake;
    late BatteryMonitor monitor;
    late NoticeList notices;

    setUp(() {
      SosStore.instance.active = null;
      SosStore.instance.records.clear();
    });

    /// [session] is what the fake Gateway answers (null = not delivered).
    Future<void> pumpMain(WidgetTester tester,
        {int level = 82, int? session, bool fail = false}) async {
      useTallScreen(tester);
      sent = [];
      fake = FakeBattery(level)..fail = fail;
      monitor = BatteryMonitor(battery: fake);
      notices = NoticeList();
      await tester.pumpWidget(MaterialApp(
        home: SosScreen(
          sendSosOverride: (msg) async {
            sent.add(msg);
            return session;
          },
          battery: monitor,
          batteryNotifier:
              BatteryNotifier(sink: notices, store: MemoryNoticeStore()),
        ),
      ));
      await tester.pumpAndSettle();
    }

    /// The phone reports a new battery value (what the 30 s timer does).
    Future<void> battery(WidgetTester tester, int level) async {
      fake.level = level;
      await monitor.refresh(); // same zone as the widget: listeners run now
      await tester.pumpAndSettle();
    }

    Future<void> finish(WidgetTester tester) async {
      await tester.pumpWidget(const SizedBox()); // stops battery polling
      monitor.dispose();
    }

    Future<void> chooseAndConfirm(WidgetTester tester, String category) async {
      await tester.tap(find.text(category));
      await tester.pump();
      await tester.tap(find.text('Continue'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Confirm and Send'));
      await tester.pumpAndSettle();
    }

    String percentShown(WidgetTester tester) =>
        tester.widget<Text>(find.byKey(const Key('batteryPercent'))).data!;

    testWidgets('shows the real percentage with an icon; no manual or test '
        'labels anywhere', (tester) async {
      await pumpMain(tester, level: 82);
      expect(percentShown(tester), '82%');
      expect(find.byKey(const Key('batteryIcon')), findsOneWidget);
      expect(find.text('Battery: 82% · On battery'), findsOneWidget);
      expect(find.textContaining('manual'), findsNothing);
      expect(find.textContaining('TEST'), findsNothing);
      expect(find.byKey(const Key('batteryPanelToggle')), findsNothing);
      expect(find.byKey(const Key('manualBatterySlider')), findsNothing);
      expect(find.text('SEND SOS'), findsOneWidget);
      expect(find.byKey(const Key('resqnetLogo')), findsOneWidget); // official logo
      await finish(tester);
    });

    testWidgets('shows the measured Gateway (Node 1) state', (tester) async {
      MeshInbox.instance.link.value = GatewayLink.unknown; // shared with earlier tests
      await pumpMain(tester);
      String gw() => tester.widget<Text>(find.byKey(const Key('gatewayStatus'))).data!;
      expect(gw(), 'Gateway (Node 1): checking...');
      MeshInbox.instance.link.value = GatewayLink.unreachable;
      await tester.pump();
      expect(gw(), contains('not reachable'));
      MeshInbox.instance.link.value = GatewayLink.connected;
      await tester.pump();
      expect(gw(), 'Gateway (Node 1): connected');
      MeshInbox.instance.link.value = GatewayLink.unknown;
      await finish(tester);
    });

    testWidgets('updates automatically, including plug / unplug', (tester) async {
      await pumpMain(tester, level: 64);
      await battery(tester, 63);
      expect(percentShown(tester), '63%');
      fake.plug(BatteryState.charging);
      await tester.pumpAndSettle(); // stream event + level re-read
      expect(find.text('Battery: 63% · Charging'), findsOneWidget);
      expect(find.byIcon(Icons.battery_charging_full), findsOneWidget);
      await finish(tester);
    });

    testWidgets('unavailable reading is shown as unavailable, never guessed',
        (tester) async {
      await pumpMain(tester, fail: true);
      expect(percentShown(tester), '--');
      expect(find.text('Battery: unavailable'), findsOneWidget);
      expect(find.byIcon(Icons.battery_unknown), findsOneWidget);
      expect(notices.shown, isEmpty);
      await finish(tester);
    });

    testWidgets('15 %: one notification + the in-app warning; no repeat while '
        'low; re-armed after charging above 20 %', (tester) async {
      await pumpMain(tester, level: 40);
      await battery(tester, 15);
      expect(notices.titles, ['ResQNet: Low Battery']);
      expect(find.text(lowText), findsOneWidget);
      expect(find.text('Battery: 15% · Low · On battery'), findsOneWidget);
      await tester.tap(find.text('Dismiss'));
      await tester.pumpAndSettle();
      expect(sent, isEmpty);

      await battery(tester, 15);
      await battery(tester, 12);
      expect(notices.titles, ['ResQNet: Low Battery']); // no duplicate
      expect(find.text(lowText), findsNothing);

      await battery(tester, 25); // charged above 20 %
      await battery(tester, 15);
      expect(notices.titles, ['ResQNet: Low Battery', 'ResQNet: Low Battery']);
      await tester.tap(find.text('Dismiss'));
      await tester.pumpAndSettle();
      await finish(tester);
    });

    testWidgets('5 %: critical notification and warning', (tester) async {
      await pumpMain(tester, level: 30);
      await battery(tester, 5);
      expect(notices.titles, ['ResQNet: Critical Battery']);
      expect(notices.shown.single.$3,
          'Your phone battery is at 5%. Connect your charger immediately.');
      expect(find.text(criticalText), findsOneWidget);
      await tester.tap(find.text("I'm Okay"));
      await tester.pumpAndSettle();
      await battery(tester, 3);
      expect(notices.titles.length, 1);
      await finish(tester);
    });

    testWidgets('no notification or warning while charging', (tester) async {
      await pumpMain(tester, level: 30);
      fake.state = BatteryState.charging;
      fake.plug(BatteryState.charging);
      await battery(tester, 10);
      expect(notices.shown, isEmpty);
      expect(find.text(lowText), findsNothing);
      await finish(tester);
    });

    testWidgets('SEND SOS carries the real battery value without the T marker',
        (tester) async {
      await pumpMain(tester, level: 42);
      final sosButton = find.text('SEND SOS');
      await tester.ensureVisible(sosButton);
      await tester.tap(sosButton);
      await tester.pumpAndSettle();
      await chooseAndConfirm(tester, 'Fire');
      expect(sent.length, 1);
      expect(sent.single, startsWith('FIRE SOS #'));
      expect(sent.single, endsWith(' B42%'));
      expect(find.text('SOS NOT delivered'), findsOneWidget);
      await finish(tester);
    });

    testWidgets('Send SOS from a battery warning still needs category + '
        'Confirm', (tester) async {
      await pumpMain(tester, level: 30, session: 4242);
      await battery(tester, 15);
      await tester.tap(find.text('Send SOS'));
      await tester.pumpAndSettle();
      expect(find.text('What kind of emergency?'), findsOneWidget);
      expect(sent, isEmpty);
      await chooseAndConfirm(tester, 'Medical Emergency');
      expect(sent.single, startsWith('MEDICAL SOS #'));
      expect(sent.single, endsWith(' B15%'));
      expect(find.text('ResQ Connect'), findsOneWidget);
      await finish(tester);
    });

    testWidgets('battery warning during an active SOS asks before a '
        'duplicate SOS', (tester) async {
      SosStore.instance.add(SosRecord(
        sosId: 'A1B2C3D4',
        category: EmergencyCategory.medical,
        createdAt: DateTime(2026, 12, 1, 10, 30),
        sessionId: 4242,
        meshMessage: 'MEDICAL SOS #A1B2C3D4 @NOGPS T1',
      ));
      await pumpMain(tester, level: 30, session: 5555);
      await battery(tester, 15);
      expect(find.text(lowText), findsOneWidget);
      await tester.tap(find.text('Send SOS'));
      await tester.pumpAndSettle();
      expect(find.text('SOS already active'), findsOneWidget);
      expect(find.text('What kind of emergency?'), findsNothing);
      await tester.tap(find.text('Send new SOS'));
      await tester.pumpAndSettle();
      expect(find.text('What kind of emergency?'), findsOneWidget);
      expect(sent, isEmpty);
      await finish(tester);
    });
  });
}
