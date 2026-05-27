#!/usr/bin/env python3
"""Build a static, offline browsable site from a scraped course dir.

Reads <course>/index.json (the "zoom" array), <course>/transcripts/*.srt,
<course>/slides/<slug>/*.png and <course>/files/*.pdf, plus an optional
<course>/summaries.json ({slug: "paragraph"}), and writes:

  <course>/index.html              landing grid of lectures
  <course>/lectures/<slug>.html    per-lecture: summary, slide lightbox, transcript
  <course>/assets/{style.css,app.js}

All links are relative so the folder works opened straight from disk / Samba.

Usage: python scripts/build_site.py data/<course-slug>
"""
from __future__ import annotations

import html
import json
import re
import sys
from pathlib import Path


# --------------------------------------------------------------------------- #
# Data loading
# --------------------------------------------------------------------------- #
def fmt_duration(secs: int | None) -> str:
    if not secs:
        return ""
    m, s = divmod(int(secs), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def week_of(topic: str) -> tuple[int, str]:
    """(week number for sorting, display label). Unknown weeks sort last."""
    m = re.search(r"week\s*(\d+)", topic or "", re.I)
    return (int(m.group(1)) if m else 99, m.group(0).title() if m else "")


def parse_srt(path: Path) -> list[tuple[float, str]]:
    """Return [(start_seconds, text)] from an SRT file."""
    if not path or not path.exists():
        return []
    cues: list[tuple[float, str]] = []
    blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8", errors="replace").strip())
    for b in blocks:
        lines = [ln for ln in b.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        ti = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ti is None:
            continue
        start = lines[ti].split("-->")[0].strip()
        m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)", start)
        secs = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))) if m else 0.0
        text = " ".join(lines[ti + 1:]).strip()
        if text:
            cues.append((secs, text))
    return cues


def transcript_paragraphs(cues: list[tuple[float, str]], per: int = 5) -> list[tuple[str, str]]:
    """Group cues into readable paragraphs; return [(timestamp, paragraph_text)]."""
    out = []
    for i in range(0, len(cues), per):
        chunk = cues[i:i + per]
        ts = chunk[0][0]
        stamp = f"{int(ts // 60):d}:{int(ts % 60):02d}"
        out.append((stamp, " ".join(c[1] for c in chunk)))
    return out


def load_lectures(course: Path) -> list[dict]:
    index = json.loads((course / "index.json").read_text(encoding="utf-8"))
    pdfs = sorted((course / "files").glob("*.pdf")) if (course / "files").exists() else []

    def pdf_for_week(wk: int) -> list[Path]:
        return [p for p in pdfs if re.search(rf"week-{wk}\b", p.name, re.I)]

    summaries = {}
    sfile = course / "summaries.json"
    if sfile.exists():
        summaries = json.loads(sfile.read_text(encoding="utf-8"))

    revision = {}
    rfile = course / "revision.json"
    if rfile.exists():
        revision = json.loads(rfile.read_text(encoding="utf-8"))

    lectures = []
    for z in index.get("zoom", []):
        slug = z.get("slug") or ""
        topic = z.get("topic") or z.get("share_url", "")
        wk, wk_label = week_of(topic)
        slides_dir = course / "slides" / slug
        slide_files = sorted(slides_dir.glob("slide_*.png")) if slides_dir.exists() else []
        cues = parse_srt(course / "transcripts" / f"{slug}.srt") if slug else []
        lectures.append({
            "slug": slug,
            "topic": topic,
            "week": wk,
            "week_label": wk_label,
            "start_time": z.get("start_time"),
            "duration": z.get("duration_seconds"),
            "share_url": z.get("share_url"),
            "slides": [f"slide_{i + 1:03d}.png" for i in range(len(slide_files))],
            "n_slides": len(slide_files),
            "cues": cues,
            "n_cues": len(cues),
            "pdfs": [p.name for p in pdf_for_week(wk)],
            "summary": summaries.get(slug, ""),
            "revision": revision.get(slug, {}),
        })
    lectures.sort(key=lambda l: (l["week"], l["topic"].lower()))
    return lectures, index


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def esc(s) -> str:
    return html.escape(str(s or ""))


