#!/usr/bin/env bash
# OPS-10: a Cloud Billing budget, a Pub/Sub topic, and a guard that detaches the
# project from billing at 2x the budget.
#
#   bash deploy/budget/deploy.sh             # deploy, keep the current enforcement state,
#                                            # and publish a safe synthetic dry-run message
#   ENFORCE=1 bash deploy/budget/deploy.sh   # after checking the dry-run log, arm the guard
#   ENFORCE=0 bash deploy/budget/deploy.sh   # disarm the guard (billing stays linked)
#
# The guard is deployed with whatever BILLING_GUARD_ENFORCE value it already has;
# a fresh service has none, and the guard treats that as 0 (dry-run). Only the
# explicit ENFORCE=1 step writes 1. A synthetic message carries the attribute
# origin=dry-run and can never unlink billing, even while the guard is armed.
#
# If a budget already covers this project it is adopted, not duplicated; its
# existing notification channels are preserved. A budget that covers other
# projects too is reported but not adopted: a 2x crossing caused by another
# project must not detach this one. In that case a project-scoped budget is
# created for the guard.
#
# The owner needs permission to grant project IAM (Owner or IAM Admin) for the
# guard's roles/billing.projectManager binding on the project.
#
# Recovery after a real unlink:
#   gcloud billing projects link "$PROJECT_ID" --billing-account "$BILLING_ACCOUNT_ID"
#   ENFORCE=0 bash deploy/budget/deploy.sh
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-studio-226725885-31239}"
REGION="${REGION:-us-central1}"
REPO="${REPO:-zapproof}"
BILLING_ACCOUNT_ID="${BILLING_ACCOUNT_ID:-016658-F73DE9-F619D3}"
BUDGET_DISPLAY_NAME="${BUDGET_DISPLAY_NAME:-zapproof-monthly}"
BUDGET_AMOUNT="${BUDGET_AMOUNT:-40THB}"
TOPIC_NAME="${TOPIC_NAME:-zapproof-budget-alerts}"
GUARD_SERVICE="${GUARD_SERVICE:-zapproof-budget-guard}"
GUARD_SA_NAME="${GUARD_SA_NAME:-zapproof-budget-guard}"
SUBSCRIPTION_NAME="${SUBSCRIPTION_NAME:-zapproof-budget-guard-push}"
ENFORCE="${ENFORCE:-keep}"
MULTIPLIER=2

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

command -v gcloud >/dev/null || { echo "gcloud is required: https://cloud.google.com/sdk/docs/install"; exit 1; }
PYTHON_BIN="$(command -v python3 || command -v python || true)"
[ -n "$PYTHON_BIN" ] || { echo "python3 or python is required to read budget JSON"; exit 1; }

echo "== project=$PROJECT_ID region=$REGION billing-account=$BILLING_ACCOUNT_ID"
gcloud config set project "$PROJECT_ID" >/dev/null

echo "== enabling APIs (idempotent)"
gcloud services enable \
  billingbudgets.googleapis.com cloudbilling.googleapis.com pubsub.googleapis.com \
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  --project "$PROJECT_ID" >/dev/null

PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"

# --------------------------------------------------------------------------- #
# find an existing budget for this project; adopt only an exact single-project
# scope, otherwise create one. Never guess that "no budgets" when the list call
# failed — a transient API error must not create a duplicate budget.
# --------------------------------------------------------------------------- #

echo "== listing existing budgets on the billing account"
# Right after billingbudgets.googleapis.com is enabled, the first list call can
# return success with empty output while the API propagates. An empty body is
# not "no budgets": retry before parsing, and refuse to create on a persistent
# empty answer for the same reason the error path below refuses.
budgets_json=""
for attempt in 1 2 3 4 5; do
  if budgets_json="$(gcloud billing budgets list \
        --billing-account "$BILLING_ACCOUNT_ID" --format=json)" \
     && [ -n "$budgets_json" ]; then
    break
  fi
  echo "   budget list returned nothing (attempt $attempt); waiting 10s"
  sleep 10
done
if [ -z "$budgets_json" ]; then
  echo "error: could not list budgets; refusing to create a budget because an" >&2
  echo "       existing one might be missed. Re-run once the API answers." >&2
  exit 1
fi

BUDGETS_JSON="$budgets_json" "$PYTHON_BIN" - "$PROJECT_NUMBER" <<'PY'
"""Report every budget mentioning this project."""
import json
import os
import sys

