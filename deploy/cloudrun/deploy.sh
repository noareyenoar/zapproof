#!/usr/bin/env bash
# Deploy the hosted Zapproof API + remote MCP to Cloud Run.
#
# The owner runs this script. It builds the compact database, builds the image with
# Cloud Build, deploys one Cloud Run service, optionally deploys the static site to
# Firebase Hosting, and adds a Cloud Logging exclusion for request logs.
#
#   bash deploy/cloudrun/deploy.sh
#
# Environment overrides:
#   PROJECT_ID=studio-226725885-31239  REGION=us-central1  SERVICE=zapproof
#   REPO=zapproof                      FIREBASE_SITE=zapproof
#   SKIP_HOSTING=1                     SKIP_LOGGING_EXCLUSION=1
set -euo pipefail

# Git Bash rewrites POSIX-looking command-line arguments into Windows paths before
# the Windows `gcloud` binary sees them. On 2026-11-17 that shipped
# REPINDEX_DB=C:\Program Files\Git\app\data\hosted.db and every database route
# answered 500 while /v1/methodology stayed green. The fix is to never pass that
# path from this script: the image's ENV already points at /app/data/hosted.db.
#
# Do NOT `export MSYS_NO_PATHCONV=1` here. On Git Bash that also stops the gcloud
# launcher from converting its own /c/... install path, so gcloud dies with
# `can't open file 'D:\c\Users\...\gcloud.py'` before the first API call. That was
# the 2026-11-23 deploy failure; path safety now comes from not passing paths.


PROJECT_ID="${PROJECT_ID:-studio-226725885-31239}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-zapproof}"
REPO="${REPO:-zapproof}"
SITE="${FIREBASE_SITE:-zapproof}"
SKIP_HOSTING="${SKIP_HOSTING:-0}"
SKIP_LOGGING_EXCLUSION="${SKIP_LOGGING_EXCLUSION:-0}"
USAGE_SALT_SECRET="${USAGE_SALT_SECRET:-zapproof-usage-salt}"
# OPS-7: a dedicated runtime identity with two least-privilege roles. The default
# compute service account carries Editor on the project; a service that serves one
# read-only API does not need that.
RUNTIME_SA_NAME="${RUNTIME_SA_NAME:-zapproof-runtime}"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

command -v gcloud >/dev/null || { echo "gcloud is required: https://cloud.google.com/sdk/docs/install"; exit 1; }
command -v uv >/dev/null || { echo "uv is required: https://docs.astral.sh/uv/"; exit 1; }

echo "== project=$PROJECT_ID region=$REGION service=$SERVICE"
gcloud config set project "$PROJECT_ID" >/dev/null

echo "== enabling APIs (idempotent)"
gcloud services enable \
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com --project "$PROJECT_ID"

# The image COPYs both databases, so both must exist before the build. A clean
# checkout has neither, and the old `if [ ! -f data/hosted.db ]` check shipped a
# hosted.db from months earlier whenever the file happened to exist (independent
# review OPS-3, OPS-9). Rebuild when the file is missing or older than its input.
if [ ! -f data/hosted.db ] || [ data/repindex.db -nt data/hosted.db ]; then
  if [ ! -f data/repindex.db ]; then
    echo "error: data/repindex.db is missing, so data/hosted.db cannot be built." >&2
    echo "       Ingest the Base evidence first (docs/deploy_local.md), then re-run." >&2
    exit 1
  fi
  echo "== building the compact hosted database"
  uv run python scripts/build_hosted_db.py
fi

if [ ! -f data/solana.db ] || [ tmp/solana/transactions.jsonl -nt data/solana.db ]; then
  if [ ! -f tmp/solana/transactions.jsonl ]; then
    echo "error: tmp/solana/transactions.jsonl is missing, so data/solana.db cannot" >&2
    echo "       be built, and the image build would fail at COPY data/solana.db." >&2
    echo "       Run scripts/solana_sample.py first (see docs/deploy_cloudrun.md)." >&2
    exit 1
  fi
  echo "== building the Solana evidence index"
  uv run python scripts/build_solana_db.py
fi

mkdir -p .deploy
if [ ! -s .deploy/usage_salt ]; then
  uv run python -c 'import secrets; print(secrets.token_hex(32))' > .deploy/usage_salt
  echo "== generated .deploy/usage_salt (keep it: changing it resets caller dedupe)"
fi
USAGE_SALT="$(cat .deploy/usage_salt)"

