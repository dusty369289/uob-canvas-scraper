"""Zoom cloud-recording client: detect Zoom share links (+ passcode) embedded in
Canvas HTML, unlock them with a headless browser, and save the transcript (SRT)
and de-duplicated slide frames (PNG). The original video is NOT kept.

Why a browser: Zoom's recording share page is a JS SPA that gates the passcode
behind client-side validation (+ a possible captcha); the passcode-check API
returns "User not login" for anonymous share links, so plain HTTP/yt-dlp can't
reach the recording. A real browser submits the passcode, after which Zoom's
``/nws/recording/1.0/play/info/{id}`` JSON exposes everything (incl. an inline
``transcriptList`` we turn straight into SRT — no second request, no expiry).

The browser is an EXTERNAL container exposing a CDP websocket (sockpuppetbrowser
/ browserless): ``docker run -d -p127.0.0.1:9933:3000 dgtlmoon/sockpuppetbrowser``.
We connect with Playwright's ``connect_over_cdp`` (no browser download needed).
playwright is imported lazily so the scraper runs fine when no Zoom links exist.

Mirrors panopto.py: (Path|None, status) returns, idempotent file checks,
module-level convenience wrappers.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

try:
    # Reuse the repo's filesystem-safe slug helper. canvas.py reads Canvas env at
    # import time, so this fails when no .env exists (e.g. unit tests before creds);
    # fall back to an identical local copy so this module works standalone.
    from canvas import slugify
except Exception:  # noqa: BLE001 — KeyError from canvas's import-time env read
    def slugify(text: str, maxlen: int = 80) -> str:
        text = (text or "").lower().strip()
        text = re.sub(r"[^\w\s.-]", "", text)
        text = re.sub(r"[\s_]+", "-", text).strip("-.")
        return text[:maxlen] or "untitled"

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

ZOOM_CDP_WS = os.environ.get("ZOOM_CDP_WS", "ws://127.0.0.1:9933").strip()
ZOOM_HOST = os.environ.get("ZOOM_HOST", "https://bham-ac-uk.zoom.us").strip().rstrip("/")
ZOOM_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# How far after a share URL (in unescaped source chars) we look for "Passcode:".
# Tunable — retune once a real Canvas page is available.
PASSCODE_WINDOW = 300

# Slide extraction: sample the share track at 1 fps (low-res analysis frames), then
# segment into slides. The hard part is embedded videos: a video inside a slide is a
# region that keeps changing (across its shot-cuts) while the slide's title/background
# stay put. We detect "video cells" — cells active in >= SLIDE_VFRAC of a wide
# (+/- SLIDE_VWIN sec) window — and MASK them, then start a new slide only when enough
# of the STATIC (non-video) cells differ from the current slide. A real slide's content
# changes once (low windowed activity, so it is NOT masked and IS counted); a playing
# video changes repeatedly (masked) so its frames collapse to one slide. Near-black
# frames (talking-head, no screen share) are skipped, yielding zero slides.
SLIDE_FPS = 1            # analysis sampling rate (frames/sec)
SLIDE_ANALYSIS_W = 320   # analysis frame width (px); downsized further to the grid
SLIDE_GRID = (24, 14)    # (cols, rows) analysis grid
SLIDE_PIX_T = 24         # per-cell luma-change threshold (0-255)
SLIDE_VWIN = 20          # video-detection half-window (seconds)
SLIDE_VFRAC = 0.06       # cell counts as "video" if active in >= this frac of the window
SLIDE_MIN_CELLS = 10     # static-area cells that must differ to start a new slide
SLIDE_MIN_DUR = 4        # min seconds between kept slides (drops transient frames)
SLIDE_DARK = 22          # mean-luma below this = blank/black frame, skip


def _segment_slides(analysis_dir: Path) -> list[int]:
    """Given 1 fps analysis frames (a_*.png), return the second-indices to keep as
    slides, collapsing embedded-video intervals. Needs numpy+Pillow; without them,
    falls back to keeping every frame (no dedup)."""
    frames = sorted(Path(analysis_dir).glob("a_*.png"))
    if not frames:
        return []
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return list(range(len(frames)))
    cols, rows = SLIDE_GRID
    C = np.stack([np.asarray(Image.open(p).convert("L").resize((cols, rows)), dtype=np.int16)
                  for p in frames])
    n = C.shape[0]
    active = np.zeros((n, rows, cols), bool)
    active[1:] = np.abs(C[1:] - C[:-1]) > SLIDE_PIX_T
    vid = np.zeros((n, rows, cols), bool)
    for i in range(n):
        lo, hi = max(0, i - SLIDE_VWIN), min(n, i + SLIDE_VWIN + 1)
        vid[i] = active[lo:hi].mean(0) >= SLIDE_VFRAC
    reps: list[int] = []
    ref = None
    for i in range(n):
        if C[i].mean() <= SLIDE_DARK:           # blank / black frame
            continue
        if ref is None:
            reps.append(i); ref = i; continue
        mask = ~(vid[i] | vid[ref])             # ignore video cells in both frames
        if (((np.abs(C[i] - C[ref]) > SLIDE_PIX_T) & mask).sum()) >= SLIDE_MIN_CELLS:
            reps.append(i); ref = i
    out = [reps[0]] if reps else []
    for r in reps[1:]:
        if r - out[-1] >= SLIDE_MIN_DUR:        # drop transient/transition frames
            out.append(r)
    return out

_ZOOM_SHARE_RE = re.compile(
    r"https?://[\w.-]*zoom\.us/rec/(?:share|play)/[A-Za-z0-9._\-]+",
    re.IGNORECASE,
)
# "Passcode: 9vV&^8hp" — capture a non-space, non-tag run (tolerates &, ^, etc.).
_PASSCODE_RE = re.compile(r"pass(?:code|word)\s*[:\-]?\s*([^\s<]+)", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# 1. Link + passcode extraction (pure, no network — the unit-test core)
# --------------------------------------------------------------------------- #
@dataclass
class ZoomLink:
    share_url: str
    passcode: str | None = None
    title_hint: str | None = None


def _clean_passcode(raw: str) -> str:
    return raw.strip().strip("\"'").rstrip(".,;)")


def _nearest_heading(node) -> str | None:
    """Walk preceding elements for a heading/strong to use as a title fallback."""
    for prev in node.find_all_previous(["h1", "h2", "h3", "h4", "strong", "b"]):
        txt = prev.get_text(" ", strip=True)
        if txt:
            return txt
    return None


def find_zoom_links(html: str) -> list[ZoomLink]:
    """Find Zoom recording share links in a Canvas page body, each paired with the
    passcode that follows it (label ``Passcode:`` on/just below the link) and a
    title hint (anchor text or nearest heading). Links without a passcode are kept
    with ``passcode=None`` so they remain visible rather than silently dropped.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")

    # url -> title hint, from anchors that link a Zoom recording
    hints: dict[str, str | None] = {}
    for a in soup.find_all("a", href=True):
        m = _ZOOM_SHARE_RE.search(a["href"])
        if m:
            url = m.group(0)
            txt = a.get_text(" ", strip=True)
            # Bare-URL anchors (text == the link) make a useless title; prefer a heading.
            if not txt or _ZOOM_SHARE_RE.search(txt):
                txt = _nearest_heading(a)
            hints.setdefault(url, txt)

    # Unescape so HTML entities in the passcode (e.g. & -> &amp;) match.
    unescaped = _html.unescape(html)

    results: list[ZoomLink] = []
    seen: set[str] = set()
    for m in _ZOOM_SHARE_RE.finditer(unescaped):
        url = m.group(0)
        if url in seen:
            continue
        seen.add(url)
        window = unescaped[m.end(): m.end() + PASSCODE_WINDOW]
        pm = _PASSCODE_RE.search(window)
        passcode = _clean_passcode(pm.group(1)) if pm else None
        results.append(ZoomLink(share_url=url, passcode=passcode, title_hint=hints.get(url)))
    return results


