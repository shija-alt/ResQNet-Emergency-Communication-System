// ResQNet - Manual battery percentage control (TESTING ONLY).
//
// Shown in a panel that opens from the battery icon at the top-right of the
// main SOS screen (hidden by default). It lets the tester choose any
// battery percentage from 0 to 100 with a slider, a number box or the
// 100% / 15% / 5% shortcut buttons.
//
// This widget ONLY reports the chosen number through [onChanged]. It does
// not read the real phone battery, does not decide about warnings and never
// sends anything. main.dart passes the number to the existing
// BatteryAlertPolicy, which decides whether a warning is shown.
//
// The value is "committed" (reported) only when:
//   * the slider is RELEASED (not while dragging, so sliding from 100% to
//     3% does not open the 15% warning half-way),
//   * a valid number is typed and "Set" / Done is pressed, or
//   * a shortcut button is pressed.

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

const Color _resqRed = Color(0xFFB3261E);

/// Battery icon matching a percentage (also used by the app-bar button).
IconData batteryIconFor(int p) {
  if (p <= 5) return Icons.battery_alert;
  if (p <= 15) return Icons.battery_1_bar;
  if (p <= 30) return Icons.battery_2_bar;
  if (p <= 50) return Icons.battery_3_bar;
  if (p <= 70) return Icons.battery_4_bar;
  if (p <= 90) return Icons.battery_5_bar;
  return Icons.battery_full;
}

/// Colour matching a percentage: red <= 5%, orange <= 15%, green otherwise.
Color batteryColorFor(int p) {
  if (p <= 5) return _resqRed;
  if (p <= 15) return Colors.orange.shade800;
  return Colors.green.shade700;
}

class ManualBatteryControl extends StatefulWidget {
  /// The committed battery percentage (0-100), owned by the parent.
  final int percent;

  /// Called with a value from 0 to 100 when the user commits a new value.
  final ValueChanged<int> onChanged;

  /// False while a battery warning flow is running.
  final bool enabled;

  /// Optional note shown under the controls (e.g. "warning already shown").
  final String? hint;

  /// When set, a close (X) button is shown in the header.
  final VoidCallback? onClose;

  const ManualBatteryControl({
    super.key,
    required this.percent,
    required this.onChanged,
    this.enabled = true,
    this.hint,
    this.onClose,
  });

  @override
  State<ManualBatteryControl> createState() => _ManualBatteryControlState();
}

class _ManualBatteryControlState extends State<ManualBatteryControl> {
  late final TextEditingController _controller =
      TextEditingController(text: '${widget.percent}');

  /// Value while the slider is being dragged (not yet committed).
  int? _dragValue;

  /// Error text for the number box, e.g. when 150 is typed.
  String? _inputError;

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  void _commit(int value) {
    setState(() {
      _dragValue = null;
      _inputError = null;
    });
    _controller.text = '$value';
    widget.onChanged(value);
  }

  void _submitText() {
    final value = int.tryParse(_controller.text.trim());
    if (value == null || value < 0 || value > 100) {
      setState(() => _inputError = 'Enter a whole number from 0 to 100');
      return;
    }
    FocusScope.of(context).unfocus();
    _commit(value);
  }

  @override
  Widget build(BuildContext context) {
    final shown = _dragValue ?? widget.percent;
    final color = batteryColorFor(shown);

    return Card(
      child: Padding(
        padding: const EdgeInsets.fromLTRB(16, 12, 16, 12),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Row(
              children: [
                Icon(batteryIconFor(shown), color: color),
                const SizedBox(width: 8),
                const Expanded(
                  child: Text(
                    'Battery (manual)',
                    style: TextStyle(fontWeight: FontWeight.bold),
                  ),
                ),
                const _TestValueBadge(),
                if (widget.onClose != null)
                  IconButton(
                    key: const Key('manualBatteryClose'),
                    tooltip: 'Close',
                    visualDensity: VisualDensity.compact,
                    icon: const Icon(Icons.close),
                    onPressed: widget.onClose,
                  ),
              ],
            ),
            const SizedBox(height: 4),
            Text(
              '$shown%',
              key: const Key('manualBatteryValue'),
              textAlign: TextAlign.center,
              style: TextStyle(
                fontSize: 32,
                fontWeight: FontWeight.bold,
                color: color,
              ),
            ),
            Slider(
              key: const Key('manualBatterySlider'),
              value: shown.toDouble(),
              min: 0,
              max: 100,
              divisions: 100,
              label: '$shown%',
              activeColor: color,
              // Update the number while dragging, commit when released.
              onChanged: widget.enabled
                  ? (v) => setState(() => _dragValue = v.round())
                  : null,
              onChangeEnd: widget.enabled ? (v) => _commit(v.round()) : null,
            ),
            Row(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Expanded(
                  child: TextField(
                    key: const Key('manualBatteryField'),
                    controller: _controller,
                    enabled: widget.enabled,
                    keyboardType: TextInputType.number,
                    textInputAction: TextInputAction.done,
                    inputFormatters: [
                      FilteringTextInputFormatter.digitsOnly,
                      LengthLimitingTextInputFormatter(3),
                    ],
                    decoration: InputDecoration(
                      labelText: 'Type a value (0-100)',
                      suffixText: '%',
                      errorText: _inputError,
                      isDense: true,
                      border: const OutlineInputBorder(),
                    ),
                    onSubmitted: (_) => _submitText(),
                  ),
                ),
                const SizedBox(width: 8),
                FilledButton(
                  key: const Key('manualBatterySet'),
                  onPressed: widget.enabled ? _submitText : null,
                  child: const Text('Set'),
                ),
              ],
            ),
            const SizedBox(height: 8),
            Wrap(
              alignment: WrapAlignment.center,
              spacing: 8,
              runSpacing: 8,
              children: [
                _preset(100),
                _preset(15),
                _preset(5),
              ],
            ),
            if (widget.hint != null) ...[
              const SizedBox(height: 8),
              Text(
                widget.hint!,
                textAlign: TextAlign.center,
                style: TextStyle(color: Colors.orange.shade900),
              ),
            ],
            const SizedBox(height: 6),
            const Text(
              'For testing the low-battery warning only. '
              "The phone's real battery is not read.",
              textAlign: TextAlign.center,
              style: TextStyle(fontSize: 12, color: Colors.black54),
            ),
          ],
        ),
      ),
    );
  }

  Widget _preset(int value) {
    return OutlinedButton(
      key: Key('batteryPreset$value'),
      onPressed: widget.enabled ? () => _commit(value) : null,
      child: Text('$value%'),
    );
  }
}

class _TestValueBadge extends StatelessWidget {
  const _TestValueBadge();

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
      decoration: BoxDecoration(
        color: Colors.blueGrey.shade700,
        borderRadius: BorderRadius.circular(6),
      ),
      child: const Text(
        'TEST VALUE',
        style: TextStyle(
          color: Colors.white,
          fontWeight: FontWeight.bold,
          fontSize: 11,
          letterSpacing: 1.0,
        ),
      ),
    );
  }
}