# N7: the salt is a secret, so it belongs in Secret Manager, not in the Cloud Run
# environment arguments (which are visible in the service description and audit logs).
# The secret and the local file must agree: silently rotating it would break caller
# deduplication for the metrics window, and silently keeping a stale one would hide
# that this checkout is deploying a different salt.
if gcloud secrets describe "$USAGE_SALT_SECRET" --project "$PROJECT_ID" >/dev/null 2>&1; then
  REMOTE_SALT="$(gcloud secrets versions access latest \
    --secret "$USAGE_SALT_SECRET" --project "$PROJECT_ID")"
  if [ "$REMOTE_SALT" != "$USAGE_SALT" ]; then
    echo "error: .deploy/usage_salt does not match secret $USAGE_SALT_SECRET." >&2
    echo "       Keep the secret and put its value back in .deploy/usage_salt; do not" >&2
    echo "       rotate the salt mid-window (it resets caller deduplication)." >&2
    exit 1
  fi
else
  echo "== creating Secret Manager secret $USAGE_SALT_SECRET from .deploy/usage_salt"
  gcloud secrets create "$USAGE_SALT_SECRET" \
    --project "$PROJECT_ID" --replication-policy=automatic \
    --data-file=.deploy/usage_salt >/dev/null
fi

# OPS-7: the runtime identity is a dedicated service account with exactly two roles:
# read this one secret, and write logs. It is created idempotently before the service
# deploy, so a fresh project needs no manual IAM step.
RUNTIME_SA="${RUNTIME_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
echo "== ensuring runtime service account $RUNTIME_SA"
if ! gcloud iam service-accounts describe "$RUNTIME_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$RUNTIME_SA_NAME" \
    --project "$PROJECT_ID" --display-name="Zapproof Cloud Run runtime" >/dev/null
fi
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$RUNTIME_SA" \
  --role="roles/logging.logWriter" >/dev/null
gcloud secrets add-iam-policy-binding "$USAGE_SALT_SECRET" \
  --project "$PROJECT_ID" \
  --member="serviceAccount:$RUNTIME_SA" \
  --role="roles/secretmanager.secretAccessor" >/dev/null

# The default compute service account keeps the secret binding it was given before
# 2026-12-02. It is no longer used by the service; revoke it when convenient:
#   gcloud secrets remove-iam-policy-binding zapproof-usage-salt \
#     --project "$PROJECT_ID" \
#     --member="serviceAccount:$(gcloud projects describe "$PROJECT_ID" \
#       --format='value(projectNumber)')-compute@developer.gserviceaccount.com" \
#     --role="roles/secretmanager.secretAccessor"
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"

# Glama verifies connector ownership by reading /.well-known/glama.json on the
# connector's own origin. The token is account-bound, generated in Glama's claim
# panel, and kept in .deploy/ (gitignored) so no deploy argument carries a raw path
# and no repository copy carries the token. Unset means the route 404s.
GLAMA_CLAIM_ENV=""
if [ -s .deploy/glama_claim_token ]; then
  GLAMA_CLAIM_ENV="@GLAMA_CLAIM_TOKEN=$(tr -d '[:space:]' < .deploy/glama_claim_token)"
  echo "== serving .deploy/glama_claim_token at /.well-known/glama.json"
fi

if ! gcloud artifacts repositories describe "$REPO" \
  --location "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "== creating Artifact Registry repository $REPO"
  gcloud artifacts repositories create "$REPO" \
    --repository-format=docker --location="$REGION" --project "$PROJECT_ID" \
    --description="Zapproof hosted containers"
fi

# OPS-10: every deploy adds an image, and Artifact Registry bills storage by the
# gigabyte-month. Keep the ten most recent versions per package and drop untagged
# layers after 90 days. Idempotent; a failure is reported but does not block the
# deploy, because a stale image costs cents while a blocked release costs the day.
if ! gcloud artifacts repositories set-cleanup-policies "$REPO" \
  --location "$REGION" --project "$PROJECT_ID" \
  --policy deploy/cloudrun/artifact-cleanup.json >/dev/null; then
  echo "warning: could not set the Artifact Registry cleanup policy; set it in the console" >&2
fi

TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)"
# A tag that names a commit while the image contains that commit's uncommitted edits
# is a false identity: two builds of the same tag can differ (independent review
# OPS-11). Untracked files are not copied by the image build, so only tracked changes
# matter here.
if ! git diff --quiet 2>/dev/null || ! git diff --cached --quiet 2>/dev/null; then
  TAG="$TAG-dirty"
  echo "warning: image is built from a tree with uncommitted tracked changes ($TAG)"
fi
IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$REPO/$SERVICE:$TAG"

echo "== building $IMAGE"
gcloud builds submit --project "$PROJECT_ID" \
  --config deploy/cloudrun/cloudbuild.yaml \
  --substitutions="_REGION=$REGION,_REPO=$REPO,_IMAGE=$SERVICE,_TAG=$TAG" .

PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
RUN_HOST="$SERVICE-$PROJECT_NUMBER.$REGION.run.app"
# Precondition for the service: ZAPPROOF_PUBLIC_URL is authoritative for every
# permalink and for the x402 challenge origin, because K_SERVICE makes the app refuse
# to start without it (independent review R1-F2). The composed host below is replaced
# with the real status.url immediately after the first deploy. Never set
# ZAPPROOF_ALLOW_HOST_FALLBACK here: it would let a caller choose the named host.
PUBLIC_URL="https://$RUN_HOST"