def page(title: str, body: str, css_href: str, js_href: str | None = None) -> str:
    js = f'<script src="{js_href}" defer></script>' if js_href else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<link rel="stylesheet" href="{css_href}">
{js}
</head>
<body>
{body}
</body>
</html>
"""


def render_index(course_title: str, lectures: list[dict], counts: dict) -> str:
    cards = []
    for l in lectures:
        thumb = (f'<img loading="lazy" src="slides/{esc(l["slug"])}/{esc(l["slides"][0])}" alt="">'
                 if l["slides"] else
                 f'<div class="thumb-empty"><span>{esc(l["week_label"] or "Lecture")}</span></div>')
        chips = []
        if l["n_slides"]:
            chips.append(f'<span class="chip">🖼 {l["n_slides"]} slides</span>')
        if l["n_cues"]:
            chips.append('<span class="chip">📝 transcript</span>')
        if l["pdfs"]:
            chips.append('<span class="chip">📄 PDF</span>')
        if l.get("revision"):
            chips.append('<span class="chip">📚 revision</span>')
        if l["duration"]:
            chips.append(f'<span class="chip">⏱ {fmt_duration(l["duration"])}</span>')
        snippet = l["summary"][:150] + ("…" if len(l["summary"]) > 150 else "") if l["summary"] else ""
        cards.append(f"""
      <a class="card" href="lectures/{esc(l['slug'])}.html">
        <div class="thumb">{thumb}{f'<span class="wk-badge">{esc(l["week_label"])}</span>' if l['week_label'] else ''}</div>
        <div class="card-body">
          <h3>{esc(l['topic'])}</h3>
          <p class="snippet">{esc(snippet)}</p>
          <div class="chips">{''.join(chips)}</div>
        </div>
      </a>""")

    total_slides = sum(l["n_slides"] for l in lectures)
    body = f"""
<header class="hero">
  <div class="hero-inner">
    <p class="eyebrow">University of Birmingham · POLSIS</p>
    <h1>{esc(course_title)}</h1>
    <p class="lede">Lecture recordings, slides &amp; transcripts — browse, read, and revise.</p>
    <div class="stats">
      <span><strong>{len(lectures)}</strong> lectures</span>
      <span><strong>{total_slides}</strong> slides</span>
      <span><strong>{counts.get('files', 0)}</strong> handouts</span>
    </div>
  </div>
</header>
<main class="wrap">
  <section class="grid">{''.join(cards)}</section>
  <footer class="foot">Generated for personal study. Recordings remain on Zoom; this is a local index.</footer>
