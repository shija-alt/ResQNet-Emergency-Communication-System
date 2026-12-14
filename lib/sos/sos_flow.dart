// ResQNet - SOS flow:
//   Emergency category  ->  Confirmation (Confirm and Send / Back)
//   ->  GPS fix  ->  send via the EXISTING POST /api/sos
//   ->  wait for rescue-receiver ACK  ->  open ResQ Connect.
//
// The same flow is used by the main SOS button, battery alerts and
// Judge Demo Mode, so all three behave identically.

import 'dart:async';

import 'package:flutter/material.dart';
import 'package:geolocator/geolocator.dart';

import '../config.dart';
import '../profile/profile_screen.dart';
import '../services/cloud_sync.dart';
import 'resq_connect_screen.dart';
import 'sos_models.dart';

const Color _resqRed = Color(0xFFB3261E);
const Color _simOrange = Color(0xFFE65100);

/// Runs the complete SOS flow. Returns true only if the SOS was delivered.
///
/// [sendSos] null means demo dry run: the screens are shown but nothing is
/// transmitted.
///
/// [batteryIsTest] marks [batteryPercent] as a manually selected test value
/// ("B15%T" in the mesh message).
Future<bool> runSosFlow(
  BuildContext context, {
  required String userId,
  required SosSender? sendSos,
  bool simulated = false,
  int? batteryPercent,
  bool batteryIsTest = false,
}) async {
  final record = await Navigator.of(context).push<SosRecord>(
    MaterialPageRoute(
      builder: (_) => EmergencyCategoryScreen(
        sendSos: sendSos,
        simulated: simulated,
        batteryPercent: batteryPercent,
        batteryIsTest: batteryIsTest,
      ),
    ),
  );

  if (record == null) return false;

  if (context.mounted) {
    // Do not await: the caller learns about delivery immediately, while
    // the user continues in ResQ Connect.
    unawaited(Navigator.of(context).push(
      MaterialPageRoute(
        builder: (_) => ResQConnectScreen(userId: userId, record: record),
      ),
    ));
  }
  return true;
}

// ======================= CATEGORY SCREEN =======================

class EmergencyCategoryScreen extends StatefulWidget {
  final SosSender? sendSos;
  final bool simulated;
  final int? batteryPercent;
  final bool batteryIsTest;

  const EmergencyCategoryScreen({
    super.key,
    required this.sendSos,
    this.simulated = false,
    this.batteryPercent,
    this.batteryIsTest = false,
  });

  @override
  State<EmergencyCategoryScreen> createState() =>
      _EmergencyCategoryScreenState();
}

class _EmergencyCategoryScreenState extends State<EmergencyCategoryScreen> {
  EmergencyCategory? selected;

