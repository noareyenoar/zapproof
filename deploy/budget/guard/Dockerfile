FROM python:3.13-slim

# OPS-10: a standard-library HTTP handler with one job — detach billing at 2x the
# budget. No dependencies, no data, no shell. The Cloud Run service is private and
# reachable only by the Pub/Sub push subscription's OIDC identity.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
RUN useradd --create-home --uid 10002 guard

COPY deploy/budget/guard/main.py /app/main.py

USER guard
CMD ["python", "/app/main.py"]
