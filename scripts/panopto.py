"""Panopto API client for folder discovery, session listing, and transcript fetching.

Auth: uses .ASPXAUTH cookie (PANOPTO_ASPXAUTH in .env). Bootstraps the csrfToken cookie
by hitting the List.aspx page once, then uses Panopto's WCF Data.svc endpoints.
"""
from __future__ import annotations

import datetime as _dt
import os
import re
import time
from pathlib import Path
from urllib.parse import unquote

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

PANOPTO_BASE = os.environ.get("PANOPTO_BASE_URL", "https://bham.cloud.panopto.eu").rstrip("/")
PANOPTO_ASPXAUTH = os.environ.get("PANOPTO_ASPXAUTH", "").strip()

_PANOPTO_ID_RE = re.compile(
    r"panopto\.eu/Panopto/Pages/(?:Viewer|Embed)\.aspx\?[^\"'\s]*?id=([0-9a-f-]{36})",
    re.IGNORECASE,
)


def find_session_ids(html: str) -> list[str]:
    return list(dict.fromkeys(_PANOPTO_ID_RE.findall(html)))


def current_academic_year_prefix(today: _dt.date | None = None) -> str:
    """Return the UK academic-year prefix Panopto uses, e.g. '2025/26'."""
    today = today or _dt.date.today()
    start_year = today.year if today.month >= 9 else today.year - 1
    return f"{start_year}/{(start_year + 1) % 100:02d}"


class PanoptoClient:
    def __init__(self) -> None:
        self.s = requests.Session()
        if PANOPTO_ASPXAUTH:
            self.s.cookies.set(".ASPXAUTH", PANOPTO_ASPXAUTH, domain="bham.cloud.panopto.eu")
        self.s.headers["User-Agent"] = "Mozilla/5.0 revision-scraper"
        self._csrf: str | None = None

    def _ensure_csrf(self) -> str:
        if not self._csrf:
            self.s.get(f"{PANOPTO_BASE}/Panopto/Pages/Sessions/List.aspx", timeout=30)
            raw = self.s.cookies.get("csrfToken") or ""
            self._csrf = unquote(raw)
            if not self._csrf:
                raise RuntimeError("Failed to obtain Panopto CSRF token (check .ASPXAUTH cookie)")
        return self._csrf

    def _post_data_svc(self, endpoint: str, body: dict) -> dict:
        csrf = self._ensure_csrf()
        url = f"{PANOPTO_BASE}/Panopto/Services/Data.svc/{endpoint}"
        headers = {"X-CSRF-Token": csrf, "Content-Type": "application/json; charset=UTF-8"}
        r = self.s.post(url, json=body, headers=headers, timeout=60)
        r.raise_for_status()
        return r.json().get("d", {})

    def search_folder(self, query: str) -> list[dict]:
        body = {
            "queryParameters": {
                "query": query,
                "sortColumn": 0,
                "sortAscending": True,
                "maxResults": 50,
                "page": 0,
                "parentFolderId": "00000000-0000-0000-0000-000000000000",
                "permissions": ["View"],
                "includeMyFolder": False,
                "includePersonalFolders": False,
            }
        }
        return self._post_data_svc("GetFolders", body).get("Results", [])

    def find_course_folder(
        self, course_name: str, year_prefix: str | None = None
    ) -> dict | None:
        """Find a Panopto folder whose name contains the (cleaned) course name.

        If year_prefix is None, prefer folders matching the current UK academic year
        (Sep–Aug, e.g. '2025/26') and fall back to whatever match exists.
        """
        keyword = course_name.split()[-1] if " " in course_name else course_name
        results = self.search_folder(keyword)
        candidates = []
        for f in results:
            name = re.sub(r"<[^>]+>", "", f.get("Name") or "")
            if course_name.lower() in name.lower():
                candidates.append({"id": f["ID"], "name": name})
        if not candidates:
            return None
        prefix = year_prefix or current_academic_year_prefix()
        for c in candidates:
            if prefix in c["name"]:
                return c
        return candidates[0]


    def list_folder_sessions(self, folder_id: str) -> list[dict]:
        all_sessions: list[dict] = []
        page = 0
        while True:
            body = {
                "queryParameters": {
                    "query": None,
                    "sortColumn": 1,
                    "sortAscending": False,
                    "maxResults": 250,
                    "page": page,
                    "startDate": None,
                    "endDate": None,
                    "folderID": folder_id,
                    "bookmarked": False,
                    "getFolderData": False,
                    "isSharedWithMe": False,
                    "includePlaylists": False,
                }
            }
            d = self._post_data_svc("GetSessions", body)
            results = d.get("Results", []) or []
            all_sessions.extend(results)
            total = d.get("TotalNumber", len(results))
            if len(all_sessions) >= total or not results:
                break
            page += 1
            time.sleep(0.2)
        return all_sessions

    def session_info(self, session_id: str) -> dict | None:
        url = f"{PANOPTO_BASE}/Panopto/api/v1/sessions/{session_id}"
        r = self.s.get(url, timeout=30)
        if r.status_code != 200:
            return None
        return r.json()

    def fetch_transcript(self, session_id: str, dest_dir: Path) -> tuple[Path | None, str]:
        """Fetch SRT for a session. Tries language=0, then English_USA, then English_GB."""
        dest = dest_dir / f"{session_id}.srt"
        if dest.exists() and dest.stat().st_size > 0:
            return dest, "cached"
        for lang in ("0", "English_USA", "English_GB"):
            url = (
                f"{PANOPTO_BASE}/Panopto/Pages/Transcription/GenerateSRT.ashx"
                f"?id={session_id}&language={lang}"
            )
            try:
                r = self.s.get(url, timeout=60, allow_redirects=False)
            except requests.RequestException as e:
                return None, f"network-error: {e.__class__.__name__}"
            if r.status_code in (301, 302):
                return None, "auth-redirect (cookie expired/missing)"
            if r.status_code in (401, 403):
                return None, f"http {r.status_code} (no access)"
            if r.status_code != 200:
                continue
            body = r.text
            if not body.strip():
                continue
            head = body[:500].lstrip().lower()
            if head.startswith("<!doctype") or head.startswith("<html") or "<head" in head:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(body, encoding="utf-8")
            return dest, f"downloaded (lang={lang})"
        return None, "no captions in any tried language"


# Backwards-compat module-level helper for the legacy scrape flow
_default_client: PanoptoClient | None = None


def _client() -> PanoptoClient:
    global _default_client
    if _default_client is None:
        _default_client = PanoptoClient()
    return _default_client


def fetch_transcript(session_id: str, dest_dir: Path) -> tuple[Path | None, str]:
    return _client().fetch_transcript(session_id, dest_dir)
