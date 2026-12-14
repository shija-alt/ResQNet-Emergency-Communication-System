// ResQNet - saves SOS records and the user-side chat on the phone, so an
// app restart never loses an active emergency or its conversation.
//
// Only the app (main.dart) installs this. Automated tests either use an
// in-memory SosPersistence or none at all.

import 'package:shared_preferences/shared_preferences.dart';

import 'sos_models.dart';

class SharedPrefsSosPersistence implements SosPersistence {
  static const String storageKey = 'resqnet_sos_store_v1';

  @override
  Future<String?> read() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getString(storageKey);
  }

  @override
  Future<void> write(String data) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(storageKey, data);
  }
}
