// ResQNet - internet copy of the SOS (Cloud API -> Firebase). OPTIONAL.
//
// The ESP32 mesh is always used first and never waits for this. When the
// phone also has internet, the same SOS (same SOS ID) is reported to the
// Cloud API; the Rescue Centre merges both copies into ONE record.
//
//   * Everything to send is saved on the phone first (outbox), so nothing is
//     lost when there is no internet or the app is closed; it is sent later.
//   * A report only leaves the outbox after the server confirmed it (2xx).
//   * Rescue status from the cloud goes through SosRecord.applyStatus - the
//     same path as mesh status lines, ordered by version, so the two paths
//     can never contradict or go backwards.
//   * Off unless the app is built with --dart-define=RESQNET_CLOUD_URL=...
//
// The phone signs in to Firebase ANONYMOUSLY only to prove to the server which
// phone it is. No service-account key or password is in the app.

import 'dart:async';
import 'dart:convert';

import 'package:firebase_auth/firebase_auth.dart';
import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';

import '../config.dart';
import '../sos/sos_models.dart';
import 'firebase_service.dart';

enum CloudState { off, idle, sending, waiting, signInFailed }

class CloudStatus {
  final CloudState state;
  final int pending;
  final String? lastError;
  final DateTime? lastSuccess;
  const CloudStatus(this.state,
      {this.pending = 0, this.lastError, this.lastSuccess});

  /// One honest line for the screens.
  String get text {
    switch (state) {
      case CloudState.off:
        return 'Internet copy: off (mesh only)';
      case CloudState.idle:
        return pending == 0
            ? 'Internet copy: sent to the Rescue Centre cloud'
            : 'Internet copy: $pending waiting';
      case CloudState.sending:
        return 'Internet copy: sending...';
      case CloudState.waiting:
        return 'Internet copy: no internet - $pending saved on this phone, '
            'sent automatically later';
      case CloudState.signInFailed:
        return 'Internet copy: cloud sign-in failed - $pending saved, will retry';
    }
  }
}

/// Text storage for the outbox (SharedPreferences in the app, memory in tests).
abstract class CloudOutboxStorage {
  Future<String?> read();
  Future<void> write(String data);
}

class SharedPrefsCloudOutbox implements CloudOutboxStorage {
  static const key = 'resqnet_cloud_outbox_v1';
  @override
  Future<String?> read() async =>
      (await SharedPreferences.getInstance()).getString(key);
  @override
  Future<void> write(String data) async =>
      (await SharedPreferences.getInstance()).setString(key, data);
}

/// Firebase anonymous sign-in -> ID token (null if Firebase is not available).
Future<String?> firebaseIdToken({bool refresh = false}) async {
  if (!await FirebaseService.instance.initialize()) return null;
  final auth = FirebaseAuth.instance;
  final user = auth.currentUser ?? (await auth.signInAnonymously()).user;
  return user?.getIdToken(refresh);
}

/// Battery value from the packed SOS text ("B15%" or "B15%T"), never guessed.
Map<String, dynamic>? batteryFromSosText(String text) {
  final m = RegExp(r' B(\d{1,3})%(T?)$').firstMatch(text);
  if (m == null) return null;
  final p = int.parse(m.group(1)!);
  if (p > 100) return null;
  return {'percent': p, 'isTest': m.group(2) == 'T'};
}

class CloudSync {
  CloudSync({
    String? baseUrl,
    http.Client? client,
    Future<String?> Function({bool refresh})? token,
    CloudOutboxStorage? storage,
    SosStore? store,
  })  : baseUrl = (baseUrl ?? cloudApiUrl).replaceAll(RegExp(r'/+$'), ''),
        _client = client ?? http.Client(),
        _token = token ?? firebaseIdToken,
        _storage = storage ?? SharedPrefsCloudOutbox(),
        _store = store ?? SosStore.instance {
    status = ValueNotifier(
        CloudStatus(enabled ? CloudState.idle : CloudState.off));
  }

  static CloudSync instance = CloudSync();

  final String baseUrl;
  final http.Client _client;
  final Future<String?> Function({bool refresh}) _token;
  final CloudOutboxStorage _storage;
  final SosStore _store;
  late final ValueNotifier<CloudStatus> status;

  /// sosId -> report body (latest wins: Try Again updates gatewayAck/sessions)
  final Map<String, Map<String, dynamic>> pendingSos = {};
  final List<Map<String, dynamic>> pendingMessages = [];
  Map<String, dynamic>? pendingProfile;

  /// SOS IDs the cloud has confirmed (status is then followed from the cloud).
  final Set<String> reported = {};
  DateTime? _lastSuccess;
  Future<void>? _running;
  Timer? _timer;
  bool _loaded = false;

