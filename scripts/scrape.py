"""Scrape a Canvas course: front page, files, folders, modules, pages, assignments,
announcements, syllabus, and Panopto transcripts.

Robust to UoB courses that disable the Files/Pages tabs at the course level — falls back
to walking folders, following module item references, and harvesting file IDs from saved HTML.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import traceback
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

# Match /courses/<cid>/files/<fid> and /files/<fid> in HTML (with or without query string)
_FILE_ID_RE = re.compile(r"/files/(\d+)(?:[/?\"'\s>]|$)")
# Match /courses/<cid>/pages/<slug>
_PAGE_SLUG_RE = re.compile(r"/courses/\d+/pages/([\w%\-./]+)")

from canvas import CanvasClient, clean_course_name, course_slug, slugify
from panopto import PanoptoClient, find_session_ids
from zoom import ZoomLink, find_zoom_links, process_zoom_links

DATA_ROOT = Path(__file__).resolve().parent.parent / "data"


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


def save_html_pair(out_dir: Path, slug: str, body: str) -> tuple[Path, Path]:
    html_path = out_dir / f"{slug}.html"
    txt_path = out_dir / f"{slug}.txt"
    html_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.write_text(body or "", encoding="utf-8")
    txt_path.write_text(html_to_text(body or ""), encoding="utf-8")
    return html_path, txt_path


def try_paginate(client: CanvasClient, path: str, **params) -> list[dict] | None:
    try:
        return list(client.paginate(path, **params))
    except requests.HTTPError as e:
        print(f"    [skip] {path}: {e.response.status_code}")
        return None


def try_get(client: CanvasClient, path: str, **params) -> Any | None:
    try:
        return client.get(path, **params)
    except requests.HTTPError as e:
        print(f"    [skip] {path}: {e.response.status_code}")
        return None


def download_file_record(
    client: CanvasClient, file_obj: dict, files_dir: Path, label: str = ""
) -> dict:
    name = file_obj.get("display_name") or file_obj.get("filename") or f"file-{file_obj['id']}"
    suffix = Path(name).suffix
    local = files_dir / f"{file_obj['id']}-{slugify(Path(name).stem)}{suffix}"
    status = "missing-url"
    if file_obj.get("url"):
        try:
            downloaded = client.download(file_obj["url"], local, label=label or name)
            status = "downloaded" if downloaded else "cached"
        except requests.HTTPError as e:
            status = f"error: {e.response.status_code}"
            print(f"      ! download {name}: {e.response.status_code}")
    return {
        "id": file_obj["id"],
        "name": name,
        "size": file_obj.get("size"),
        "content_type": file_obj.get("content-type") or file_obj.get("content_type"),
        "updated_at": file_obj.get("updated_at"),
        "url": file_obj.get("url"),
        "folder_id": file_obj.get("folder_id"),
        "local_path": str(local.relative_to(DATA_ROOT)) if local.exists() else None,
        "status": status,
    }


def scrape_files_via_folders(client: CanvasClient, course_id: int, out_dir: Path) -> list[dict]:
    """Fallback when /courses/<id>/files is 403: walk folders and list files per folder."""
    files_dir = out_dir / "files"
    folders = try_paginate(client, f"/api/v1/courses/{course_id}/folders") or []
    folder_path = {f["id"]: f.get("full_name") or f.get("name") for f in folders}
    records = []
    seen = set()
    for folder in folders:
        items = try_paginate(client, f"/api/v1/folders/{folder['id']}/files") or []
        for f in items:
            if f["id"] in seen:
                continue
            seen.add(f["id"])
            rec = download_file_record(client, f, files_dir)
            rec["folder_path"] = folder_path.get(rec["folder_id"])
            records.append(rec)
    return records


def scrape_files(client: CanvasClient, course_id: int, out_dir: Path) -> list[dict]:
    files_dir = out_dir / "files"
    files = try_paginate(client, f"/api/v1/courses/{course_id}/files")
    if files is None:
        print("    -> falling back to folder walk")
        return scrape_files_via_folders(client, course_id, out_dir)
    out = []
    for n, f in enumerate(files, 1):
        out.append(download_file_record(client, f, files_dir, label=f"({n}/{len(files)}) {f.get('display_name','?')}"))
    return out


def fetch_page_content(client: CanvasClient, course_id: int, url_slug: str) -> dict | None:
    return try_get(client, f"/api/v1/courses/{course_id}/pages/{url_slug}")


def scrape_pages(
    client: CanvasClient,
    course_id: int,
    out_dir: Path,
    extra_slugs: set[str],
) -> tuple[list[dict], set[str]]:
    pages_dir = out_dir / "pages"
    records: list[dict] = []
    panopto_ids: set[str] = set()
    seen: set[str] = set()

    listed = try_paginate(client, f"/api/v1/courses/{course_id}/pages") or []
    listed_slugs = {p["url"] for p in listed}
    all_slugs = listed_slugs | extra_slugs

    for url_slug in sorted(all_slugs):
        if url_slug in seen:
            continue
        seen.add(url_slug)
        full = fetch_page_content(client, course_id, url_slug)
        if not full:
            continue
        body = full.get("body") or ""
        slug = slugify(full.get("title") or url_slug)
        save_html_pair(pages_dir, slug, body)
        ids = find_session_ids(body)
        panopto_ids.update(ids)
        records.append({
            "page_id": full.get("page_id"),
            "url": url_slug,
            "title": full.get("title"),
            "updated_at": full.get("updated_at"),
            "html_path": str((pages_dir / f"{slug}.html").relative_to(DATA_ROOT)),
            "text_path": str((pages_dir / f"{slug}.txt").relative_to(DATA_ROOT)),
            "panopto_session_ids": ids,
        })
    return records, panopto_ids


def scrape_modules(client: CanvasClient, course_id: int) -> tuple[list[dict], set[str], set[int]]:
    """Returns (module records, page slugs to fetch, file ids to ensure downloaded)."""
    out: list[dict] = []
    page_slugs: set[str] = set()
    file_ids: set[int] = set()
    modules = try_paginate(client, f"/api/v1/courses/{course_id}/modules", **{"include[]": "items"}) or []
    for m in modules:
        items = m.get("items") or []
        if not items:
            items = try_paginate(client, f"/api/v1/courses/{course_id}/modules/{m['id']}/items") or []
        cleaned = []
        for i in items:
            cleaned.append({
                "id": i.get("id"),
                "title": i.get("title"),
                "type": i.get("type"),
                "position": i.get("position"),
                "indent": i.get("indent"),
                "html_url": i.get("html_url"),
                "url": i.get("url"),
                "content_id": i.get("content_id"),
                "page_url": i.get("page_url"),
                "external_url": i.get("external_url"),
            })
            if i.get("type") == "Page" and i.get("page_url"):
                page_slugs.add(i["page_url"])
            if i.get("type") == "File" and i.get("content_id"):
                file_ids.add(i["content_id"])
        out.append({
            "id": m["id"],
            "name": m.get("name"),
            "position": m.get("position"),
            "items": cleaned,
        })
    return out, page_slugs, file_ids


def ensure_files_by_id(
    client: CanvasClient, file_ids: set[int], out_dir: Path, existing: list[dict]
) -> list[dict]:
    """Download any module-referenced files we didn't already get from folders."""
    have = {r["id"] for r in existing}
    todo = sorted(file_ids - have)
    extra: list[dict] = []
    files_dir = out_dir / "files"
    for n, fid in enumerate(todo, 1):
        f = try_get(client, f"/api/v1/files/{fid}")
        if not f:
            continue
        label = f"({n}/{len(todo)}) {f.get('display_name','?')}"
        extra.append(download_file_record(client, f, files_dir, label=label))
    return extra


