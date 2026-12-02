# Telegram brief — Cloud Scheduler + Cloud Run Job

The daily brief and the outage watch used to be GitHub Actions on a `schedule:`
trigger. Almost no scheduled run actually fired, and an Apps Script replacement
never fired once. This deployment replaces the trigger with Cloud Scheduler,
which reports whether each run happened, and runs `scripts/telegram_brief.py`
inside a Cloud Run Job.

```
Cloud Scheduler (Asia/Bangkok 10:30, hourly UTC) --OAuth--> Run Admin API :run
        └─> Cloud Run Job zapproof-brief-daily | zapproof-brief-health
                └─> python /app/scripts/telegram_brief.py <mode>
                        ├─ reads the public API/site over HTTPS (read-only)
                        ├─ sends to Telegram with a Secret Manager token
                        └─ health: writes /state/health.json (GCS FUSE mount)
```

The container has no index data, no repository checkout and no git history. The
brief says so explicitly ("อ่านประวัติคอมมิตไม่ได้ในรันไทม์นี้") instead of
claiming there were no commits.

## Cost

Both jobs run for well under a minute, twice a day plus 24 hourly probes. Cloud
Scheduler gives 3 jobs free per billing account; Cloud Run Jobs bill only for
run time; storage is one tiny JSON object. This fits inside the ~40 THB/month
budget guarded by `deploy/budget/`.

## Secrets (the owner creates them; this repository never holds them)

The bot token comes from @BotFather. The chat id is the owner's chat with the
bot. Create both in Secret Manager:

```bash
gcloud secrets create zapproof-telegram-bot-token \
  --project studio-226725885-31239 --replication-policy=automatic
printf 'PASTE_BOT_TOKEN' | gcloud secrets versions add zapproof-telegram-bot-token \
  --project studio-226725885-31239 --data-file=-

gcloud secrets create zapproof-telegram-chat-id \
  --project studio-226725885-31239 --replication-policy=automatic
printf 'PASTE_CHAT_ID' | gcloud secrets versions add zapproof-telegram-chat-id \
  --project studio-226725885-31239 --data-file=-
```

Optional — without it the brief uses the deterministic Thai template:

```bash
gcloud secrets create zapproof-gemini-api-key \
  --project studio-226725885-31239 --replication-policy=automatic
printf 'PASTE_KEY' | gcloud secrets versions add zapproof-gemini-api-key \
  --project studio-226725885-31239 --data-file=-
```

Rotate by adding a new version (`gcloud secrets versions add ... --data-file=-`)
and disabling the old one. `deploy.sh` reads `:latest`, so no redeploy is needed.

## Deploy

```bash
bash deploy/telegram/deploy.sh                # build image, create/update jobs and schedules
RUN_DAILY=1 bash deploy/telegram/deploy.sh    # also send one real brief now
```

`deploy.sh` stops before doing anything if either required secret is missing and
prints the commands above; it never generates a placeholder secret. It creates:

| Resource | Name |
|---|---|
| Cloud Run Job | `zapproof-brief-daily`, `zapproof-brief-health` |
| Cloud Scheduler job | same names; health `17 * * * *` UTC, daily `30 10 * * *` Asia/Bangkok |
| Service account (job) | `zapproof-brief@` — secretAccessor on the three secrets, objectAdmin on the state bucket only |
| Service account (scheduler) | `zapproof-scheduler@` — run.invoker on the two jobs only |
| Cloud Storage bucket | `zapproof-brief-state` (same region), mounted read-write at `/state` |
| Artifact Registry image | `us-central1-docker.pkg.dev/studio-226725885-31239/zapproof/telegram-brief:<sha>` |

The daily job also carries the exact source commit in its image tag; an
uncommitted tree gets a `-dirty` suffix and a warning.

## Run it by hand

```bash
gcloud run jobs execute zapproof-brief-health \
  --project studio-226725885-31239 --region us-central1 --wait
gcloud run jobs execute zapproof-brief-daily \
  --project studio-226725885-31239 --region us-central1 --wait
```

The health job sends nothing while every surface is healthy, so the daily job is
the one that proves Telegram delivery. The health job alerts on the first
failure and repeats at most every 6 hours; when the failure clears it sends a
recovery message. State lives in `gs://zapproof-brief-state/health.json`, so a
new container does not re-alert on the same outage.

## Change the schedule

Cloud Scheduler owns the schedule; editing crontab anywhere else does nothing.

```bash
# 09:00 Thailand time
gcloud scheduler jobs update http zapproof-brief-daily \
  --project studio-226725885-31239 --location us-central1 \
  --schedule "0 9 * * *" --time-zone Asia/Bangkok
```

## Pause, resume, delete

```bash
gcloud scheduler jobs pause  zapproof-brief-health  --location us-central1 --project studio-226725885-31239
gcloud scheduler jobs resume zapproof-brief-health  --location us-central1 --project studio-226725885-31239
gcloud scheduler jobs pause  zapproof-brief-daily   --location us-central1 --project studio-226725885-31239
```

To remove everything: delete the two scheduler jobs, the two Cloud Run Jobs, the
bucket, the two service accounts and the `telegram-brief` image. Removing the
scheduler jobs stops all messages immediately; the jobs send nothing on their own.

## Troubleshooting

- **No message at 10:30** — `gcloud scheduler jobs describe zapproof-brief-daily
  --location us-central1` shows `lastAttemptTime` and a status. If the schedule
  ran, list executions: `gcloud run jobs executions list --job zapproof-brief-daily
  --region us-central1`.
- **Job fails at startup** — the log never contains the token (the script
  redacts configured secrets); check that the secret versions exist and the job
  service account has `secretAccessor`.
- **Health job cannot write state** — the Cloud Run Job must mount the bucket at
  `/state`; redeploy with `deploy.sh`, which sets the volume and
  `BRIEF_STATE_FILE=/state/health.json`.
- **Wrong chat** — update the `zapproof-telegram-chat-id` secret, then run the
  daily job once to verify.
