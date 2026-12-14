# ResQNet – Cloud Run deployment guide (hybrid architecture)

> **On hold (2026-12-11):** Google Cloud billing is disabled and the project stays on Firebase Spark.
> Cloud Run needs billing, so this guide cannot be used yet. Zero-budget plan: [hosting_readiness.md](hosting_readiness.md).

Target project: **`your-firebase-project-id`** (Firestore `(default)`, asia-south1). Every command below names the
project explicitly. **Nothing in this guide has been run against the live project.** Each step marked
🔴 LIVE changes Google Cloud / Firebase and needs your approval first.

Related: [firebase_integration.md](firebase_integration.md) (architecture, local runs),
[hardware_test_checklist.md](hardware_test_checklist.md) (real ESP32 tests).

```
Phone ──ESP-NOW mesh (always, no internet)──► Node1 ► Node2/3 ► Node4 ◄── laptop live_server.py ─┐
  │                                                                     (dashboard, SQLite)      │ Admin SDK
  └─HTTPS + Firebase ID token ─► Cloud Run: resqnet-cloud-api (cloud_api.py) ─ Admin SDK ─► Firestore ◄┘
```
* Client Firestore access stays **closed** (live rules = deny-all). Only the two trusted servers use
  Firestore, through the Admin SDK, which is not subject to rules.
* No Firestore rules or composite indexes need deploying for this architecture (checked on live
  2026-12-11: every query the Cloud API and the laptop run works without a composite index).

---------------------------------------------------------------------------------------------------

## 0. Before you start

| Need | Why |
|---|---|
| Google Cloud SDK (`gcloud`) installed and `gcloud auth login` as a project Owner/Editor | Not installed on this laptop yet |
| Billing on the project (Firebase **Blaze** plan) | Cloud Run, Cloud Build and Artifact Registry need billing |
| Firebase CLI (already in `firebase_tests/node_modules`) | Verification only |

Set the project for this shell only (does not change anything in the cloud):
```
gcloud config set project your-firebase-project-id
```

## 1. Verify the live Firebase configuration (read-only)

```
npx --prefix firebase_tests firebase firestore:databases:get "(default)" --project your-firebase-project-id
npx --prefix firebase_tests firebase firestore:indexes --project your-firebase-project-id
gcloud services list --enabled --project your-firebase-project-id
```
Expected today: database Native / asia-south1; indexes `[]`; rules deny-all (Firebase console →
Firestore → Rules). Anonymous + Email/Password sign-in enabled (console → Authentication).

## 2. 🔴 LIVE – Enable the APIs Cloud Run needs

**Changes:** turns on three Google APIs. **Risk:** billing starts only when they are used (Cloud Run
free tier covers light use). **Rollback:** `gcloud services disable <api> --project your-firebase-project-id`.
```
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com --project your-firebase-project-id
```

## 3. 🔴 LIVE – Dedicated service identity (least privilege)

