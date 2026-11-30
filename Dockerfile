# The team web app (src/shopify_audit/web). Secrets come only from environment variables at run time.
# Python 3.14: the version the test suite runs on.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# opencv-python-headless needs GLib at run time (package name differs between Debian releases)
RUN apt-get update \
 && (apt-get install -y --no-install-recommends libglib2.0-0t64 || apt-get install -y --no-install-recommends libglib2.0-0) \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY pyproject.toml README.md ./
COPY src ./src
# rules templates (config/rules/*.json) and the banned-words seed file; no secrets live in config/
COPY config ./config
RUN pip install --no-deps .

RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown app:app /data
USER app

ENV APP_CONFIG_DIR=/app/config \
    DATABASE_URL=sqlite:////data/app.db \
    PORT=8000
EXPOSE 8000

# One worker: the daily scheduler runs inside the app process.
# --proxy-headers: behind Render's proxy, so the Google callback URL is built with https.
CMD ["sh", "-c", "exec uvicorn --factory shopify_audit.web.app:create_app --host 0.0.0.0 --port \"$PORT\" --workers 1 --proxy-headers --forwarded-allow-ips='*'"]
