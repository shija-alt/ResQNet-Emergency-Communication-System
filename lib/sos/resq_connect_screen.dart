// ResQNet - ResQ Connect: chat between the SOS sender and the rescue centre.
//
// Transport: the EXISTING offline ESP32 mesh (no internet needed)
//   send   : POST /api/chat  (user, session, "[TAG] text", mid) -> waits for
//            the Node 4 ACK. Tag and mid are reused on retry (protocol v3),
//            so a retried message is never stored twice.
//   receive: GET  /api/messages?since=0 via MeshInbox (polled every 3 s):
//            replies for any session of this SOS + rescue-status lines.
//
// When the rescue is closed (status RESOLVED / CANCELLED / REJECTED) the
// user-side chat of THIS SOS is cleared; the Rescue Centre keeps its copy.
//
// Who can reply: only Node 4 (Rescue Receiver) creates CHAT_REPLY packets,
// and the Gateway only accepts them from the two known relay MAC addresses.
//
// History lives in SosStore, so closing this screen never deletes the SOS
// or its messages.

import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:http/http.dart' as http;

import '../config.dart';
import '../services/cloud_sync.dart';
import 'mesh_inbox.dart';
import 'sos_models.dart';

const Color _resqRed = Color(0xFFB3261E);

class ResQConnectScreen extends StatefulWidget {
  final String userId;
  final SosRecord record;

  /// Injectable for tests; defaults to a real HTTP client.
  final http.Client? client;

  const ResQConnectScreen({
    super.key,
    required this.userId,
    required this.record,
    this.client,
  });

  @override
  State<ResQConnectScreen> createState() => _ResQConnectScreenState();
}

class _ResQConnectScreenState extends State<ResQConnectScreen> {
  final TextEditingController messageController = TextEditingController();
  final ScrollController scrollController = ScrollController();
  late final http.Client client = widget.client ?? http.Client();

  Timer? pollingTimer;
  bool polling = false;
  int sendingCount = 0;

  /// null = not checked yet, true = last poll reached the Gateway.
  bool? gatewayReachable;
  DateTime? lastPollOk;

  SosRecord get record => widget.record;

  @override
  void initState() {
    super.initState();
    // The record shown here is the one replies are filed under (in the app
    // it already is; this keeps the screen correct on its own too).
    SosStore.instance.records[record.sosId] = record;
    SosStore.instance.changes.addListener(_onStoreChanged);
    fetchReplies();
    pollingTimer = Timer.periodic(
      const Duration(seconds: 3),
      (_) => fetchReplies(),
    );
  }

  void _onStoreChanged() {
    if (mounted) setState(() {});
  }

  @override
  void dispose() {
    SosStore.instance.changes.removeListener(_onStoreChanged);
    pollingTimer?.cancel();
    messageController.dispose();
    scrollController.dispose();
    if (widget.client == null) client.close();
    super.dispose();
  }

  // ---------------- SEND ----------------

  Future<void> sendMessage() async {
    final text = messageController.text.trim();
    if (text.isEmpty || !record.canSendChat) return;
    if (utf8Length(text) > chatTextMaxBytes) {
      ScaffoldMessenger.of(context).showSnackBar(const SnackBar(
        content: Text('Message too long for the mesh (max 56 bytes). '
            'Please shorten it.'),
      ));
      return;
    }

    final entry = ChatEntry(
      text: text,
      mine: true,
      time: DateTime.now(),
      status: ChatStatus.sending,
      tag: generateTag(),
      meshMessageId: generateMeshMessageId(),
    );
    setState(() {
      record.messages.add(entry);
      messageController.clear();
    });
    scrollToBottom();
    // Optional internet copy with the SAME tag: the Rescue Centre keeps one message.
    unawaited(CloudSync.instance.reportMessage(record.sosId, entry.tag!, text));
    await enqueue(entry);
  }

  // The Gateway's web server handles one request at a time, so messages are
  // sent strictly one after another. This also keeps them in order.
  Future<void> sendQueue = Future.value();

  Future<void> enqueue(ChatEntry entry) {
    sendQueue = sendQueue.then((_) => deliver(entry));
    return sendQueue;
  }

