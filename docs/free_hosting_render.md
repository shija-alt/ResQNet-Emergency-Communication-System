# ResQNet – free hosting on Render (cloud Rescue Centre)

Prepared 2026-12-14. **Not deployed yet** – the steps below need your GitHub and Render accounts.
Firebase stays on the **Spark** plan; Google Cloud billing stays **off**.

## 1. What gets hosted, and why this way

```
Phone ─Wi-Fi─► Node 1 ─ESP-NOW─► Node 2/3 ─► Node 4 ─Wi-Fi─► Laptop: live_server.py  (RESQNET_CLOUD_SYNC=1)
                                                                     │  Admin SDK
                                                                     ▼
                                                        Firestore (your-firebase-project-id, Spark)
                                                                     ▲  Admin SDK
                     Browser (anywhere) ─HTTPS─► Render: live_server.py in CLOUD MODE
                                                 (dashboard + Rescue Centre API, one service)
```

* **One Render service = dashboard + API**, from the existing `backend/live_server.py`. Same origin
  means the existing secure login cookie works (SameSite=strict, HttpOnly, Secure) and no CORS is
  needed. A separate static host (GitHub Pages) would force cross-site cookies or a weaker login,
  so it is not used.
* **Cloud mode** (`RESQNET_NODE4_URL=off`): Node 4 is on the Rescue Centre's local Wi-Fi and can't be
  reached from the internet. The cloud instance gets SOS, messages and locations **through Firestore**
  (written by the laptop's cloud sync or by the phone Cloud API) and writes decisions back to
  Firestore; the laptop pulls them and sends them to the phone over the mesh.
* **Offline still works**: the laptop + mesh never depend on Render or Firebase.
* Firestore client rules stay **deny-all**; only the two servers (Admin SDK) touch the data.

### Free-tier limits (Render free web service – check current terms when you sign up)
* Sleeps after ~15 min without traffic; the first request then takes about a minute.
* Monthly free instance-hour allowance; small RAM/CPU.
* **No persistent disk**: the service's SQLite is rebuilt from Firestore at every start (operator
  account from env vars, SOS / teams / history pulled from Firestore). Nothing is lost as long as the
  data is in Firestore.
* Firestore Spark quota: 50k reads / 20k writes / 1 GiB per day – plenty for a demo; the cloud
  instance polls Firestore every few seconds while awake (≈ a few thousand reads per awake hour).

## 2. Security checklist (verified locally 2026-12-14)