# --------------------------------------------------------------------------- #
# 2. play/info model
# --------------------------------------------------------------------------- #
@dataclass
class PlayInfo:
    raw: dict = field(repr=False)
    topic: str | None = None
    start_time_str: str | None = None
    duration_seconds: int | None = None
    share_mp4_url: str | None = None       # pure shared-screen mp4 = slide source
    transcript_url: str | None = None      # host-relative VTT (captions), fallback
    transcript_list: list = field(default_factory=list)  # inline captions, primary
    share_window: tuple[str, str] | None = None          # (start, end) of active share
    has_transcript: bool = False
    disable_download: bool = False
    expired_time_ms: int | None = None


def _as_int(x) -> int | None:
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _as_bool(x) -> bool:
    return x is True or str(x).strip().lower() == "true"


def build_play_info(result: dict) -> PlayInfo:
    meet = result.get("meet") or {}
    share_window = None
    share_ranges = (result.get("vttRanges") or {}).get("share") or []
    if share_ranges:
        seg = share_ranges[0]
        if seg.get("startTime") and seg.get("endTime"):
            share_window = (seg["startTime"], seg["endTime"])
    return PlayInfo(
        raw=result,
        topic=(meet.get("topic") or "").strip() or None,
        start_time_str=meet.get("meetingStartTimeStr"),
        duration_seconds=_as_int(result.get("duration")),
        share_mp4_url=result.get("shareMp4Url") or None,
        transcript_url=result.get("transcriptUrl") or None,
        transcript_list=result.get("transcriptList") or [],
        share_window=share_window,
        has_transcript=_as_bool(result.get("hasTranscript")),
        disable_download=_as_bool(result.get("disableDownload")),
        expired_time_ms=_as_int(result.get("expiredTime")),
    )


