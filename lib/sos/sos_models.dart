// ResQNet - SOS data models shared by the SOS flow and ResQ Connect.
//
// The ESP-NOW packet used by all four ESP32 boards has a 64-byte message
// field (63 characters + terminator). Everything an SOS needs (category,
// SOS ID, GPS, timestamp, battery) is packed into ONE readable line that
// always fits, so no firmware change is needed:
//
//   MEDICAL SOS #A1B2C3D4 @12.97160,77.59457 T1764590000 B15%
//
// In Judge Demo Mode "SOS" is replaced by "DEMO".
//
// When the battery percentage is a manually selected TEST value (not the
// phone's real battery), a "T" is added after it so the Rescue Centre can
// tell the difference:
//
//   MEDICAL SOS #A1B2C3D4 @12.97160,77.59457 T1764590000 B15%T

import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:flutter/material.dart';

const int meshMessageMaxChars = 63;

/// User chat travels as "[TAG] text": 63-byte mesh field minus "[TAG] ".
const int chatTextMaxBytes = 56;

/// Shown wherever delivery is displayed. The mesh cannot tell the phone
/// whether the Rescue Centre laptop has synced the SOS to Firebase.
const String firebaseNotConfirmedText =
    'Firebase status not confirmed over mesh.';

/// Sends an SOS message to the Gateway (POST /api/sos).
/// Returns the Gateway session ID when the rescue receiver acknowledged it,
/// or null when delivery was not confirmed.
typedef SosSender = Future<int?> Function(String message);

// ======================= EMERGENCY CATEGORY =======================

enum EmergencyCategory { medical, fire, accident, other }

extension EmergencyCategoryInfo on EmergencyCategory {
  String get label {
    switch (this) {
      case EmergencyCategory.medical:
        return 'Medical Emergency';
      case EmergencyCategory.fire:
        return 'Fire';
      case EmergencyCategory.accident:
        return 'Accident';
      case EmergencyCategory.other:
        return 'Other Emergency';
    }
  }

  /// Short word used inside the 63-character mesh message.
  String get code {
    switch (this) {
      case EmergencyCategory.medical:
        return 'MEDICAL';
      case EmergencyCategory.fire:
        return 'FIRE';
      case EmergencyCategory.accident:
        return 'ACCIDENT';
      case EmergencyCategory.other:
        return 'OTHER';
    }
  }

  IconData get icon {
    switch (this) {
      case EmergencyCategory.medical:
        return Icons.medical_services;
      case EmergencyCategory.fire:
        return Icons.local_fire_department;
      case EmergencyCategory.accident:
        return Icons.car_crash;
      case EmergencyCategory.other:
        return Icons.report;
    }
  }

  Color get color {
    switch (this) {
      case EmergencyCategory.medical:
        return const Color(0xFFC62828);
      case EmergencyCategory.fire:
        return const Color(0xFFE65100);
      case EmergencyCategory.accident:
        return const Color(0xFF6A1B9A);
      case EmergencyCategory.other:
        return const Color(0xFF37474F);
    }
  }
}

// ======================= SOS ID + MESSAGE =======================

final Random _secureRandom = Random.secure();

/// 8 hex characters (32 random bits), e.g. "A1B2C3D4".
String generateSosId() {
  return List.generate(4, (_) => _secureRandom.nextInt(256))
      .map((b) => b.toRadixString(16).padLeft(2, '0'))
      .join()
      .toUpperCase();
}

/// Builds the mesh SOS message. Never longer than [meshMessageMaxChars].
///
/// [batteryIsTest] adds a "T" after the battery percentage ("B15%T") to mark
/// it as a manually selected test value. If the marked battery field does
/// not fit, the battery field is left out completely, so a test value is
/// never sent looking like a real reading.
String buildSosMessage({
  required EmergencyCategory category,
  required String sosId,
  required DateTime timestamp,
  double? lat,
  double? lon,
  int? batteryPercent,
  bool simulated = false,
  bool batteryIsTest = false,
}) {
  final gps = (lat != null && lon != null)
      ? '@${lat.toStringAsFixed(5)},${lon.toStringAsFixed(5)}'
      : '@NOGPS';
  final unix = timestamp.toUtc().millisecondsSinceEpoch ~/ 1000;
  final kind = simulated ? 'DEMO' : 'SOS';

  var message = '${category.code} $kind #$sosId $gps T$unix';
  if (batteryPercent != null) {
    final marker = batteryIsTest ? 'T' : '';
    final withBattery = '$message B$batteryPercent%$marker';
    if (withBattery.length <= meshMessageMaxChars) message = withBattery;
  }
  if (message.length > meshMessageMaxChars) {
    message = message.substring(0, meshMessageMaxChars);
  }
  return message;
}

