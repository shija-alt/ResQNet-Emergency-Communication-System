// ResQNet - reads Rescue Centre replies and rescue-status lines from the
// Gateway (GET /api/messages) and files them under the right SOS.
//
// * Replies are matched by Gateway session. An SOS may own several sessions
//   (Try Again), and replies for other people's sessions are ignored.
// * Status lines ("#A1B2C3D4 ST3 RESCUE_DISPATCHED ...") are matched by
//   SOS ID; older versions are ignored.
// * When an SOS is closed (RESOLVED / CANCELLED / REJECTED) only THAT SOS's
//   user-side chat is cleared. The Rescue Centre keeps the full history.
// * Always asks with since=0: the Gateway keeps only its last 20 replies,
//   and its sequence numbers restart when it reboots. Duplicates are
//   skipped with the "session:messageId" key.

import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;

import '../config.dart';
import 'sos_models.dart';

enum InboxPoll { skipped, unreachable, noChange, changed }

/// Whether the phone can reach the Gateway (Node 1), as measured by the last poll.
enum GatewayLink { unknown, connected, unreachable }

class MeshInbox {
  MeshInbox._();
  static final MeshInbox instance = MeshInbox._();

  bool _busy = false;

  /// Result of the latest real poll (never guessed; "unknown" until the first one).
  final ValueNotifier<GatewayLink> link = ValueNotifier(GatewayLink.unknown);

  Future<InboxPoll> pollOnce(http.Client client) async {
    final result = await _poll(client);
    if (result != InboxPoll.skipped) {
      link.value = result == InboxPoll.unreachable
          ? GatewayLink.unreachable
          : GatewayLink.connected;
    }
    return result;
  }

  Future<InboxPoll> _poll(http.Client client) async {
    if (_busy) return InboxPoll.skipped;
    _busy = true;
    try {
      final response = await client
          .get(Uri.parse('$espBaseUrl/api/messages?since=0'))
          .timeout(const Duration(seconds: 5));
      if (response.statusCode != 200) return InboxPoll.unreachable;
      final data = jsonDecode(response.body);
      if (data is! Map<String, dynamic>) return InboxPoll.unreachable;
      final list = data['messages'];
      if (list is! List) return InboxPoll.unreachable;
      final changed = applyMessages(list, DateTime.now());
      return changed ? InboxPoll.changed : InboxPoll.noChange;
    } catch (_) {
      return InboxPoll.unreachable;
    } finally {
      _busy = false;
    }
  }

  /// Files Gateway messages into SosStore. Returns true if anything changed.
  bool applyMessages(List<dynamic> list, DateTime now) {
    final store = SosStore.instance;
    var changed = false;
    for (final item in list) {
      if (item is! Map<String, dynamic>) continue;
      final session = (item['sessionId'] as num?)?.toInt();
      final messageId = (item['messageId'] as num?)?.toInt();
      final text = '${item['message'] ?? ''}';
      if (session == null || messageId == null || text.isEmpty) continue;
      final key = '$session:$messageId';

      final status = parseStatusLine(text);
      if (status != null) {
        final record = store.records[status.sosId];
        if (record == null) continue; // not one of this phone's SOS
        record.addSession(session);
        record.seenReplyKeys.add(key);
        if (record.applyStatus(status, now)) changed = true;
        continue;
      }

      final record = store.recordForSession(session);
      if (record == null || record.seenReplyKeys.contains(key)) continue;
      record.seenReplyKeys.add(key);
      if (record.isClosed) continue; // rescue closed: chat already cleared
      record.messages.add(ChatEntry(
        text: text,
        mine: false,
        time: now,
        status: ChatStatus.received,
        gatewayMessageId: messageId,
      ));
      changed = true;
    }
    if (changed) store.notifyChanged();
    return changed;
  }
}
