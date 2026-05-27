# revision — Canvas → local mirror for RAG / revision

A small Python tool that scrapes a UoB Canvas course (slides, pages, assignments,
announcements, discussions, quizzes) plus the matching Panopto folder
(transcripts of every recorded lecture) into `data/<course-slug>/`. The output
is structured for downstream RAG pipelines or plain browsing.

This file is the **agent playbook**. If you are an LLM-based assistant (Claude
Code or similar) launched in this directory, follow the workflow below. If you
are a human, the same steps work — just run the commands yourself.

---

## What an agent should do, in order

### 0. Sanity-check the environment

Before doing anything Canvas-related, verify the local setup:

1. Python 3.10+ is on PATH (`python --version`).
2. A virtualenv exists at `./venv/`. If not, create one:
   - `python -m venv venv`
   - `source venv/Scripts/activate` (Git Bash on Windows) or `source venv/bin/activate` (Unix)
   - `pip install -r requirements.txt`
3. **Always** run scripts inside the venv. On Git Bash:
   `source venv/Scripts/activate && python scripts/...`

### 1. Make sure `.env` is filled in

Copy `.env.example` → `.env` if it doesn't exist. The relevant keys are:

| Key | Required | What it does |
|---|---|---|
| `CANVAS_BASE_URL` | yes | e.g. `https://canvas.bham.ac.uk` |
| `CANVAS_API_TOKEN` | **yes** | Personal access token. Lets the scraper hit the Canvas REST API. |
| `PANOPTO_BASE_URL` | yes | e.g. `https://bham.cloud.panopto.eu` |
| `PANOPTO_ASPXAUTH` | optional | `.ASPXAUTH` cookie from Panopto. Without it, transcripts for non-public sessions can't be fetched. |
| `ZOOM_CDP_WS` | optional | CDP websocket of an external headless-browser container (default `ws://127.0.0.1:9933`). Only used when a page links a Zoom recording. |
| `ZOOM_HOST` | optional | Zoom tenant host for the share links (default `https://bham-ac-uk.zoom.us`). |
| `ZOOM_FFMPEG` | optional | Path to ffmpeg for slide extraction. Blank = auto-discover (PATH, then bundled static). |
| `CANVAS_SESSION_COOKIE` | unused | Reserved for a future cookie-auth fallback; ignore for now. |

If `CANVAS_API_TOKEN` is missing or blank, **stop and tell the user how to get one**:

> 1. Visit `<CANVAS_BASE_URL>/profile/settings`
> 2. Scroll to **Approved Integrations** → click **+ New Access Token**
> 3. Name it (e.g. "revision-scraper"), pick an expiry, click **Generate**
> 4. Copy the token into `.env` as `CANVAS_API_TOKEN=...`

If `PANOPTO_ASPXAUTH` is missing, **explain it's optional but recommended**:

> 1. Open `<PANOPTO_BASE_URL>` in a browser, log in via SSO
> 2. F12 → Application → Cookies → that domain
> 3. Copy the value of the `.ASPXAUTH` cookie
> 4. Paste into `.env` as `PANOPTO_ASPXAUTH=...`
>
> Without this, the scraper still gets transcripts for sessions that have public
> SRTs (a small minority), but most sessions need the cookie.

Both keys can be regenerated freely if leaked. `.env` is in `.gitignore`.

### 2. Verify auth works before scraping

Run a one-shot list of the user's enrolled courses:

```bash
source venv/Scripts/activate
python scripts/list_courses.py
```

If this fails with a 401, the Canvas token is wrong/expired — go back to step 1.
If it returns courses, proceed.

### 3. Ask the user which courses to scrape

The `list_courses.py` output is a table:

```
ID     CODE                              NAME
83876  LH/LM Advanced Cryptography       LH/LM Advanced Cryptography (40087, 40091)
83878  LH/LM Evolutionary Computation    LH/LM Evolutionary Computation (35310, 35376, 37205)
...
```

Show this to the user and ask **which course IDs** they want to download. They
will reply with a list (e.g. "all four current modules" or "83876, 83878").
Don't guess — confirm the IDs explicitly. The list contains every active
enrolment, including admin/wellbeing/orientation courses they almost certainly
don't want, so user confirmation matters.

### 4. Run the scraper

```bash
source venv/Scripts/activate
python scripts/scrape.py <id1> <id2> ... <idN>
```

The scraper:
- Auto-derives a folder slug from the Canvas course name
  (`LH/LM Foo Bar (12345)` → `data/foo-bar/`).
- Auto-finds the matching Panopto folder by name + current academic year.
- Walks Canvas modules, pages, files, folders, assignments, announcements,
  discussions, quizzes; harvests embedded `/files/<id>` links from any saved
  HTML; lists every Panopto session in the course's Panopto folder; fetches
  the SRT transcript for each.
- Writes per-course `index.json` plus `course.json`, `modules.json`, and
  per-content directories (`files/`, `pages/`, `transcripts/`, etc.).
- Is **idempotent**: re-running skips files already on disk; only new content
  downloads. Safe to run repeatedly.

