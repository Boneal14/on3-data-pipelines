#!/usr/bin/env bash
# Deploy the Big Pond -> BigQuery pipeline. Safe to re-run: every step creates
# or updates in place. Run from anywhere; needs gcloud, bq, curl and python3,
# logged in (`gcloud auth login`) as someone with Owner (or equivalent) on the project.
#
# Does NOT create the dataset/tables: those come from bigpond/sql/*.sql.
# Does NOT read or print the API key.
set -euo pipefail

PROJECT="${PROJECT:-ga4-on3-media}"
REGION="${REGION:-us-central1}"
FUNCTION="${FUNCTION:-bigpond-loader}"
DATASET="${DATASET:-bigpond}"
SECRET="${SECRET:-bigpond-api-key}"
ALERT_EMAIL="${ALERT_EMAIL:-brandon.oneal@on3.com}"
SCHED_TZ="America/Chicago"

RUNTIME_SA="bigpond-loader@${PROJECT}.iam.gserviceaccount.com"
SCHEDULER_SA="bigpond-scheduler@${PROJECT}.iam.gserviceaccount.com"
POLICY_NAME="Big Pond pipeline failure (${FUNCTION})"
HERE="$(cd "$(dirname "$0")" && pwd)"

step() { printf '\n==> %s\n' "$*"; }

# --------------------------------------------------------------------------
step "0/8 Preflight"
ACCOUNT="$(gcloud config get-value account 2>/dev/null || true)"
if [ -z "$ACCOUNT" ]; then echo "Not logged in. Run: gcloud auth login"; exit 1; fi
echo "Deploying as ${ACCOUNT} to project ${PROJECT} (${REGION})"
gcloud secrets describe "$SECRET" --project "$PROJECT" --format='value(name)' >/dev/null \
  || { echo "Secret ${SECRET} not found in ${PROJECT}"; exit 1; }
bq --project_id="$PROJECT" show --format=none "${PROJECT}:${DATASET}" \
  || { echo "Dataset ${DATASET} not found; create it from bigpond/sql first"; exit 1; }

# --------------------------------------------------------------------------
step "1/8 Enable APIs"
gcloud services enable --project "$PROJECT" \
  cloudfunctions.googleapis.com run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com cloudscheduler.googleapis.com secretmanager.googleapis.com \
  bigquery.googleapis.com logging.googleapis.com monitoring.googleapis.com iam.googleapis.com

# --------------------------------------------------------------------------
step "2/8 Service accounts"
CREATED_SA=0
ensure_sa() {  # $1 = email, $2 = display name
  local name="${1%%@*}"
  if gcloud iam service-accounts describe "$1" --project "$PROJECT" >/dev/null 2>&1; then
    echo "exists: $1"
  else
    gcloud iam service-accounts create "$name" --project "$PROJECT" --display-name "$2"
    CREATED_SA=1
  fi
}
ensure_sa "$RUNTIME_SA" "Big Pond pipeline (Cloud Function runtime)"
ensure_sa "$SCHEDULER_SA" "Big Pond pipeline (Cloud Scheduler invoker)"
if [ "$CREATED_SA" = "1" ]; then echo "Waiting 20s for new service accounts to propagate"; sleep 20; fi

# --------------------------------------------------------------------------
step "3/8 Least-privilege IAM for ${RUNTIME_SA}"
echo "- Secret Manager Secret Accessor on secret ${SECRET} only"
gcloud secrets add-iam-policy-binding "$SECRET" --project "$PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" --role roles/secretmanager.secretAccessor --format=none
echo "- BigQuery Job User on the project (required to run queries/loads)"
gcloud projects add-iam-policy-binding "$PROJECT" \
  --member "serviceAccount:${RUNTIME_SA}" --role roles/bigquery.jobUser --condition=None --format=none
echo "- BigQuery Data Editor on dataset ${DATASET} only"
bq --project_id="$PROJECT" query --use_legacy_sql=false --location=US --format=none \
  "GRANT \`roles/bigquery.dataEditor\` ON SCHEMA \`${PROJECT}.${DATASET}\` TO \"serviceAccount:${RUNTIME_SA}\""

