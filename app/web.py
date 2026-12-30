"""Files the browser keeps, so a second page needs only its own few kilobytes."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

from starlette.staticfiles import StaticFiles

STATIC = Path(__file__).parent / "static"


@lru_cache
def asset(name: str) -> str:
    """The address of a file. It changes when the file does, so old copies are never used."""
    return "/static/%s?v=%s" % (name, hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:10])


class SmallFiles(StaticFiles):
    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        if scope["query_string"].startswith(b"v=") or str(full_path).endswith(".woff2"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response
