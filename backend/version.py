"""Build version shown in the UI and on /health.

The Docker build bakes these in from CI (see .github/workflows/docker-image.yml):
APP_VERSION is the number of the latest merged pull request, APP_COMMIT the
short commit sha. Local runs without them show "dev".
"""
import os

APP_VERSION = os.getenv("APP_VERSION", "").strip() or "dev"
APP_COMMIT = os.getenv("APP_COMMIT", "").strip()


def version_label() -> str:
    """Short text for the corner badge, e.g. "PR #12" or "dev"."""
    return f"PR #{APP_VERSION}" if APP_VERSION.isdigit() else APP_VERSION
