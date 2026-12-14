// ResQNet - Battery alert decision logic.
//
// This file contains NO Flutter UI and NO battery plugin code. It only
// decides "should we show a warning right now, and which one?".
//
// The SAME class is used by:
//   * the real phone battery (BatteryMonitor in main.dart), and
//   * Judge Demo Mode (a separate instance with simulated percentages).
//
// Because each mode owns its own instance, a simulated percentage can never
// change the state of the real battery alerts.

enum BatteryAlertLevel { none, low, critical }

class BatteryAlertPolicy {
  static const int lowThreshold = 15;
  static const int criticalThreshold = 5;
  static const int resetAbove = 20;

  /// True once the 15% prompt has been shown in this discharge cycle.
  bool lowPrompted = false;

  /// True once the 5% prompt has been shown in this discharge cycle.
  bool criticalPrompted = false;

  /// True once a battery-triggered SOS was DELIVERED in this cycle.
  /// A failed SOS does not set this, so the 5% prompt can still offer help.
  bool sosDelivered = false;

  /// Decide which prompt (if any) to show for a battery reading.
  ///
  /// Call [markShown] after you actually display the returned prompt.
  BatteryAlertLevel evaluate(int percent, {required bool charging}) {
    // Battery recovered above 20%: start a fresh cycle.
    if (percent > resetAbove) {
      reset();
      return BatteryAlertLevel.none;
    }

    // Plugged in: the phone is not about to die, so do not interrupt.
    // We do NOT reset here, so plugging in briefly and unplugging does not
    // re-ask a question the user already answered.
    if (charging) return BatteryAlertLevel.none;

    // SOS already delivered in this cycle: no more prompts.
    if (sosDelivered) return BatteryAlertLevel.none;

    if (percent <= criticalThreshold && !criticalPrompted) {
      return BatteryAlertLevel.critical;
    }
    if (percent <= lowThreshold &&
        percent > criticalThreshold &&
        !lowPrompted) {
      return BatteryAlertLevel.low;
    }
    return BatteryAlertLevel.none;
  }

  void markShown(BatteryAlertLevel level) {
    if (level == BatteryAlertLevel.low) lowPrompted = true;
    if (level == BatteryAlertLevel.critical) {
      // If the phone jumped straight to 5%, the 15% prompt is no longer useful.
      lowPrompted = true;
      criticalPrompted = true;
    }
  }

  void markSosDelivered() => sosDelivered = true;

  void reset() {
    lowPrompted = false;
    criticalPrompted = false;
    sosDelivered = false;
  }

  /// The level that describes a percentage, ignoring whether it was prompted.
  /// Used only for display ("Current alert level").
  static BatteryAlertLevel levelFor(int percent) {
    if (percent <= criticalThreshold) return BatteryAlertLevel.critical;
    if (percent <= lowThreshold) return BatteryAlertLevel.low;
    return BatteryAlertLevel.none;
  }
}
