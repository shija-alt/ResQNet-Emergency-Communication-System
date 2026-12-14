// Public Firebase Web config for project your-firebase-project-id
// (generated from lib/firebase_options.dart -> web). These values are NOT
// secrets: they identify the project; access is controlled by firestore.rules
// and staff sign-in. Never put service-account keys or passwords here.
export const firebaseConfig = {
  apiKey: 'YOUR_FIREBASE_WEB_OR_ANDROID_API_KEY',
  appId: '1:000000000000:web:0000000000000000',
  messagingSenderId: '000000000000',
  projectId: 'your-firebase-project-id',
  authDomain: 'your-firebase-project-id.firebaseapp.com',
  storageBucket: 'your-firebase-project-id.firebasestorage.app',
};

// ?emulator=1 -> local emulators only (testing). Uses a demo project ID that
// cannot reach any real Firebase project.
export const emulatorConfig = {
  apiKey: 'demo-api-key',
  projectId: 'demo-resqnet',
  authDomain: 'demo-resqnet.firebaseapp.com',
};
export const EMULATOR_HOSTS = { firestore: ['127.0.0.1', 8080], auth: 'http://127.0.0.1:9099' };