</main>
"""
    return page(course_title, body, "assets/style.css")


def render_lecture(l: dict, course_title: str) -> str:
    # slides
    if l["slides"]:
        thumbs = "".join(
            f'<button class="slide-thumb" data-i="{i}" style="--n:{i}">'
            f'<img loading="lazy" src="../slides/{esc(l["slug"])}/{esc(s)}" alt="Slide {i + 1}">'
            f'<span>{i + 1}</span></button>'
            for i, s in enumerate(l["slides"])
        )
        slides_section = f"""
  <section id="slides" class="panel">
    <h2>Slides <span class="muted">({l['n_slides']})</span></h2>
    <div class="slide-grid">{thumbs}</div>
  </section>"""
        slide_srcs = json.dumps([f"../slides/{l['slug']}/{s}" for s in l["slides"]])
    else:
        slides_section = """
  <section id="slides" class="panel">
    <h2>Slides</h2>
    <p class="muted empty">No slides — this recording had no screen share (talking-head). The transcript below has the full content.</p>
  </section>"""
        slide_srcs = "[]"

    # transcript
    paras = transcript_paragraphs(l["cues"])
    if paras:
        tx = "".join(
            f'<p class="cue"><a class="ts">{esc(stamp)}</a> {esc(text)}</p>'
            for stamp, text in paras
        )
        transcript_section = f"""
  <section id="transcript" class="panel">
    <div class="tx-head">
      <h2>Transcript <span class="muted">({l['n_cues']} cues)</span></h2>
      <input id="tx-search" type="search" placeholder="Search transcript…">
    </div>
    <div id="tx-body" class="transcript">{tx}</div>
  </section>"""
    else:
        transcript_section = """
  <section id="transcript" class="panel"><h2>Transcript</h2>
  <p class="muted empty">No transcript available.</p></section>"""

    # resources
    res = []
    for pdf in l["pdfs"]:
        nice = re.sub(r"^\d+-", "", pdf)
        res.append(f'<a class="res" href="../files/{esc(pdf)}">📄 {esc(nice)}</a>')
    if l["share_url"]:
        res.append(f'<a class="res" href="{esc(l["share_url"])}" target="_blank" rel="noopener">🎥 Original Zoom recording</a>')
    resources_section = (f'<section class="panel"><h2>Resources</h2><div class="res-list">{"".join(res)}</div></section>'
                         if res else "")

    summary_html = (f'<section class="panel summary"><h2>Summary</h2><p>{esc(l["summary"])}</p></section>'
                    if l["summary"] else "")

    # revision section (topics, key terms, questions, quick facts)
    rev = l.get("revision") or {}
    if rev:
        def _ul(items):
            return "<ul>" + "".join(f"<li>{esc(x)}</li>" for x in items) + "</ul>"
        topics = f'<h3>Key topics</h3>{_ul(rev.get("topics", []))}' if rev.get("topics") else ""
        facts = f'<h3>Quick facts</h3>{_ul(rev.get("quick_facts", []))}' if rev.get("quick_facts") else ""
        terms = ""
        if rev.get("terms"):
            dts = "".join(f"<dt>{esc(t.get('term'))}</dt><dd>{esc(t.get('definition'))}</dd>"
                          for t in rev["terms"])
            terms = f"<h3>Key terms</h3><dl class='terms'>{dts}</dl>"
        questions = ""
        if rev.get("questions"):
            qs = "".join(f"<li>{esc(q)}</li>" for q in rev["questions"])
            questions = f'<h3>Revision questions</h3><ol class="rev-q">{qs}</ol>'
        revision_html = f"""
  <section id="revision" class="panel revision-box">
    <h2>📚 Revision</h2>
    <div class="rev-grid">
      <div class="rev-col">{topics}{facts}</div>
      <div class="rev-col">{terms}</div>
    </div>
    {questions}
  </section>"""
    else:
        revision_html = ""

    meta = []
    if l["week_label"]:
        meta.append(f'<span class="wk-badge dark">{esc(l["week_label"])}</span>')
    if l["start_time"]:
        meta.append(f'<span>{esc(l["start_time"])}</span>')
    if l["duration"]:
        meta.append(f'<span>⏱ {fmt_duration(l["duration"])}</span>')

    body = f"""
<header class="lec-head">
  <div class="wrap">
    <a class="back" href="../index.html">← All lectures</a>
    <h1>{esc(l['topic'])}</h1>
    <div class="meta">{' · '.join(meta)}</div>
    <nav class="anchors">
      {'<a href="#revision">Revision</a>' if revision_html else ''}
      {'<a href="#slides">Slides</a>' if l['slides'] else ''}
      <a href="#transcript">Transcript</a>
    </nav>
  </div>
</header>
<main class="wrap lecture">
  {summary_html}
  {revision_html}
  {slides_section}
  {transcript_section}
  {resources_section}
</main>

<div id="lightbox" class="lightbox" hidden>
  <button class="lb-close" aria-label="Close">✕</button>
  <button class="lb-prev" aria-label="Previous">‹</button>
  <img id="lb-img" alt="">
  <button class="lb-next" aria-label="Next">›</button>
  <div class="lb-counter"></div>
