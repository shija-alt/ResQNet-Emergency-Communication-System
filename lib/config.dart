// Both ESP32 hotspots use the same IP.
// Gateway Wi-Fi  = ResQNet_Gateway -> used to SEND an SOS, CHAT and LOCATION
// Rescue Wi-Fi   = ResQNet_Rescue  -> used to VIEW alerts
const String espBaseUrl = 'http://192.168.4.1';

// Optional internet copy (Cloud API -> Firebase), set at build time:
//   flutter build apk --dart-define=RESQNET_CLOUD_URL=https://your-cloud-api.example
// Empty (default) = mesh only, exactly as before. The mesh never depends on it.
const String cloudApiUrl = String.fromEnvironment('RESQNET_CLOUD_URL');

// Firebase is initialised only when the internet copy is configured.
const bool firebaseEnabled = cloudApiUrl != '';

// User ID carried in every mesh packet (unchanged).
const String meshUserId = 'USER_01';
