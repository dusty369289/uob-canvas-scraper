"""Canvas API client with rate limiting and pagination."""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Iterator
from urllib.parse import urljoin

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

BASE_URL = os.environ["CANVAS_BASE_URL"].rstrip("/")
TOKEN = os.environ["CANVAS_API_TOKEN"]
RATE_LIMIT_SLEEP = 0.2  # ~5 req/s, well under 700/hr soft limit


def slugify(text: str, maxlen: int = 80) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s.-]", "", text)
    text = re.sub(r"[\s_]+", "-", text).strip("-.")
    return text[:maxlen] or "untitled"


# Course-code prefixes UoB Canvas uses (LH/LM, LI, LC, etc.) plus other admin tags
_PREFIX_RE = re.compile(r"^(LH/LM|LH|LM|LI|LC|L&LR|EPS\w*|LH/LI)\s+", re.IGNORECASE)
# Trailing parenthesised module codes like " (35310, 35376, 37205)"
_TRAILING_CODES_RE = re.compile(r"\s*[\(\[][\d,\s]+[\)\]]\s*$")


def clean_course_name(name: str) -> str:
    """Strip UoB course-code prefixes and trailing module-code lists.

    "LH/LM Evolutionary Computation (35310, 35376, 37205)" -> "Evolutionary Computation"
    """
    cleaned = _TRAILING_CODES_RE.sub("", name or "").strip()
    cleaned = _PREFIX_RE.sub("", cleaned).strip()
    return cleaned or name


def course_slug(name: str) -> str:
    """Filesystem-safe folder name derived from a Canvas course name."""
    return slugify(clean_course_name(name))


class CanvasClient:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {TOKEN}"
        self.session.headers["Accept"] = "application/json"

    def _sleep(self) -> None:
        time.sleep(RATE_LIMIT_SLEEP)

    def get(self, path: str, **params) -> dict | list:
        url = path if path.startswith("http") else urljoin(BASE_URL + "/", path.lstrip("/"))
        self._sleep()
        r = self.session.get(url, params=params, timeout=60)
        r.raise_for_status()
        return r.json()

    def paginate(self, path: str, **params) -> Iterator[dict]:
        url = path if path.startswith("http") else urljoin(BASE_URL + "/", path.lstrip("/"))
        params = {"per_page": 100, **params}
        while url:
            self._sleep()
            r = self.session.get(url, params=params, timeout=60)
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                yield from data
            else:
                yield data
                return
            url = r.links.get("next", {}).get("url")
            params = None  # next URL has params baked in

    def download(self, url: str, dest: Path, label: str = "") -> bool:
        """Download a file. Returns True if downloaded, False if skipped (already present)."""
        if dest.exists() and dest.stat().st_size > 0:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._sleep()
        with self.session.get(url, stream=True, timeout=300) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            size_str = f"{total/1024/1024:.1f}MB" if total > 1024 * 1024 else f"{total/1024:.0f}KB" if total else "?"
            sys.stdout.write(f"      [dl] {label or dest.name} ({size_str})\n")
            sys.stdout.flush()
            tmp = dest.with_suffix(dest.suffix + ".part")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        f.write(chunk)
            tmp.replace(dest)
        return True
