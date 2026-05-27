"""Unit tests for scripts/zoom.py — pure logic, no network/browser/ffmpeg.

Run: source venv/bin/activate && pytest tests/test_zoom_unit.py -q
"""
import subprocess
from pathlib import Path

import pytest

import zoom
from zoom import (
    PlayInfo,
    ZoomClient,
    ZoomLink,
    build_play_info,
    find_ffmpeg,
    find_zoom_links,
    transcript_list_to_srt,
    vtt_to_srt,
    _looks_like_chapters,
)

SHARE = "https://bham-ac-uk.zoom.us/rec/share/ctCzm0tTZGr-3EVeE.yjBuvK02pH2m7Vlo"


# --------------------------------------------------------------------------- #
# Link + passcode extraction
# --------------------------------------------------------------------------- #
def test_real_example_anchor_with_passcode_below():
    """The format the friend has: an anchor, then 'Passcode: ...' on the line below.
    The passcode '9vV&^8hp' is HTML-escaped as 9vV&amp;^8hp in the page body."""
    html = (
        f'<p>Week 1 recording: <a href="{SHARE}">Watch the lecture</a></p>\n'
        f'<p>Passcode: 9vV&amp;^8hp</p>'
    )
    links = find_zoom_links(html)
    assert len(links) == 1
    assert links[0].share_url == SHARE
    assert links[0].passcode == "9vV&^8hp"
    assert links[0].title_hint == "Watch the lecture"


def test_plaintext_url_then_passcode_line():
    html = f"Recording: {SHARE}\nPasscode: hunter2\n"
    links = find_zoom_links(html)
    assert links[0].passcode == "hunter2"


def test_br_separated_passcode():
    html = f'<a href="{SHARE}">L1</a><br>Passcode: abcd1234<br>'
    assert find_zoom_links(html)[0].passcode == "abcd1234"


def test_password_label_variant():
    html = f"{SHARE}\nPassword: zoompass\n"
    assert find_zoom_links(html)[0].passcode == "zoompass"


def test_two_links_each_with_own_passcode():
    u1 = "https://bham-ac-uk.zoom.us/rec/share/AAA.bbb"
    u2 = "https://bham-ac-uk.zoom.us/rec/share/CCC.ddd"
    html = f"<p>{u1}<br>Passcode: pass1</p><p>{u2}<br>Passcode: pass2</p>"
    links = {l.share_url: l.passcode for l in find_zoom_links(html)}
    assert links[u1] == "pass1"
    assert links[u2] == "pass2"


def test_link_without_passcode_is_kept():
    links = find_zoom_links(f'<a href="{SHARE}">x</a>')
    assert len(links) == 1 and links[0].passcode is None


def test_passcode_too_far_is_not_paired():
    """A passcode beyond the lookahead window must not be falsely attached."""
    filler = "x" * (zoom.PASSCODE_WINDOW + 50)
    html = f"{SHARE}\n{filler}\nPasscode: faraway\n"
    assert find_zoom_links(html)[0].passcode is None


def test_no_links_in_unrelated_html():
    assert find_zoom_links("<p>nothing to see, panopto.eu only</p>") == []
    assert find_zoom_links("") == []


# --------------------------------------------------------------------------- #
# Transcript conversion
# --------------------------------------------------------------------------- #
def test_transcript_list_to_srt():
    cues = [
        {"ts": "00:00:13.340", "end_ts": "00:00:27.000", "text": "Hello and welcome"},
        {"ts": "00:00:27.840", "end_ts": "00:00:30.100", "text": "Next line"},
    ]
    srt = transcript_list_to_srt(cues)
    lines = srt.splitlines()
    assert lines[0] == "1"
    assert lines[1] == "00:00:13,340 --> 00:00:27,000"  # '.' -> ',' for SRT
    assert lines[2] == "Hello and welcome"
    assert "2" in srt and "00:00:27,840 --> 00:00:30,100" in srt


def test_transcript_list_skips_empty_and_renumbers():
    cues = [
        {"ts": "00:00:01.000", "end_ts": "00:00:02.000", "text": "  "},   # empty -> skip
        {"ts": "00:00:03.000", "end_ts": "00:00:04.000", "text": "real"},
    ]
    srt = transcript_list_to_srt(cues)
    assert srt.startswith("1\n00:00:03,000 --> 00:00:04,000\nreal")