// ======================= PROTOCOL v3 HELPERS =======================
// docs/mesh_protocol_v3.md

const String _tagChars = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';

int utf8Length(String s) => utf8.encode(s).length;

/// 4-character message tag, e.g. "K7Q2". Reused when a message is retried,
/// so the Rescue Centre (Firestore u_TAG) stores it only once.
String generateTag() =>
    List.generate(4, (_) => _tagChars[_secureRandom.nextInt(36)]).join();

/// App-chosen mesh message ID (1 ... 4294967295). Sent as "mid"; the
/// Gateway (protocol v3) uses it as the packet's messageId, so a retry is
/// recognised by Node 4 as the same packet.
int generateMeshMessageId() => _secureRandom.nextInt(0xFFFFFFFF) + 1;

/// "[K7Q2] text" - what goes into the 63-byte mesh field.
String formatChatPacket(String tag, String text) => '[$tag] $text';

/// The SOS ID inside a packed SOS message ("... #A1B2C3D4 ..."), or null.
String? sosIdFromMessage(String message) =>
    RegExp(r'#([0-9A-F]{8})(?![0-9A-Fa-f])').firstMatch(message)?.group(1);

// ---------------- rescue status
// Must match backend/rescue_centre/schema.py STATUSES and the web dashboard
// (checked by backend/tests/test_dashboard_consistency.py).

const List<String> rescueStatuses = [
  'PENDING', 'APPROVED', 'REJECTED', 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED',
  'REACHED_LOCATION', 'RESCUE_IN_PROGRESS', 'RESOLVED', 'CANCELLED',
];
const List<String> closedStatuses = ['REJECTED', 'RESOLVED', 'CANCELLED'];

bool isClosedStatus(String? status) => closedStatuses.contains(status);

bool isTeamReachedNote(String? note) =>
    note != null &&
    note.trim().toLowerCase().startsWith('team reached location');

/// User-facing names of the Rescue Centre dashboard's statuses. A
/// RESCUE_IN_PROGRESS line with a "Team reached location" note is also shown
/// as "Team Reached Location".
String statusDisplayName(String? status, [String? note]) {
  if (status == null) return 'Waiting for Rescue Centre';
  switch (status) {
    case 'PENDING':
      return 'Waiting for Rescue Centre';
    case 'APPROVED':
      return 'SOS Confirmed';
    case 'TEAM_ASSIGNED':
      return 'Team Assigned';
    case 'REACHED_LOCATION':
      return 'Team Reached Location';
    case 'REJECTED':
      return 'Request Rejected';
    case 'RESCUE_DISPATCHED':
      return 'Team Dispatched';
    case 'RESCUE_IN_PROGRESS':
      return isTeamReachedNote(note)
          ? 'Team Reached Location'
          : 'Rescue In Progress';
    case 'RESOLVED':
      return 'Rescue Completed';
    case 'CANCELLED':
      return 'Request Cancelled';
    default:
      return status;
  }
}

/// A status line sent by the Rescue Centre as a CHAT_REPLY:
/// "#A1B2C3D4 ST3 RESCUE_IN_PROGRESS Team reached location"
class MeshStatusUpdate {
  final String sosId;
  final int version;
  final String status;
  final String? note;

  const MeshStatusUpdate(this.sosId, this.version, this.status, this.note);
}

final RegExp _statusLineRe =
    RegExp(r'^#([0-9A-F]{8}) ST(\d{1,4}) ([A-Z_]+)(?: (.+))?$');

