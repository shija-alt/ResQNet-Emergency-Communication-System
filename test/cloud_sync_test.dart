// ResQNet - tests for the optional internet copy (lib/services/cloud_sync.dart).
//
// SIMULATED: the Cloud API is a fake HTTP client and the Firebase ID token is a
// fixed string; no Firebase project or internet is used.

import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';

import 'package:rescue_mesh/services/cloud_sync.dart';
import 'package:rescue_mesh/sos/sos_models.dart';

class MemoryOutbox implements CloudOutboxStorage {
  String? data;
  @override
  Future<String?> read() async => data;
  @override
  Future<void> write(String d) async => data = d;
}

/// Fake Cloud API: records every request, answers with [answer].
class FakeApi {
  final List<http.Request> requests = [];
  http.Response Function(http.Request r) answer =
      (_) => http.Response('{}', 200);

  late final MockClient client = MockClient((r) async {
    requests.add(r);
    return answer(r);
  });

  List<String> get paths => requests.map((r) => '${r.method} ${r.url.path}').toList();
}

SosRecord rec(String id) => SosRecord(
      sosId: id,
      category: EmergencyCategory.medical,
      createdAt: DateTime(2026, 12, 2, 10),
      sessionId: 111,
      meshMessage: 'MEDICAL SOS #$id @10.1,76.3 T1 B15%',
    );

CloudSync make(FakeApi api, MemoryOutbox box,
        {String url = 'https://cloud.test/', String? token = 'tok'}) =>
    CloudSync(
      baseUrl: url,
      client: api.client,
      token: ({bool refresh = false}) async => token,
      storage: box,
      store: SosStore.instance,
    );

Future<void> report(CloudSync c, String id, {bool delivered = true}) =>
    c.reportSos(
      sosId: id,
      meshUserId: 'USER_01',
      category: 'MEDICAL',
      meshMessage: 'MEDICAL SOS #$id @10.1,76.3 T1 B15%',
      createdAt: DateTime.utc(2026, 12, 2, 10),
      gatewayDelivered: delivered,
      lat: 10.1,
      lon: 76.3,
      sessionId: 111,
    );