  bool get enabled => baseUrl.isNotEmpty;
  int get pendingCount =>
      pendingSos.length + pendingMessages.length + (pendingProfile == null ? 0 : 1);

  // ------------------------------------------------------------ persistence

  Future<void> load() async {
    if (_loaded || !enabled) return;
    _loaded = true;
    try {
      final raw = await _storage.read();
      if (raw == null) return;
      final j = jsonDecode(raw) as Map<String, dynamic>;
      (j['sos'] as Map<String, dynamic>? ?? {}).forEach(
          (k, v) => pendingSos[k] = Map<String, dynamic>.from(v as Map));
      for (final m in (j['messages'] as List? ?? [])) {
        pendingMessages.add(Map<String, dynamic>.from(m as Map));
      }
      pendingProfile = (j['profile'] as Map?)?.cast<String, dynamic>();
      reported.addAll((j['reported'] as List? ?? []).cast<String>());
    } catch (e) {
      debugPrint('Cloud outbox could not be read: $e');
    }
    _publish(status.value.state);
  }

  Future<void> _save() => _storage.write(jsonEncode({
        'sos': pendingSos,
        'messages': pendingMessages,
        'profile': pendingProfile,
        'reported': reported.toList(),
      }));

  // ------------------------------------------------------------ what to send

  /// Queue the internet copy of an SOS. Called for EVERY attempt (delivered
  /// over the mesh or not): if the mesh failed, this may be the only path.
  Future<void> reportSos({
    required String sosId,
    required String meshUserId,
    required String category,
    required String meshMessage,
    required DateTime createdAt,
    required bool gatewayDelivered,
    double? lat,
    double? lon,
    double? accuracy,
    int? sessionId,
    bool simulated = false,
    String? userName,
  }) async {
    if (!enabled) return;
    await load();
    // The server refuses impossible fixes (and with them the whole report), so an
    // invalid position is sent as "no location" - never a guessed one.
    final gpsOk = lat != null &&
        lon != null &&
        lat.isFinite &&
        lon.isFinite &&
        lat >= -90 &&
        lat <= 90 &&
        lon >= -180 &&
        lon <= 180 &&
        !(lat == 0 && lon == 0);
    if (!gpsOk) {
      lat = null;
      lon = null;
      accuracy = null;
    }
    final old = pendingSos[sosId];
    final sessions = <int>{...?(old?['sessionIds'] as List?)?.cast<int>()};
    if (sessionId != null) sessions.add(sessionId);
    pendingSos[sosId] = {
      'sosId': sosId,
      'meshUserId': meshUserId,
      'category': category,
      'simulated': simulated,
      // Required by the server: proves this phone made the SOS (same text as the mesh packet).
      'meshMessage': meshMessage,
      'latitude': lat,
      'longitude': lon,
      'accuracy': accuracy,
      'locationAt': lat == null ? null : createdAt.millisecondsSinceEpoch / 1000,
      'deviceCreatedAt': createdAt.millisecondsSinceEpoch / 1000,
      'battery': batteryFromSosText(meshMessage),
      'gatewayAck': gatewayDelivered
          ? 'DELIVERED'
          : (old?['gatewayAck'] == 'DELIVERED' ? 'DELIVERED' : 'NOT_CONFIRMED'),
      'sessionIds': sessions.toList(),
      'userName': userName,
    };
    await _save();
    unawaited(flush());
  }

  /// Queue the internet copy of a chat message (same [TAG] as the mesh copy).
  Future<void> reportMessage(String sosId, String tag, String text) async {
    if (!enabled) return;
    await load();
    if (pendingMessages.any((m) => m['alertId'] == sosId && m['tag'] == tag)) {
      return;
    }
    pendingMessages.add({
      'alertId': sosId,
      'tag': tag,
      'message': text,
      'clientCreatedAt': DateTime.now().millisecondsSinceEpoch / 1000,
    });
    await _save();
    unawaited(flush());
  }

  Future<void> saveProfile(
      {required String name, required String phone, required String contact}) async {
    if (!enabled) return;
    await load();
    pendingProfile = {'name': name, 'phone': phone, 'emergencyContact': contact};
    await _save();
    unawaited(flush());
  }

  // ------------------------------------------------------------ sending

  /// Send everything waiting. Never throws; safe to call any time.
  Future<void> flush() {
    if (!enabled) return Future.value();
    return _running ??= _flush().whenComplete(() => _running = null);
  }