# --------------------------------------------------------------------------
step "4/8 Deploy Cloud Function ${FUNCTION} (gen2, python312) - takes a few minutes"
gcloud functions deploy "$FUNCTION" --gen2 --quiet \
  --project "$PROJECT" --region "$REGION" \
  --runtime python312 --source "$HERE" --entry-point run \
  --trigger-http --no-allow-unauthenticated \
  --service-account "$RUNTIME_SA" \
  --timeout 3600s --memory 512Mi --max-instances 2 --concurrency 1 \
  --set-env-vars "GCP_PROJECT=${PROJECT},BQ_DATASET=${DATASET},SECRET_ID=${SECRET}"
URL="$(gcloud functions describe "$FUNCTION" --gen2 --project "$PROJECT" --region "$REGION" --format='value(serviceConfig.uri)')"
echo "Function URL: ${URL}"

# --------------------------------------------------------------------------
step "5/8 Allow ${SCHEDULER_SA} to invoke this function only (roles/run.invoker)"
gcloud functions add-invoker-policy-binding "$FUNCTION" --project "$PROJECT" --region "$REGION" \
  --member "serviceAccount:${SCHEDULER_SA}" --format=none

# --------------------------------------------------------------------------
step "6/8 Cloud Scheduler jobs (${SCHED_TZ})"
upsert_job() {  # $1 name, $2 cron, $3 body, $4 description
  local verb="create" hdr="--headers"
  if gcloud scheduler jobs describe "$1" --project "$PROJECT" --location "$REGION" >/dev/null 2>&1; then
    verb="update"; hdr="--update-headers"
  fi
  gcloud scheduler jobs "$verb" http "$1" --project "$PROJECT" --location "$REGION" \
    --schedule "$2" --time-zone "$SCHED_TZ" --description "$4" \
    --uri "$URL" --http-method POST "$hdr" "Content-Type=application/json" --message-body "$3" \
    --oidc-service-account-email "$SCHEDULER_SA" --oidc-token-audience "$URL" \
    --attempt-deadline 1800s --format=none
  echo "${verb}d: $1  [$2]  $3"
}
upsert_job bigpond-daily       "0 7 * * *" '{"mode":"daily"}'       "Big Pond: podcasts + last 7 days of revenue/downloads"
upsert_job bigpond-daily-retry "0 9 * * *" '{"mode":"daily_retry"}' "Big Pond: retry if yesterday's revenue was missing at 7am (no-op otherwise)"
upsert_job bigpond-weekly      "0 8 * * 0" '{"mode":"weekly"}'      "Big Pond: weekly episode snapshot"