</div>
<script>window.SLIDES = {slide_srcs};</script>
"""
    return page(f"{l['topic']} — {course_title}", body, "../assets/style.css", "../assets/app.js")


CSS = r"""
:root{
  --bg:#f6f7fb; --card:#fff; --ink:#16202e; --muted:#5f6b7a; --line:#e6e9f0;
  --navy:#13294b; --crimson:#c8102e; --accent:#2563eb; --radius:14px;
  --shadow:0 1px 3px rgba(16,32,55,.06),0 8px 24px rgba(16,32,55,.06);
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
  font:16px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;}
a{color:inherit;text-decoration:none}
.wrap{max-width:1100px;margin:0 auto;padding:0 24px}
.muted{color:var(--muted);font-weight:400}

/* hero */
.hero{background:linear-gradient(135deg,var(--navy),#1f3a63 60%,#33507f);color:#fff;
  padding:64px 0 56px;position:relative;overflow:hidden}
.hero:after{content:"";position:absolute;right:-80px;top:-80px;width:320px;height:320px;
  background:radial-gradient(circle,var(--crimson),transparent 70%);opacity:.35}
.hero-inner{max-width:1100px;margin:0 auto;padding:0 24px;position:relative}
.eyebrow{letter-spacing:.12em;text-transform:uppercase;font-size:12px;opacity:.8;margin:0 0 8px}
.hero h1{font-size:clamp(28px,5vw,46px);line-height:1.1;margin:0 0 10px;font-weight:800}
.lede{font-size:18px;opacity:.9;margin:0 0 22px;max-width:60ch}
.stats{display:flex;gap:28px;flex-wrap:wrap;font-size:14px;opacity:.95}
.stats strong{font-size:22px;display:block;font-weight:800}

/* grid */
.grid{display:grid;gap:22px;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));
  padding:40px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  overflow:hidden;box-shadow:var(--shadow);transition:transform .15s,box-shadow .15s;display:flex;flex-direction:column}
.card:hover{transform:translateY(-3px);box-shadow:0 12px 32px rgba(16,32,55,.14)}
.thumb{position:relative;aspect-ratio:16/10;background:#0d1b2a;overflow:hidden}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.thumb-empty{width:100%;height:100%;display:grid;place-items:center;
  background:linear-gradient(135deg,#1f3a63,#13294b);color:#cdd7e6;font-weight:700}
.wk-badge{position:absolute;left:10px;top:10px;background:var(--crimson);color:#fff;
  font-size:12px;font-weight:700;padding:3px 9px;border-radius:999px}
.wk-badge.dark{position:static;display:inline-block}
.card-body{padding:14px 16px 16px;display:flex;flex-direction:column;gap:8px;flex:1}
.card-body h3{margin:0;font-size:16px;line-height:1.3}
.snippet{margin:0;font-size:13px;color:var(--muted);flex:1}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-size:11px;background:#eef2f8;color:#3a4a5e;padding:3px 8px;border-radius:999px;border:1px solid var(--line)}
.foot{color:var(--muted);font-size:13px;padding:20px 0 60px;text-align:center}

/* lecture page */
.lec-head{background:var(--navy);color:#fff;padding:30px 0 0}
.lec-head .back{font-size:13px;opacity:.85}
.lec-head h1{margin:10px 0 8px;font-size:clamp(22px,3.5vw,32px);font-weight:800}
.lec-head .meta{display:flex;gap:14px;flex-wrap:wrap;font-size:14px;opacity:.9;align-items:center}
.anchors{display:flex;gap:18px;margin-top:18px;font-size:14px;font-weight:600}
.anchors a{padding:10px 2px;border-bottom:3px solid transparent;opacity:.9}
.anchors a:hover{border-color:var(--crimson);opacity:1}
.lecture{padding:28px 24px 80px;display:flex;flex-direction:column;gap:22px}
.panel{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:22px 24px;box-shadow:var(--shadow)}
.panel h2{margin:0 0 14px;font-size:18px}
.summary{border-left:4px solid var(--crimson)}
.summary p{margin:0;font-size:17px;line-height:1.65}
.empty{font-style:italic}

/* slide grid */
.slide-grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fill,minmax(180px,1fr))}
.slide-thumb{padding:0;border:1px solid var(--line);background:#0d1b2a;border-radius:10px;
  overflow:hidden;cursor:zoom-in;position:relative;aspect-ratio:16/10}
.slide-thumb img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .2s}
.slide-thumb:hover img{transform:scale(1.04)}
.slide-thumb span{position:absolute;right:6px;bottom:6px;background:rgba(0,0,0,.6);color:#fff;
  font-size:11px;padding:1px 7px;border-radius:999px}