def test_vtt_to_srt():
    vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:03.500 align:start\nHello world\n"
    srt = vtt_to_srt(vtt)
    assert "1\n00:00:01,000 --> 00:00:03,500\nHello world" in srt
    assert "align" not in srt  # cue settings stripped


def test_reject_chapters_track():
    """The 'chapters' VTT (Sharing Started/Stopped) must be detected and rejected."""
    chapters = (
        "WEBVTT\n\nchapter-0\n00:00:00.000 --> 00:26:50.240\nSharing Started\n\n"
        "chapter-1\n00:26:50.240 --> 00:26:55.600\nSharing Stopped\n"
    )
    assert _looks_like_chapters(chapters) is True
    real = "WEBVTT\n\n1\n00:00:01.000 --> 00:00:03.000\nHello and welcome\n"
    assert _looks_like_chapters(real) is False


def test_reject_real_poc_chapters_file_if_present():
    """If the PoC chapters capture exists, confirm it's classified as chapters."""
    p = Path.home() / "workspace" / "zoom-scraper" / "transcript_raw.vtt"
    if not p.exists():
        pytest.skip("PoC transcript_raw.vtt not present")
    assert _looks_like_chapters(p.read_text(encoding="utf-8")) is True


# --------------------------------------------------------------------------- #
# build_play_info
# --------------------------------------------------------------------------- #
def test_build_play_info_from_real_shape():
    result = {
        "duration": "1615",
        "disableDownload": "True",
        "hasTranscript": "True",
        "expiredTime": "3600000",
        "shareMp4Url": "https://ssrweb.zoom.us/.../as_1920x1200.mp4",
        "transcriptUrl": "/rec/play/vtt?type=transcript&fid=abc",
        "transcriptList": [{"ts": "00:00:01.000", "end_ts": "00:00:02.000", "text": "hi"}],
        "vttRanges": {"share": [{"startTime": "00:00:00.000", "endTime": "00:26:50.240",
                                 "text": "Sharing Started\n"}]},
        "meet": {"topic": "Week 1 - crisis lecture re-recording",
                 "meetingStartTimeStr": "Apr 14, 2026 01:22 PM"},
    }
    p = build_play_info(result)
    assert p.topic == "Week 1 - crisis lecture re-recording"
    assert p.duration_seconds == 1615
    assert p.disable_download is True and p.has_transcript is True
    assert p.expired_time_ms == 3600000
    assert p.share_window == ("00:00:00.000", "00:26:50.240")
    assert p.transcript_list and p.share_mp4_url.endswith(".mp4")


# --------------------------------------------------------------------------- #
# ffmpeg discovery
# --------------------------------------------------------------------------- #
def test_find_ffmpeg_env_first(tmp_path, monkeypatch):
    fake = tmp_path / "ffmpeg"
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setenv("ZOOM_FFMPEG", str(fake))
    assert find_ffmpeg() == str(fake)


