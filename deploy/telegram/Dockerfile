FROM python:3.13-slim

# OPS-1/16: the brief is a standard-library script that talks HTTPS. Nothing from
# the index or the scoring pipeline is copied in, so the image has no dependencies
# to audit and no data to leak.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
# Explicit uid AND gid: the Cloud Storage volume is mounted with these ids
# (deploy.sh passes mount-options=uid=10001;gid=10001). Cloud Run mounts volumes
# as root by default, so a non-root process could not write the health state
# without matching ids.
RUN groupadd --gid 10001 brief \
    && useradd --create-home --uid 10001 --gid 10001 brief

# Keep the repository layout (scripts/…, reports/…): telegram_brief.py resolves
# REPO_ROOT as the parent of its own directory.
COPY scripts/telegram_brief.py /app/scripts/telegram_brief.py
# Optional usage figures; usage_numbers() returns None when the file is absent, and
# the brief simply omits that line.
COPY reports/usage_metrics.json /app/reports/usage_metrics.json

USER brief
ENTRYPOINT ["python", "/app/scripts/telegram_brief.py"]
