from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

VERSION = "0.1.0"

DEFAULT_DB_PATH = "var/lab.db"


@dataclass(frozen=True)
class Settings:
    # A PostgreSQL URL, or the path of a SQLite file.
    database: Path | str
    git_sha: str
    # Where refunds are sent. Empty means this server only has demo stores.
    provider_url: str = ""
    store_name: str = "My store"
    store_email: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        """DATABASE_URL wins. Without it the app uses one SQLite file."""
        url = os.environ.get("DATABASE_URL", "").strip()
        return cls(
            database=url or Path(os.environ.get("LAB_DB_PATH", DEFAULT_DB_PATH)),
            git_sha=resolve_source_commit(),
            provider_url=os.environ.get("PROVIDER_URL", "").strip(),
            store_name=os.environ.get("STORE_NAME", "").strip() or cls.store_name,
            store_email=os.environ.get("STORE_EMAIL", "").strip(),
        )


def resolve_source_commit() -> str:
    """Identify the running source commit.

    LAB_GIT_SHA is baked at image build time for hosts that do not tell us. Render
    injects RENDER_GIT_COMMIT for the commit it deployed. An empty or placeholder
    value falls through so an image default never masks the platform value.
    """
    for key in ("LAB_GIT_SHA", "RENDER_GIT_COMMIT"):
        value = os.environ.get(key, "").strip()
        if value and value.lower() != "unknown":
            return value
    return _git_sha_fallback()


def _git_sha_fallback() -> str:
    """Best-effort SHA for local runs.

    The container image bakes LAB_GIT_SHA at build time, so a missing git binary
    inside the image is expected and reported as "unknown" rather than crashing.
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and sha else "unknown"