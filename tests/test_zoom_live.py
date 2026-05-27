"""Live end-to-end test against a known-good Zoom recording. Opt-in.

Prereqs:
  - headless-browser container running:
      docker run -d -p127.0.0.1:9933:3000 dgtlmoon/sockpuppetbrowser
  - ffmpeg discoverable (system PATH or bundled static; or set ZOOM_FFMPEG)

Run: ZOOM_LIVE_TEST=1 pytest tests/test_zoom_live.py -q
"""
import os
from pathlib import Path

import pytest

from zoom import ZoomLink, process_zoom_links

# Known-good target (friend's "Week 1" re-recording — see project memory/PoC).
KNOWN_SHARE = (
    "https://bham-ac-uk.zoom.us/rec/share/"
    "ctCzm0tTZGr-3EVeE-O3lNJOvzTS3V8QseEiSpQ4_eSFd0hJMRBJdY_tQZNrqBF6.yjBuvK02pH2m7Vlo"
)
KNOWN_PASSCODE = "9vV&^8hp"

pytestmark = pytest.mark.skipif(
    os.environ.get("ZOOM_LIVE_TEST") != "1",
    reason="set ZOOM_LIVE_TEST=1 (needs the sockpuppetbrowser container + ffmpeg)",
)


def test_zoom_end_to_end(tmp_path):
    link = ZoomLink(share_url=KNOWN_SHARE, passcode=KNOWN_PASSCODE)
    records = process_zoom_links([link], tmp_path, tmp_path)
    assert len(records) == 1
    rec = records[0]
    print("record:", rec)

    assert rec["topic"] == "Week 1 - crisis lecture re-recording"
    assert rec["duration_seconds"] == 1615

    # transcript present and is real captions (not the chapters track)
    assert rec["transcript_path"], f"no transcript: {rec['transcript_status']}"
    srt = (tmp_path / rec["transcript_path"]).read_text(encoding="utf-8")
    assert srt.strip()
    assert "Sharing Started" not in srt
    assert "-->" in srt  # has timed cues

    # at least one slide extracted from the shared-screen track
    assert rec["slide_count"] >= 1, f"no slides: {rec['slides_status']}"
    slide_dir = tmp_path / rec["slides_dir"]
    assert list(slide_dir.glob("slide_*.png"))
