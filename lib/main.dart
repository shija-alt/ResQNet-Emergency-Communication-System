import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:geolocator/geolocator.dart';
import 'package:http/http.dart' as http;

import 'battery/battery_alert_policy.dart';
import 'battery/battery_indicator.dart';
import 'battery/battery_monitor.dart';
import 'battery/battery_notifications.dart';
import 'battery/battery_warning_ui.dart';
import 'config.dart';
import 'profile/profile_screen.dart';
import 'services/cloud_sync.dart';
import 'services/firebase_service.dart';
import 'sos/mesh_inbox.dart';
import 'sos/resq_connect_screen.dart';
import 'sos/sos_flow.dart';
import 'sos/sos_models.dart';
import 'sos/sos_persistence.dart';

// Battery: the REAL phone battery (battery/battery_monitor.dart, battery_plus) is
// shown in the app bar and sent in every SOS. Low (15 %) / critical (5 %) battery:
// the in-app warning (offers an SOS) and an Android notification
// (battery/battery_notifications.dart). Judge Demo Mode and the manual battery
// control are no longer used by the app (files kept for reference only).

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  // Restore saved SOS records + user-side chat (local storage, at most 2 s,
  // so an app restart never loses an active emergency).
  SosStore.instance.persistence = SharedPrefsSosPersistence();
  await SosStore.instance.load().timeout(
        const Duration(seconds: 2),
        onTimeout: () {},
      );
  await UserProfile.load().timeout(const Duration(seconds: 2),
      onTimeout: () => UserProfile.current);
  runApp(const ResQNetApp());
  // Internet copy only when built with RESQNET_CLOUD_URL (config.dart).
  // The mesh never waits for it; failures only show as "Internet copy: ...".
  if (firebaseEnabled) {
    unawaited(FirebaseService.instance.initialize());
    CloudSync.instance.start();
  }
  if (!kIsWeb && defaultTargetPlatform == TargetPlatform.android) {
    unawaited(_startBatteryNotifications());
  }
}

/// Android: ask once for notification permission (Android 13+) and register the
/// ~15-minute background battery check. Failures never affect the SOS functions.
Future<void> _startBatteryNotifications() async {
  try {
    await AndroidNotificationSink.instance.requestPermission();
  } catch (e) {
    debugPrint('Notification permission request failed: $e');
  }
  await scheduleBackgroundBatteryChecks();
}

class ResQNetApp extends StatelessWidget {
  const ResQNetApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'ResQNet',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(
          seedColor: const Color(0xFFB3261E),
        ),
        useMaterial3: true,
        // Official ResQNet branding: black bar, white text, red accents.
        appBarTheme: const AppBarTheme(
          backgroundColor: Colors.black,
          foregroundColor: Colors.white,
          centerTitle: true,
        ),
      ),
      home: const SosScreen(backgroundInbox: true),
    );
  }
}

// ======================= SOS SCREEN =======================

class SosScreen extends StatefulWidget {
  /// FOR AUTOMATED TESTS ONLY. When set, SOS messages are given to this
  /// function instead of being POSTed to the Gateway. The app itself never
  /// sets it, so on a phone the real Gateway is always used.
  final SosSender? sendSosOverride;

  /// Poll the Gateway for Rescue Centre replies and status updates while the
  /// main screen is open (also when ResQ Connect is closed). The app turns
  /// this on; automated tests leave it off.
  final bool backgroundInbox;

  /// Real phone battery reader. The app creates its own (backgroundInbox);
  /// tests pass one with a fake battery. Null = no battery reading.
  final BatteryMonitor? battery;

  /// Android low/critical battery notifications (app: production notifier).
  final BatteryNotifier? batteryNotifier;

  const SosScreen({
    super.key,
    this.sendSosOverride,
    this.backgroundInbox = false,
    this.battery,
    this.batteryNotifier,
  });

  @override
  State<SosScreen> createState() => _SosScreenState();
}