MeshStatusUpdate? parseStatusLine(String text) {
  final m = _statusLineRe.firstMatch(text);
  if (m == null || !rescueStatuses.contains(m.group(3))) return null;
  return MeshStatusUpdate(
      m.group(1)!, int.parse(m.group(2)!), m.group(3)!, m.group(4));
}

const String approvedNotice =
    'Your emergency request has been approved by the Rescue Centre. '
    'You can now continue chatting.';

const String waitingApprovalText =
    'Waiting for Rescue Centre approval. Your one message was used; '
    'chat opens after approval.';

/// Pop-up text for a Rescue Centre decision (null = no pop-up).
String? decisionNotice(MeshStatusUpdate u) {
  if (u.status == 'APPROVED') return approvedNotice;
  if (u.status == 'REJECTED') {
    final reason = u.note == null ? '' : ' Reason: ${u.note}';
    return 'Your emergency request was rejected by the Rescue Centre.$reason';
  }
  return null;
}

// ---------------- SOS delivery stages (never claim more than proven)

enum SosDeliveryStage {
  createdLocally,
  sendingToGateway,
  gatewayNotReached,
  gatewayReachedNotConfirmed,
  confirmedByNode4,
}

String sosStageText(SosDeliveryStage stage) {
  switch (stage) {
    case SosDeliveryStage.createdLocally:
      return 'SOS created on this phone (not sent yet)';
    case SosDeliveryStage.sendingToGateway:
      return 'Sending to Gateway...';
    case SosDeliveryStage.gatewayNotReached:
      return 'Gateway not reached - connect to Wi-Fi ResQNet_Gateway';
    case SosDeliveryStage.gatewayReachedNotConfirmed:
      return 'Gateway reached, but the Rescue Receiver (Node 4) did not '
          'confirm';
    case SosDeliveryStage.confirmedByNode4:
      return 'Received by the Rescue Receiver (Node 4 acknowledged)';
  }
}

/// One SOS ID's send attempts: the same mesh message ID and Gateway
/// session are reused on Try Again (protocol v3), and every session the
/// Gateway reported is remembered so no Rescue Centre reply is missed.
class SosAttempt {
  final int meshMessageId;
  int? sessionId;
  final List<int> knownSessions = [];
  SosDeliveryStage stage = SosDeliveryStage.createdLocally;

  SosAttempt(this.meshMessageId);

  Map<String, dynamic> toJson() => {
        'mid': meshMessageId,
        'session': sessionId,
        'sessions': knownSessions,
        'stage': stage.name,
      };

  static SosAttempt fromJson(Map<String, dynamic> j) {
    final a = SosAttempt((j['mid'] as num).toInt());
    a.sessionId = (j['session'] as num?)?.toInt();
    a.knownSessions.addAll(
        ((j['sessions'] as List?) ?? const []).map((e) => (e as num).toInt()));
    a.stage = SosDeliveryStage.values.firstWhere((s) => s.name == j['stage'],
        orElse: () => SosDeliveryStage.createdLocally);
    return a;
  }
}

// ======================= SOS RECORD + CHAT =======================

enum ChatStatus { sending, delivered, failed, received }

class ChatEntry {
  final String text;
  final bool mine;
  final DateTime time; // sent time (mine) or time the phone received it
  ChatStatus status;
  final int? gatewayMessageId; // for incoming replies (duplicate check)

  /// Outgoing only: "[tag] text" and the mesh message ID, both reused on
  /// retry so a retried message is never stored twice.
  final String? tag;
  final int? meshMessageId;

  ChatEntry({
    required this.text,
    required this.mine,
    required this.time,
    required this.status,
    this.gatewayMessageId,
    this.tag,
    this.meshMessageId,
  });

  Map<String, dynamic> toJson() => {
        'text': text,
        'mine': mine,
        'time': time.toIso8601String(),
        // A message still "sending" when the app stopped was not confirmed.
        'status': (status == ChatStatus.sending ? ChatStatus.failed : status)
            .name,
        'gid': gatewayMessageId,
        'tag': tag,
        'mid': meshMessageId,
      };

