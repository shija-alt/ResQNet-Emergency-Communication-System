import 'package:flutter_test/flutter_test.dart';
import 'package:rescue_mesh/services/firebase_service.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test('Firebase init failure is caught and never thrown (app stays offline-capable)',
      () async {
    // No Firebase platform implementation exists under `flutter test`,
    // so initialisation fails - exactly like a broken/unavailable setup.
    final service = FirebaseService.instance;
    final ok = await service.initialize();

    expect(ok, isFalse);
    expect(service.state.value, FirebaseInitState.failed);
    expect(service.lastError, isNotNull);

    // A later retry is allowed and still does not throw.
    expect(await service.initialize(), isFalse);
  });
}