# --------------------------------------------------------------------------- #
# 3. Transcript helpers (pure — unit-tested)
# --------------------------------------------------------------------------- #
def _ts_to_srt(t: str) -> str:
    """'00:00:13.340' -> '00:00:13,340'; pad/append ms if missing."""
    t = (t or "").strip()
    if "." in t:
        head, ms = t.rsplit(".", 1)
        return f"{head},{(ms + '000')[:3]}"
    return f"{t},000"


def transcript_list_to_srt(cues: list[dict]) -> str:
    out: list[str] = []
    idx = 1
    for c in cues:
        ts, end = c.get("ts"), c.get("end_ts")
        text = (c.get("text") or "").strip()
        if not ts or not end or not text:
            continue
        out.append(f"{idx}\n{_ts_to_srt(ts)} --> {_ts_to_srt(end)}\n{text}\n")
        idx += 1
    return "\n".join(out) + "\n" if out else ""


def _parse_vtt_cues(vtt: str) -> list[dict]:
    cues: list[dict] = []
    cur: dict | None = None
    for ln in vtt.replace("\r", "").split("\n"):
        if "-->" in ln:
            cur = {"time": ln.strip(), "text": []}
            cues.append(cur)
        elif cur is not None:
            if ln.strip() == "":
                cur = None
            else:
                cur["text"].append(ln)
    return cues


def _looks_like_chapters(vtt: str) -> bool:
    """The Zoom 'chapters' track only contains 'Sharing Started/Stopped' markers,
    not real captions. Reject it so we never save it as a transcript."""
    cues = _parse_vtt_cues(vtt)
    texts = [" ".join(c["text"]).strip() for c in cues if c["text"]]
    if not texts:
        return False
    return all(re.fullmatch(r"Sharing (Started|Stopped)", t, re.IGNORECASE) for t in texts)


def vtt_to_srt(vtt: str) -> str:
    out: list[str] = []
    idx = 1
    for c in _parse_vtt_cues(vtt):
        time = re.sub(r"(\d{2}:\d{2}:\d{2})\.(\d{3})", r"\1,\2", c["time"])
        time = re.sub(r"\s+(?:align|position|size|line|vertical):\S+", "", time)
        text = "\n".join(c["text"]).strip()
        if not text:
            continue
        out.append(f"{idx}\n{time}\n{text}\n")
        idx += 1
    return "\n".join(out) + "\n" if out else ""


# --------------------------------------------------------------------------- #
# 4. ffmpeg discovery
# --------------------------------------------------------------------------- #
def find_ffmpeg() -> str | None:
    """ZOOM_FFMPEG env -> system PATH -> bundled static build."""
    env = os.environ.get("ZOOM_FFMPEG", "").strip()
    if env and Path(env).exists():
        return env
    which = shutil.which("ffmpeg")
    if which:
        return which
    bundled = Path.home() / "workspace" / "zoom-scraper" / "ffmpeg-static" / "ffmpeg"
    return str(bundled) if bundled.exists() else None


# --------------------------------------------------------------------------- #
# 5. Client: browser unlock + transcript + slides + orchestration
# --------------------------------------------------------------------------- #
def _cookies_to_session(cookies: list[dict]) -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = ZOOM_UA
    s.headers["Referer"] = ZOOM_HOST + "/"
    for c in cookies or []:
        try:
            s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
        except Exception:
            pass
    return s


