#!/usr/bin/env bash
# Deploy the Telegram daily brief and outage watch as Cloud Run Jobs, triggered by
# Cloud Scheduler (OPS-1/16, owner decision 2026-12-02).
#
# Why this exists: the GitHub `schedule:` trigger dropped almost every run and the
# Apps Script trigger never fired once. A Cloud Scheduler job is a managed trigger
# that either runs or reports an error; there is no workflow to be disabled, no
# repository permission to expire and no browser session to be logged out.
#
# The owner creates the two required secrets first; this script refuses to invent
# them. It never prints a secret value.
#
#   bash deploy/telegram/deploy.sh                 # deploy, run nothing
#   RUN_DAILY=1 bash deploy/telegram/deploy.sh     # deploy and send one real brief
#
# Environment overrides:
#   PROJECT_ID=studio-226725885-31239  REGION=us-central1  REPO=zapproof
#   STATE_BUCKET=zapproof-brief-state  JOB_SA_NAME=zapproof-brief
#   SCHEDULER_SA_NAME=zapproof-scheduler
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-studio-226725885-31239}"
REGION="${REGION:-us-central1}"
REPO="${REPO:-zapproof}"
STATE_BUCKET="${STATE_BUCKET:-zapproof-brief-state}"
JOB_SA_NAME="${JOB_SA_NAME:-zapproof-brief}"
SCHEDULER_SA_NAME="${SCHEDULER_SA_NAME:-zapproof-scheduler}"
RUN_DAILY="${RUN_DAILY:-0}"

BOT_SECRET="zapproof-telegram-bot-token"
CHAT_SECRET="zapproof-telegram-chat-id"
GEMINI_SECRET="zapproof-gemini-api-key"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

command -v gcloud >/dev/null || { echo "gcloud is required: https://cloud.google.com/sdk/docs/install"; exit 1; }

echo "== project=$PROJECT_ID region=$REGION bucket=$STATE_BUCKET"
gcloud config set project "$PROJECT_ID" >/dev/null

echo "== enabling APIs (idempotent)"
gcloud services enable \
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com cloudscheduler.googleapis.com storage.googleapis.com \
  --project "$PROJECT_ID" >/dev/null

# --------------------------------------------------------------------------- #
# secrets: the owner creates them, this script only checks they exist
# --------------------------------------------------------------------------- #

missing=0
for secret in "$BOT_SECRET" "$CHAT_SECRET"; do
  if ! gcloud secrets describe "$secret" --project "$PROJECT_ID" >/dev/null 2>&1; then
    echo "error: Secret Manager secret '$secret' is missing." >&2
    missing=1
  fi
done
if [ "$missing" != "0" ]; then
  cat >&2 <<EOF

Create the secrets yourself (never paste a token into this script or a shell
history). Telegram: @BotFather gives the bot token; the chat id is the owner's
chat with the bot.

  gcloud secrets create $BOT_SECRET --project $PROJECT_ID --replication-policy=automatic
  printf 'PASTE_BOT_TOKEN' | gcloud secrets versions add $BOT_SECRET --project $PROJECT_ID --data-file=-

  gcloud secrets create $CHAT_SECRET --project $PROJECT_ID --replication-policy=automatic
  printf 'PASTE_CHAT_ID' | gcloud secrets versions add $CHAT_SECRET --project $PROJECT_ID --data-file=-

Then re-run: bash deploy/telegram/deploy.sh
EOF
  exit 1
fi

SECRET_BINDINGS="TELEGRAM_BOT_TOKEN=${BOT_SECRET}:latest,TELEGRAM_CHAT_ID=${CHAT_SECRET}:latest"
EXTRA_SECRETS=""
if gcloud secrets describe "$GEMINI_SECRET" --project "$PROJECT_ID" >/dev/null 2>&1; then
  SECRET_BINDINGS="$SECRET_BINDINGS,GEMINI_API_KEY=${GEMINI_SECRET}:latest"
  EXTRA_SECRETS=" $GEMINI_SECRET"
  echo "== Gemini key secret found; the brief will ask the model for its summary"
else
  echo "== no $GEMINI_SECRET; the brief will use the deterministic template"
fi

# --------------------------------------------------------------------------- #
# identities and storage
# --------------------------------------------------------------------------- #

JOB_SA="${JOB_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
SCHEDULER_SA="${SCHEDULER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

for sa_name in "$JOB_SA_NAME" "$SCHEDULER_SA_NAME"; do
  sa="${sa_name}@${PROJECT_ID}.iam.gserviceaccount.com"
  if ! gcloud iam service-accounts describe "$sa" --project "$PROJECT_ID" >/dev/null 2>&1; then
    echo "== creating service account $sa"
    gcloud iam service-accounts create "$sa_name" --project "$PROJECT_ID" \
      --display-name="Zapproof ${sa_name}" >/dev/null
  fi
done

for secret in "$BOT_SECRET" "$CHAT_SECRET" $EXTRA_SECRETS; do
  gcloud secrets add-iam-policy-binding "$secret" --project "$PROJECT_ID" \
    --member="serviceAccount:$JOB_SA" \
    --role="roles/secretmanager.secretAccessor" >/dev/null
done

if ! gcloud storage buckets describe "gs://$STATE_BUCKET" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "== creating Cloud Storage bucket gs://$STATE_BUCKET"
  gcloud storage buckets create "gs://$STATE_BUCKET" \
    --project "$PROJECT_ID" --location "$REGION" --uniform-bucket-level-access >/dev/null