def scrape_assignments(client: CanvasClient, course_id: int, out_dir: Path) -> list[dict]:
    records = []
    assigns = try_paginate(client, f"/api/v1/courses/{course_id}/assignments") or []
    a_dir = out_dir / "assignments"
    for a in assigns:
        slug = slugify(a.get("name") or f"assignment-{a['id']}")
        body = a.get("description") or ""
        save_html_pair(a_dir, slug, body)
        records.append({
            "id": a["id"],
            "name": a.get("name"),
            "due_at": a.get("due_at"),
            "points_possible": a.get("points_possible"),
            "html_path": str((a_dir / f"{slug}.html").relative_to(DATA_ROOT)),
            "text_path": str((a_dir / f"{slug}.txt").relative_to(DATA_ROOT)),
        })
    return records


def scrape_quizzes(client: CanvasClient, course_id: int, out_dir: Path) -> list[dict]:
    records = []
    quizzes = try_paginate(client, f"/api/v1/courses/{course_id}/quizzes") or []
    q_dir = out_dir / "quizzes"
    for q in quizzes:
        slug = slugify(q.get("title") or f"quiz-{q['id']}")
        body = q.get("description") or ""
        save_html_pair(q_dir, slug, body)
        records.append({
            "id": q["id"],
            "title": q.get("title"),
            "quiz_type": q.get("quiz_type"),
            "due_at": q.get("due_at"),
            "points_possible": q.get("points_possible"),
            "html_path": str((q_dir / f"{slug}.html").relative_to(DATA_ROOT)),
            "text_path": str((q_dir / f"{slug}.txt").relative_to(DATA_ROOT)),
        })
    return records