class _SosScreenState extends State<SosScreen> {
  static const String userId = meshUserId;

  // Real phone battery (null reading = unavailable, never guessed).
  BatteryMonitor? battery;
  bool _ownsBattery = false;
  BatteryNotifier? batteryNotifier;
  final BatteryAlertPolicy batteryPolicy = BatteryAlertPolicy();
  bool batteryFlowRunning = false;

  bool isSending = false;
  String statusMessage = 'Connect to Wi-Fi ResQNet_Gateway, then send SOS';
  bool? sosDelivered;

  // Session created by the Gateway for the latest delivered SOS
  int? sessionId;

  // Live location sharing
  Timer? locationTimer;
  bool sendingLocation = false;
  String locationStatus = 'Location: starts after SOS is delivered';

  /// The function that delivers an SOS message: the real Gateway (sendSOS),
  /// or the test replacement in automated tests.
  SosSender get sosSender => widget.sendSosOverride ?? sendSOS;

  // Background inbox (replies + rescue status) - see MeshInbox.
  Timer? inboxTimer;
  http.Client? inboxClient;

  AppLifecycleListener? lifecycle;

  @override
  void initState() {
    super.initState();
    SosStore.instance.changes.addListener(onStoreChanged);
    battery = widget.battery ?? (widget.backgroundInbox ? BatteryMonitor() : null);
    _ownsBattery = widget.battery == null && battery != null;
    batteryNotifier = widget.batteryNotifier ??
        (widget.backgroundInbox ? BatteryNotifier.production() : null);
    battery?.addListener(onBatteryChanged);
    battery?.start();
    if (widget.backgroundInbox || battery != null) {
      lifecycle = AppLifecycleListener(
        onResume: () {
          battery?.resumePolling(); // read the battery again at once
          // Back in the app: send what waited and fetch the rescue status.
          if (widget.backgroundInbox && CloudSync.instance.enabled) {
            CloudSync.instance.tick();
          }
        },
        // In the background the WorkManager job takes over (no 30 s polling).
        onHide: () => battery?.pausePolling(),
      );
    }
    if (widget.backgroundInbox) {
      inboxClient = http.Client();
      inboxTimer = Timer.periodic(
        const Duration(seconds: 4),
        (_) => MeshInbox.instance.pollOnce(inboxClient!),
      );
    }
  }

