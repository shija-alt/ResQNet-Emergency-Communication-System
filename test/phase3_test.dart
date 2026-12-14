// ResQNet Phase 3 tests: protocol v3 chat, status updates, honest states,
// persistence and per-SOS chat clearing. Run with:  flutter test
//
// SIMULATED: the Gateway is a fake HTTP client; no ESP32 is involved.

import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:rescue_mesh/sos/mesh_inbox.dart';
import 'package:rescue_mesh/sos/resq_connect_screen.dart';
import 'package:rescue_mesh/sos/sos_models.dart';
import 'package:rescue_mesh/sos/sos_persistence.dart';

class MemoryPersistence implements SosPersistence {
  String? data;
  int writes = 0;

  @override
  Future<String?> read() async => data;

  @override
  Future<void> write(String d) async {
    data = d;
    writes++;
  }
}

SosRecord rec(String id, int session) => SosRecord(
      sosId: id,
      category: EmergencyCategory.medical,
      createdAt: DateTime(2026, 12, 2, 10),
      sessionId: session,
      meshMessage: 'MEDICAL SOS #$id @NOGPS T1',
    );

Map<String, dynamic> reply(int seq, int session, int id, String text) => {
      'sequence': seq,
      'sessionId': session,
      'messageId': id,
      'user': 'USER_01',
      'message': text,
    };

void resetStore() {
  final s = SosStore.instance;
  s.records.clear();
  s.attempts.clear();
  s.active = null;
  s.persistence = null;
}