| Item | State |
|---|---|
| Firebase key in the repository | none – key lives in `%USERPROFILE%\resqnet-secrets\`; on Render a **Secret File** (or secret env var) |
| `.gitignore` | key patterns, `.env*` (keeps `.env.example`), `backend/live_data/`, build, node_modules |
| Operator password | Render secret env var; stored only as an scrypt hash; never logged |
| Login | required for every `/api/*` route except `/health`; HTTPS-only cookie on Render |
| Host header allow-list | `*.onrender.com` (only `/health` is exempt, for the platform probe) |
| CORS | none on this service (same origin) |
| Firestore rules | deny-all for clients (unchanged) |

## 3. Step A – put the project on GitHub (private repository recommended)

```
cd <project-folder>
git init
git add .
git status                      # CHECK: no serviceAccountKey / resqnet-admin / *.env / live_data files listed
git ls-files | Select-String -Pattern "serviceAccount|adminsdk|resqnet-admin|\.env$|live_data"   # must print nothing
git commit -m "ResQNet: offline ESP32 emergency system with free hosting config"
git branch -M main
git remote add origin https://github.com/<your-user>/resqnet.git      # create the EMPTY private repo first on github.com
git push -u origin main
```

## 4. Step B – create the Render service

1. https://render.com → sign up / log in with GitHub (free plan).
2. **New → Blueprint** → choose the `resqnet` repository → Render reads `render.yaml`
   (service `resqnet-rescue-centre`, plan free, root `backend`, build
   `pip install -r requirements.txt`, start `python live_server.py`, health check `/health`).
3. Render asks for the two `sync: false` values:
   * `RESQNET_ADMIN_USERNAME` – e.g. `duty`
   * `RESQNET_ADMIN_PASSWORD` – a long new password (not used anywhere else)
4. **Before the first deploy finishes**, add the Firebase key as a Secret File:
   service → **Environment** → **Secret Files** → Add → filename `firebase-admin.json`, contents = the
   JSON of `%USERPROFILE%\resqnet-secrets\resqnet-admin-new.json` (paste in the browser only;
   never commit it). It is mounted at `/etc/secrets/firebase-admin.json` (already set in
   `RESQNET_FIREBASE_CREDENTIALS`).
   Alternative: environment variable `RESQNET_FIREBASE_CREDENTIALS_JSON` with the key's JSON (or base64).
5. Deploy. If Render rejects `PYTHON_VERSION=3.14`, set it to the newest 3.14.x or 3.13.x it offers.
6. If you give the service a custom domain, add it to `RESQNET_ALLOWED_HOSTS` (comma-separated).

### Environment variables (all set by render.yaml except the two secrets)

| Name | Value | Where it comes from |
|---|---|---|
| `PYTHON_VERSION` | `3.14` | render.yaml |
| `RESQNET_NODE4_URL` | `off` | render.yaml (cloud mode) |
| `RESQNET_CLOUD_SYNC` | `1` | render.yaml |
| `RESQNET_FIREBASE_CREDENTIALS` | `/etc/secrets/firebase-admin.json` | render.yaml + your Secret File |
| `RESQNET_FIREBASE_CREDENTIALS_JSON` | (optional alternative) | your key file's content |
| `RESQNET_COOKIE_SECURE` | `1` | render.yaml |
| `RESQNET_ALLOWED_HOSTS` | `*.onrender.com` | render.yaml |
| `RESQNET_ADMIN_USERNAME` / `RESQNET_ADMIN_PASSWORD` | your choice | you, in the Render dashboard |
| `PORT`, `RENDER` | automatic | Render |

## 5. Step C – feed Firestore from the Rescue Centre laptop

The hosted dashboard only shows what is in Firestore. On the laptop (Wi-Fi `ResQNet_Rescue`):
```
cd <project-folder>\backend
$env:RESQNET_CLOUD_SYNC = "1"; python live_server.py
```
**This uploads the laptop's 20 queued SOS records to Firestore** – do it only when you decide to.

## 6. Step D – test the live deployment

```
curl.exe -s https://<your-service>.onrender.com/health          # {"status":"ok",...} (first call may take ~1 min)
```
1. Open `https://<your-service>.onrender.com` → sign in with the operator from step B.
2. Top bar: **Cloud Rescue Centre · live via Firebase** (red text = Firebase key/connection problem,
   with the error shown). Device Network → Diagnostics shows the same.
3. With the laptop syncing (step C), send an SOS from the phone over the mesh → it appears on the
   laptop dashboard immediately and on the Render dashboard after the next sync (seconds).
4. Accept it on Render → the laptop dashboard shows APPROVED → the phone receives the status over the mesh.

## 7. Optional – phone internet path (second free service)

`backend/cloud_api.py` (phone API with Firebase ID tokens, rate limits) can be a second Render web
service: root `backend`, build `pip install -r requirements-cloud.txt`, start
`python cloud_api.py`, env `RESQNET_FIREBASE_PROJECT_ID=your-firebase-project-id`,
`RESQNET_FIREBASE_CREDENTIALS=/etc/secrets/firebase-admin.json` (secret file),
`RESQNET_TRUSTED_PROXY_HOPS=1`, `RESQNET_RATE_LIMIT_BACKEND=firestore`. Then build the app with
`flutter build apk --release --dart-define=RESQNET_CLOUD_URL=https://<phone-api>.onrender.com`.
Because free services sleep, the first phone report after idle can take ~1 min; the app keeps it in
its outbox and retries, and the mesh path is unaffected.

## 8. Rollback

Render: suspend or delete the service (Firestore data stays). Laptop: start without
`RESQNET_CLOUD_SYNC`. Code: `backup_before_free_hosting/` holds the files changed for this setup.