  Future<void> continueToConfirm() async {
    final category = selected;
    if (category == null) return;

    final record = await Navigator.of(context).push<SosRecord>(
      MaterialPageRoute(
        builder: (_) => SosConfirmScreen(
          category: category,
          sendSos: widget.sendSos,
          simulated: widget.simulated,
          batteryPercent: widget.batteryPercent,
          batteryIsTest: widget.batteryIsTest,
        ),
      ),
    );

    // Delivered -> hand the record back to runSosFlow.
    // Back pressed -> stay here so the user can change the category.
    if (record != null && mounted) Navigator.of(context).pop(record);
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFFF7F7F7),
      appBar: AppBar(
        title: const Text('Select Emergency'),
        backgroundColor: Colors.white,
        actions: [if (widget.simulated) const _DemoBadge()],
      ),
      body: SafeArea(
        child: Center(
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 480),
            child: ListView(
              padding: const EdgeInsets.all(20),
              children: [
                const Text(
                  'What kind of emergency?',
                  textAlign: TextAlign.center,
                  style: TextStyle(fontSize: 22, fontWeight: FontWeight.bold),
                ),
                const SizedBox(height: 6),
                const Text(
                  'Choose one. You will confirm before anything is sent.',
                  textAlign: TextAlign.center,
                  style: TextStyle(color: Colors.black54),
                ),
                const SizedBox(height: 20),
                GridView.count(
                  crossAxisCount: 2,
                  shrinkWrap: true,
                  physics: const NeverScrollableScrollPhysics(),
                  mainAxisSpacing: 12,
                  crossAxisSpacing: 12,
                  childAspectRatio: 1.05,
                  children: [
                    for (final c in EmergencyCategory.values)
                      _CategoryCard(
                        category: c,
                        selected: selected == c,
                        onTap: () => setState(() => selected = c),
                      ),
                  ],
                ),
                const SizedBox(height: 24),
                FilledButton.icon(
                  style: FilledButton.styleFrom(
                    backgroundColor: _resqRed,
                    minimumSize: const Size.fromHeight(56),
                  ),
                  onPressed: selected == null ? null : continueToConfirm,
                  icon: const Icon(Icons.arrow_forward),
                  label: const Text('Continue'),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

class _CategoryCard extends StatelessWidget {
  final EmergencyCategory category;
  final bool selected;
  final VoidCallback onTap;

  const _CategoryCard({
    required this.category,
    required this.selected,
    required this.onTap,
  });

  @override
  Widget build(BuildContext context) {
    final color = category.color;
    return Semantics(
      selected: selected,
      button: true,
      child: Material(
        color: selected ? color.withValues(alpha: 0.12) : Colors.white,
        borderRadius: BorderRadius.circular(16),
        child: InkWell(
          borderRadius: BorderRadius.circular(16),
          onTap: onTap,
          child: Container(
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(16),
              border: Border.all(
                color: selected ? color : Colors.black12,
                width: selected ? 3 : 1,
              ),
            ),
            padding: const EdgeInsets.all(12),
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                Icon(category.icon, size: 48, color: color),
                const SizedBox(height: 10),
                Text(
                  category.label,
                  textAlign: TextAlign.center,
                  style: const TextStyle(
                    fontWeight: FontWeight.bold,
                    fontSize: 15,
                  ),
                ),
                if (selected)
                  Padding(
                    padding: const EdgeInsets.only(top: 4),
                    child: Icon(Icons.check_circle, color: color, size: 20),
                  ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}

// ======================= CONFIRM SCREEN =======================
// Pops with a SosRecord only when the Gateway confirmed delivery.

enum _Stage { confirm, locating, sending, failed, dryRun }

class SosConfirmScreen extends StatefulWidget {
  final EmergencyCategory category;
  final SosSender? sendSos;
  final bool simulated;
  final int? batteryPercent;
  final bool batteryIsTest;

  const SosConfirmScreen({
    super.key,
    required this.category,
    required this.sendSos,
    this.simulated = false,
    this.batteryPercent,
    this.batteryIsTest = false,
  });

  @override
  State<SosConfirmScreen> createState() => _SosConfirmScreenState();
}

class _SosConfirmScreenState extends State<SosConfirmScreen> {
  _Stage stage = _Stage.confirm;

  // Generated once: a retry after a failure reuses the same SOS ID, so the
  // rescue centre can recognise it as the same emergency.
  final String sosId = generateSosId();

  Position? position;
  String gpsNote = '';
  String? lastMessage;

  /// Set when the message is first built. Try Again resends the IDENTICAL
  /// message (same SOS ID, GPS, time, battery) - with protocol v3 also the
  /// same mesh message ID and session, so it is never stored twice.
  DateTime? createdAt;

  bool get busy => stage == _Stage.locating || stage == _Stage.sending;

  Future<Position?> captureGps() async {
    try {
      if (!await Geolocator.isLocationServiceEnabled()) {
        gpsNote = 'GPS is turned off - SOS sent without location.';
        return null;
      }
      var permission = await Geolocator.checkPermission();
      if (permission == LocationPermission.denied) {
        permission = await Geolocator.requestPermission();
      }
      if (permission != LocationPermission.whileInUse &&
          permission != LocationPermission.always) {
        gpsNote = 'Location permission denied - SOS sent without location.';
        return null;
      }
      final p = await Geolocator.getCurrentPosition(
        locationSettings: const LocationSettings(
          accuracy: LocationAccuracy.high,
          timeLimit: Duration(seconds: 10),
        ),
      );
      gpsNote = 'GPS fix captured.';
      return p;
    } catch (e) {
      debugPrint('SOS GPS error: $e');
      gpsNote = 'No GPS fix yet - SOS sent without location. '
          'Live location will be shared once a fix is available.';
      return null;
    }
  }

  Future<void> confirmAndSend() async {
    if (busy) return; // duplicate-tap protection

    // Never delay an emergency for GPS longer than the 10 s limit, and
    // never fake coordinates: missing GPS is sent as "@NOGPS".
    if (position == null && lastMessage == null) {
      setState(() => stage = _Stage.locating);
      // Hard limit in Dart as well: even if the GPS plugin never answers,
      // the SOS still goes out after 15 seconds.
      position = await captureGps().timeout(
        const Duration(seconds: 15),
        onTimeout: () {
          gpsNote = 'No GPS fix in time - SOS sent without location. '
              'Live location will be shared once a fix is available.';
          return null;
        },
      );
      if (!mounted) return;
    }

    final now = createdAt ??= DateTime.now();
    final message = lastMessage ??= buildSosMessage(
      category: widget.category,
      sosId: sosId,
      timestamp: now,
      lat: position?.latitude,
      lon: position?.longitude,
      batteryPercent: widget.batteryPercent,
      simulated: widget.simulated,
      batteryIsTest: widget.batteryIsTest,
    );

    final sender = widget.sendSos;
    if (sender == null) {
      setState(() => stage = _Stage.dryRun);
      return;
    }

    setState(() => stage = _Stage.sending);

    int? sessionId;
    try {
      sessionId = await sender(message);
    } catch (e) {
      debugPrint('SOS send error: $e');
    }

    // Internet copy (optional, never blocks the mesh): queued for EVERY
    // attempt - if the mesh failed, the internet may be the only way out.
    // Same SOS ID, so the Rescue Centre keeps one record.
    unawaited(CloudSync.instance.reportSos(
      sosId: sosId,
      meshUserId: meshUserId,
      category: widget.category.code,
      meshMessage: message,
      createdAt: now,
      gatewayDelivered: sessionId != null,
      sessionId: sessionId,
      lat: position?.latitude,
      lon: position?.longitude,
      accuracy: position?.accuracy,
      simulated: widget.simulated,
      userName:
          UserProfile.current.name.isEmpty ? null : UserProfile.current.name,
    ));
    if (!mounted) return;

    if (sessionId == null) {
      setState(() => stage = _Stage.failed);
      return;
    }

    final record = SosRecord(
      sosId: sosId,
      category: widget.category,
      createdAt: now,
      sessionId: sessionId,
      meshMessage: message,
      lat: position?.latitude,
      lon: position?.longitude,
      simulated: widget.simulated,
    );
    SosStore.instance.add(record);
    Navigator.of(context).pop(record);
  }

  @override
  Widget build(BuildContext context) {
    final c = widget.category;

    return PopScope(
      canPop: !busy,
      child: Scaffold(
        backgroundColor: const Color(0xFFF7F7F7),
        appBar: AppBar(
          title: const Text('Confirm SOS'),
          backgroundColor: Colors.white,
          automaticallyImplyLeading: !busy,
          actions: [if (widget.simulated) const _DemoBadge()],
        ),
        body: SafeArea(
          child: Center(
            child: SingleChildScrollView(
              padding: const EdgeInsets.all(24),
              child: ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 440),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Card(
                      child: Padding(
                        padding: const EdgeInsets.all(20),
                        child: Column(
                          children: [
                            Icon(c.icon, size: 64, color: c.color),
                            const SizedBox(height: 8),
                            const Text(
                              'Selected emergency',
                              style: TextStyle(color: Colors.black54),
                            ),
                            Text(
                              c.label,
                              style: TextStyle(
                                fontSize: 24,
                                fontWeight: FontWeight.bold,
                                color: c.color,
                              ),
                            ),
                            const SizedBox(height: 8),
                            Text(
                              'SOS ID: $sosId',
                              style: const TextStyle(color: Colors.black54),
                            ),
                          ],
                        ),
                      ),
                    ),
                    const SizedBox(height: 16),
                    ..._stageContent(),
                  ],
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }

  List<Widget> _stageContent() {
    switch (stage) {
      case _Stage.confirm:
        return [
          Text(
            widget.sendSos == null
                ? 'DRY RUN: demo delivery is off. Nothing will be sent.'
                : 'Your SOS, GPS location and time will be sent through the '
                    'ResQNet mesh. Stay connected to Wi-Fi ResQNet_Gateway.',
            textAlign: TextAlign.center,
          ),
          if (widget.simulated && widget.sendSos != null) ...[
            const SizedBox(height: 12),
            _notice('Demo mode: a REAL packet goes through the ESP32 mesh, '
                'labelled "DEMO" instead of "SOS".'),
          ],
          const SizedBox(height: 24),
          FilledButton.icon(
            style: FilledButton.styleFrom(
              backgroundColor: _resqRed,
              minimumSize: const Size.fromHeight(60),
              textStyle:
                  const TextStyle(fontSize: 18, fontWeight: FontWeight.bold),
            ),
            onPressed: confirmAndSend,
            icon: const Icon(Icons.sos),
            label: const Text('Confirm and Send'),
          ),
          const SizedBox(height: 12),
          OutlinedButton.icon(
            style: OutlinedButton.styleFrom(
              minimumSize: const Size.fromHeight(48),
            ),
            onPressed: () => Navigator.of(context).pop(),
            icon: const Icon(Icons.arrow_back),
            label: const Text('Back'),
          ),
        ];

      case _Stage.locating:
        return _progress('Getting your GPS location...\n(up to 10 seconds)');

      case _Stage.sending:
        return _progress('Sending SOS through the mesh...\n'
            'Waiting for acknowledgement from the rescue receiver.');

      case _Stage.failed:
        return [
          const Icon(Icons.error, size: 56, color: _resqRed),
          const SizedBox(height: 8),
          const Text(
            'SOS NOT delivered',
            textAlign: TextAlign.center,
            style: TextStyle(
              fontSize: 20,
              fontWeight: FontWeight.bold,
              color: _resqRed,
            ),
          ),
          const SizedBox(height: 8),
          if (SosStore.instance.attempts[sosId] case final attempt?)
            Padding(
              padding: const EdgeInsets.only(bottom: 8),
              child: Text(
                sosStageText(attempt.stage),
                key: const Key('sosAttemptStage'),
                textAlign: TextAlign.center,
                style: const TextStyle(fontWeight: FontWeight.w600),
              ),
            ),
          Text(
            'No acknowledgement from the rescue centre. Check that you are '
            'connected to Wi-Fi ResQNet_Gateway (turn off mobile data if '
            'Android keeps switching away), then try again.\n$gpsNote',
            textAlign: TextAlign.center,
          ),
          if (CloudSync.instance.enabled)
            Padding(
              padding: const EdgeInsets.only(top: 8),
              child: ValueListenableBuilder<CloudStatus>(
                valueListenable: CloudSync.instance.status,
                builder: (_, s, _) => Text(
                  s.text,
                  key: const Key('sosCloudStatus'),
                  textAlign: TextAlign.center,
                  style: const TextStyle(fontWeight: FontWeight.w600),
                ),
              ),
            ),
          const SizedBox(height: 20),
          FilledButton.icon(
            style: FilledButton.styleFrom(
              backgroundColor: _resqRed,
              minimumSize: const Size.fromHeight(56),
            ),
            onPressed: confirmAndSend,
            icon: const Icon(Icons.refresh),
            label: const Text('Try Again'),
          ),
          const SizedBox(height: 12),
          OutlinedButton(
            onPressed: () => Navigator.of(context).pop(),
            child: const Text('Back'),
          ),
        ];

      case _Stage.dryRun:
        return [
          const Icon(Icons.science, size: 56, color: _simOrange),
          const Text(
            'Dry run complete',
            textAlign: TextAlign.center,
            style: TextStyle(
              fontSize: 20,
              fontWeight: FontWeight.bold,
              color: _simOrange,
            ),
          ),
          const SizedBox(height: 8),
          Text(
            'Nothing was transmitted. This message would have been sent:\n'
            '"$lastMessage"\n$gpsNote',
            textAlign: TextAlign.center,
          ),
          const SizedBox(height: 20),
          FilledButton(
            onPressed: () => Navigator.of(context).pop(),
            child: const Text('Done'),
          ),
        ];
    }
  }

  List<Widget> _progress(String text) => [
        const Center(child: CircularProgressIndicator()),
        const SizedBox(height: 16),
        Text(text, textAlign: TextAlign.center),
      ];

  Widget _notice(String text) => Container(
        padding: const EdgeInsets.all(12),
        decoration: BoxDecoration(
          color: Colors.orange.shade50,
          border: Border.all(color: _simOrange),
          borderRadius: BorderRadius.circular(8),
        ),
        child: Text(text, textAlign: TextAlign.center),
      );
}

class _DemoBadge extends StatelessWidget {
  const _DemoBadge();

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(right: 12),
      child: Center(
        child: Container(
          padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
          decoration: BoxDecoration(
            color: _simOrange,
            borderRadius: BorderRadius.circular(6),
          ),
          child: const Text(
            'SIMULATED',
            style: TextStyle(
              color: Colors.white,
              fontWeight: FontWeight.bold,
              fontSize: 12,
            ),
          ),
        ),
      ),
    );
  }
}