# --------------------------------------------------------------------------
step "7/8 Alerting: email ${ALERT_EMAIL} on function errors / zero-row runs"
TOKEN="$(gcloud auth print-access-token)"
mon() {  # $1 method, $2 path, [$3 json body]
  if [ $# -ge 3 ]; then
    curl -sS --fail-with-body -X "$1" "https://monitoring.googleapis.com/v3/$2" \
      -H "Authorization: Bearer ${TOKEN}" -H "x-goog-user-project: ${PROJECT}" \
      -H "Content-Type: application/json" --data "$3"
  else
    curl -sS --fail-with-body -X "$1" "https://monitoring.googleapis.com/v3/$2" \
      -H "Authorization: Bearer ${TOKEN}" -H "x-goog-user-project: ${PROJECT}"
  fi
}

CHANNEL="$(mon GET "projects/${PROJECT}/notificationChannels?pageSize=1000" | python3 -c '
import json, sys
email = sys.argv[1].lower()
for c in json.load(sys.stdin).get("notificationChannels", []):
    if c.get("type") == "email" and c.get("labels", {}).get("email_address", "").lower() == email:
        print(c["name"]); break
' "$ALERT_EMAIL")"
if [ -z "$CHANNEL" ]; then
  CHANNEL_JSON="$(python3 -c 'import json,sys; print(json.dumps({"type":"email","displayName":"Big Pond alerts: "+sys.argv[1],"labels":{"email_address":sys.argv[1]}}))' "$ALERT_EMAIL")"
  CHANNEL="$(mon POST "projects/${PROJECT}/notificationChannels" "$CHANNEL_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')"
  echo "created notification channel: ${CHANNEL}"
else
  echo "reusing notification channel: ${CHANNEL}"
fi

POLICY_JSON="$(python3 - "$CHANNEL" "$FUNCTION" "$POLICY_NAME" <<'PY'
import json, sys
channel, function, name = sys.argv[1:4]
log_filter = (
    f'(resource.type="cloud_run_revision" AND resource.labels.service_name="{function}" '
    f'AND ((severity>=ERROR AND jsonPayload.component="bigpond") OR httpRequest.status>=500)) '
    f'OR (resource.type="cloud_scheduler_job" AND resource.labels.job_id:"bigpond-" AND severity>=ERROR)'
)
print(json.dumps({
    "displayName": name,
    "combiner": "OR",
    "severity": "ERROR",
    "conditions": [{
        "displayName": "Big Pond function error, zero-row run, or Scheduler failure",
        "conditionMatchedLog": {
            "filter": log_filter,
            "labelExtractors": {
                "mode": "EXTRACT(jsonPayload.mode)",
                "message": "EXTRACT(jsonPayload.message)",
            },
        },
    }],
    "alertStrategy": {"notificationRateLimit": {"period": "300s"}, "autoClose": "604800s"},
    "notificationChannels": [channel],
    "documentation": {
        "mimeType": "text/markdown",
        "content": (
            "The Big Pond -> BigQuery pipeline failed (function error, an endpoint returned zero rows, "
            "yesterday's revenue was still missing at the 9am retry, or a Scheduler job could not call the function).\n\n"
            f"Logs: Cloud Run service `{function}` in us-central1, filter `jsonPayload.component=\"bigpond\"`.\n"
            "Runbook: bigpond/README.md in the data-pipelines repo."
        ),
    },
}))
PY
)"

POLICY="$(mon GET "projects/${PROJECT}/alertPolicies?pageSize=1000" | python3 -c '
import json, sys
for p in json.load(sys.stdin).get("alertPolicies", []):
    if p.get("displayName") == sys.argv[1]:
        print(p["name"]); break
' "$POLICY_NAME")"
if [ -z "$POLICY" ]; then
  POLICY="$(mon POST "projects/${PROJECT}/alertPolicies" "$POLICY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')"
  echo "created alert policy: ${POLICY}"
else
  mon PATCH "${POLICY}" "$POLICY_JSON" >/dev/null
  echo "updated alert policy: ${POLICY}"
fi

# --------------------------------------------------------------------------
step "8/8 Verify"
echo
echo "=================== BIGPOND DEPLOY SUMMARY (send this back) ==================="
echo "deployed_by: ${ACCOUNT}"
gcloud functions describe "$FUNCTION" --gen2 --project "$PROJECT" --region "$REGION" \
  --format='yaml(name,state,environment,updateTime,serviceConfig.uri,serviceConfig.serviceAccountEmail,serviceConfig.timeoutSeconds,serviceConfig.availableMemory,serviceConfig.maxInstanceCount,buildConfig.runtime,buildConfig.entryPoint)'
echo "--- run.invoker on ${FUNCTION}:"
gcloud run services get-iam-policy "$FUNCTION" --project "$PROJECT" --region "$REGION" \
  --flatten='bindings[].members' --filter='bindings.role:roles/run.invoker' --format='value(bindings.members)'
echo "--- secret ${SECRET} accessors:"
gcloud secrets get-iam-policy "$SECRET" --project "$PROJECT" \
  --flatten='bindings[].members' --filter='bindings.role:roles/secretmanager.secretAccessor' --format='value(bindings.members)'
echo "--- scheduler jobs:"
gcloud scheduler jobs list --project "$PROJECT" --location "$REGION" --filter='name~bigpond' \
  --format='table(name.basename(),schedule,timeZone,state,httpTarget.body.decode(base64))'
echo "--- alert: ${POLICY}"
echo "--- channel: ${CHANNEL}"
echo "================================ END SUMMARY ================================="
