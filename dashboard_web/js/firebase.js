// Firebase SDK (v12.19.0, same version as the rules tests) loaded as ES modules.
import { initializeApp } from 'https://www.gstatic.com/firebasejs/12.19.0/firebase-app.js';
import { connectAuthEmulator, getAuth } from 'https://www.gstatic.com/firebasejs/12.19.0/firebase-auth.js';
import { connectFirestoreEmulator, getFirestore } from 'https://www.gstatic.com/firebasejs/12.19.0/firebase-firestore.js';
import { EMULATOR_HOSTS, emulatorConfig, firebaseConfig } from './firebase-config.js';

export const HARDWARE = false;   // true in hardware-source.js (live Node 4 mode)
export const hardwareStatus = () => ({ problem: null, node4: null });
export const EMULATOR = new URLSearchParams(window.location.search).get('emulator') === '1';

const app = initializeApp(EMULATOR ? emulatorConfig : firebaseConfig);
export const auth = getAuth(app);
export const db = getFirestore(app);

if (EMULATOR) {
  connectAuthEmulator(auth, EMULATOR_HOSTS.auth, { disableWarnings: true });
  connectFirestoreEmulator(db, ...EMULATOR_HOSTS.firestore);
}

export {
  onAuthStateChanged, signInWithEmailAndPassword, signOut,
} from 'https://www.gstatic.com/firebasejs/12.19.0/firebase-auth.js';
export {
  collection, collectionGroup, doc, getDoc, limit, limitToLast, onSnapshot, orderBy, query,
  runTransaction, serverTimestamp, writeBatch,
} from 'https://www.gstatic.com/firebasejs/12.19.0/firebase-firestore.js';