/* transcript */
.tx-head{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
#tx-search{padding:8px 12px;border:1px solid var(--line);border-radius:10px;font-size:14px;min-width:220px}
.transcript{max-height:560px;overflow:auto;padding-right:8px}
.cue{margin:0 0 12px}
.cue .ts{color:var(--accent);font-variant-numeric:tabular-nums;font-size:13px;font-weight:600;margin-right:8px}
.cue.hide{display:none}
mark{background:#fde68a;border-radius:3px}

/* revision */
.revision-box{border-left:4px solid var(--accent);background:linear-gradient(180deg,#f7faff,#fff)}
.rev-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px 32px}
@media(max-width:720px){.rev-grid{grid-template-columns:1fr}}
.revision-box h3{font-size:14px;text-transform:uppercase;letter-spacing:.05em;color:var(--navy);
  margin:18px 0 8px}
.rev-col ul{margin:0;padding-left:20px}
.rev-col li{margin:4px 0}
dl.terms{margin:0}
dl.terms dt{font-weight:700;color:var(--navy);margin-top:10px}
dl.terms dd{margin:2px 0 0;color:#33414f;font-size:15px}
.rev-q{margin:6px 0 0;padding-left:22px}
.rev-q li{margin:0 0 10px;font-weight:500}
/* resources */
.res-list{display:flex;flex-wrap:wrap;gap:10px}
.res{background:#eef2f8;border:1px solid var(--line);padding:9px 14px;border-radius:10px;font-size:14px;font-weight:600}
.res:hover{background:#e2e9f4}

/* lightbox */
.lightbox{position:fixed;inset:0;background:rgba(8,12,20,.94);display:grid;place-items:center;z-index:50}
.lightbox[hidden]{display:none}
#lb-img{max-width:92vw;max-height:88vh;border-radius:6px;box-shadow:0 20px 60px rgba(0,0,0,.5)}
.lb-close,.lb-prev,.lb-next{position:absolute;background:rgba(255,255,255,.12);color:#fff;border:none;
  cursor:pointer;border-radius:50%;width:48px;height:48px;font-size:24px;display:grid;place-items:center}
.lb-close:hover,.lb-prev:hover,.lb-next:hover{background:rgba(255,255,255,.25)}
.lb-close{top:18px;right:18px;font-size:18px}
.lb-prev{left:18px;top:50%;transform:translateY(-50%)}
.lb-next{right:18px;top:50%;transform:translateY(-50%)}
.lb-counter{position:absolute;bottom:20px;color:#fff;font-size:14px;background:rgba(0,0,0,.4);padding:4px 12px;border-radius:999px}
"""

JS = r"""
// Slide lightbox
(function(){
  const slides = window.SLIDES || [];
  const lb = document.getElementById('lightbox');
  if(!lb || !slides.length) return;
  const img = document.getElementById('lb-img');
  const counter = lb.querySelector('.lb-counter');
  let i = 0;
  function show(n){ i=(n+slides.length)%slides.length; img.src=slides[i];
    counter.textContent=(i+1)+' / '+slides.length; }
  function open(n){ show(n); lb.hidden=false; document.body.style.overflow='hidden'; }
  function close(){ lb.hidden=true; document.body.style.overflow=''; }
  document.querySelectorAll('.slide-thumb').forEach(b=>{
    b.addEventListener('click',()=>open(+b.dataset.i)); });
  lb.querySelector('.lb-close').onclick=close;
  lb.querySelector('.lb-next').onclick=()=>show(i+1);
  lb.querySelector('.lb-prev').onclick=()=>show(i-1);
  lb.addEventListener('click',e=>{ if(e.target===lb) close(); });
  document.addEventListener('keydown',e=>{ if(lb.hidden) return;
    if(e.key==='Escape')close(); if(e.key==='ArrowRight')show(i+1); if(e.key==='ArrowLeft')show(i-1); });
})();

// Transcript search
(function(){
  const box=document.getElementById('tx-search'), body=document.getElementById('tx-body');
  if(!box||!body) return;
  const cues=[...body.querySelectorAll('.cue')];
  const orig=cues.map(c=>c.innerHTML);
  box.addEventListener('input',()=>{
    const q=box.value.trim().toLowerCase();
    cues.forEach((c,idx)=>{
      const txt=c.textContent.toLowerCase();
      if(!q){ c.classList.remove('hide'); c.innerHTML=orig[idx]; return; }
      if(txt.includes(q)){ c.classList.remove('hide');
        const re=new RegExp('('+q.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+')','ig');
        // re-highlight from original text nodes only (keep the timestamp link)
        const ts=c.querySelector('.ts'); const tsHtml=ts?ts.outerHTML+' ':'';
        const rest=c.textContent.replace(/^\s*\d+:\d{2}\s*/,'');
        c.innerHTML=tsHtml+rest.replace(re,'<mark>$1</mark>');
      } else { c.classList.add('hide'); }
    });
  });
})();
"""


def revision_markdown(l: dict) -> str:
    """Plain-text/markdown revision sheet stored alongside each lecture."""
    rev = l.get("revision") or {}
    out = [f"# {l['topic']} — Revision\n"]
    if l.get("summary"):
        out.append(l["summary"] + "\n")
    if rev.get("topics"):
        out.append("## Key topics\n" + "\n".join(f"- {t}" for t in rev["topics"]) + "\n")
    if rev.get("terms"):
        out.append("## Key terms\n" + "\n".join(f"- **{t['term']}** — {t['definition']}" for t in rev["terms"]) + "\n")
    if rev.get("quick_facts"):
        out.append("## Quick facts\n" + "\n".join(f"- {f}" for f in rev["quick_facts"]) + "\n")
    if rev.get("questions"):
        out.append("## Revision questions\n" + "\n".join(f"{i}. {q}" for i, q in enumerate(rev["questions"], 1)) + "\n")
    return "\n".join(out)


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: build_site.py <course-dir>")
        return 2
    course = Path(sys.argv[1]).resolve()
    if not (course / "index.json").exists():
        print(f"no index.json in {course}")
        return 1

    course_title = json.loads((course / "index.json").read_text())["course"].get("name") or course.name
    course_title = re.sub(r"^\s*L[HIC]\s+", "", course_title)  # drop UoB level prefix
    course_title = re.sub(r"\s*\(\d+\)\s*$", "", course_title).replace(" 40169", "")

    lectures, index = load_lectures(course)

    (course / "assets").mkdir(exist_ok=True)
    (course / "assets" / "style.css").write_text(CSS, encoding="utf-8")
    (course / "assets" / "app.js").write_text(JS, encoding="utf-8")
    (course / "lectures").mkdir(exist_ok=True)
    (course / "index.html").write_text(
        render_index(course_title, lectures, index.get("counts", {})), encoding="utf-8")
    for l in lectures:
        (course / "lectures" / f"{l['slug']}.html").write_text(
            render_lecture(l, course_title), encoding="utf-8")

    # revision sheets stored alongside each lecture (portable markdown)
    rev_dir = course / "revision"
    rev_dir.mkdir(exist_ok=True)
    n_rev = 0
    for l in lectures:
        if l.get("revision"):
            (rev_dir / f"{l['slug']}.md").write_text(revision_markdown(l), encoding="utf-8")
            n_rev += 1

    print(f"built site: {course/'index.html'}")
    print(f"  {len(lectures)} lectures, "
          f"{sum(l['n_slides'] for l in lectures)} slides, "
          f"{sum(1 for l in lectures if l['summary'])} summaries, "
          f"{n_rev} revision sheets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