  Future<void> _flush() async {
    await load();
    if (pendingCount == 0) {
      _publish(CloudState.idle);
      return;
    }
    _publish(CloudState.sending);
    String? token;
    try {
      token = await _token().timeout(const Duration(seconds: 15));
    } catch (e) {
      token = null;
      debugPrint('Cloud sign-in failed: $e');
    }
    if (token == null) {
      _publish(CloudState.signInFailed, error: 'sign-in unavailable');
      return;
    }
    try {
      for (final id in pendingSos.keys.toList()) {
        if (await _send('POST', '/api/sos', pendingSos[id]!, token)) {
          pendingSos.remove(id);
          reported.add(id);
          await _save();
        }
      }
      for (final m in List.of(pendingMessages)) {
        // A message can only be stored after its SOS is in the cloud.
        if (pendingSos.containsKey(m['alertId'])) continue;
        if (await _send('POST', '/api/messages', m, token)) {
          pendingMessages.remove(m);
          await _save();
        }
      }
      if (pendingProfile != null &&
          await _send('PUT', '/api/users/me', pendingProfile!, token)) {
        pendingProfile = null;
        await _save();
      }
      _lastSuccess = DateTime.now();
      _publish(CloudState.idle);
    } on _Offline catch (e) {
      _publish(CloudState.waiting, error: e.message);
    }
  }

  /// true = done (stored, or refused for good); throws _Offline to stop and retry later.
  Future<bool> _send(String method, String path, Map body, String token) async {
    http.Response r;
    try {
      final req = http.Request(method, Uri.parse('$baseUrl$path'))
        ..headers['Content-Type'] = 'application/json'
        ..headers['Authorization'] = 'Bearer $token'
        ..body = jsonEncode(body);
      r = await http.Response.fromStream(
          await _client.send(req).timeout(const Duration(seconds: 15)));
    } catch (e) {
      throw _Offline('no internet ($e)');
    }
    if (r.statusCode >= 200 && r.statusCode < 300) return true;
    if (r.statusCode == 401 || r.statusCode == 429 || r.statusCode >= 500) {
      if (r.statusCode == 401) unawaited(_token(refresh: true).catchError((_) => null));
      throw _Offline('server answered ${r.statusCode}');
    }
    // 4xx = the server will never accept this (e.g. invalid data, chat closed).
    debugPrint('Cloud refused $path (${r.statusCode}): ${r.body}');
    return true;
  }

  // ------------------------------------------------------------ status from the cloud

  /// Rescue status of every open SOS that reached the cloud. Returns how many changed.
  Future<int> refreshStatuses() async {
    if (!enabled) return 0;
    await load();
    final open = _store.records.values
        .where((r) => !r.isClosed && reported.contains(r.sosId))
        .toList();
    if (open.isEmpty) return 0;
    String? token;
    try {
      token = await _token().timeout(const Duration(seconds: 15));
    } catch (_) {
      return 0;
    }
    if (token == null) return 0;
    var changed = 0;
    for (final rec in open) {
      try {
        final r = await _client.get(Uri.parse('$baseUrl/api/sos/${rec.sosId}'),
            headers: {'Authorization': 'Bearer $token'}).timeout(
            const Duration(seconds: 15));
        if (r.statusCode != 200) continue;
        final j = jsonDecode(r.body) as Map<String, dynamic>;
        final version = (j['statusVersion'] as num?)?.toInt() ?? 0;
        final st = j['status'] as String?;
        if (version > 0 && st != null && rescueStatuses.contains(st)) {
          final note = st == 'REJECTED'
              ? j['rejectionReason'] as String?
              : (j['assignedTeam'] as Map?)?['teamName'] as String?;
          if (rec.applyStatus(
              MeshStatusUpdate(rec.sosId, version, st, note), DateTime.now())) {
            changed++;
          }
        }
      } catch (_) {
        break; // no internet: try again next time
      }
    }
    if (changed > 0) {
      _store.notifyChanged();
      await _store.save();
    }
    return changed;
  }

  /// Retry every 30 s while the app is open (and when it comes back).
  void start() {
    if (!enabled || _timer != null) return;
    unawaited(load().then((_) => flush()));
    _timer = Timer.periodic(const Duration(seconds: 30), (_) => tick());
  }

  Future<void> tick() async {
    await flush();
    await refreshStatuses();
  }

  void stop() {
    _timer?.cancel();
    _timer = null;
  }

  void _publish(CloudState s, {String? error}) {
    status.value = CloudStatus(enabled ? s : CloudState.off,
        pending: pendingCount, lastError: error, lastSuccess: _lastSuccess);
  }
}

class _Offline implements Exception {
  final String message;
  _Offline(this.message);
}
