// ResQNet - Judge Demo Mode ("Emergency Battery Simulation").
//
// Lets a presenter show the 15% and 5% battery alerts in seconds.
//
// Safety rules implemented here:
//  * Uses its OWN BatteryAlertPolicy, never the real one.
//  * Never writes to BatteryMonitor (the real battery reading).
//  * Uses the exact same dialog + confirmation screen as the real feature.
//  * Never sends anything automatically. Even after two confirmations, it
//    only transmits if "Deliver demo SOS over the mesh" is switched on, and
//    the packet text says "DEMO" instead of "SOS".
//  * Only available in debug/profile builds, or a release build made with
//    --dart-define=RESQNET_DEMO=true. A normal release build hides it.

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

import 'battery_alert_policy.dart';
import 'battery_monitor.dart';
import 'battery_warning_ui.dart';
import '../sos/sos_models.dart';

const bool kJudgeDemoAvailable = bool.fromEnvironment(
  'RESQNET_DEMO',
  defaultValue: !kReleaseMode,
);

class JudgeDemoScreen extends StatefulWidget {
  final BatteryMonitor realBattery;
  final SosSender sendSos;
  final String userId;

  const JudgeDemoScreen({
    super.key,
    required this.realBattery,
    required this.sendSos,
    required this.userId,
  });

  @override
  State<JudgeDemoScreen> createState() => _JudgeDemoScreenState();
}

class _JudgeDemoScreenState extends State<JudgeDemoScreen> {
  static const Color orange = Color(0xFFE65100);

  final BatteryAlertPolicy demoPolicy = BatteryAlertPolicy();

  int simulatedPercent = 100;
  bool deliverOverMesh = false; // OFF by default = dry run
  bool flowRunning = false;
  String? hint;

  Future<void> setSimulatedPercent(int percent) async {
    setState(() {
      simulatedPercent = percent;
      hint = null;
    });

    if (flowRunning) return;

    final level = demoPolicy.evaluate(percent, charging: false);

    if (level == BatteryAlertLevel.none) {
      final display = BatteryAlertPolicy.levelFor(percent);
      if (display != BatteryAlertLevel.none) {
        setState(() => hint = demoPolicy.sosDelivered
            ? 'No prompt: a demo SOS was already delivered in this cycle.'
            : 'No prompt: this warning was already shown in this cycle. '
                'Press "Reset Demo" or go above 20% to show it again.');
      }
      return;
    }

    flowRunning = true;
    try {
      await runBatteryAlertFlow(
        context: context,
        policy: demoPolicy,
        level: level,
        percent: percent,
        simulated: true,
        userId: widget.userId,
        sendSos: deliverOverMesh ? widget.sendSos : null,
      );
    } finally {
      flowRunning = false;
      if (mounted) setState(() {});
    }
  }

  void resetDemo() {
    setState(() {
      demoPolicy.reset();
      simulatedPercent = 100;
      hint = null;
    });
  }

  IconData batteryIcon(int p) {
    if (p <= 5) return Icons.battery_alert;
    if (p <= 15) return Icons.battery_1_bar;
    if (p <= 30) return Icons.battery_2_bar;
    if (p <= 50) return Icons.battery_3_bar;
    if (p <= 70) return Icons.battery_4_bar;
    if (p <= 90) return Icons.battery_5_bar;
    return Icons.battery_full;
  }

  Color batteryColor(int p) {
    if (p <= 5) return const Color(0xFFB3261E);
    if (p <= 15) return Colors.orange.shade800;
    return Colors.green.shade700;
  }

  String alertLevelText(int p) {
    switch (BatteryAlertPolicy.levelFor(p)) {
      case BatteryAlertLevel.critical:
        return 'CRITICAL (5% threshold)';
      case BatteryAlertLevel.low:
        return 'LOW (15% threshold)';
      case BatteryAlertLevel.none:
        return 'Normal - no warning';
    }
  }

  String statusText(int p) {
    switch (BatteryAlertPolicy.levelFor(p)) {
      case BatteryAlertLevel.critical:
        return 'Critically low - phone may shut down';
      case BatteryAlertLevel.low:
        return 'Running low';
      case BatteryAlertLevel.none:
        return 'Normal battery';
    }
  }