def test_find_ffmpeg_falls_back_to_path(monkeypatch):
    monkeypatch.delenv("ZOOM_FFMPEG", raising=False)
    monkeypatch.setattr(zoom.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    assert find_ffmpeg() == "/usr/bin/ffmpeg"


def test_find_ffmpeg_none(monkeypatch):
    monkeypatch.setenv("ZOOM_FFMPEG", "/nonexistent/ffmpeg")
    monkeypatch.setattr(zoom.shutil, "which", lambda name: None)
    monkeypatch.setattr(zoom.Path, "home", staticmethod(lambda: Path("/nonexistent")))
    assert find_ffmpeg() is None


# --------------------------------------------------------------------------- #
# Slide segmentation + extraction (numpy/ffmpeg) — verifies video collapse + cleanup
# --------------------------------------------------------------------------- #
def _play_with_share():
    return PlayInfo(raw={}, share_mp4_url="https://ssrweb.zoom.us/x/share.mp4", share_window=None)


def _make_analysis(adir, n_a=8, n_b=16):
    """Synthetic 1fps frames: slide A (static), then slide B with a PLAYING video
    region (noise) bottom-right. _segment_slides should collapse to ~2 slides."""
    import numpy as np
    from PIL import Image
    adir.mkdir(parents=True, exist_ok=True)
    H, W = 140, 240
    rng = np.random.default_rng(0)
    idx = 1

    def save(arr):
        nonlocal idx
        Image.fromarray(arr.astype("uint8"), "L").save(adir / f"a_{idx:05d}.png")
        idx += 1

    for _ in range(n_a):                       # slide A
        f = np.full((H, W), 180, np.uint8)
        f[0:30, :] = 210; f[60:90, 20:120] = 60
        save(f)
    for _ in range(n_b):                       # slide B + playing video
        f = np.full((H, W), 180, np.uint8)
        f[0:30, :] = 120; f[60:90, 20:120] = 160
        f[90:140, 140:240] = rng.integers(0, 255, (50, 100))
        save(f)


def test_segment_slides_collapses_embedded_video(tmp_path):
    adir = tmp_path / "ana"
    _make_analysis(adir)
    reps = zoom._segment_slides(adir)
    # 24 frames -> ~2 slides (A, B); the 16 video frames collapse into B.
    assert 2 <= len(reps) <= 3, reps


def test_segment_slides_skips_blank(tmp_path):
    import numpy as np
    from PIL import Image
    adir = tmp_path / "ana"; adir.mkdir()
    for i in range(1, 9):                       # all-black share track (talking head)
        Image.fromarray(np.zeros((140, 240), np.uint8), "L").save(adir / f"a_{i:05d}.png")
    assert zoom._segment_slides(adir) == []


def test_extract_slides_orchestration_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(zoom, "find_ffmpeg", lambda: "ffmpeg")
    holder = {}

    def fake_download(self, url, cookies, dest):
        Path(dest).write_bytes(b"fakemp4"); holder["mp4"] = Path(dest); return True, "ok"

    monkeypatch.setattr(ZoomClient, "_download", fake_download)
    monkeypatch.setattr(zoom, "_segment_slides", lambda adir: [0, 5, 9])

    def fake_run(cmd, **kw):
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        if "%05d" in out.name:                  # analysis pass -> a dummy frame
            (out.parent / "a_00001.png").write_bytes(b"x")
        else:                                    # full-res rep extraction
            out.write_bytes(b"\x89PNG")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(zoom.subprocess, "run", fake_run)

    path, status = ZoomClient().extract_slides(_play_with_share(), [], tmp_path / "slides", "week-1")
    assert status == "extracted (3 slides)"      # 3 reps -> 3 full-res slides
    assert sorted(p.name for p in path.glob("*.png")) == ["slide_001.png", "slide_002.png", "slide_003.png"]
    assert not holder["mp4"].exists()            # temp mp4 cleaned up


def test_extract_slides_ffmpeg_error_still_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(zoom, "find_ffmpeg", lambda: "ffmpeg")
    holder = {}

    def fake_download(self, url, cookies, dest):
        Path(dest).write_bytes(b"fakemp4"); holder["mp4"] = Path(dest); return True, "ok"

    monkeypatch.setattr(ZoomClient, "_download", fake_download)
    monkeypatch.setattr(zoom.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b"", b"boom"))

    path, status = ZoomClient().extract_slides(_play_with_share(), [], tmp_path / "slides", "week-1")
    assert path is None and status.startswith("ffmpeg-error")
    assert not holder["mp4"].exists()


def test_extract_slides_no_share_video(tmp_path):
    path, status = ZoomClient().extract_slides(PlayInfo(raw={}), [], tmp_path, "x")
    assert path is None and status == "no-share-video"


def test_extract_slides_idempotent_cache(tmp_path):
    out = tmp_path / "week-1"; out.mkdir()
    (out / "slide_001.png").write_bytes(b"\x89PNG")
    path, status = ZoomClient().extract_slides(_play_with_share(), [], tmp_path, "week-1")
    assert status == "cached" and path == out


# --------------------------------------------------------------------------- #
# Transcript writing (inline path, no network) + idempotency
# --------------------------------------------------------------------------- #
def test_fetch_transcript_inline(tmp_path):
    play = PlayInfo(raw={}, transcript_list=[
        {"ts": "00:00:01.000", "end_ts": "00:00:02.000", "text": "hello"}])
    dest, status = ZoomClient().fetch_transcript(play, [], tmp_path, "week-1")
    assert status == "downloaded (inline)"
    assert dest.read_text().startswith("1\n00:00:01,000 --> 00:00:02,000\nhello")
    # second call is cached
    _, status2 = ZoomClient().fetch_transcript(play, [], tmp_path, "week-1")
    assert status2 == "cached"


def test_fetch_transcript_none_when_empty(tmp_path):
    play = PlayInfo(raw={}, transcript_list=[], transcript_url=None)
    dest, status = ZoomClient().fetch_transcript(play, [], tmp_path, "week-1")
    assert dest is None and status == "no captions"
