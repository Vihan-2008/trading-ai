# Pinned by digest so every build uses the same base image. Refresh deliberately, with a new digest.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_CONFIG_PATH=/app/config/app.yaml \
    RISK_LIMITS_PATH=/app/config/risk_limits.yaml \
    SHADOW_LIMITS_PATH=/app/config/shadow_risk_limits.yaml \
    FEE_SCHEDULES_PATH=/app/config/fee_schedules.yaml \
    FORECAST_POLICY_PATH=/app/config/forecast_policy.json \
    TRADING_MODE=paper

WORKDIR /app
COPY requirements.lock ./
COPY pyproject.toml README.md ./
COPY src ./src
# Upgrade zlib1g to the patched Debian release (CVE-2026-76844, CVE-2026-85091).
RUN apt-get update && apt-get install -y --only-upgrade zlib1g && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -r requirements.lock \
    && pip install --no-cache-dir --no-deps . && useradd --create-home --uid 10001 trader \
    && mkdir -p /app/data && chown trader:trader /app/data
USER trader

# config/ is mounted read-only at runtime (see docker-compose.yml)
CMD ["sh", "-c", "trading-ai db-init && trading-ai run"]