  @override
  Widget build(BuildContext context) {
    final p = simulatedPercent;

    return Scaffold(
      backgroundColor: const Color(0xFFFFF8F2),
      appBar: AppBar(
        backgroundColor: orange,
        foregroundColor: Colors.white,
        title: const Text(
          'ResQNet – Emergency Battery Simulation',
          style: TextStyle(fontSize: 17, fontWeight: FontWeight.bold),
        ),
      ),
      body: SafeArea(
        child: Center(
          child: SingleChildScrollView(
            padding: const EdgeInsets.all(16),
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 480),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  _simulatedBanner(),
                  const SizedBox(height: 16),
                  _batteryCard(p),
                  const SizedBox(height: 16),
                  _controls(p),
                  if (hint != null) ...[
                    const SizedBox(height: 12),
                    Text(
                      hint!,
                      textAlign: TextAlign.center,
                      style: TextStyle(color: Colors.orange.shade900),
                    ),
                  ],
                  const SizedBox(height: 16),
                  _deliverySwitch(),
                  const SizedBox(height: 16),
                  _cycleState(),
                  const SizedBox(height: 20),
                  OutlinedButton.icon(
                    onPressed: resetDemo,
                    icon: const Icon(Icons.restart_alt),
                    label: const Text('Reset Demo'),
                  ),
                  const SizedBox(height: 8),
                  FilledButton.icon(
                    style: FilledButton.styleFrom(
                      backgroundColor: Colors.black87,
                    ),
                    onPressed: () => Navigator.of(context).pop(),
                    icon: const Icon(Icons.exit_to_app),
                    label: const Text('Exit Demo Mode'),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _simulatedBanner() {
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: Colors.orange.shade50,
        border: Border.all(color: orange, width: 2),
        borderRadius: BorderRadius.circular(10),
      ),
      child: Column(
        children: [
          const SimulatedBadge(),
          const SizedBox(height: 8),
          const Text(
            'Values on this screen are simulated. The real phone battery '
            'is not changed and real battery alerts keep working '
            'independently.',
            textAlign: TextAlign.center,
          ),
          const SizedBox(height: 6),
          ListenableBuilder(
            listenable: widget.realBattery,
            builder: (_, _) {
              final real = widget.realBattery.level;
              return Text(
                real == null
                    ? 'Real battery: unavailable'
                    : 'Real battery: $real% (${widget.realBattery.stateLabel})',
                style: const TextStyle(
                  color: Colors.black54,
                  fontWeight: FontWeight.w600,
                ),
              );
            },
          ),
        ],
      ),
    );
  }

  Widget _batteryCard(int p) {
    final color = batteryColor(p);
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(20),
        child: Column(
          children: [
            Icon(batteryIcon(p), size: 72, color: color),
            Text(
              '$p%',
              style: TextStyle(
                fontSize: 48,
                fontWeight: FontWeight.bold,
                color: color,
              ),
            ),
            const Text(
              'SIMULATED BATTERY',
              style: TextStyle(
                color: orange,
                fontWeight: FontWeight.bold,
                letterSpacing: 1.1,
              ),
            ),
            const SizedBox(height: 12),
            _row('Battery status', statusText(p)),
            _row('Current alert level', alertLevelText(p)),
          ],
        ),
      ),
    );
  }

  Widget _row(String label, String value) {
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 3),
      child: Row(
        children: [
          Expanded(
            child: Text(label, style: const TextStyle(color: Colors.black54)),
          ),
          Flexible(
            child: Text(
              value,
              textAlign: TextAlign.right,
              style: const TextStyle(fontWeight: FontWeight.w600),
            ),
          ),
        ],
      ),
    );
  }

  Widget _controls(int p) {
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            const Text(
              'Demonstration controls',
              style: TextStyle(fontWeight: FontWeight.bold),
            ),
            Slider(
              value: p.toDouble(),
              min: 0,
              max: 100,
              divisions: 100,
              label: '$p%',
              activeColor: batteryColor(p),
              // Update the number while dragging, evaluate when released.
              onChanged: flowRunning
                  ? null
                  : (v) => setState(() => simulatedPercent = v.round()),
              onChangeEnd: flowRunning
                  ? null
                  : (v) => setSimulatedPercent(v.round()),
            ),
            Wrap(
              alignment: WrapAlignment.center,
              spacing: 8,
              runSpacing: 8,
              children: [
                _presetButton(100, 'Normal', Colors.green.shade700),
                _presetButton(15, 'Low warning', Colors.orange.shade800),
                _presetButton(5, 'Critical', const Color(0xFFB3261E)),
              ],
            ),
          ],
        ),
      ),
    );
  }

  Widget _presetButton(int value, String label, Color color) {
    return FilledButton(
      style: FilledButton.styleFrom(backgroundColor: color),
      onPressed: flowRunning ? null : () => setSimulatedPercent(value),
      child: Text('$value% – $label'),
    );
  }

  Widget _deliverySwitch() {
    return Card(
      child: SwitchListTile(
        value: deliverOverMesh,
        onChanged: (v) => setState(() => deliverOverMesh = v),
        title: const Text('Deliver demo SOS over the mesh'),
        subtitle: Text(
          deliverOverMesh
              ? 'ON: after confirmation, a packet labelled "DEMO" (instead '
                  'of "SOS") is sent through the real ESP32 Gateway.'
              : 'OFF (dry run): the full flow is shown but nothing is sent.',
        ),
      ),
    );
  }

  Widget _cycleState() {
    String yesNo(bool v) => v ? 'Yes' : 'No';
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            const Text(
              'Alert cycle (demo)',
              style: TextStyle(fontWeight: FontWeight.bold),
            ),
            const SizedBox(height: 6),
            _row('15% prompt shown', yesNo(demoPolicy.lowPrompted)),
            _row('5% prompt shown', yesNo(demoPolicy.criticalPrompted)),
            _row('Demo SOS delivered', yesNo(demoPolicy.sosDelivered)),
            const SizedBox(height: 4),
            const Text(
              'The cycle resets automatically above 20%.',
              style: TextStyle(color: Colors.black54, fontSize: 12),
            ),
          ],
        ),
      ),
    );
  }
}