number = sys.argv[1]
budgets = json.loads(os.environ["BUDGETS_JSON"]) or []
for budget in budgets:
    projects = budget.get("budgetFilter", {}).get("projects", [])
    if not any(str(p).endswith(number) for p in projects):
        continue
    print(
        f"   found: {budget.get('displayName')!r} "
        f"({budget.get('name')}) projects={projects}"
    )
PY
adopted="$(BUDGETS_JSON="$budgets_json" "$PYTHON_BIN" - "$PROJECT_NUMBER" <<'PY'
import json
import os
import sys

number = sys.argv[1]
budgets = json.loads(os.environ["BUDGETS_JSON"]) or []
for budget in budgets:
    projects = budget.get("budgetFilter", {}).get("projects", [])
    if len(projects) == 1 and str(projects[0]).endswith(number):
        topic = (budget.get("notificationsRule") or {}).get("pubsubTopic", "")
        channels = ",".join(
            (budget.get("notificationsRule") or {}).get(
                "monitoringNotificationChannels", []
            )
        )
        percents = ",".join(
            str(rule.get("thresholdPercent"))
            for rule in budget.get("thresholdRules", [])
        )
        # Unit separator, not tab: bash `read` collapses runs of IFS whitespace,
        # so an empty topic would shift every later field left by one.
        print("\x1f".join([
            budget["name"], budget.get("displayName", ""), topic, percents, channels
        ]))
        break
PY
)"

BUDGET_REF=""
BUDGET_DISPLAY=""
EXISTING_TOPIC=""
PERCENTS=""
EXISTING_CHANNELS=""
if [ -n "$adopted" ]; then
  IFS=$'\x1f' read -r BUDGET_REF BUDGET_DISPLAY EXISTING_TOPIC PERCENTS EXISTING_CHANNELS <<< "$adopted"
  echo "== adopting budget $BUDGET_REF ($BUDGET_DISPLAY)"
else
  echo "== no single-project budget found; creating one for this project"
  BUDGET_DISPLAY="$BUDGET_DISPLAY_NAME"
fi

# --------------------------------------------------------------------------- #
# topic
# --------------------------------------------------------------------------- #

TOPIC_REF=""
if [ -n "$EXISTING_TOPIC" ]; then
  TOPIC_REF="$EXISTING_TOPIC"
  TOPIC_NAME="${TOPIC_REF##*/}"
  echo "== existing budget already notifies topic $TOPIC_REF; reusing it"
else
  TOPIC_REF="projects/$PROJECT_ID/topics/$TOPIC_NAME"
fi

if ! gcloud pubsub topics describe "$TOPIC_NAME" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "== creating Pub/Sub topic $TOPIC_NAME"
  gcloud pubsub topics create "$TOPIC_NAME" --project "$PROJECT_ID" >/dev/null
fi

if [ -n "$BUDGET_REF" ]; then
  update_args=(--billing-account "$BILLING_ACCOUNT_ID")
  # The owner's decision on 2026-12-02 fixes the guardrail at BUDGET_AMOUNT
  # (40 THB) and the guard detaches billing at 2x it (80 THB). An adopted
  # budget with a different amount would silently move that line -- the
  # pre-existing Firebase budget was 1,000 THB -- so enforce the chosen amount
  # here instead of inheriting whatever the console had.
  update_args+=("--budget-amount" "$BUDGET_AMOUNT")
  if [ -z "$EXISTING_TOPIC" ]; then
    update_args+=("--notifications-rule-pubsub-topic=$TOPIC_REF")
  fi
  if [ -n "$EXISTING_CHANNELS" ]; then
    # Preserve any email/monitoring channels the owner already had; the update
    # mask replaces the whole notifications rule when a subfield is set.
    update_args+=("--notifications-rule-monitoring-notification-channels=$EXISTING_CHANNELS")
  fi
  case ",$PERCENTS," in
    *,2,*|*,2.0,*) ;;
    *) update_args+=("--add-threshold-rule=percent=2.0") ;;
  esac
  if [ "${#update_args[@]}" -gt 1 ]; then
    echo "== updating adopted budget (2x threshold and/or alert topic)"
    gcloud billing budgets update "$BUDGET_REF" "${update_args[@]}" >/dev/null
  fi