Progress is printed live (`[dl] filename (size)` per file, `OK/--` per
transcript with the lecture date).

### 5. Verify and report

After the run, the scraper writes `data/summary.json` with per-course counts.
Sanity-check:

- `files_downloaded` ≈ `files` (otherwise some 403'd — usually permission edge cases, mention them but don't retry)
- `transcripts_fetched` close to `panopto_folder_sessions` (any `no captions in any tried language` entries are sessions where the lecturer didn't enable transcription — nothing to do)
- If `transcripts_fetched` is 0 and `panopto_folder_sessions` > 0, the Panopto cookie has likely expired — ask the user to refresh `PANOPTO_ASPXAUTH`.

Report to the user a per-course table of file count + transcript count.

---

## Output layout

For each scraped course, under `data/<course-slug>/`:

```
course.json              # raw Canvas course metadata
index.json               # the master manifest — feed this to RAG
modules.json             # module → item hierarchy (raw Canvas)
front-page.{html,txt}    # course homepage (where present)
syllabus.{html,txt}      # syllabus body (where present)
files/                   # downloaded PDFs / PPTX / ZIPs / images
  <canvas_id>-<slug>.<ext>
pages/                   # one html + one stripped-text per Canvas Page
  <slug>.html
  <slug>.txt
assignments/             # one html + txt per assignment description
announcements/
discussions/
quizzes/
transcripts/             # SRT per Panopto session (<session-uuid>.srt) AND per
                         #   Zoom recording (<topic-slug>.srt)
slides/                  # Zoom only: deduped slide frames per recording
  <topic-slug>/slide_001.png ...
```

### Zoom recordings

Some Canvas pages embed a **Zoom share link with a `Passcode:`** below it. The scraper
detects these (`scripts/zoom.py`), unlocks each with a headless browser, and saves the
**transcript** (`transcripts/<topic-slug>.srt`) plus **deduped slide frames**
(`slides/<topic-slug>/`). The video itself is **discarded** (still reachable via the link).
Recorded in `index.json` under a `"zoom"` array.

Requires an **external** headless-browser container (one-off, not pip-installed) and ffmpeg:

```bash
docker run -d -p127.0.0.1:9933:3000 dgtlmoon/sockpuppetbrowser   # CDP at ZOOM_CDP_WS
```

`ZOOM_CDP_WS` / `ZOOM_HOST` / `ZOOM_FFMPEG` (all optional, see `.env.example`) tune it.
Idempotent like the rest; if no Zoom links are found, nothing here runs (playwright is
imported lazily, so the scraper works without it). Personal-use / UoB-ToS rules apply as
for Panopto.

`index.json` is the canonical entry point. Every record contains:
`local_path` (relative to `data/`), original `name`, Canvas `id`, `updated_at`,
and where applicable a Panopto `viewer_url` and `session_name` (which is
typically the lecture date/time).

---

## Scripts

| Script | What it does |
|---|---|
| `scripts/list_courses.py` | Print enrolled active Canvas courses. `--json` for machine output, `--all` to include concluded enrolments. |
| `scripts/scrape.py <course_id> [<course_id> ...]` | Scrape one or more courses. Optional `--slug NAME` per course to override the auto-derived folder name (repeat the flag once per course id, in matching order). |
| `scripts/canvas.py` | `CanvasClient` (auth, pagination, rate limit, downloads) plus `slugify` / `clean_course_name` helpers. Imported, not run directly. |
| `scripts/panopto.py` | `PanoptoClient` (folder search, session list, transcript fetch) plus the academic-year helper. Imported, not run directly. |

---

## Operational rules

- **Read-only against Canvas + Panopto.** No posting, no submissions, no edits — pure scraping.
- **Rate limit:** ~5 req/s baked into `CanvasClient` (`RATE_LIMIT_SLEEP = 0.2`). Canvas has a soft 700 req/hr cap per user; one full scrape stays well under this.
- **Idempotent re-runs:** existing files are kept; the scraper only downloads what's new.
- **Personal use only.** Respect UoB ToS. Don't redistribute scraped materials.
- **Never commit** `.env`, cookies, tokens, or anything under `data/`.
- **Token hygiene:** if the Canvas token leaks, regenerate via Canvas settings; if the Panopto cookie leaks, log out of Panopto to invalidate.

---

## Known limitations

- **Course-level `/files` is often 403** for students at UoB. The scraper falls back to walking folders and harvesting `/files/<id>` references from saved HTML — this is enough to recover everything linked anywhere in the course.
- **Slides only exist as Canvas uploads.** Panopto sessions are video-only (HLS streams); there is no separately-downloadable PowerPoint/PDF per Panopto session. If a lecturer never uploads a deck to Canvas, the slide content lives only inside the recorded video frames.
- **Some Panopto sessions have no captions.** The scraper reports them as `no captions in any tried language` — the lecturer didn't enable transcription.
- **Panopto cookie expires.** Sessions typically last hours-to-days; refresh as needed.