class ZoomClient:
    """Holds one CDP browser connection, reused across all links in a course
    (keeps the warmed Cloudflare cookies, reducing captcha risk)."""

    def __init__(self, ws: str = ZOOM_CDP_WS) -> None:
        self.ws = ws
        self._pw = None
        self._browser = None
        self._ctx = None
        self._slug_counts: dict[str, int] = {}

    # --- browser lifecycle ---------------------------------------------------
    def _ensure_browser(self) -> str | None:
        if self._ctx is not None:
            return None
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return "playwright-not-installed"
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.connect_over_cdp(self.ws)
        except Exception as e:  # connection refused / no container
            self._pw.stop()
            self._pw = None
            return f"browser-unavailable: {e.__class__.__name__}"
        self._ctx = self._browser.new_context(
            user_agent=ZOOM_UA, viewport={"width": 1366, "height": 900}
        )
        return None

    def close(self) -> None:
        for obj, meth in ((self._ctx, "close"), (self._browser, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:
                pass
        self._pw = self._browser = self._ctx = None

    @staticmethod
    def _looks_like_captcha(page) -> bool:
        try:
            sel = "iframe[src*='recaptcha'], iframe[src*='hcaptcha'], #captcha, .g-recaptcha"
            loc = page.locator(sel)
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:
            return False

    def resolve_play_info(self, share_url: str, passcode: str | None):
        """Drive the browser through the passcode gate.
        Returns (cookies, PlayInfo) on success, or (None, reason) on failure."""
        err = self._ensure_browser()
        if err:
            return None, err
        captured: dict[str, str] = {}

        def _on_response(r):
            if "/play/info/" in r.url:
                try:
                    captured["info"] = r.text()
                except Exception:
                    pass

        page = self._ctx.new_page()
        page.on("response", _on_response)
        try:
            try:
                page.goto(share_url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                return None, f"goto-failed: {e.__class__.__name__}"
            page.wait_for_timeout(3000)
            if self._looks_like_captcha(page):
                return None, "captcha-blocked"
            try:
                if page.locator("#passcode").count() > 0:
                    if not passcode:
                        return None, "no-passcode"
                    page.fill("#passcode", passcode)
                    page.locator("#passcode_btn").first.click()
                    try:
                        page.wait_for_url("**/rec/play/**", timeout=30000)
                    except Exception:
                        pass  # may already be capturing play/info
            except Exception as e:
                return None, f"passcode-step-failed: {e.__class__.__name__}"
            page.wait_for_timeout(6000)
            cookies = self._ctx.cookies()
        finally:
            try:
                page.close()
            except Exception:
                pass

        body = captured.get("info")
        if not body:
            return None, "no-play-info (wrong passcode or layout change)"
        try:
            result = json.loads(body)
        except json.JSONDecodeError:
            return None, "play-info-not-json"
        return cookies, build_play_info(result.get("result", result))

    # --- transcript ----------------------------------------------------------
    def fetch_transcript(self, play: PlayInfo, cookies: list[dict],
                         dest_dir: Path, slug: str) -> tuple[Path | None, str]:
        dest = dest_dir / f"{slug}.srt"
        if dest.exists() and dest.stat().st_size > 0:
            return dest, "cached"
        # Primary: inline transcriptList (no network, no expiry).
        if play.transcript_list:
            srt = transcript_list_to_srt(play.transcript_list)
            if srt.strip():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(srt, encoding="utf-8")
                return dest, "downloaded (inline)"
        # Fallback: the captions VTT endpoint.
        if play.transcript_url:
            url = play.transcript_url
            if url.startswith("/"):
                url = ZOOM_HOST + url
            try:
                r = _cookies_to_session(cookies).get(url, timeout=60)
            except requests.RequestException as e:
                return None, f"network-error: {e.__class__.__name__}"
            if r.status_code != 200:
                return None, f"http {r.status_code}"
            body = r.text
            if not body.lstrip().upper().startswith("WEBVTT"):
                return None, "not-vtt"
            if _looks_like_chapters(body):
                return None, "chapters-only (no captions)"
            srt = vtt_to_srt(body)
            if not srt.strip():
                return None, "empty-vtt"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(srt, encoding="utf-8")
            return dest, "downloaded (vtt)"
        return None, "no captions"

    # --- slides --------------------------------------------------------------
    def _download(self, url: str, cookies: list[dict], dest: Path) -> tuple[bool, str]:
        try:
            with _cookies_to_session(cookies).get(url, stream=True, timeout=600) as r:
                if r.status_code not in (200, 206):
                    return False, f"download http {r.status_code}"
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        if chunk:
                            f.write(chunk)
            return True, "ok"
        except requests.RequestException as e:
            return False, f"network-error: {e.__class__.__name__}"

    def extract_slides(self, play: PlayInfo, cookies: list[dict],
                       dest_dir: Path, slug: str) -> tuple[Path | None, str]:
        out = dest_dir / slug
        if out.exists() and any(out.glob("slide_*.png")):
            return out, "cached"
        if not play.share_mp4_url:
            return None, "no-share-video"
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return None, "ffmpeg-not-found"

        tmp = tempfile.NamedTemporaryFile(prefix="zoomslides_", suffix=".mp4", delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        analysis = Path(tempfile.mkdtemp(prefix="zoomana_"))
        try:
            ok, status = self._download(play.share_mp4_url, cookies, tmp_path)
            if not ok:
                return None, status
            # Pass 1: low-res 1 fps analysis frames for segmentation.
            try:
                a = subprocess.run(
                    [ffmpeg, "-nostdin", "-y", "-i", str(tmp_path),
                     "-vf", f"fps={SLIDE_FPS},scale={SLIDE_ANALYSIS_W}:-1",
                     str(analysis / "a_%05d.png")],
                    capture_output=True, timeout=1800)
            except subprocess.TimeoutExpired:
                return None, "ffmpeg-timeout"
            if a.returncode != 0:
                return None, f"ffmpeg-error: rc={a.returncode}"
            reps = _segment_slides(analysis)
            if not reps:
                return None, "no-slides (no screen content)"
            # Pass 2: extract one full-resolution frame per kept slide (at its second).
            out.mkdir(parents=True, exist_ok=True)
            for idx, sec in enumerate(reps, 1):
                try:
                    subprocess.run(
                        [ffmpeg, "-nostdin", "-y", "-ss", str(sec), "-i", str(tmp_path),
                         "-frames:v", "1", "-q:v", "2", str(out / f"slide_{idx:03d}.png")],
                        capture_output=True, timeout=120)
                except subprocess.TimeoutExpired:
                    continue
            n = len(list(out.glob("slide_*.png")))
            if n == 0:
                try:
                    out.rmdir()
                except OSError:
                    pass
                return None, "no-slides (no screen content)"
            return out, f"extracted ({n} slides)"
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            shutil.rmtree(analysis, ignore_errors=True)

    # --- orchestration -------------------------------------------------------
    def _unique_slug(self, base: str) -> str:
        base = base or "zoom-recording"
        n = self._slug_counts.get(base, 0) + 1
        self._slug_counts[base] = n
        return base if n == 1 else f"{base}-{n}"

    def process_link(self, link: ZoomLink, out_dir: Path, data_root: Path) -> dict:
        rec: dict = {
            "share_url": link.share_url,
            "topic": None,
            "start_time": None,
            "duration_seconds": None,
            "slug": None,
            "transcript_path": None,
            "transcript_status": None,
            "slides_dir": None,
            "slide_count": 0,
            "slides_status": None,
        }
        cookies, play = self.resolve_play_info(link.share_url, link.passcode)
        if cookies is None:
            rec["transcript_status"] = rec["slides_status"] = play  # reason string
            return rec

        base = (slugify(play.topic) if play.topic
                else slugify(link.title_hint) if link.title_hint
                else slugify(link.share_url.rsplit("/", 1)[-1]))
        slug = self._unique_slug(base)
        rec.update(slug=slug, topic=play.topic, start_time=play.start_time_str,
                   duration_seconds=play.duration_seconds)

        tpath, tstatus = self.fetch_transcript(play, cookies, out_dir / "transcripts", slug)
        rec["transcript_status"] = tstatus
        if tpath:
            rec["transcript_path"] = str(tpath.relative_to(data_root))

        spath, sstatus = self.extract_slides(play, cookies, out_dir / "slides", slug)
        rec["slides_status"] = sstatus
        if spath:
            rec["slides_dir"] = str(spath.relative_to(data_root))
            rec["slide_count"] = len(list(spath.glob("slide_*.png")))
        return rec


def process_zoom_links(links: list[ZoomLink], out_dir: Path, data_root: Path) -> list[dict]:
    """Process every detected Zoom link end-to-end. Connects the browser once iff
    there are links, and always closes it. Never raises through to the caller's
    course scrape — failures are recorded per link as status strings."""
    if not links:
        return []
    client = ZoomClient()
    records: list[dict] = []
    try:
        for link in links:
            try:
                records.append(client.process_link(link, out_dir, data_root))
            except Exception as e:  # one bad link must not kill the rest
                records.append({
                    "share_url": link.share_url, "topic": None, "slug": None,
                    "transcript_path": None, "transcript_status": f"error: {e.__class__.__name__}",
                    "slides_dir": None, "slide_count": 0,
                    "slides_status": f"error: {e.__class__.__name__}",
                })
    finally:
        client.close()
    return records