else
  echo "== creating budget $BUDGET_DISPLAY ($BUDGET_AMOUNT, 50/90/100/200%)"
  gcloud billing budgets create \
    --billing-account "$BILLING_ACCOUNT_ID" \
    --display-name "$BUDGET_DISPLAY" \
    --budget-amount "$BUDGET_AMOUNT" \
    --filter-projects "projects/$PROJECT_NUMBER" \
    --threshold-rule=percent=0.5 \
    --threshold-rule=percent=0.9 \
    --threshold-rule=percent=1.0 \
    --threshold-rule=percent=2.0 \
    --notifications-rule-pubsub-topic "$TOPIC_REF" >/dev/null
fi

# The Budget API grants billing-budget-alert@system.gserviceaccount.com the
# Publisher role on the topic when a budget is created or updated with it. The
# synthetic message later proves the guard works, but it is published by this
# script, not by Cloud Billing, so it cannot prove this binding exists. Check it
# and warn; a missing binding means real budget notifications never arrive.
if policy="$(gcloud pubsub topics get-iam-policy "$TOPIC_NAME" \
      --project "$PROJECT_ID" --format=json 2>/dev/null)"; then
  if ! printf '%s' "$policy" | grep -q "billing-budget-alert@system.gserviceaccount.com"; then
    echo "warning: the topic does not show billing-budget-alert@system.gserviceaccount.com" >&2
    echo "         as a publisher. Cloud Billing grants it when the budget is saved;" >&2
    echo "         if real notifications never arrive, grant it in the console or:" >&2
    echo "  gcloud pubsub topics add-iam-policy-binding $TOPIC_NAME \\" >&2
    echo "    --member=serviceAccount:billing-budget-alert@system.gserviceaccount.com \\" >&2
    echo "    --role=roles/pubsub.publisher --project $PROJECT_ID" >&2
  fi
fi

# --------------------------------------------------------------------------- #
# guard service
# --------------------------------------------------------------------------- #

GUARD_SA="${GUARD_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
if ! gcloud iam service-accounts describe "$GUARD_SA" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "== creating service account $GUARD_SA"
  gcloud iam service-accounts create "$GUARD_SA_NAME" --project "$PROJECT_ID" \
    --display-name="Zapproof budget guard" >/dev/null
fi

# Project Billing Manager is a PROJECT-level role: it carries
# resourcemanager.projects.createBillingAssignment/deleteBillingAssignment,
# which is what updateBillingInfo needs to detach this project. Binding it on
# the billing account is rejected with INVALID_ARGUMENT.
echo "== granting roles/billing.projectManager on the project"
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$GUARD_SA" \
  --role="roles/billing.projectManager" >/dev/null

if ! gcloud artifacts repositories describe "$REPO" \
  --location "$REGION" --project "$PROJECT_ID" >/dev/null 2>&1; then
  gcloud artifacts repositories create "$REPO" \
    --repository-format=docker --location="$REGION" --project "$PROJECT_ID" \
    --description="Zapproof hosted containers" >/dev/null
fi

TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)"
if ! git diff --quiet 2>/dev/null || ! git diff --cached --quiet 2>/dev/null; then
  TAG="$TAG-dirty"
fi

echo "== building budget-guard:$TAG"
gcloud builds submit --project "$PROJECT_ID" \
  --config deploy/budget/cloudbuild.yaml \
  --substitutions="_REGION=$REGION,_REPO=$REPO,_TAG=$TAG" . >/dev/null

echo "== deploying $GUARD_SERVICE (private)"
gcloud run deploy "$GUARD_SERVICE" \
  --project "$PROJECT_ID" --region "$REGION" --platform managed \
  --image "$REGION-docker.pkg.dev/$PROJECT_ID/$REPO/budget-guard:$TAG" \
  --no-allow-unauthenticated \
  --service-account "$GUARD_SA" \
  --memory 256Mi --cpu 1 --concurrency 20 \
  --min-instances 0 --max-instances 1 --timeout 30 \
  --update-env-vars "BILLING_GUARD_PROJECT=$PROJECT_ID,BILLING_GUARD_BUDGET_NAME=$BUDGET_DISPLAY,BILLING_GUARD_MULTIPLIER=$MULTIPLIER" >/dev/null

GUARD_URL="$(gcloud run services describe "$GUARD_SERVICE" \
  --project "$PROJECT_ID" --region "$REGION" --format='value(status.url)')"
echo "== guard URL: $GUARD_URL"

