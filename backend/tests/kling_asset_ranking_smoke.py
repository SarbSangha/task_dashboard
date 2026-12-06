"""Which captured file a Kling card shows (utils.generation_backfill._ranked_asset_choices).

Run from backend/:  python tests/kling_asset_ranking_smoke.py

Shapes taken from real cards (2026-11-25 investigation, ~1 card in 10 with
no video): Kling's history row lists a finished video as renditions with no
.mp4 and type "media" (v15-kling.../bs2/..._720p_hd_v2_<hash>), next to its
first-frame image (s15-kling.../kimg/...). A lip-sync job also carries its
voice track (minimax_tts/.../audio.mp3) typed "media".
"""

import os
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.environ.setdefault("DATABASE_URL", "postgresql://placeholder:placeholder@localhost:5432/placeholder")
os.environ.setdefault("ARCHIVE_DATABASE_URL", os.environ["DATABASE_URL"])
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.generation_backfill import _asset_kind, _ranked_asset_choices  # noqa: E402

failures = 0


def check(condition, message):
    global failures
    print(("ok   - " if condition else "FAIL - ") + message)
    if not condition:
        failures += 1


V = "https://v15-kling.klingai.com/bs2/upload-ylab-stunt-sgp/"
FIRST_FRAME = "https://s15-kling.klingai.com/kimg/EMXN1y8qYwoGdXBsb2FkEg55b2V0cHV0X2ZmLmpwZw.origin?x-kcdn-pid=112372"
R540 = V + "3f77-VS7s-kling_540p_v2_a3d8?x-kcdn-pid=112372"
R720 = V + "3f77-VS7s-kling_720p_hd_v2_9ae1?x-kcdn-pid=112372"
OWN_MP4 = V + "e02a-VS7s-output.mp4?x-kcdn-pid=112372"
OTHER_JOB_MP4 = V + "145f-qFXw-output.mp4?x-kcdn-pid=112372"
AUDIO = V + "minimax_tts/06bf/audio.mp3?x-kcdn-pid=112372"
PAGE_THUMB = "https://s15-kling.klingai.com/kimg/EMXN1y8qd:720x540.webp?x-kcdn-pid=112372"


def asset(url, source, asset_type="media", role="output"):
    return {"url": url, "source": source, "assetType": asset_type, "assetRole": role}


def top(*assets):
    ranked = _ranked_asset_choices({"mediaAssets": list(assets)})
    return ranked[0][0] if ranked else None


# What a file is, from where Kling stores it.
check(_asset_kind(asset(R720, "asset_history_works")) == "video", "a history rendition (no .mp4, typed media) is a video")
check(_asset_kind(asset(FIRST_FRAME, "asset_history_works")) == "image", "a kimg file is an image")
check(_asset_kind(asset(AUDIO, "json")) == "audio", "a TTS audio track is audio, not a video")
check(_asset_kind(asset(OWN_MP4, "json", "video")) == "video", "an .mp4 is a video")

# Card 2611: history row = first frame + renditions; the page saw the mp4.
check(top(asset(FIRST_FRAME, "asset_history_works"), asset(R540, "asset_history_works"),
          asset(R720, "asset_history_works"), asset(OWN_MP4, "json", "video")) == R720,
      "history renditions beat the first-frame image; the highest rendition wins")

# A trusted .mp4 beats a rendition of the same tier.
check(top(asset(R720, "asset_history_works"), asset(OWN_MP4, "asset_history_works", "video")) == OWN_MP4,
      "a real .mp4 from the history row beats a rendition")

# Card 2634: history row has only an image; the videos came from a list response (other jobs).
check(top(asset(FIRST_FRAME, "asset_history_works"), asset(OTHER_JOB_MP4, "json", "video")) == FIRST_FRAME,
      "an untrusted page/list video never beats this job's own history image")

# Card 1466: lip-sync - the voice track must never win over a video or an image.
check(top(asset(AUDIO, "asset_history_works"), asset(R720, "asset_history_works")) == R720, "video beats the voice track")
check(top(asset(AUDIO, "json"), asset(PAGE_THUMB, "dom", "image")) == PAGE_THUMB, "even a page image beats the voice track")

# API single-job video is trusted too.
check(top(asset(FIRST_FRAME, "asset_history_works"), asset(OWN_MP4, "fetch_response", "video")) == OWN_MP4,
      "a video from an API response about this job beats a history image")

# Inputs are never shown.
check(top(asset(OWN_MP4, "request_payload", "video", role="input")) is None, "input files are never the card's output")

print("\nall Kling asset ranking checks passed" if not failures else f"\n{failures} check(s) failed")
sys.exit(1 if failures else 0)
