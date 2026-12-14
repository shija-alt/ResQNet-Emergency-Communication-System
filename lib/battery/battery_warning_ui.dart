// ResQNet - Battery warning UI shared by battery alerts and Judge Demo.
//
// Flow:  warning dialog  ->  (Send SOS)  ->  the normal SOS flow
//        (category -> Confirm and Send -> ACK -> ResQ Connect).
//
// Nothing in this file sends an SOS on its own.

import 'package:flutter/material.dart';

import '../sos/sos_flow.dart';
import '../sos/sos_models.dart';
import 'battery_alert_policy.dart';

const Color _resqRed = Color(0xFFB3261E);
const Color _simOrange = Color(0xFFE65100);

/// Starts the SOS flow chosen by the caller. Returns true only if a NEW SOS
/// was delivered. Used by the main screen so that a battery warning goes
/// through the same "SOS already active?" check as the SEND SOS button.
typedef SosFlowStarter = Future<bool> Function();

/// Small orange "SIMULATED" badge shown on every demo surface.
class SimulatedBadge extends StatelessWidget {
  const SimulatedBadge({super.key});

  @override
  Widget build(BuildContext context) {
    return Container(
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
          letterSpacing: 1.2,
          fontSize: 12,
        ),
      ),
    );
  }
}

/// Runs the battery alert flow for one prompt.
///
/// [sendSos] is null in demo dry-run mode: the screens are shown but
/// nothing is transmitted.
///
/// [startSos] is optional. When given, it is called instead of the built-in
/// [runSosFlow] after the user taps "Send SOS" (the main screen uses this to
/// check for an already active SOS first). When it is null, the behaviour is
/// exactly as before (Judge Demo Mode does not pass it).
Future<void> runBatteryAlertFlow({
  required BuildContext context,
  required BatteryAlertPolicy policy,
  required BatteryAlertLevel level,
  required int percent,
  required bool simulated,
  required String userId,
  required SosSender? sendSos,
  SosFlowStarter? startSos,
}) async {
  if (level == BatteryAlertLevel.none) return;

  // Mark as shown BEFORE awaiting, so a second battery reading arriving
  // while the dialog is open cannot stack a duplicate dialog.
  policy.markShown(level);

  final wantsSos = await showDialog<bool>(
    context: context,
    barrierDismissible: false, // must choose a button
    builder: (_) => BatteryWarningDialog(
      level: level,
      percent: percent,
      simulated: simulated,
    ),
  );

  if (wantsSos != true || !context.mounted) return;

  final bool delivered;
  if (startSos != null) {
    delivered = await startSos();
  } else {
    delivered = await runSosFlow(
      context,
      userId: userId,
      sendSos: sendSos,
      simulated: simulated,
      batteryPercent: percent,
    );
  }

  if (delivered) policy.markSosDelivered();
}

// ======================= WARNING DIALOG =======================

class BatteryWarningDialog extends StatelessWidget {
  final BatteryAlertLevel level;
  final int percent;
  final bool simulated;

  const BatteryWarningDialog({
    super.key,
    required this.level,
    required this.percent,
    required this.simulated,
  });

  bool get isCritical => level == BatteryAlertLevel.critical;

  @override
  Widget build(BuildContext context) {
    final title = isCritical ? 'Critical Battery' : 'Low Battery';
    final body = isCritical
        ? 'Your battery is critically low! Your phone may shut down soon. '
            'Do you need emergency assistance?'
        : 'Your battery is running low. Do you need emergency assistance?';
    final dismissLabel = isCritical ? "I'm Okay" : 'Dismiss';
    final sosLabel = isCritical ? 'Send SOS Now' : 'Send SOS';

    return AlertDialog(
      icon: Icon(
        isCritical ? Icons.battery_alert : Icons.battery_2_bar,
        size: 48,
        color: isCritical ? _resqRed : Colors.orange.shade800,
      ),
      title: Column(
        children: [
          if (simulated) ...[
            const SimulatedBadge(),
            const SizedBox(height: 8),
          ],
          Text('$title - $percent%', textAlign: TextAlign.center),
        ],
      ),
      content: Text(body, textAlign: TextAlign.center),
      actionsAlignment: MainAxisAlignment.spaceEvenly,
      actions: [
        OutlinedButton(
          onPressed: () => Navigator.of(context).pop(false),
          child: Text(dismissLabel),
        ),
        FilledButton.icon(
          style: FilledButton.styleFrom(backgroundColor: _resqRed),
          onPressed: () => Navigator.of(context).pop(true),
          icon: const Icon(Icons.sos),
          label: Text(sosLabel),
        ),
      ],
    );
  }
}