  /// Retry a failed message with the SAME tag and mesh message ID, so if
  /// the first attempt did arrive (ACK lost), Node 4 and the Rescue Centre
  /// recognise the retry and keep only one copy (protocol v3 firmware).
  Future<void> retry(ChatEntry entry) async {
    if (entry.status != ChatStatus.failed) return;
    setState(() => entry.status = ChatStatus.sending);
    await enqueue(entry);
  }

  Future<void> deliver(ChatEntry entry) async {
    sendingCount++;
    bool delivered = false;
    String? blocked;
    try {
      final response = await client.post(
        Uri.parse('$espBaseUrl/api/chat'),
        body: {
          'user': widget.userId,
          'session': '${record.sessionId}',
          'message': entry.tag == null
              ? entry.text
              : formatChatPacket(entry.tag!, entry.text),
          if (entry.meshMessageId != null) 'mid': '${entry.meshMessageId}',
        },
      ).timeout(const Duration(seconds: 12)); // Gateway may try both routes

      if (response.statusCode == 200) {
        final data = jsonDecode(response.body) as Map<String, dynamic>;
        delivered = data['delivered'] == true;
        blocked = data['blocked'] as String?;
      }
      gatewayReachable = true;
    } catch (e) {
      debugPrint('ResQ Connect send error: $e');
      gatewayReachable = false;
    } finally {
      sendingCount--;
    }
    entry.status = delivered ? ChatStatus.delivered : ChatStatus.failed;
    SosStore.instance.notifyChanged(); // saved on the phone
    if (!mounted) return;
    setState(() {});
    if (blocked != null) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(blocked == 'CLOSED'
            ? 'Not sent: this emergency chat is closed.'
            : 'Not sent: waiting for Rescue Centre approval.'),
      ));
    }
  }

  // ---------------- RECEIVE ----------------

  Future<void> fetchReplies() async {
    if (polling) return;
    polling = true;
    try {
      final before = record.messages.length;
      final result = await MeshInbox.instance.pollOnce(client);
      if (!mounted) return;
      if (result == InboxPoll.skipped) return;
      setState(() {
        gatewayReachable = result != InboxPoll.unreachable;
        if (gatewayReachable == true) lastPollOk = DateTime.now();
      });
      if (record.messages.length > before) scrollToBottom();
    } finally {
      polling = false;
    }
  }

  void scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (scrollController.hasClients) {
        scrollController.animateTo(
          scrollController.position.maxScrollExtent,
          duration: const Duration(milliseconds: 250),
          curve: Curves.easeOut,
        );
      }
    });
  }

  // ---------------- CLOSE CHAT ----------------

  Future<void> confirmCloseChat() async {
    final close = await showDialog<bool>(
      context: context,
      builder: (dialogContext) => AlertDialog(
        title: const Text('Close Chat'),
        content: const Text(
          'Are you sure you want to close this emergency chat?',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(dialogContext).pop(false),
            child: const Text('Cancel'),
          ),
          FilledButton(
            style: FilledButton.styleFrom(backgroundColor: _resqRed),
            onPressed: () => Navigator.of(dialogContext).pop(true),
            child: const Text('Close Chat'),
          ),
        ],
      ),
    );
    if (close == true && mounted) {
      // Only leaves the screen. The SOS stays active and its history is
      // kept in SosStore; location sharing keeps running.
      Navigator.of(context).pop();
    }
  }

  // ---------------- UI ----------------

  String hhmm(DateTime t) =>
      '${t.hour.toString().padLeft(2, '0')}:'
      '${t.minute.toString().padLeft(2, '0')}';

  @override
  Widget build(BuildContext context) {
    final c = record.category;

    return PopScope(
      canPop: false,
      onPopInvokedWithResult: (didPop, _) {
        if (!didPop) confirmCloseChat();
      },
      child: Scaffold(
        backgroundColor: const Color(0xFFF7F7F7),
        appBar: AppBar(
          backgroundColor: Colors.white,
          title: const Text(
            'ResQ Connect',
            style: TextStyle(fontWeight: FontWeight.bold),
          ),
          actions: [
            TextButton.icon(
              onPressed: confirmCloseChat,
              icon: const Icon(Icons.close),
              label: const Text('Close Chat'),
            ),
          ],
        ),
        body: Column(
          children: [
            _header(c),
            Expanded(
              child: record.messages.isEmpty
                  ? Center(
                      child: Padding(
                        padding: const EdgeInsets.all(24),
                        child: Text(
                          record.chatCleared
                              ? '${record.statusText}.\nYour temporary chat '
                                  'for this SOS was cleared on this phone. '
                                  'The Rescue Centre keeps the full history.'
                              : 'No messages yet.\nReplies from the rescue '
                                  'centre will appear here.\n'
                                  '${record.isPending ? 'Before approval you can send one message.' : ''}',
                          textAlign: TextAlign.center,
                          style: const TextStyle(color: Colors.black54),
                        ),
                      ),
                    )
                  : ListView.builder(
                      controller: scrollController,
                      padding: const EdgeInsets.symmetric(vertical: 8),
                      itemCount: record.messages.length,
                      itemBuilder: (_, i) => _bubble(record.messages[i]),
                    ),
            ),
            if (record.canSendChat)
              _inputBar()
            else if (!record.isClosed)
              const Padding(
                key: Key('waitingApproval'),
                padding: EdgeInsets.all(16),
                child: Text(
                  waitingApprovalText,
                  textAlign: TextAlign.center,
                  style: TextStyle(color: Colors.black54),
                ),
              ),
          ],
        ),
      ),
    );
  }

  Widget _header(EmergencyCategory c) {
    final reachable = gatewayReachable;
    final connText = reachable == null
        ? 'Checking Gateway connection...'
        : reachable
            ? 'Connected to Gateway (offline mesh)'
            : 'Gateway not reachable - connect to Wi-Fi ResQNet_Gateway';
    final connColor = reachable == null
        ? Colors.blueGrey
        : reachable
            ? Colors.green.shade700
            : _resqRed;

    return Material(
      color: Colors.white,
      elevation: 1,
      child: Padding(
        padding: const EdgeInsets.fromLTRB(16, 10, 16, 12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Icon(c.icon, color: c.color, size: 32),
                const SizedBox(width: 10),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        c.label + (record.simulated ? '  (DEMO)' : ''),
                        style: TextStyle(
                          fontWeight: FontWeight.bold,
                          fontSize: 16,
                          color: c.color,
                        ),
                      ),
                      Text(
                        'SOS #${record.sosId} · Session ${record.sessionId}'
                        '${record.sessionIds.length > 1 ? ' (+${record.sessionIds.length - 1})' : ''}',
                        style: const TextStyle(
                          color: Colors.black54,
                          fontSize: 12,
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
            const SizedBox(height: 8),
            Row(
              children: [
                Icon(Icons.verified, size: 16, color: Colors.green.shade700),
                const SizedBox(width: 6),
                Expanded(
                  child: Text(
                    'SOS delivered at ${hhmm(record.createdAt)} - '
                    'acknowledged by the rescue receiver',
                    style: const TextStyle(fontSize: 13),
                  ),
                ),
              ],
            ),
            // Internet copy state - only when the app was built with a cloud URL.
            if (CloudSync.instance.enabled) ...[
              const SizedBox(height: 4),
              Row(
                children: [
                  Icon(Icons.cloud_outlined, size: 16, color: Colors.blueGrey.shade600),
                  const SizedBox(width: 6),
                  Expanded(
                    child: Text(
                      CloudSync.instance.status.value.text,
                      style: const TextStyle(fontSize: 13),
                    ),
                  ),
                ],
              ),
            ],
            const SizedBox(height: 4),
            Row(
              key: const Key('rescueStatusRow'),
              children: [
                Icon(Icons.flag,
                    size: 16,
                    color: record.isClosed
                        ? Colors.green.shade700
                        : Colors.orange.shade800),
                const SizedBox(width: 6),
                Expanded(
                  child: Text(
                    'Rescue status: ${record.statusText}'
                    '${record.statusVersion > 0 ? ' (update ${record.statusVersion})' : ''}',
                    style: const TextStyle(
                        fontSize: 13, fontWeight: FontWeight.w600),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 4),
            const Row(
              children: [
                Icon(Icons.support_agent, size: 16, color: Colors.black54),
                SizedBox(width: 6),
                Expanded(
                  child: Text(
                    'Responder: Rescue Centre (operator name not provided '
                    'by the mesh)',
                    style: TextStyle(fontSize: 13),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 4),
            Row(
              children: [
                Icon(Icons.circle, size: 10, color: connColor),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    connText,
                    style: TextStyle(fontSize: 12, color: connColor),
                  ),
                ),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _bubble(ChatEntry m) {
    final mine = m.mine;

    IconData? statusIcon;
    String statusText = '';
    Color statusColor = mine ? Colors.white70 : Colors.black45;
    switch (m.status) {
      case ChatStatus.sending:
        statusIcon = Icons.schedule;
        statusText = 'Sending';
      case ChatStatus.delivered:
        statusIcon = Icons.done_all;
        statusText = 'Delivered to Rescue Receiver';
      case ChatStatus.failed:
        statusIcon = Icons.error_outline;
        statusText = 'Not delivered - tap to retry';
        statusColor = Colors.yellow.shade200;
      case ChatStatus.received:
        statusText = 'received';
    }

    final bubble = Container(
      margin: const EdgeInsets.symmetric(vertical: 5, horizontal: 12),
      padding: const EdgeInsets.fromLTRB(12, 8, 12, 6),
      constraints: const BoxConstraints(maxWidth: 300),
      decoration: BoxDecoration(
        color: mine ? _resqRed : Colors.white,
        border: mine ? null : Border.all(color: Colors.black12),
        borderRadius: BorderRadius.circular(16),
      ),
      child: Column(
        crossAxisAlignment:
            mine ? CrossAxisAlignment.end : CrossAxisAlignment.start,
        children: [
          if (!mine)
            const Text(
              'Rescue Centre',
              style: TextStyle(
                fontWeight: FontWeight.bold,
                fontSize: 12,
                color: _resqRed,
              ),
            ),
          Text(
            m.text,
            style: TextStyle(
              color: mine ? Colors.white : Colors.black87,
              fontSize: 15,
            ),
          ),
          const SizedBox(height: 4),
          Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              Flexible(
                child: Text(
                  '${hhmm(m.time)}  $statusText',
                  style: TextStyle(fontSize: 11, color: statusColor),
                ),
              ),
              if (statusIcon != null) ...[
                const SizedBox(width: 4),
                Icon(statusIcon, size: 14, color: statusColor),
              ],
            ],
          ),
        ],
      ),
    );

    return Align(
      alignment: mine ? Alignment.centerRight : Alignment.centerLeft,
      child: m.status == ChatStatus.failed
          ? GestureDetector(onTap: () => retry(m), child: bubble)
          : bubble,
    );
  }

  Widget _inputBar() {
    return Material(
      color: Colors.white,
      elevation: 4,
      child: SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(12, 8, 12, 8),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Expanded(
                child: TextField(
                  controller: messageController,
                  // 63-byte mesh field minus "[TAG] " = 56 bytes of text.
                  maxLength: chatTextMaxBytes,
                  textInputAction: TextInputAction.send,
                  onSubmitted: (_) => sendMessage(),
                  decoration: const InputDecoration(
                    hintText: 'Type a message...',
                    border: OutlineInputBorder(),
                    isDense: true,
                  ),
                ),
              ),
              const SizedBox(width: 8),
              Padding(
                padding: const EdgeInsets.only(top: 2),
                child: IconButton.filled(
                  style: IconButton.styleFrom(backgroundColor: _resqRed),
                  onPressed: sendMessage,
                  tooltip: 'Send',
                  icon: sendingCount > 0
                      ? const SizedBox(
                          width: 20,
                          height: 20,
                          child: CircularProgressIndicator(
                            strokeWidth: 2,
                            color: Colors.white,
                          ),
                        )
                      : const Icon(Icons.send),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