echo "== deploying Cloud Run service $SERVICE"
gcloud run deploy "$SERVICE" \
  --project "$PROJECT_ID" --region "$REGION" --platform managed \
  --image "$IMAGE" --allow-unauthenticated --service-account "$RUNTIME_SA" \
  --memory 1Gi --cpu 1 --concurrency 20 \
  --min-instances 0 --max-instances 3 --timeout 60 \
  --set-env-vars "^@^ZAPPROOF_PUBLIC_URL=$PUBLIC_URL@ZAPPROOF_MCP_ALLOWED_HOSTS=$RUN_HOST@ZAPPROOF_TRUST_PROXY=1@ZAPPROOF_MCP_STATELESS=1@ZAPPROOF_MCP_JSON_RESPONSE=1@USAGE_METRICS=1@USAGE_SINK=stdout$GLAMA_CLAIM_ENV" \
  --set-secrets "USAGE_SALT=$USAGE_SALT_SECRET:latest"
# REPINDEX_DB is deliberately absent: the image's ENV already points at
# /app/data/hosted.db, and keeping the path out of the gcloud arguments means no
# shell can rewrite it (see MSYS_NO_PATHCONV above).

# Read the URL Google actually assigned instead of trusting the composed name.
URL="$(gcloud run services describe "$SERVICE" \
  --project "$PROJECT_ID" --region "$REGION" --format='value(status.url)')"
RUN_HOST="${URL#https://}"
gcloud run services update "$SERVICE" \
  --project "$PROJECT_ID" --region "$REGION" \
  --update-env-vars "ZAPPROOF_PUBLIC_URL=$URL,ZAPPROOF_MCP_ALLOWED_HOSTS=$RUN_HOST" >/dev/null

# A deploy is not done because Cloud Run says the revision is ready: on 2026-11-17
# every route was up while /v1/health and /v1/score answered 500 (independent review
# OPS-2). The script fails here, before hosting/logging work, when the service is not
# actually answering.
echo "== smoke-checking $URL"
uv run python scripts/smoke_hosted.py --base-url "$URL"

if [ "$SKIP_LOGGING_EXCLUSION" != "1" ]; then
  echo "== excluding Cloud Run request logs (they contain caller paths and addresses)"
  if gcloud logging sinks describe _Default --project "$PROJECT_ID" \
    --format='value(exclusions.name)' 2>/dev/null | grep -qw "zapproof-request-logs"; then
    echo "   exclusion already present"
  else
    # This is a privacy control, not an optimisation: without it Cloud Logging keeps
    # caller paths for the retention window. The old `|| echo` hid a failed update
    # (independent review OPS-8), so the deploy now fails loudly instead.
    gcloud logging sinks update _Default --project "$PROJECT_ID" \
      --add-exclusion='name=zapproof-request-logs,filter=LOG_ID("run.googleapis.com/requests")' \
      || { echo "error: could not add the request-log exclusion; caller paths will be" >&2
           echo "       retained in Cloud Logging until it is added. See docs/deploy_cloudrun.md." >&2
           exit 1; }
  fi
fi

if [ "$SKIP_HOSTING" != "1" ] && [ -n "$SITE" ]; then
  if command -v firebase >/dev/null; then
    echo "== rendering and deploying the static site to Firebase Hosting ($SITE)"
    uv run python scripts/render_site.py \
      --base-url "https://$SITE.web.app" --api-url "$URL" --out public
    if ! firebase deploy --only "hosting:$SITE" --project "$PROJECT_ID"; then
      # A new Firebase project has only its default site; a named site must be created
      # once before the first deploy.
      echo "== hosting site $SITE not found; creating it once and retrying"
      firebase hosting:sites:create "$SITE" --project "$PROJECT_ID" || true
      firebase deploy --only "hosting:$SITE" --project "$PROJECT_ID"
    fi
  else
    echo "== firebase CLI not found; skipped the static site (npm i -g firebase-tools)"
  fi
fi

echo
echo "== done"
echo "API:   $URL"
echo "MCP:   $URL/mcp"
echo "Skill: $URL/skill.md"
if [ "$SKIP_HOSTING" != "1" ] && [ -n "$SITE" ] && command -v firebase >/dev/null; then
  echo "Site:  https://$SITE.web.app"
fi
echo
echo "Verify:"
echo "  curl -s $URL/v1/health"
echo "  curl -s $URL/skill.md | head"
echo "  curl -s -o /dev/null -w '%{http_code}\\n' -X POST $URL/mcp \\"
echo "    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \\"
echo "    -d '{\"jsonrpc\":\"2.0\",\"method\":\"initialize\",\"id\":1,\"params\":{\"protocolVersion\":\"2025-06-18\",\"capabilities\":{},\"clientInfo\":{\"name\":\"deploy-check\",\"version\":\"0\"}}}'"