void main() {
  setUp(() {
    SosStore.instance.records.clear();
    SosStore.instance.attempts.clear();
    SosStore.instance.active = null;
    SosStore.instance.persistence = null;
  });

  test('off without RESQNET_CLOUD_URL: nothing is sent or stored', () async {
    final api = FakeApi(), box = MemoryOutbox();
    final c = make(api, box, url: '');
    await report(c, 'A1B2C3D4');
    await c.flush();
    expect(c.enabled, isFalse);
    expect(api.requests, isEmpty);
    expect(box.data, isNull);
    expect(c.status.value.text, contains('off'));
  });

  test('SOS is sent with the Firebase ID token and leaves the outbox on 2xx',
      () async {
    final api = FakeApi(), box = MemoryOutbox();
    final c = make(api, box);
    await report(c, 'A1B2C3D4');
    await c.flush();
    expect(api.paths, ['POST /api/sos']);
    final r = api.requests.single;
    expect(r.url.toString(), 'https://cloud.test/api/sos');
    expect(r.headers['Authorization'], 'Bearer tok');
    final body = jsonDecode(r.body) as Map<String, dynamic>;
    expect(body['sosId'], 'A1B2C3D4');
    expect(body['latitude'], 10.1);
    expect(body['gatewayAck'], 'DELIVERED');
    expect(body['battery'], {'percent': 15, 'isTest': false});
    expect(c.pendingSos, isEmpty);
    expect(c.reported, contains('A1B2C3D4'));
    expect(c.status.value.state, CloudState.idle);
    expect(jsonDecode(box.data!)['reported'], ['A1B2C3D4']);
  });

  test('no internet: SOS stays saved on the phone and is sent later', () async {
    final api = FakeApi(), box = MemoryOutbox();
    api.answer = (_) => throw const SocketLikeError();
    final c = make(api, box);
    await report(c, 'A1B2C3D4', delivered: false);
    await c.flush();
    expect(c.pendingSos.keys, ['A1B2C3D4']);
    expect(c.status.value.state, CloudState.waiting);
    expect(c.status.value.text, contains('saved on this phone'));

    // App restarted: the outbox is read back from storage.
    final api2 = FakeApi();
    final c2 = make(api2, box);
    await c2.flush();
    expect(api2.paths, ['POST /api/sos']);
    expect(jsonDecode(api2.requests.single.body)['gatewayAck'], 'NOT_CONFIRMED');
    expect(c2.pendingSos, isEmpty);
  });

  test('401/429/5xx keep the report; other 4xx drop it', () async {
    for (final code in [401, 429, 500, 503]) {
      final api = FakeApi(), box = MemoryOutbox();
      api.answer = (_) => http.Response('{}', code);
      final c = make(api, box);
      await report(c, 'A1B2C3D4');
      await c.flush();
      expect(c.pendingSos, isNotEmpty, reason: 'HTTP $code must retry');
    }
    final api = FakeApi(), box = MemoryOutbox();
    api.answer = (_) => http.Response('{"detail":"bad"}', 422);
    final c = make(api, box);
    await report(c, 'A1B2C3D4');
    await c.flush();
    expect(c.pendingSos, isEmpty);
  });

  test('sign-in unavailable: nothing is lost', () async {
    final api = FakeApi(), box = MemoryOutbox();
    final c = make(api, box, token: null);
    await report(c, 'A1B2C3D4');
    await c.flush();
    expect(api.requests, isEmpty);
    expect(c.pendingSos, isNotEmpty);
    expect(c.status.value.state, CloudState.signInFailed);
  });

  test('a chat message is only sent after its SOS reached the cloud', () async {
    final api = FakeApi(), box = MemoryOutbox();
    api.answer = (r) => r.url.path == '/api/sos'
        ? http.Response('{}', 503)
        : http.Response('{}', 200);
    final c = make(api, box);
    await report(c, 'A1B2C3D4');
    await c.reportMessage('A1B2C3D4', 'AB12', 'leg injured');
    await c.reportMessage('A1B2C3D4', 'AB12', 'leg injured'); // same tag
    await c.flush();
    expect(api.paths.where((p) => p == 'POST /api/messages'), isEmpty);
    expect(c.pendingMessages.length, 1);

    api.answer = (_) => http.Response('{}', 200);
    api.requests.clear();
    await c.flush();
    expect(api.paths, ['POST /api/sos', 'POST /api/messages']);
    expect(jsonDecode(api.requests.last.body),
        containsPair('tag', 'AB12'));
    expect(c.pendingCount, 0);
  });

  test('profile is sent with PUT /api/users/me', () async {
    final api = FakeApi(), box = MemoryOutbox();
    final c = make(api, box);
    await c.saveProfile(name: 'Asha', phone: '+919876543210', contact: 'Ravi');
    await c.flush();
    expect(api.paths, ['PUT /api/users/me']);
    expect(c.pendingProfile, isNull);
  });

  test('rescue status from the cloud goes through applyStatus (ordered)',
      () async {
    final api = FakeApi(), box = MemoryOutbox();
    final c = make(api, box);
    final r = rec('A1B2C3D4');
    SosStore.instance.add(r);
    await report(c, 'A1B2C3D4');
    await c.flush();

    api.answer = (_) => http.Response(
        jsonEncode({
          'status': 'TEAM_ASSIGNED',
          'statusVersion': 3,
          'assignedTeam': {'teamName': 'Alpha'},
        }),
        200);
    expect(await c.refreshStatuses(), 1);
    expect(r.rescueStatus, 'TEAM_ASSIGNED');
    expect(r.statusVersion, 3);
    expect(r.statusNote, 'Alpha');

    // An older version (e.g. a stale copy) never moves the status back.
    api.answer = (_) => http.Response(
        jsonEncode({'status': 'APPROVED', 'statusVersion': 2}), 200);
    expect(await c.refreshStatuses(), 0);
    expect(r.rescueStatus, 'TEAM_ASSIGNED');
  });

  test('an impossible GPS fix is sent as no location (the SOS is still sent)',
      () async {
    final api = FakeApi(), box = MemoryOutbox();
    final c = make(api, box);
    for (final fix in [
      [0.0, 0.0],
      [91.0, 10.0],
      [10.0, double.nan],
    ]) {
      api.requests.clear();
      await c.reportSos(
        sosId: 'A1B2C3D4',
        meshUserId: 'USER_01',
        category: 'MEDICAL',
        meshMessage: 'MEDICAL SOS #A1B2C3D4 @NOGPS T1',
        createdAt: DateTime.utc(2026, 12, 2, 10),
        gatewayDelivered: true,
        lat: fix[0],
        lon: fix[1],
        accuracy: 5,
      );
      await c.flush();
      final body = jsonDecode(api.requests.single.body) as Map<String, dynamic>;
      expect([body['latitude'], body['longitude'], body['accuracy']],
          [null, null, null],
          reason: '$fix');
      expect(body['meshMessage'], 'MEDICAL SOS #A1B2C3D4 @NOGPS T1');
    }
  });

  test('battery is read from the packed SOS text, never guessed', () {
    expect(batteryFromSosText('MEDICAL SOS #A @1,2 T1 B15%'),
        {'percent': 15, 'isTest': false});
    expect(batteryFromSosText('MEDICAL SOS #A @1,2 T1 B5%T'),
        {'percent': 5, 'isTest': true});
    expect(batteryFromSosText('MEDICAL SOS #A @1,2 T1'), isNull);
    expect(batteryFromSosText('MEDICAL SOS #A @1,2 T1 B150%'), isNull);
  });
}

class SocketLikeError implements Exception {
  const SocketLikeError();
}