  static ChatEntry fromJson(Map<String, dynamic> j) => ChatEntry(
        text: j['text'] as String,
        mine: j['mine'] as bool,
        time: DateTime.parse(j['time'] as String),
        status: ChatStatus.values.firstWhere((s) => s.name == j['status'],
            orElse: () => ChatStatus.failed),
        gatewayMessageId: (j['gid'] as num?)?.toInt(),
        tag: j['tag'] as String?,
        meshMessageId: (j['mid'] as num?)?.toInt(),
      );
}

/// One emergency. Kept in memory for as long as the app is running, so
/// closing ResQ Connect never deletes the SOS or its chat history.
class SosRecord {
  final String sosId;
  final EmergencyCategory category;
  final DateTime createdAt;
  final int sessionId; // Gateway session that carries chat + location
  final double? lat;
  final double? lon;
  final bool simulated;
  final String meshMessage;

  final List<ChatEntry> messages = [];

  /// Cursor for GET /api/messages?since=...
  int lastReplySequence = 0;

  /// Every Gateway session that belongs to this SOS (Try Again may have
  /// produced more than one). Replies on any of them are shown here.
  final List<int> sessionIds = [];

  /// Latest rescue status received over the mesh (null = none yet).
  String? rescueStatus;
  int statusVersion = 0;
  String? statusNote;
  DateTime? statusReceivedAt;

  /// True once the rescue was closed and the user-side chat was cleared.
  /// The Rescue Centre keeps its own permanent copy.
  bool chatCleared = false;

  /// "session:messageId" of replies already handled, so a reply is never
  /// shown twice - not even after the chat was cleared.
  final Set<String> seenReplyKeys = {};

  SosRecord({
    required this.sosId,
    required this.category,
    required this.createdAt,
    required this.sessionId,
    required this.meshMessage,
    this.lat,
    this.lon,
    this.simulated = false,
  }) {
    sessionIds.add(sessionId);
  }

  bool get isClosed => isClosedStatus(rescueStatus);

  /// Waiting for the Rescue Centre: one message only (the Gateway and the
  /// Rescue Centre apply the same rule).
  bool get isPending => rescueStatus == null || rescueStatus == 'PENDING';

  bool get canSendChat =>
      !isClosed && (!isPending || !messages.any((m) => m.mine));

  String get statusText => statusDisplayName(rescueStatus, statusNote);

  void addSession(int session) {
    if (session > 0 && !sessionIds.contains(session)) sessionIds.add(session);
  }

  /// Applies a status line. Older or repeated versions are ignored. When
  /// the rescue is closed, ONLY this SOS's user-side chat is cleared.
  bool applyStatus(MeshStatusUpdate u, DateTime now) {
    if (u.sosId != sosId || u.version <= statusVersion) return false;
    rescueStatus = u.status;
    statusVersion = u.version;
    statusNote = u.note;
    statusReceivedAt = now;
    final text = decisionNotice(u);
    if (isClosed && !chatCleared) {
      messages.clear();
      chatCleared = true;
    }
    if (u.status == 'APPROVED') {
      messages.add(ChatEntry(
        text: approvedNotice,
        mine: false,
        time: now,
        status: ChatStatus.received,
      ));
    }
    if (text != null) SosStore.instance._notice = text;
    return true;
  }

  Map<String, dynamic> toJson() => {
        'sosId': sosId,
        'category': category.name,
        'createdAt': createdAt.toIso8601String(),
        'sessionId': sessionId,
        'sessionIds': sessionIds,
        'meshMessage': meshMessage,
        'lat': lat,
        'lon': lon,
        'simulated': simulated,
        'lastReplySequence': lastReplySequence,
        'rescueStatus': rescueStatus,
        'statusVersion': statusVersion,
        'statusNote': statusNote,
        'statusReceivedAt': statusReceivedAt?.toIso8601String(),
        'chatCleared': chatCleared,
        'seen': seenReplyKeys.toList(),
        'messages': chatCleared ? [] : messages.map((m) => m.toJson()).toList(),
      };