**Changes:** creates service account `resqnet-cloud-api` and gives it **only** `roles/datastore.user`
(read/write Firestore documents). It cannot change rules, indexes, Auth users, IAM, or deploy anything.
No key is ever created for it: Cloud Run hands it short-lived tokens.
Verifying Firebase ID tokens needs no IAM role (Google's public certificates).
**Risk:** low. **Rollback:** remove the binding and delete the account (commands below).
```
gcloud iam service-accounts create resqnet-cloud-api --display-name "ResQNet Cloud API (Cloud Run)" --project your-firebase-project-id
gcloud projects add-iam-policy-binding your-firebase-project-id --member "serviceAccount:resqnet-cloud-api@your-firebase-project-id.iam.gserviceaccount.com" --role roles/datastore.user --condition None
```
Rollback:
```
gcloud projects remove-iam-policy-binding your-firebase-project-id --member "serviceAccount:resqnet-cloud-api@your-firebase-project-id.iam.gserviceaccount.com" --role roles/datastore.user
gcloud iam service-accounts delete resqnet-cloud-api@your-firebase-project-id.iam.gserviceaccount.com --project your-firebase-project-id
```
The person deploying needs `roles/run.admin` and `roles/iam.serviceAccountUser` on this account
(Owners have both).

## 4. 🔴 LIVE – TTL for rate-limit counters (recommended)

The shared rate limiter writes small `rate_limits/*` documents with an `expireAt` time. A TTL policy
deletes them automatically (they contain only hashed keys and a count).
**Changes:** one TTL field policy. **Risk:** it deletes only expired `rate_limits` documents.
**Rollback:** same command with `--disable-ttl`.
```
gcloud firestore fields ttls update expireAt --collection-group=rate_limits --enable-ttl --database="(default)" --project your-firebase-project-id
```

## 5. 🔴 LIVE – Deploy the Cloud API

Build context is `backend/`; `backend/.dockerignore` lets only `cloud_api.py`, `rescue_centre/` and
`requirements-cloud.txt` into the image (no key file, no local databases). The Dockerfile fails the
build if a `serviceAccountKey*.json` is found in the image.

Generate a random salt for the rate-limit key hashes (keep it out of git; any long random text):
```
python -c "import secrets; print(secrets.token_urlsafe(32))"
```
Deploy (one line):
```
gcloud run deploy resqnet-cloud-api --source backend --region asia-south1 --project your-firebase-project-id --service-account resqnet-cloud-api@your-firebase-project-id.iam.gserviceaccount.com --allow-unauthenticated --set-env-vars RESQNET_FIREBASE_PROJECT_ID=your-firebase-project-id,RESQNET_RATE_LIMIT_SALT=<the random text> --cpu 1 --memory 512Mi --concurrency 40 --timeout 30 --min-instances 0 --max-instances 3 --ingress all
```
* `--allow-unauthenticated` is required: phones authenticate with **Firebase ID tokens**, which Cloud
  Run IAM does not understand. The API itself refuses every `/api/*` request without a valid token
  (401). Only `/health` is public, and it touches no data.
* `--max-instances 3` bounds cost and keeps the in-memory limits meaningful; the Firestore limiter is
  shared by all instances anyway.
* HTTPS: Cloud Run serves only HTTPS on its `*.run.app` address (plain HTTP is redirected).

**Risk:** a new public HTTPS endpoint writing to Firestore. **Rollback:**
```
gcloud run services delete resqnet-cloud-api --region asia-south1 --project your-firebase-project-id
```
(or, after a later bad update, send traffic back to the previous revision:
`gcloud run services update-traffic resqnet-cloud-api --to-revisions <previous-revision>=100 --region asia-south1 --project your-firebase-project-id`).
Deleting the service does not delete any Firestore data.

## 6. Health check (read-only)

```
gcloud run services describe resqnet-cloud-api --region asia-south1 --project your-firebase-project-id --format "value(status.url)"
curl -s https://<service-url>/health                → {"status":"ok","service":"resqnet-cloud-api"}
curl -s -o NUL -w "%{http_code}\n" https://<service-url>/openapi.json        → 404
curl -s -o NUL -w "%{http_code}\n" -X POST https://<service-url>/api/sos     → 401
```
Then check the logs (Cloud Console → Cloud Run → resqnet-cloud-api → Logs): one line
`Firebase Admin initialised for project your-firebase-project-id (Application Default Credentials)` appears on
the first API call.

## 7. 🔴 LIVE – Live API test (writes one test SOS)

**Changes:** creates one anonymous Firebase user and one SOS marked **DEMO** (simulated, priority LOW)
in `sos_requests`. **Risk:** a visible DEMO record on the dashboards. Production data is never
deleted; close the DEMO record with Reject ("live API test") from the dashboard.

PowerShell (`$KEY` = the **public** Web API key from `lib/firebase_options.dart`, not a secret):
```
$URL = "https://<service-url>"
$tok = (Invoke-RestMethod -Method Post "https://identitytoolkit.googleapis.com/v1/accounts:signUp?key=$KEY" -ContentType application/json -Body '{"returnSecureToken":true}').idToken
$now = [int][double]::Parse((Get-Date -UFormat %s))
$id = -join ((48..57 + 65..70) | Get-Random -Count 8 | ForEach-Object {[char]$_})
$body = @{ sosId=$id; meshUserId="USER_TEST"; category="OTHER"; simulated=$true; meshMessage="OTHER DEMO #$id @NOGPS T$now"; gatewayAck="NOT_CONFIRMED" } | ConvertTo-Json
Invoke-RestMethod -Method Post "$URL/api/sos" -Headers @{Authorization="Bearer $tok"} -ContentType application/json -Body $body
Invoke-RestMethod "$URL/api/sos/$id" -Headers @{Authorization="Bearer $tok"}
```
Expect `status: PENDING`, then the record appears on the laptop dashboard within seconds when cloud
sync is on (§9). **Check once:** in the request log, the client IP in rate-limit warnings should be
your public IP; if Google adds more proxy hops, adjust `RESQNET_TRUSTED_PROXY_HOPS`.

## 8. Flutter APK (production build)

```
flutter build apk --release --dart-define=RESQNET_CLOUD_URL=https://<service-url>
```
Output: `build/app/outputs/flutter-apk/app-release.apk`. The APK contains only the public Firebase
client config; no service-account key. Without `--dart-define` the app is mesh-only, as before.

Before publishing beyond testing:
* Release builds are currently signed with the **debug key** (`android/app/build.gradle.kts`). Create
  your own upload keystore and keep it secret (Flutter guide "Build and release an Android app").
* `applicationId` is `com.example.rescue_mesh`, which is what the Firebase Android app is registered
  with. Changing it needs a new Firebase Android app + new `google-services.json`; do both together.

## 9. Rescue Centre laptop (backend + dashboard + cloud sync)

```
cd backend
python -m pip install -r requirements.txt
python -m rescue_centre.local.users add op1 --name "Duty officer" --role operator     (once; asks for a password)
```
Mesh only (no internet needed, Firebase never loaded):
```
python live_server.py
```
With cloud sync (PowerShell):
```
$env:RESQNET_CLOUD_SYNC = "1"
python live_server.py
```
Open **http://127.0.0.1:8010** → log in → dashboard (server mode). Top bar shows Node 4 and
"Cloud copy …" state. The laptop uses `backend/serviceAccountKey.json` (or
`RESQNET_FIREBASE_CREDENTIALS`). Other PCs on the LAN: set `RESQNET_HOST=0.0.0.0` and add the laptop's
IP to `RESQNET_ALLOWED_HOSTS`.

## 10. 🔴 LIVE (optional, recommended) – Protection and backups for Firestore

| Setting | Command | Cost / rollback |
|---|---|---|
| Delete protection | `gcloud firestore databases update --database="(default)" --delete-protection --project your-firebase-project-id` | free; `--no-delete-protection` |
| Point-in-time recovery (7 days) | `gcloud firestore databases update --database="(default)" --enable-pitr --project your-firebase-project-id` | storage cost; `--no-enable-pitr` |
| Daily backups, kept 14 days | `gcloud firestore backups schedules create --database="(default)" --recurrence=daily --retention=14d --project your-firebase-project-id` | storage cost; `gcloud firestore backups schedules delete …` |

Recommended minimum: delete protection + daily backups. The laptop's SQLite (`backend/live_data/`) is
an independent local copy: back it up by copying the folder while `live_server.py` is stopped.

---------------------------------------------------------------------------------------------------

## Environment variables

### Cloud API (Cloud Run)
| Variable | Image default | Meaning |
|---|---|---|
| `RESQNET_FIREBASE_PROJECT_ID` | – (**required**) | `your-firebase-project-id` |
| `RESQNET_FIREBASE_AUTH` | `adc` | `adc` = service identity, no key file. Unset = key file (laptop) |
| `RESQNET_RATE_LIMIT_BACKEND` | `firestore` | `firestore` = shared counters for writes (+ memory); `memory` = per-instance only |
| `RESQNET_RATE_LIMIT_SALT` | `resqnet` | Salt for hashing uid/IP in `rate_limits` doc IDs. Set a random value |
| `RESQNET_TRUSTED_PROXY_HOPS` | `1` | Client IP = last `X-Forwarded-For` entry (Cloud Run front end). `0` locally |
| `RESQNET_FIRESTORE_TIMEOUT` | `8` | Seconds per Firestore call |
| `RESQNET_RL_SOS_PER_USER` / `_PER_IP` | 20 / 120 | SOS reports per 10 min |
| `RESQNET_RL_WRITE_PER_USER` / `_PER_IP` | 60 / 600 | Messages + profile per 10 min |
| `RESQNET_RL_READ_PER_USER` / `_PER_IP` | 600 / 6000 | Status / message reads per 10 min (memory only) |
| `RESQNET_CORS_ORIGINS` | empty | Leave empty: the app is not a browser |
| `RESQNET_LOG_LEVEL` | `INFO` | |
| `PORT`, `K_SERVICE` | set by Cloud Run | `K_SERVICE` switches logs to JSON on stdout |

Per-IP limits are generous on purpose: in a disaster many phones share one mobile-carrier IP.

### Laptop server
See [firebase_integration.md §2](firebase_integration.md#2-environment-variables) (`RESQNET_CLOUD_SYNC`,
`RESQNET_FIREBASE_CREDENTIALS`, `RESQNET_NODE4_URL`, `RESQNET_HOST`, `RESQNET_PORT`, `RESQNET_ALLOWED_HOSTS`,
`RESQNET_COOKIE_SECURE`, `RESQNET_LIVE_DB`, `RESQNET_LOG_LEVEL`).

### Flutter build
`--dart-define=RESQNET_CLOUD_URL=https://<service-url>` – nothing else.

---------------------------------------------------------------------------------------------------

## Rollback summary

| Step | Undo | Data affected |
|---|---|---|
| §2 APIs | `gcloud services disable …` | none |
| §3 service account | remove binding, delete account | none |
| §4 TTL | `--disable-ttl` | none (only expired counters were deleted) |
| §5 Cloud Run | delete service / previous revision | none – Firestore data stays |
| §8 APK | reinstall previous APK or build without `RESQNET_CLOUD_URL` (mesh-only) | phone outbox kept |
| §9 cloud sync | stop laptop, start without `RESQNET_CLOUD_SYNC` | local SQLite keeps everything |
| §10 protection | `--no-delete-protection`, `--no-enable-pitr`, delete schedule | none |
| Local code | copy back from `backup_before_cloud_run/` | none |

Rules and indexes are **not** part of this deployment. The live ruleset stays the deny-all one
(`<previous-ruleset-id>`). Never run a bare `firebase deploy`: it would also publish
`firestore.rules`, `firestore.indexes.json` and Hosting. Always use `--only`.