def scrape_discussions(client: CanvasClient, course_id: int, out_dir: Path) -> list[dict]:
    records = []
    topics = try_paginate(client, f"/api/v1/courses/{course_id}/discussion_topics") or []
    d_dir = out_dir / "discussions"
    for t in topics:
        slug = slugify(t.get("title") or f"topic-{t['id']}")
        body = t.get("message") or ""
        save_html_pair(d_dir, slug, body)
        records.append({
            "id": t["id"],
            "title": t.get("title"),
            "posted_at": t.get("posted_at"),
            "discussion_type": t.get("discussion_type"),
            "html_path": str((d_dir / f"{slug}.html").relative_to(DATA_ROOT)),
            "text_path": str((d_dir / f"{slug}.txt").relative_to(DATA_ROOT)),
        })
    return records


def scrape_announcements(client: CanvasClient, course_id: int, out_dir: Path) -> list[dict]:
    records = []
    anns = try_paginate(
        client,
        "/api/v1/announcements",
        **{"context_codes[]": f"course_{course_id}", "start_date": "2020-01-01", "end_date": "2030-12-31"},
    ) or []
    ann_dir = out_dir / "announcements"
    for a in anns:
        slug = slugify(a.get("title") or f"ann-{a['id']}")
        body = a.get("message") or ""
        save_html_pair(ann_dir, slug, body)
        records.append({
            "id": a["id"],
            "title": a.get("title"),
            "posted_at": a.get("posted_at"),
            "html_path": str((ann_dir / f"{slug}.html").relative_to(DATA_ROOT)),
            "text_path": str((ann_dir / f"{slug}.txt").relative_to(DATA_ROOT)),
        })
    return records


def scrape_front_page(client: CanvasClient, course_id: int, out_dir: Path) -> tuple[dict | None, set[str]]:
    fp = try_get(client, f"/api/v1/courses/{course_id}/front_page")
    if not fp:
        return None, set()
    body = fp.get("body") or ""
    save_html_pair(out_dir, "front-page", body)
    return (
        {
            "title": fp.get("title"),
            "url": fp.get("url"),
            "updated_at": fp.get("updated_at"),
            "html_path": "front-page.html",
            "text_path": "front-page.txt",
            "panopto_session_ids": find_session_ids(body),
        },
        set(find_session_ids(body)),
    )


def scrape_syllabus(client: CanvasClient, course_id: int, out_dir: Path) -> dict | None:
    course = try_get(client, f"/api/v1/courses/{course_id}", **{"include[]": "syllabus_body"})
    if not course:
        return None
    body = course.get("syllabus_body") or ""
    if not body.strip():
        return None
    save_html_pair(out_dir, "syllabus", body)
    return {"html_path": "syllabus.html", "text_path": "syllabus.txt"}


