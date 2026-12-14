// ResQNet - Firebase initialisation (cloud sync layer).
//
// Firebase is an ADDITIONAL synchronisation layer. The SOS flow, battery
// alerts and ESP32 mesh communication never depend on it:
//   - main() starts the app first and initialises Firebase in the background.
//   - Any initialisation error is caught and recorded, never thrown to the UI.
//   - Initialisation itself is local (no internet needed); syncing happens
//     later, only when connectivity is available.
//
// Only the public client config (lib/firebase_options.dart) is used here.
// The Admin service account key stays in backend/ and is never used by the app.

import 'dart:async';

import 'package:firebase_core/firebase_core.dart';
import 'package:flutter/foundation.dart';

import '../firebase_options.dart';

enum FirebaseInitState { notStarted, initializing, ready, failed }

class FirebaseService {
  FirebaseService._();
  static final FirebaseService instance = FirebaseService._();

  /// Listenable state so screens can show cloud-sync status if needed.
  final ValueNotifier<FirebaseInitState> state =
      ValueNotifier(FirebaseInitState.notStarted);

  /// Last initialisation error (for diagnostics only).
  Object? lastError;

  Future<bool>? _pending;

  bool get isReady => state.value == FirebaseInitState.ready;

  /// Initialises Firebase once. Safe to call many times; never throws.
  /// Returns true when Firebase is ready.
  Future<bool> initialize() {
    if (isReady) return Future.value(true);
    return _pending ??= _initialize();
  }

  Future<bool> _initialize() async {
    state.value = FirebaseInitState.initializing;
    try {
      if (Firebase.apps.isEmpty) {
        await Firebase.initializeApp(
          options: DefaultFirebaseOptions.currentPlatform,
        ).timeout(const Duration(seconds: 15));
      }
      lastError = null;
      state.value = FirebaseInitState.ready;
      debugPrint('Firebase initialised (${Firebase.app().options.projectId})');
      return true;
    } catch (e) {
      lastError = e;
      state.value = FirebaseInitState.failed;
      debugPrint('Firebase initialisation failed (app continues offline): $e');
      _pending = null; // allow a later retry
      return false;
    }
  }
}
