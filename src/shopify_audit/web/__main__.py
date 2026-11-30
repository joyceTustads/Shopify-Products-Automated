"""Local run: `python -m shopify_audit.web` (reads a git-ignored .env, serves http://127.0.0.1:8000).

For http://localhost set SESSION_HTTPS_ONLY=false, and add http://127.0.0.1:8000/auth/callback as an
authorized redirect URI of your Google OAuth client.
"""

from __future__ import annotations

import os

import uvicorn

from ..tokens import load_env_file


def main() -> None:
    load_env_file(".env")
    uvicorn.run("shopify_audit.web.app:create_app", factory=True, host="127.0.0.1",
                port=int(os.environ.get("PORT", "8000")), proxy_headers=True)


if __name__ == "__main__":
    main()
