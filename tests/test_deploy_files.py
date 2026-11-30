"""Deployment files: no secrets in git or the image, one instance and one worker (the scheduler lives in the app)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRETS = ["APP_ENCRYPTION_KEY", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "ADMIN_EMAILS"]


def test_render_yaml_never_holds_secret_values():
    text = (ROOT / "render.yaml").read_text(encoding="utf-8")
    for name in SECRETS:
        block = text.split(f"- key: {name}", 1)[1].split("- key:", 1)[0]
        assert "sync: false" in block and "value:" not in block, name
    assert "generateValue: true" in text.split("- key: SESSION_SECRET", 1)[1].split("- key:", 1)[0]
    assert "numInstances: 1" in text and "healthCheckPath: /healthz" in text
    assert not re.search(r"shp[a-z]{2}_|AIza|BEGIN .*PRIVATE KEY", text)


def test_dockerfile_runs_one_worker_as_non_root():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--workers 1" in text and "--factory shopify_audit.web.app:create_app" in text
    assert "USER app" in text and "--proxy-headers" in text
    assert "COPY .env" not in text


def test_secrets_and_data_stay_out_of_git_and_the_image():
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").split()
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    for pattern in (".env", "data/", "*.db", "reports/"):
        assert pattern in gitignore and pattern in dockerignore, pattern
