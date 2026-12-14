# ResQNet Cloud API - container for Google Cloud Run.
#
# Build context: backend/  (see .dockerignore: only cloud_api.py, rescue_centre/, requirements-cloud.txt)
# NO service-account key is ever copied in. On Cloud Run the API signs in to Firestore with the
# service's own identity (Application Default Credentials, RESQNET_FIREBASE_AUTH=adc).
# Deployment guide: docs/cloud_run_deployment.md

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements-cloud.txt .
RUN pip install -r requirements-cloud.txt

COPY cloud_api.py .
COPY rescue_centre/ rescue_centre/

# Fail the build if a key file ever slipped into the image; run as an unprivileged user.
RUN if find /app -name 'serviceAccountKey*.json' | grep -q .; then echo "key file in image" && exit 1; fi \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin resqnet
USER 10001

# Production defaults (override with gcloud run deploy --set-env-vars):
#   adc        -> no key file, Cloud Run service identity
#   firestore  -> rate limits shared by all instances
#   proxy hops -> client IP = last X-Forwarded-For entry added by Google's front end
#   K_SERVICE (set by Cloud Run) -> JSON logs on stdout
# RESQNET_FIREBASE_PROJECT_ID must be set at deploy time (your-firebase-project-id).
ENV RESQNET_FIREBASE_AUTH=adc \
    RESQNET_RATE_LIMIT_BACKEND=firestore \
    RESQNET_TRUSTED_PROXY_HOPS=1 \
    RESQNET_FIRESTORE_TIMEOUT=8 \
    PORT=8080

EXPOSE 8080
CMD ["python", "cloud_api.py"]