  /// A reply or status arrived (or a record changed): refresh, and stop
  /// sharing location once the active rescue is closed.
  void onStoreChanged() {
    if (!mounted) return;
    final notice = SosStore.instance.takeNotice();
    if (notice != null) {
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(notice),
        duration: const Duration(seconds: 12),
      ));
    }
    final active = SosStore.instance.active;
    if (active != null && active.isClosed && locationTimer != null) {
      locationTimer?.cancel();
      locationTimer = null;
      locationStatus = 'Location sharing stopped: ${active.statusText}';
    }
    setState(() {});
  }

  @override
  void dispose() {
    SosStore.instance.changes.removeListener(onStoreChanged);
    battery?.removeListener(onBatteryChanged);
    battery?.stop();
    if (_ownsBattery) battery?.dispose();
    lifecycle?.dispose();
    inboxTimer?.cancel();
    inboxClient?.close();
    locationTimer?.cancel();
    super.dispose();
  }

  // ---------------- REAL PHONE BATTERY ----------------

  /// A new real battery reading (timer, plug/unplug, resume). Updates the
  /// display, the Android notification state and the in-app warning.
  void onBatteryChanged() {
    if (!mounted) return;
    setState(() {});
    final m = battery;
    final value = m?.level;
    if (m == null || value == null) return; // unavailable: no warnings
    unawaited(batteryNotifier?.onReading(value, charging: m.isCharging));
    unawaited(_batteryWarning(value, charging: m.isCharging));
  }

  /// In-app warning (offers an SOS) - same policy and dialogs as before.
  Future<void> _batteryWarning(int value, {required bool charging}) async {
    if (batteryFlowRunning) return;
    final level = batteryPolicy.evaluate(value, charging: charging);
    if (level == BatteryAlertLevel.none) return;

    setState(() => batteryFlowRunning = true);
    try {
      await runBatteryAlertFlow(
        context: context,
        policy: batteryPolicy,
        level: level,
        percent: value,
        simulated: false,
        userId: userId,
        sendSos: sosSender,
        // Battery warnings use the same duplicate check as SEND SOS.
        startSos: startSos,
      );
    } finally {
      batteryFlowRunning = false;
      if (mounted) setState(() {}); // refresh "Open ResQ Connect" button
    }
  }

  // ---------------- SOS BUTTON -> CATEGORY FLOW ----------------

  /// Starts the SOS flow, used by BOTH the SEND SOS button and the battery
  /// warnings. If an SOS is already active, the user must choose first
  /// (duplicate protection). Returns true only if a NEW SOS was delivered.
  Future<bool> startSos() async {
    final active = SosStore.instance.active;

    // Duplicate protection: an SOS is already active (a closed / completed
    // rescue no longer blocks a new SOS).
    if (active != null && !active.isClosed) {
      final choice = await showDialog<String>(
        context: context,
        builder: (dialogContext) => AlertDialog(
          title: const Text('SOS already active'),
          content: Text(
            'Your ${active.category.label} SOS #${active.sosId} was already '
            'delivered. Do you want to open ResQ Connect, or send a new SOS?',
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.of(dialogContext).pop('new'),
              child: const Text('Send new SOS'),
            ),
            FilledButton(
              onPressed: () => Navigator.of(dialogContext).pop('chat'),
              child: const Text('Open ResQ Connect'),
            ),
          ],
        ),
      );
      if (!mounted) return false;
      if (choice == 'chat') {
        openChat();
        return false;
      }
      if (choice != 'new') return false;
    }

    // Every SOS carries the REAL battery percentage (left out if unavailable).
    final delivered = await runSosFlow(
      context,
      userId: userId,
      sendSos: sosSender,
      batteryPercent: battery?.level,
    );
    if (mounted) setState(() {});
    return delivered;
  }

  Future<void> onSosPressed() async {
    await startSos();
  }

  String get batteryText => batteryStatusText(battery);

  /// Sends an SOS to the Gateway (POST /api/sos).
  /// Returns the session ID only when the Gateway reports end-to-end
  /// delivery (rescue receiver ACK); otherwise null.
  ///
  /// Protocol v3: sends the app's mesh message ID ("mid") and, on Try Again,
  /// the session of the first attempt, so a retry is recognised as the same
  /// packet. Every session the Gateway reports is remembered for the SOS.
  Future<int?> sendSOS([String message = 'SOS']) async {
    if (isSending) return null; // a send is already in progress
    bool delivered = false;
    int? deliveredSession;

    final sosId = sosIdFromMessage(message);
    final attempt = sosId == null ? null : SosStore.instance.attemptFor(sosId);

    setState(() {
      isSending = true;
      sosDelivered = null;
      attempt?.stage = SosDeliveryStage.sendingToGateway;
      statusMessage = sosStageText(SosDeliveryStage.sendingToGateway);
    });

    try {
      final response = await http
          .post(
            Uri.parse('$espBaseUrl/api/sos'),
            body: {
              'user': userId,
              'message': message,
              if (attempt != null) 'mid': '${attempt.meshMessageId}',
              if (attempt?.sessionId != null) 'session': '${attempt!.sessionId}',
            },
          )
          .timeout(const Duration(seconds: 15));

      if (response.statusCode == 200) {
        final data = jsonDecode(response.body) as Map<String, dynamic>;
        final sid = (data['sessionId'] as num?)?.toInt();
        delivered = data['delivered'] == true && sid != null;
        if (delivered) deliveredSession = sid;
        if (attempt != null && sid != null && sid > 0) {
          attempt.sessionId ??= sid;
          if (!attempt.knownSessions.contains(sid)) {
            attempt.knownSessions.add(sid);
          }
        }
        attempt?.stage = delivered
            ? SosDeliveryStage.confirmedByNode4
            : SosDeliveryStage.gatewayReachedNotConfirmed;

        if (!mounted) return deliveredSession;

        setState(() {
          sosDelivered = delivered;
          if (delivered && sid != null) sessionId = sid;
          statusMessage = delivered
              ? '${sosStageText(SosDeliveryStage.confirmedByNode4)}.'
              : '${sosStageText(SosDeliveryStage.gatewayReachedNotConfirmed)}'
                  '. Retry.';
        });

        if (delivered) {
          startLocationSharing();
        }
      } else {
        attempt?.stage = SosDeliveryStage.gatewayReachedNotConfirmed;
        if (!mounted) return null;
        setState(() {
          sosDelivered = false;
          statusMessage = 'Request failed: HTTP ${response.statusCode}';
        });
      }
    } catch (error) {
      debugPrint('SOS error: $error');
      attempt?.stage = SosDeliveryStage.gatewayNotReached;
      if (!mounted) return null;

      setState(() {
        sosDelivered = false;
        statusMessage =
            'Cannot reach the gateway. Connect to Wi-Fi ResQNet_Gateway.';
      });
    } finally {
      SosStore.instance.notifyChanged(); // save attempt (mid, sessions)
      if (mounted) {
        setState(() => isSending = false);
      }
    }
    return deliveredSession;
  }

  // ---------------- LIVE LOCATION ----------------

  Future<bool> ensureLocationPermission() async {
    final enabled = await Geolocator.isLocationServiceEnabled();
    if (!enabled) return false;

    var permission = await Geolocator.checkPermission();
    if (permission == LocationPermission.denied) {
      permission = await Geolocator.requestPermission();
    }

    return permission == LocationPermission.whileInUse ||
        permission == LocationPermission.always;
  }

  Future<void> startLocationSharing() async {
    locationTimer?.cancel();

    final allowed = await ensureLocationPermission();
    if (!mounted) return;

    if (!allowed) {
      setState(() => locationStatus =
          'Location: turn on GPS and allow location permission');
      return;
    }

    setState(() => locationStatus = 'Location: getting GPS fix...');

    await sendLocationOnce();
    if (!mounted) return;

    locationTimer = Timer.periodic(
      const Duration(seconds: 5),
      (_) => sendLocationOnce(),
    );
  }

  Future<void> sendLocationOnce() async {
    final sid = sessionId;
    if (sid == null || sendingLocation) return;

    sendingLocation = true;

    try {
      final position = await Geolocator.getCurrentPosition(
        locationSettings: const LocationSettings(
          accuracy: LocationAccuracy.high,
          timeLimit: Duration(seconds: 4),
        ),
      );

      final response = await http.post(
        Uri.parse('$espBaseUrl/api/location'),
        body: {
          'user': userId,
          'session': '$sid',
          'lat': position.latitude.toStringAsFixed(6),
          'lon': position.longitude.toStringAsFixed(6),
        },
      ).timeout(const Duration(seconds: 5));

      if (!mounted) return;

      // "sent" = the Gateway's radio accepted it. Location updates have no
      // end-to-end acknowledgement, so never claim they were received.
      setState(() {
        locationStatus = response.statusCode == 200
            ? 'Location: sent to Gateway, no delivery confirmation '
                '(${position.latitude.toStringAsFixed(5)}, '
                '${position.longitude.toStringAsFixed(5)})'
            : 'Location: gateway error ${response.statusCode}';
      });
    } catch (e) {
      debugPrint('Location error: $e');
      if (mounted) {
        setState(() => locationStatus = 'Location: waiting for GPS / gateway');
      }
    } finally {
      sendingLocation = false;
    }
  }

  Color get statusColor {
    if (sosDelivered == true) return Colors.green;
    if (sosDelivered == false) return Colors.red;
    return Colors.blueGrey;
  }

  void openAlerts() {
    Navigator.push(
      context,
      MaterialPageRoute(builder: (_) => const AlertsScreen()),
    );
  }

  /// After an app restart the active SOS is restored, but location sharing
  /// only restarts when the user asks (it needs the GPS permission flow).
  void resumeLocationSharing() {
    final active = SosStore.instance.active;
    if (active == null || active.isClosed) return;
    setState(() => sessionId = active.sessionId);
    startLocationSharing();
  }

  // Re-opens ResQ Connect for the active SOS. History is kept in SosStore,
  // so messages from before "Close Chat" are still there.
  void openChat() {
    final record = SosStore.instance.active;
    if (record == null) return;

    Navigator.push(
      context,
      MaterialPageRoute(
        builder: (_) => ResQConnectScreen(userId: userId, record: record),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFFF7F7F7),
      appBar: AppBar(
        title: const Text(
          'ResQNet',
          style: TextStyle(fontWeight: FontWeight.bold),
        ),
        centerTitle: true,
        backgroundColor: Colors.black,
        foregroundColor: Colors.white,
        actions: [
          IconButton(
            key: const Key('profileButton'),
            tooltip: 'My profile and emergency contact',
            icon: const Icon(Icons.person_outline),
            onPressed: () => Navigator.of(context).push(
                MaterialPageRoute(builder: (_) => const ProfileScreen())),
          ),
          BatteryIndicator(monitor: battery, onDark: true),
          const SizedBox(width: 4),
        ],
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
                  Center(
                    child: ClipRRect(
                      borderRadius: BorderRadius.circular(20),
                      child: Image.asset(
                        'assets/branding/resqnet_splash.png',
                        key: const Key('resqnetLogo'),
                        height: 96,
                        width: 96,
                        fit: BoxFit.contain,
                        semanticLabel: 'ResQNet',
                      ),
                    ),
                  ),
                  const SizedBox(height: 12),
                  const Text(
                    'Emergency SOS',
                    textAlign: TextAlign.center,
                    style: TextStyle(
                      fontSize: 26,
                      fontWeight: FontWeight.bold,
                    ),
                  ),
                  const SizedBox(height: 8),
                  const Text(
                    'Send an emergency alert through the ResQNet mesh.',
                    textAlign: TextAlign.center,
                    style: TextStyle(color: Colors.black54),
                  ),
                  const SizedBox(height: 28),
                  Card(
                    child: Padding(
                      padding: const EdgeInsets.all(16),
                      child: Row(
                        children: [
                          Icon(Icons.circle, size: 12, color: statusColor),
                          const SizedBox(width: 10),
                          Expanded(child: Text(statusMessage)),
                        ],
                      ),
                    ),
                  ),
                  // Live Gateway (Node 1) reachability from the 4-second inbox poll.
                  ValueListenableBuilder<GatewayLink>(
                    valueListenable: MeshInbox.instance.link,
                    builder: (_, link, _) {
                      final (text, color, icon) = switch (link) {
                        GatewayLink.connected => (
                            'Gateway (Node 1): connected',
                            const Color(0xFF2E7D32),
                            Icons.wifi_tethering
                          ),
                        GatewayLink.unreachable => (
                            'Gateway (Node 1): not reachable - join Wi-Fi '
                                'ResQNet_Gateway',
                            const Color(0xFFB3261E),
                            Icons.wifi_tethering_off
                          ),
                        GatewayLink.unknown => (
                            'Gateway (Node 1): checking...',
                            Colors.black54,
                            Icons.wifi_find
                          ),
                      };
                      return Padding(
                        padding: const EdgeInsets.only(top: 6),
                        child: Row(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            Icon(icon, size: 16, color: color),
                            const SizedBox(width: 6),
                            Flexible(
                              child: Text(
                                text,
                                key: const Key('gatewayStatus'),
                                style: TextStyle(color: color, fontSize: 13),
                              ),
                            ),
                          ],
                        ),
                      );
                    },
                  ),
                  if (sessionId != null) ...[
                    const SizedBox(height: 8),
                    Text(
                      'Session: $sessionId',
                      textAlign: TextAlign.center,
                      style: const TextStyle(color: Colors.black54),
                    ),
                  ],
                  if (SosStore.instance.active case final active?) ...[
                    const SizedBox(height: 8),
                    Text(
                      'SOS #${active.sosId} - rescue status: '
                      '${active.statusText}',
                      key: const Key('mainRescueStatus'),
                      textAlign: TextAlign.center,
                      style: const TextStyle(fontWeight: FontWeight.w600),
                    ),
                    if (active.chatCleared)
                      const Text(
                        'Temporary chat cleared on this phone. The Rescue '
                        'Centre keeps the full history.',
                        textAlign: TextAlign.center,
                        style: TextStyle(color: Colors.black54),
                      ),
                    if (CloudSync.instance.enabled)
                      ValueListenableBuilder<CloudStatus>(
                        valueListenable: CloudSync.instance.status,
                        builder: (_, s, _) => Text(
                          s.text,
                          key: const Key('mainCloudStatus'),
                          textAlign: TextAlign.center,
                          style: const TextStyle(
                              color: Colors.black54, fontSize: 12),
                        ),
                      ),
                    if (!active.isClosed &&
                        locationTimer == null &&
                        sessionId == null)
                      TextButton.icon(
                        onPressed: resumeLocationSharing,
                        icon: const Icon(Icons.my_location),
                        label: const Text('Resume live location sharing'),
                      ),
                  ],
                  const SizedBox(height: 4),
                  Text(
                    locationStatus,
                    textAlign: TextAlign.center,
                    style: const TextStyle(color: Colors.black54),
                  ),
                  const SizedBox(height: 4),
                  Text(
                    batteryText,
                    key: const Key('batteryStatusText'),
                    textAlign: TextAlign.center,
                    style: TextStyle(
                      color: batteryBand(battery?.level) == BatteryBand.normal ||
                              battery?.level == null
                          ? Colors.black54
                          : batteryBandColor(batteryBand(battery?.level)),
                      fontWeight:
                          batteryBand(battery?.level) == BatteryBand.critical
                              ? FontWeight.w700
                              : FontWeight.normal,
                    ),
                  ),
                  const SizedBox(height: 20),
                  SizedBox(
                    height: 180,
                    child: FilledButton(
                      onPressed: isSending ? null : onSosPressed,
                      style: FilledButton.styleFrom(
                        backgroundColor: const Color(0xFFB3261E),
                        foregroundColor: Colors.white,
                        shape: const CircleBorder(),
                      ),
                      child: isSending
                          ? const CircularProgressIndicator(
                              color: Colors.white,
                            )
                          : const Column(
                              mainAxisAlignment: MainAxisAlignment.center,
                              children: [
                                Icon(Icons.warning_rounded, size: 42),
                                SizedBox(height: 8),
                                Text(
                                  'SEND SOS',
                                  style: TextStyle(
                                    fontSize: 22,
                                    fontWeight: FontWeight.bold,
                                  ),
                                ),
                              ],
                            ),
                    ),
                  ),
                  const SizedBox(height: 28),
                  OutlinedButton.icon(
                    onPressed: openAlerts,
                    icon: const Icon(Icons.notifications_active_outlined),
                    label: const Text('View Rescue Centre Alerts'),
                  ),
                  const SizedBox(height: 12),
                  FilledButton.icon(
                    onPressed:
                        SosStore.instance.active != null ? openChat : null,
                    icon: const Icon(Icons.forum),
                    label: Text(
                      SosStore.instance.active != null
                          ? 'Open ResQ Connect '
                              '(SOS #${SosStore.instance.active!.sosId})'
                          : 'ResQ Connect (after SOS is delivered)',
                    ),
                  ),
                  const SizedBox(height: 16),
                  const Text(
                    'Use only during an emergency.',
                    textAlign: TextAlign.center,
                    style: TextStyle(color: Colors.black54),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

// ======================= ALERTS SCREEN =======================
// Uses the Rescue Wi-Fi (ResQNet_Rescue)

class AlertsScreen extends StatefulWidget {
  const AlertsScreen({super.key});

  @override
  State<AlertsScreen> createState() => _AlertsScreenState();
}

class _AlertsScreenState extends State<AlertsScreen> {
  List<Map<String, dynamic>> alerts = [];
  bool isLoading = false;
  String? errorMessage;
  Timer? refreshTimer;

  @override
  void initState() {
    super.initState();

    loadAlerts();

    refreshTimer = Timer.periodic(
      const Duration(seconds: 3),
      (_) => loadAlerts(),
    );
  }

  @override
  void dispose() {
    refreshTimer?.cancel();
    super.dispose();
  }

  Future<void> loadAlerts() async {
    if (isLoading) return;

    final firstLoad = alerts.isEmpty && errorMessage == null;

    if (firstLoad) {
      setState(() => isLoading = true);
    } else {
      isLoading = true;
    }

    try {
      final response = await http
          .get(Uri.parse('$espBaseUrl/alerts'))
          .timeout(const Duration(seconds: 5));

      if (response.statusCode != 200) {
        throw Exception('Server returned HTTP ${response.statusCode}');
      }

      final decoded = jsonDecode(response.body) as Map<String, dynamic>;
      final alertList = decoded['alerts'] as List<dynamic>? ?? [];

      if (!mounted) return;

      setState(() {
        alerts = alertList.whereType<Map<String, dynamic>>().toList();
        errorMessage = null;
      });
    } catch (error) {
      if (!mounted) return;

      setState(() {
        errorMessage =
            'Cannot reach the rescue receiver. Connect to Wi-Fi ResQNet_Rescue.';
      });

      debugPrint('Alerts error: $error');
    } finally {
      isLoading = false;

      if (mounted) {
        setState(() {});
      }
    }
  }

  String agoText(dynamic seconds) {
    final s = seconds is int ? seconds : int.tryParse('$seconds') ?? 0;

    if (s < 60) return '$s s ago';
    return '${s ~/ 60} min ago';
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('Rescue Centre Alerts'),
        actions: [
          IconButton(
            onPressed: loadAlerts,
            icon: const Icon(Icons.refresh),
            tooltip: 'Refresh alerts',
          ),
        ],
      ),
      body: isLoading && alerts.isEmpty
          ? const Center(child: CircularProgressIndicator())
          : errorMessage != null
              ? Center(
                  child: Padding(
                    padding: const EdgeInsets.all(24),
                    child: Text(
                      errorMessage!,
                      textAlign: TextAlign.center,
                    ),
                  ),
                )
              : alerts.isEmpty
                  ? const Center(child: Text('No SOS alerts received yet.'))
                  : RefreshIndicator(
                      onRefresh: loadAlerts,
                      child: ListView.builder(
                        padding: const EdgeInsets.all(16),
                        itemCount: alerts.length,
                        itemBuilder: (context, index) {
                          final alert = alerts[index];

                          return Card(
                            child: ListTile(
                              leading: const CircleAvatar(
                                backgroundColor: Color(0xFFB3261E),
                                child: Icon(
                                  Icons.warning_rounded,
                                  color: Colors.white,
                                ),
                              ),
                              title: Text(
                                '${alert['message'] ?? 'SOS'}',
                                style: const TextStyle(
                                  fontWeight: FontWeight.bold,
                                ),
                              ),
                              subtitle: Text(
                                'User: ${alert['user'] ?? 'Unknown'}\n'
                                'Session: ${alert['sessionId'] ?? '-'}\n'
                                '${agoText(alert['seconds_ago'])}',
                              ),
                              isThreeLine: true,
                            ),
                          );
                        },
                      ),
                    ),
    );
  }
}