fi
# The health job writes one small JSON file; objectAdmin on this bucket only.
gcloud storage buckets add-iam-policy-binding "gs://$STATE_BUCKET" \
  --member="serviceAccount:$JOB_SA" --role="roles/storage.objectAdmin" >/dev/null

if ! gcloud artifacts repositories describe "$REPO" \
  --location "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "== creating Artifact Registry repository $REPO"
  gcloud artifacts repositories create "$REPO" \
    --repository-format=docker --location="$REGION" --project "$PROJECT_ID" \
    --description="Zapproof hosted containers" >/dev/null
fi

# --------------------------------------------------------------------------- #
# image
# --------------------------------------------------------------------------- #

TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)"
if ! git diff --quiet 2>/dev/null || ! git diff --cached --quiet 2>/dev/null; then
  TAG="$TAG-dirty"
  echo "warning: image is built from a tree with uncommitted tracked changes ($TAG)"
fi
IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$REPO/telegram-brief:$TAG"

echo "== building $IMAGE"
gcloud builds submit --project "$PROJECT_ID" \
  --config deploy/telegram/cloudbuild.yaml \
  --substitutions="_REGION=$REGION,_REPO=$REPO,_IMAGE=telegram-brief,_TAG=$TAG" .

# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #

ensure_job() {
  local job="$1" mode="$2"
  local -a common=(
    --project "$PROJECT_ID" --region "$REGION"
    --image "$IMAGE"
    --service-account "$JOB_SA"
    --set-secrets "$SECRET_BINDINGS"
    --set-env-vars "BRIEF_STATE_FILE=/state/health.json"
    --clear-volumes
    # Cloud Run mounts volumes as root; the container runs as brief 10001:10001,
    # so the mount must carry those ids or the health state cannot be written.
    --add-volume "name=state,type=cloud-storage,bucket=$STATE_BUCKET,readonly=false,mount-options=uid=10001;gid=10001"
    --clear-volume-mounts
    --add-volume-mount "volume=state,mount-path=/state"
    --args "$mode"
    --max-retries 1
    --task-timeout 300
    --cpu 1 --memory 512Mi
  )
  if gcloud run jobs describe "$job" --project "$PROJECT_ID" --region "$REGION" >/dev/null 2>&1; then
    echo "== updating Cloud Run Job $job"
    gcloud run jobs update "$job" "${common[@]}" >/dev/null
  else
    echo "== creating Cloud Run Job $job"
    gcloud run jobs create "$job" "${common[@]}" >/dev/null
  fi
  gcloud run jobs add-iam-policy-binding "$job" \
    --project "$PROJECT_ID" --region "$REGION" \
    --member="serviceAccount:$SCHEDULER_SA" --role="roles/run.invoker" >/dev/null
}

ensure_job zapproof-brief-daily daily
ensure_job zapproof-brief-health health

# --------------------------------------------------------------------------- #
# scheduler
# --------------------------------------------------------------------------- #

ensure_schedule() {
  local name="$1" schedule="$2" tz="$3" job="$4"
  local uri="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${job}:run"
  local verb="create"
  if gcloud scheduler jobs describe "$name" --project "$PROJECT_ID" --location "$REGION" >/dev/null 2>&1; then
    verb="update"
  fi
  echo "== $verb Cloud Scheduler job $name ($schedule $tz)"
  gcloud scheduler jobs "$verb" http "$name" \
    --project "$PROJECT_ID" --location "$REGION" \
    --schedule "$schedule" --time-zone "$tz" \
    --uri "$uri" --http-method POST \
    --headers "Content-Type=application/json" \
    --message-body "{}" \
    --oauth-service-account-email "$SCHEDULER_SA" \
    --oauth-token-scope "https://www.googleapis.com/auth/cloud-platform" >/dev/null
}

# :17 every hour keeps the probe off the top-of-hour crowd; the daily brief lands at
# 10:30 Thailand time, after the owner's morning.
ensure_schedule zapproof-brief-health "17 * * * *" "UTC" zapproof-brief-health
ensure_schedule zapproof-brief-daily "30 10 * * *" "Asia/Bangkok" zapproof-brief-daily

if [ "$RUN_DAILY" = "1" ]; then
  echo "== executing zapproof-brief-daily once (a real message will be sent)"
  gcloud run jobs execute zapproof-brief-daily \
    --project "$PROJECT_ID" --region "$REGION" --wait
fi

echo
echo "== done"
echo "Schedules:"
gcloud scheduler jobs list --project "$PROJECT_ID" --location "$REGION" \
  --format="table(name,schedule,timeZone,state)"
echo
echo "Verify:"
echo "  gcloud run jobs execute zapproof-brief-health --project $PROJECT_ID --region $REGION --wait"
echo "  gcloud run jobs execute zapproof-brief-daily  --project $PROJECT_ID --region $REGION --wait"
echo "  gcloud scheduler jobs describe zapproof-brief-daily --project $PROJECT_ID --location $REGION"
echo "Pause everything (no messages until resumed):"
echo "  gcloud scheduler jobs pause zapproof-brief-health  --project $PROJECT_ID --location $REGION"
echo "  gcloud scheduler jobs pause zapproof-brief-daily   --project $PROJECT_ID --location $REGION"