gcloud run services add-iam-policy-binding "$GUARD_SERVICE" \
  --project "$PROJECT_ID" --region "$REGION" \
  --member="serviceAccount:$GUARD_SA" --role="roles/run.invoker" >/dev/null

# Pub/Sub must be allowed to mint the OIDC token for the push identity.
PUBSUB_AGENT="service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com"
# Enabling the Pub/Sub API does not create its service agent; the push OIDC
# token cannot be minted, and this binding fails with "does not exist", until
# the agent is generated. generateServiceIdentity is idempotent. A describe on
# the Google-managed account is denied, so do not gate this on one.
echo "== ensuring the Pub/Sub service agent exists"
curl -sS -X POST \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" -d '' \
  "https://serviceusage.googleapis.com/v1beta1/projects/${PROJECT_ID}/services/pubsub.googleapis.com:generateServiceIdentity" >/dev/null

gcloud iam service-accounts add-iam-policy-binding "$GUARD_SA" \
  --project "$PROJECT_ID" \
  --member="serviceAccount:$PUBSUB_AGENT" \
  --role="roles/iam.serviceAccountTokenCreator" >/dev/null

if gcloud pubsub subscriptions describe "$SUBSCRIPTION_NAME" --project "$PROJECT_ID" >/dev/null 2>&1; then
  echo "== updating push subscription $SUBSCRIPTION_NAME"
  gcloud pubsub subscriptions update "$SUBSCRIPTION_NAME" --project "$PROJECT_ID" \
    --push-endpoint "$GUARD_URL" \
    --push-auth-service-account "$GUARD_SA" >/dev/null
else
  echo "== creating push subscription $SUBSCRIPTION_NAME"
  gcloud pubsub subscriptions create "$SUBSCRIPTION_NAME" --project "$PROJECT_ID" \
    --topic "$TOPIC_NAME" \
    --push-endpoint "$GUARD_URL" \
    --push-auth-service-account "$GUARD_SA" \
    --ack-deadline 60 >/dev/null
fi

# --------------------------------------------------------------------------- #
# enforcement state
# --------------------------------------------------------------------------- #

case "$ENFORCE" in
  keep)
    echo "== leaving BILLING_GUARD_ENFORCE unchanged (a fresh service defaults to 0)"
    ;;
  0|1)
    echo "== setting BILLING_GUARD_ENFORCE=$ENFORCE"
    gcloud run services update "$GUARD_SERVICE" \
      --project "$PROJECT_ID" --region "$REGION" \
      --update-env-vars "BILLING_GUARD_ENFORCE=$ENFORCE" >/dev/null
    ;;
  *)
    echo "error: ENFORCE must be keep, 0 or 1 (got '$ENFORCE')" >&2
    exit 1
    ;;
esac

# --------------------------------------------------------------------------- #
# safe synthetic test: origin=dry-run can never unlink
# --------------------------------------------------------------------------- #

echo "== publishing a synthetic dry-run notification (2.5x the budget)"
gcloud pubsub topics publish "$TOPIC_NAME" --project "$PROJECT_ID" \
  --attribute="origin=dry-run" \
  --message="{\"budgetDisplayName\": \"$BUDGET_DISPLAY\", \"costAmount\": 100, \"budgetAmount\": 40, \"alertThresholdExceeded\": 2.0}" >/dev/null

echo
echo "== done"
echo "Budget:"
gcloud billing budgets list --billing-account "$BILLING_ACCOUNT_ID" \
  --format="table(displayName,amount.specifiedAmount.units,thresholdRules.list())" | head -20
echo
echo "Check the guard saw the synthetic message (expect WOULD UNLINK):"
echo "  gcloud logging read 'resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"$GUARD_SERVICE\"' \\"
echo "    --project $PROJECT_ID --limit 10 --freshness=10m --format='value(textPayload)'"
echo
echo "Arm it only after that log line is present:"
echo "  ENFORCE=1 bash deploy/budget/deploy.sh"
echo "Disarm at any time:"
echo "  ENFORCE=0 bash deploy/budget/deploy.sh"
echo
echo "Costs may take a few minutes to appear; a real notification exists only when a"
echo "threshold (50/90/100/200%) is crossed."
echo
echo "Recovery after a real unlink:"
echo "  gcloud billing projects link $PROJECT_ID --billing-account $BILLING_ACCOUNT_ID"
echo "  ENFORCE=0 bash deploy/budget/deploy.sh"