void main() {
  setUp(resetStore);

  group('Protocol v3 helpers', () {
    test('tags and mesh message IDs', () {
      for (var i = 0; i < 200; i++) {
        expect(generateTag(), matches(RegExp(r'^[0-9A-Z]{4}$')));
        final mid = generateMeshMessageId();
        expect(mid, inInclusiveRange(1, 0xFFFFFFFF));
      }
    });

    test('"[TAG] text" with 56 bytes fits the 63-byte mesh field', () {
      final p = formatChatPacket('K7Q2', 'x' * chatTextMaxBytes);
      expect(utf8Length(p), lessThanOrEqualTo(meshMessageMaxChars));
    });

    test('SOS ID is read from a packed SOS message', () {
      expect(sosIdFromMessage('FIRE SOS #C0FFEE42 @NOGPS T1 B42%T'), 'C0FFEE42');
      expect(sosIdFromMessage('HELP'), isNull);
    });

    test('status lines are parsed; chat text is not a status', () {
      final u = parseStatusLine(
          '#A1B2C3D4 ST3 RESCUE_IN_PROGRESS Team reached location')!;
      expect(u.sosId, 'A1B2C3D4');
      expect(u.version, 3);
      expect(u.status, 'RESCUE_IN_PROGRESS');
      expect(u.note, 'Team reached location');
      expect(parseStatusLine('#A1B2C3D4 ST1 APPROVED')!.note, isNull);
      expect(parseStatusLine('#A1B2C3D4 ST1 FLYING'), isNull);
      expect(parseStatusLine('Help is on the way'), isNull);
    });

    test('agreed display names', () {
      // Dashboard workflow: confirmation and team assignment are two steps.
      expect(statusDisplayName('APPROVED'), 'SOS Confirmed');
      expect(statusDisplayName('TEAM_ASSIGNED'), 'Team Assigned');
      expect(statusDisplayName('REACHED_LOCATION'), 'Team Reached Location');
      expect(parseStatusLine('#A1B2C3D4 ST2 TEAM_ASSIGNED Alpha Team')!.note,
          'Alpha Team');
      expect(parseStatusLine('#A1B2C3D4 ST4 REACHED_LOCATION'), isNotNull);
      expect(statusDisplayName('RESCUE_DISPATCHED'), 'Team Dispatched');
      expect(statusDisplayName('RESCUE_IN_PROGRESS', 'Team reached location'),
          'Team Reached Location');
      expect(statusDisplayName('RESCUE_IN_PROGRESS'), 'Rescue In Progress');
      expect(statusDisplayName('RESOLVED'), 'Rescue Completed');
      expect(statusDisplayName(null), 'Waiting for Rescue Centre');
    });

    test('stage texts never overclaim', () {
      expect(sosStageText(SosDeliveryStage.gatewayReachedNotConfirmed),
          contains('did not confirm'));
      expect(sosStageText(SosDeliveryStage.confirmedByNode4),
          contains('Node 4'));
      for (final s in SosDeliveryStage.values) {
        expect(sosStageText(s).toLowerCase(), isNot(contains('firebase')));
      }
      expect(firebaseNotConfirmedText, 'Firebase status not confirmed over mesh.');
    });
  });

  group('Gateway (Node 1) reachability', () {
    test('the inbox poll records connected / not reachable, never guesses', () async {
      final inbox = MeshInbox.instance;
      inbox.link.value = GatewayLink.unknown;
      await inbox.pollOnce(MockClient((_) async =>
          http.Response(jsonEncode({'messages': []}), 200)));
      expect(inbox.link.value, GatewayLink.connected);
      await inbox.pollOnce(MockClient((_) async => throw Exception('no Wi-Fi')));
      expect(inbox.link.value, GatewayLink.unreachable);
      await inbox.pollOnce(MockClient((_) async => http.Response('busy', 503)));
      expect(inbox.link.value, GatewayLink.unreachable);
      await inbox.pollOnce(MockClient((_) async =>
          http.Response(jsonEncode({'messages': []}), 200)));
      expect(inbox.link.value, GatewayLink.connected);
      inbox.link.value = GatewayLink.unknown;
    });
  });

  group('Status updates and chat clearing', () {
    test('newer versions win, older are ignored', () {
      final r = rec('A1B2C3D4', 1);
      final t = DateTime(2026);
      expect(r.applyStatus(const MeshStatusUpdate('A1B2C3D4', 2, 'RESCUE_DISPATCHED', null), t), isTrue);
      expect(r.applyStatus(const MeshStatusUpdate('A1B2C3D4', 1, 'APPROVED', null), t), isFalse);
      expect(r.statusText, 'Team Dispatched');
      expect(r.applyStatus(const MeshStatusUpdate('FFFFFFFF', 9, 'RESOLVED', null), t), isFalse);
    });

    test('completion clears ONLY that SOS chat, other SOS untouched', () {
      final a = rec('A1B2C3D4', 1)
        ..messages.add(ChatEntry(text: 'a', mine: true, time: DateTime(2026), status: ChatStatus.delivered));
      final b = rec('0BADF00D', 2)
        ..messages.add(ChatEntry(text: 'b', mine: true, time: DateTime(2026), status: ChatStatus.delivered));
      SosStore.instance.add(a);
      SosStore.instance.add(b);
      MeshInbox.instance.applyMessages([
        reply(1, 1, 500, '#A1B2C3D4 ST4 RESOLVED Rescue complete'),
      ], DateTime(2026));
      expect(a.messages, isEmpty);
      expect(a.chatCleared, isTrue);
      expect(a.statusText, 'Rescue Completed');
      expect(b.messages.single.text, 'b');
      expect(b.chatCleared, isFalse);
    });

    test('replies are filed by session, never mixed between SOS', () {
      final a = rec('A1B2C3D4', 111);
      final b = rec('0BADF00D', 222);
      SosStore.instance.add(a);
      SosStore.instance.add(b);
      MeshInbox.instance.applyMessages([
        reply(1, 111, 1, 'for A'),
        reply(2, 222, 2, 'for B'),
        reply(3, 999, 3, 'someone else'),
      ], DateTime(2026));
      expect(a.messages.map((m) => m.text), ['for A']);
      expect(b.messages.map((m) => m.text), ['for B']);
    });

    test('Try Again sessions: replies on the first session still arrive', () {
      SosStore.instance.attemptFor('A1B2C3D4').knownSessions.addAll([111, 333]);
      final a = rec('A1B2C3D4', 333);
      SosStore.instance.add(a);
      expect(a.sessionIds, containsAll([111, 333]));
      MeshInbox.instance.applyMessages([reply(1, 111, 7, 'on first session')], DateTime(2026));
      expect(a.messages.single.text, 'on first session');
    });

    test('duplicates skipped, and nothing re-appears after clearing', () {
      final a = rec('A1B2C3D4', 1);
      SosStore.instance.add(a);
      final msgs = [reply(1, 1, 5, 'hello')];
      MeshInbox.instance.applyMessages(msgs, DateTime(2026));
      MeshInbox.instance.applyMessages(msgs, DateTime(2026));
      expect(a.messages.length, 1);
      MeshInbox.instance.applyMessages([reply(2, 1, 6, '#A1B2C3D4 ST1 RESOLVED')], DateTime(2026));
      MeshInbox.instance.applyMessages(msgs, DateTime(2026));
      expect(a.messages, isEmpty);
    });
  });

  group('Persistence (app restart)', () {
    test('records, chat, sessions, status and attempts survive a restart', () async {
      final mem = MemoryPersistence();
      SosStore.instance.persistence = mem;
      SosStore.instance.attemptFor('A1B2C3D4').knownSessions.add(111);
      final a = rec('A1B2C3D4', 333)
        ..messages.add(ChatEntry(
            text: 'I am injured', mine: true, time: DateTime(2026, 12, 2),
            status: ChatStatus.sending, tag: 'K7Q2', meshMessageId: 12345));
      SosStore.instance.add(a);
      MeshInbox.instance.applyMessages([reply(1, 333, 9, '#A1B2C3D4 ST1 APPROVED Team Alpha')], DateTime(2026));
      await SosStore.instance.save();

      resetStore();
      SosStore.instance.persistence = mem;
      await SosStore.instance.load();
      final r = SosStore.instance.records['A1B2C3D4']!;
      expect(SosStore.instance.active, same(r));
      expect(r.sessionIds, containsAll([111, 333]));
      expect(r.statusText, 'SOS Confirmed');
      expect(r.messages.map((m) => m.text), ['I am injured', approvedNotice]);
      expect(r.messages.first.tag, 'K7Q2');
      expect(r.messages.first.meshMessageId, 12345);
      // "sending" when the app stopped was never confirmed -> failed (retry)
      expect(r.messages.first.status, ChatStatus.failed);
      expect(SosStore.instance.attempts['A1B2C3D4']!.knownSessions, [111]);
    });

    test('a cleared chat stays cleared after restart; the SOS is kept', () async {
      final mem = MemoryPersistence();
      SosStore.instance.persistence = mem;
      final a = rec('A1B2C3D4', 1)
        ..messages.add(ChatEntry(text: 'x', mine: true, time: DateTime(2026), status: ChatStatus.delivered));
      SosStore.instance.add(a);
      MeshInbox.instance.applyMessages([reply(1, 1, 2, '#A1B2C3D4 ST4 RESOLVED')], DateTime(2026));
      await SosStore.instance.save();
      expect(jsonDecode(mem.data!)['records'][0]['messages'], isEmpty);
      resetStore();
      SosStore.instance.persistence = mem;
      await SosStore.instance.load();
      final r = SosStore.instance.records['A1B2C3D4']!;
      expect(r.chatCleared, isTrue);
      expect(r.messages, isEmpty);
      expect(r.statusText, 'Rescue Completed');
    });

    test('damaged storage does not crash the app', () async {
      SosStore.instance.persistence = MemoryPersistence()..data = '{not json';
      await SosStore.instance.load();
      expect(SosStore.instance.records, isEmpty);
    });

    test('shared_preferences adapter round trip', () async {
      SharedPreferences.setMockInitialValues({});
      final p = SharedPrefsSosPersistence();
      await p.write('{"version":1}');
      expect(await p.read(), '{"version":1}');
    });
  });

  group('ResQ Connect with protocol v3', () {
    MockClient gateway({
      required List<bool> chatAnswers,
      List<Map<String, dynamic>> Function()? replies,
      List<http.Request>? log,
    }) {
      var i = 0;
      return MockClient((request) async {
        log?.add(request);
        if (request.url.path == '/api/chat') {
          final ok = chatAnswers[i < chatAnswers.length ? i : chatAnswers.length - 1];
          i++;
          return http.Response(
              jsonEncode({'delivered': ok, 'sessionId': 4242, 'messageId': 1}), 200);
        }
        if (request.url.path == '/api/messages') {
          return http.Response(jsonEncode({'messages': replies?.call() ?? []}), 200);
        }
        return http.Response('not found', 404);
      });
    }

    testWidgets('one message before approval, chat opens after it', (tester) async {
      final record = rec('A1B2C3D4', 4242);
      var lines = <Map<String, dynamic>>[];
      await tester.pumpWidget(MaterialApp(
        home: ResQConnectScreen(
          userId: 'USER_01',
          record: record,
          client: gateway(chatAnswers: [true], replies: () => lines),
        ),
      ));
      await tester.pump();
      await tester.enterText(find.byType(TextField), 'Two people hurt');
      await tester.tap(find.byIcon(Icons.send));
      await tester.pump();
      await tester.pump();
      expect(find.byKey(const Key('waitingApproval')), findsOneWidget);
      expect(find.byType(TextField), findsNothing);
      lines = [reply(1, 4242, 1, '#A1B2C3D4 ST1 APPROVED')];
      await tester.pump(const Duration(seconds: 4));
      await tester.pump();
      expect(find.text(approvedNotice), findsOneWidget);
      expect(find.byType(TextField), findsOneWidget);
      expect(SosStore.instance.takeNotice(), approvedNotice);
      expect(SosStore.instance.takeNotice(), isNull);
      await tester.pumpWidget(const SizedBox());
    });

    test('an SOS that is not approved or rejected follows the one-message rule', () {
      final r = rec('A1B2C3D4', 1);
      expect(r.canSendChat, isTrue);
      r.messages.add(ChatEntry(
          text: 'x', mine: true, time: DateTime(2026), status: ChatStatus.failed));
      expect(r.canSendChat, isFalse);
      r.applyStatus(const MeshStatusUpdate('A1B2C3D4', 1, 'REJECTED', 'Test'), DateTime(2026));
      expect(r.canSendChat, isFalse);
      expect(SosStore.instance.takeNotice(), contains('Reason: Test'));
    });

    testWidgets('retry reuses the same tag and mesh message ID', (tester) async {
      final log = <http.Request>[];
      final record = rec('A1B2C3D4', 4242);
      await tester.pumpWidget(MaterialApp(
        home: ResQConnectScreen(
          userId: 'USER_01',
          record: record,
          client: gateway(chatAnswers: [false, true], log: log),
        ),
      ));
      await tester.enterText(find.byType(TextField), 'Are you there?');
      await tester.tap(find.byIcon(Icons.send));
      await tester.pump();
      await tester.pump();
      expect(find.textContaining('Not delivered - tap to retry'), findsOneWidget);
      await tester.tap(find.text('Are you there?'));
      await tester.pump();
      await tester.pump();
      expect(find.textContaining('Delivered to Rescue Receiver'), findsOneWidget);
      final chats = log.where((r) => r.url.path == '/api/chat').toList();
      expect(chats.length, 2);
      expect(chats[0].bodyFields['message'], chats[1].bodyFields['message']);
      expect(chats[0].bodyFields['mid'], chats[1].bodyFields['mid']);
      expect(chats[0].bodyFields['message'], endsWith('] Are you there?'));
      await tester.pumpWidget(const SizedBox());
    });

    testWidgets('shows Firebase honesty line and rescue status', (tester) async {
      final record = rec('A1B2C3D4', 4242);
      await tester.pumpWidget(MaterialApp(
        home: ResQConnectScreen(
          userId: 'USER_01',
          record: record,
          client: gateway(chatAnswers: [true], replies: () => [
                reply(1, 4242, 1, '#A1B2C3D4 ST2 RESCUE_DISPATCHED'),
              ]),
        ),
      ));
      await tester.pump();
      await tester.pump();
      // Without a cloud URL there is no internet-copy line (no Firebase claim at all).
      expect(find.text(firebaseNotConfirmedText), findsNothing);
      expect(find.textContaining('Internet copy'), findsNothing);
      expect(find.textContaining('Rescue status: Team Dispatched'), findsOneWidget);
      // the status line is NOT shown as a chat bubble
      expect(find.textContaining('#A1B2C3D4 ST2'), findsNothing);
      await tester.pumpWidget(const SizedBox());
    });

    testWidgets('rescue completed: chat cleared, input removed', (tester) async {
      final record = rec('A1B2C3D4', 4242)
        ..messages.add(ChatEntry(text: 'earlier', mine: true, time: DateTime(2026), status: ChatStatus.delivered));
      await tester.pumpWidget(MaterialApp(
        home: ResQConnectScreen(
          userId: 'USER_01',
          record: record,
          client: gateway(chatAnswers: [true], replies: () => [
                reply(1, 4242, 1, '#A1B2C3D4 ST4 RESOLVED'),
              ]),
        ),
      ));
      await tester.pump();
      await tester.pump();
      expect(find.text('earlier'), findsNothing);
      expect(find.textContaining('Rescue Completed'), findsWidgets);
      expect(find.textContaining('Rescue Centre keeps the full history'), findsOneWidget);
      expect(find.byType(TextField), findsNothing);
      await tester.pumpWidget(const SizedBox());
    });

    testWidgets('message over 56 bytes is refused, not cut', (tester) async {
      final log = <http.Request>[];
      await tester.pumpWidget(MaterialApp(
        home: ResQConnectScreen(
          userId: 'USER_01',
          record: rec('A1B2C3D4', 4242),
          client: gateway(chatAnswers: [true], log: log),
        ),
      ));
      // 30 x "é" = 30 characters but 60 bytes
      await tester.enterText(find.byType(TextField), 'é' * 30);
      await tester.tap(find.byIcon(Icons.send));
      await tester.pump();
      expect(find.textContaining('max 56 bytes'), findsOneWidget);
      expect(log.where((r) => r.url.path == '/api/chat'), isEmpty);
      await tester.pumpWidget(const SizedBox());
    });
  });
}