def scrape_course(course_id: int, slug: str | None = None) -> dict:
    """Scrape one course. If slug is None, derive it from the course name."""
    client = CanvasClient()
    course = client.get(f"/api/v1/courses/{course_id}")
    if slug is None:
        slug = course_slug(course.get("name") or f"course-{course_id}")
    out_dir = DATA_ROOT / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n=== {slug} (course {course_id}) ===")

    print("  [1/8] course metadata")
    save_json(out_dir / "course.json", course)

    print("  [2/8] front page")
    front_page, fp_panopto = scrape_front_page(client, course_id, out_dir)

    print("  [3/8] syllabus")
    syllabus = scrape_syllabus(client, course_id, out_dir)

    print("  [4/8] modules")
    modules, module_page_slugs, module_file_ids = scrape_modules(client, course_id)
    save_json(out_dir / "modules.json", modules)

    print("  [5/8] files (course/folders)")
    files = scrape_files(client, course_id, out_dir)

    print("  [6/8] files referenced by modules (top-up)")
    extra_files = ensure_files_by_id(client, module_file_ids, out_dir, files)
    files.extend(extra_files)

    print("  [7/8] pages")
    pages, pages_panopto = scrape_pages(client, course_id, out_dir, module_page_slugs)

    print("  [8/8] assignments + announcements + quizzes + discussions")
    assignments = scrape_assignments(client, course_id, out_dir)
    announcements = scrape_announcements(client, course_id, out_dir)
    quizzes = scrape_quizzes(client, course_id, out_dir)
    discussions = scrape_discussions(client, course_id, out_dir)

    print("  [9/9] harvesting embedded file/page links from all HTML")
    embedded_file_ids: set[int] = set()
    embedded_page_slugs: set[str] = set()
    for hp in out_dir.glob("**/*.html"):
        try:
            text = hp.read_text(encoding="utf-8")
        except OSError:
            continue
        embedded_file_ids.update(int(x) for x in _FILE_ID_RE.findall(text))
        embedded_page_slugs.update(s.rstrip("/") for s in _PAGE_SLUG_RE.findall(text))
    new_files = ensure_files_by_id(client, embedded_file_ids, out_dir, files)
    files.extend(new_files)
    print(f"    embedded files added: {len(new_files)}")

    new_pages_to_fetch = embedded_page_slugs - {p["url"] for p in pages}
    if new_pages_to_fetch:
        more_pages, more_panopto = scrape_pages(client, course_id, out_dir, new_pages_to_fetch)
        # de-dup
        existing_urls = {p["url"] for p in pages}
        pages.extend(p for p in more_pages if p["url"] not in existing_urls)
        pages_panopto |= more_panopto
        print(f"    embedded pages added: {len(more_pages)}")

    # Re-scan after potentially adding more HTML (Panopto session ids + Zoom links)
    panopto_ids = fp_panopto | pages_panopto
    zoom_links_by_url: dict[str, ZoomLink] = {}
    for hp in out_dir.glob("**/*.html"):
        try:
            html_text = hp.read_text(encoding="utf-8")
        except OSError:
            continue
        panopto_ids.update(find_session_ids(html_text))
        for zl in find_zoom_links(html_text):
            zoom_links_by_url.setdefault(zl.share_url, zl)

    print(f"  Panopto sessions in Canvas HTML: {len(panopto_ids)}")
    panopto = PanoptoClient()
    folder_hint = clean_course_name(course.get("name") or "")
    folder_info = panopto.find_course_folder(folder_hint) if folder_hint else None
    folder_sessions: list[dict] = []
    if folder_info:
        print(f"  Panopto folder: {folder_info['name']} ({folder_info['id']})")
        folder_sessions = panopto.list_folder_sessions(folder_info["id"])
        print(f"  Sessions in folder: {len(folder_sessions)}")
        for fs in folder_sessions:
            sid = fs.get("DeliveryID")
            if sid:
                panopto_ids.add(sid)
    else:
        print(f"  ! could not find Panopto folder for '{folder_hint}'")

    session_meta = {fs.get("DeliveryID"): {
        "name": fs.get("SessionName"),
        "duration": fs.get("Duration"),
        "start_time": fs.get("StartTime"),
        "viewer_url": f"https://bham.cloud.panopto.eu/Panopto/Pages/Viewer.aspx?id={fs.get('DeliveryID')}",
    } for fs in folder_sessions if fs.get("DeliveryID")}

    print(f"  -> total unique Panopto sessions to fetch: {len(panopto_ids)}")
    transcripts = []
    sorted_ids = sorted(panopto_ids)
    status_counts: dict[str, int] = {}
    for n, sid in enumerate(sorted_ids, 1):
        path, status = panopto.fetch_transcript(sid, out_dir / "transcripts")
        bucket = status.split(" ")[0]
        status_counts[bucket] = status_counts.get(bucket, 0) + 1
        marker = "OK " if path else "-- "
        meta = session_meta.get(sid, {})
        label = meta.get("name", "")
        print(f"      {marker}[{n}/{len(sorted_ids)}] {sid} {label[:40]:40s} - {status}")
        transcripts.append({
            "session_id": sid,
            "session_name": meta.get("name"),
            "duration_seconds": meta.get("duration"),
            "viewer_url": meta.get("viewer_url") or f"https://bham.cloud.panopto.eu/Panopto/Pages/Viewer.aspx?id={sid}",
            "transcript_path": str(path.relative_to(DATA_ROOT)) if path else None,
            "status": status,
        })
    if status_counts:
        print(f"    panopto status tally: {status_counts}")

    # Zoom recordings linked from Canvas HTML: transcript + slides (video discarded).
    zoom_links = list(zoom_links_by_url.values())
    print(f"  Zoom recordings in Canvas HTML: {len(zoom_links)}")
    zoom_records: list[dict] = []
    if zoom_links:
        try:
            zoom_records = process_zoom_links(zoom_links, out_dir, DATA_ROOT)
        except Exception as e:  # a Zoom failure must never abort the course scrape
            print(f"  ! zoom phase failed: {e!r}")
        for z in zoom_records:
            marker = "OK " if (z.get("transcript_path") or z.get("slide_count")) else "-- "
            print(f"      {marker}{(z.get('topic') or z['share_url'])[:50]:50s}"
                  f" - t:{z.get('transcript_status')} s:{z.get('slides_status')}")

    index = {
        "course": {
            "id": course["id"],
            "name": course.get("name"),
            "course_code": course.get("course_code"),
            "term_id": course.get("enrollment_term_id"),
        },
        "counts": {
            "files": len(files),
            "files_downloaded": sum(1 for f in files if f["status"] in ("downloaded", "cached")),
            "pages": len(pages),
            "modules": len(modules),
            "module_items": sum(len(m["items"]) for m in modules),
            "assignments": len(assignments),
            "announcements": len(announcements),
            "quizzes": len(quizzes),
            "discussions": len(discussions),
            "panopto_sessions": len(panopto_ids),
            "panopto_folder_sessions": len(folder_sessions),
            "transcripts_fetched": sum(1 for t in transcripts if t["transcript_path"]),
            "zoom_recordings": len(zoom_links),
            "zoom_transcripts": sum(1 for z in zoom_records if z.get("transcript_path")),
            "zoom_slide_sets": sum(1 for z in zoom_records if z.get("slide_count")),
        },
        "front_page": front_page,
        "syllabus": syllabus,
        "modules": modules,
        "files": files,
        "pages": pages,
        "assignments": assignments,
        "announcements": announcements,
        "quizzes": quizzes,
        "discussions": discussions,
        "transcripts": transcripts,
        "zoom": zoom_records,
    }
    save_json(out_dir / "index.json", index)
    print(f"  done. {index['counts']}")
    return index


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scrape one or more Canvas courses (slides, transcripts, etc.).",
    )
    parser.add_argument(
        "course_ids",
        nargs="*",
        type=int,
        help="Canvas course IDs to scrape (find via scripts/list_courses.py).",
    )
    parser.add_argument(
        "--slug",
        action="append",
        default=[],
        help="Optional slug override per course-id (one per --slug, in matching order).",
    )
    args = parser.parse_args()

    if not args.course_ids:
        parser.error("at least one course_id is required (run scripts/list_courses.py to find IDs)")

    slug_overrides = list(args.slug) + [None] * (len(args.course_ids) - len(args.slug))
    summary: dict[str, dict] = {}
    for cid, slug in zip(args.course_ids, slug_overrides):
        try:
            res = scrape_course(cid, slug=slug)
            summary[res["course"]["name"] if isinstance(res.get("course"), dict) else str(cid)] = res["counts"]
        except Exception as e:
            print(f"  !! course {cid} crashed: {e}")
            traceback.print_exc()
            summary[str(cid)] = {"error": str(e)}

    print("\n=== SUMMARY ===")
    print(json.dumps(summary, indent=2))
    save_json(DATA_ROOT / "summary.json", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