  static SosRecord fromJson(Map<String, dynamic> j) {
    final r = SosRecord(
      sosId: j['sosId'] as String,
      category: EmergencyCategory.values.firstWhere(
          (c) => c.name == j['category'],
          orElse: () => EmergencyCategory.other),
      createdAt: DateTime.parse(j['createdAt'] as String),
      sessionId: (j['sessionId'] as num).toInt(),
      meshMessage: j['meshMessage'] as String,
      lat: (j['lat'] as num?)?.toDouble(),
      lon: (j['lon'] as num?)?.toDouble(),
      simulated: j['simulated'] as bool? ?? false,
    );
    for (final s in (j['sessionIds'] as List?) ?? const []) {
      r.addSession((s as num).toInt());
    }
    r.lastReplySequence = (j['lastReplySequence'] as num?)?.toInt() ?? 0;
    r.rescueStatus = j['rescueStatus'] as String?;
    r.statusVersion = (j['statusVersion'] as num?)?.toInt() ?? 0;
    r.statusNote = j['statusNote'] as String?;
    final sra = j['statusReceivedAt'] as String?;
    r.statusReceivedAt = sra == null ? null : DateTime.parse(sra);
    r.chatCleared = j['chatCleared'] as bool? ?? false;
    r.seenReplyKeys.addAll(((j['seen'] as List?) ?? const []).cast<String>());
    for (final m in (j['messages'] as List?) ?? const []) {
      r.messages.add(ChatEntry.fromJson(m as Map<String, dynamic>));
    }
    return r;
  }
}

/// Where SosStore is saved. The app uses shared_preferences
/// (sos/sos_persistence.dart); tests use an in-memory implementation or
/// none at all (then nothing is saved).
abstract class SosPersistence {
  Future<String?> read();
  Future<void> write(String data);
}

class SosStore {
  SosStore._();
  static final SosStore instance = SosStore._();

  final Map<String, SosRecord> records = {};
  SosRecord? active;

  /// Send attempts per SOS ID (mesh message ID + sessions for Try Again).
  final Map<String, SosAttempt> attempts = {};

  /// null = nothing is saved (automated tests). Set by main().
  SosPersistence? persistence;

  /// Notified whenever records change (new reply, status, clear).
  final ValueNotifier<int> changes = ValueNotifier<int>(0);

  void add(SosRecord record) {
    final attempt = attempts[record.sosId];
    if (attempt != null) {
      for (final s in attempt.knownSessions) {
        record.addSession(s);
      }
    }
    records[record.sosId] = record;
    active = record;
    notifyChanged();
  }

  SosAttempt attemptFor(String sosId) =>
      attempts.putIfAbsent(sosId, () => SosAttempt(generateMeshMessageId()));

  /// The record a Gateway session belongs to, or null.
  SosRecord? recordForSession(int session) {
    for (final r in records.values) {
      if (r.sessionIds.contains(session)) return r;
    }
    return null;
  }

  String? _notice;

  /// Decision pop-up not shown yet (returned once).
  String? takeNotice() {
    final n = _notice;
    _notice = null;
    return n;
  }

  void notifyChanged() {
    changes.value++;
    unawaited(save());
  }

  String toJsonString() => jsonEncode({
        'version': 1,
        'active': active?.sosId,
        'records': records.values.map((r) => r.toJson()).toList(),
        'attempts': attempts.map((k, v) => MapEntry(k, v.toJson())),
      });

  void loadFromJsonString(String data) {
    final j = jsonDecode(data) as Map<String, dynamic>;
    records.clear();
    attempts.clear();
    for (final r in (j['records'] as List?) ?? const []) {
      final rec = SosRecord.fromJson(r as Map<String, dynamic>);
      records[rec.sosId] = rec;
    }
    ((j['attempts'] as Map?) ?? const {}).forEach((k, v) {
      attempts[k as String] = SosAttempt.fromJson(v as Map<String, dynamic>);
    });
    active = records[j['active']];
  }

  /// Loads saved SOS records (app start). A damaged file is ignored rather
  /// than crashing the emergency app.
  Future<void> load() async {
    final p = persistence;
    if (p == null) return;
    try {
      final data = await p.read();
      if (data != null && data.isNotEmpty) loadFromJsonString(data);
    } catch (e) {
      debugPrint('SosStore load failed (starting empty): $e');
    }
  }

  Future<void> save() async {
    final p = persistence;
    if (p == null) return;
    try {
      await p.write(toJsonString());
    } catch (e) {
      debugPrint('SosStore save failed: $e');
    }
  }
}
