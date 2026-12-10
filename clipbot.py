"""Posts the most-viewed new Twitch clips of CaseOh and Jynxzi as YouTube Shorts.

Viewers clip the hype moments themselves, so Twitch's top clips are the viral picks.
Each run: list the last 24h's top clips, take the best one not posted yet, make it 9:16,
host it as a GitHub release asset, and send it to a Zapier webhook that uploads to YouTube.
"""
import json, os, subprocess, sys, time, urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

STREAMERS = {"caseoh_": "CaseOh", "jynxzi": "Jynxzi"}
MIN_VIEWS = int(os.environ.get("MIN_VIEWS", "1000"))
MAX_PER_DAY = int(os.environ.get("MAX_PER_DAY", "5"))
PRIVACY = os.environ.get("PRIVACY", "public")
HOOK = os.environ.get("ZAP_HOOK", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
RELEASE = "clips"
STATE = Path(__file__).with_name("state.json")
DAY = 24 * 3600
EASTERN = ZoneInfo("America/New_York")


def posts_today(posted, now=None):
    """Posts since midnight Eastern: the daily cap resets at midnight, not on a rolling 24h."""
    now = datetime.fromtimestamp(now or time.time(), EASTERN)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return sum(1 for t in posted.values() if t >= midnight)


# Self-check: at 11:55 PM an 11:50 PM post counts; at 12:10 AM the next day starts a fresh count.
_eve = datetime(2026, 12, 10, 23, 50, tzinfo=EASTERN).timestamp()
assert posts_today({"a": _eve}, _eve + 300) == 1 and posts_today({"a": _eve}, _eve + 1200) == 0


def run(*cmd):
    subprocess.run(cmd, check=True)


def top_clips(login):
    out = subprocess.run(
        [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--playlist-end", "10", "-j",
         f"https://www.twitch.tv/{login}/clips?filter=clips&range=24hr"],
        capture_output=True, text=True, check=True).stdout
    return [dict(json.loads(l), login=login) for l in out.splitlines() if l.strip()]


def pick(clips, posted):
    ok = [c for c in clips if c["id"] not in posted
          and (c.get("view_count") or 0) >= MIN_VIEWS and (c.get("duration") or 99) <= 60]
    return max(ok, key=lambda c: c["view_count"], default=None)


def make_short(src, dst):
    # Blurred copy fills the 9:16 frame; the full 16:9 clip sits in the middle so the facecam isn't cropped off.
    run("ffmpeg", "-y", "-loglevel", "error", "-i", src, "-filter_complex",
        "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:2[bg];"
        "[0:v]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", dst)


def main():
    state = json.loads(STATE.read_text()) if STATE.exists() else {"posted": {}}
    posted = state["posted"]
    now = time.time()
    if posts_today(posted, now) >= MAX_PER_DAY:
        print("daily cap reached"); return
    clips = [c for login in STREAMERS for c in top_clips(login)]
    clip = pick(clips, posted)
    if not clip:
        print("no new clip above", MIN_VIEWS, "views"); return
    name = STREAMERS[clip["login"]]
    print(f"picked {name}: {clip['title']!r} ({clip['view_count']} views) {clip['url']}")

    run(sys.executable, "-m", "yt_dlp", "-q", "-f", "best[ext=mp4]/best", "-o", "raw.mp4", clip["url"])
    short = f"{clip['login']}_{clip['id']}.mp4"
    make_short("raw.mp4", short)
    run("gh", "release", "upload", RELEASE, short, "--clobber", "-R", REPO)
    video_url = f"https://github.com/{REPO}/releases/download/{RELEASE}/{short}"

    title = f"{name}: {clip['title']}"[:90] + " #shorts"
    desc = (f"{name} live on Twitch: https://www.twitch.tv/{clip['login']}\n"
            f"Original clip: {clip['url']}\n\nAll credit to {name}. #{name.lower()} #shorts")
    body = json.dumps({"title": title, "description": desc, "video_url": video_url,
                       "privacy": PRIVACY, "tags": f"{name},{name.lower()} clips,shorts,twitch"}).encode()
    req = urllib.request.Request(HOOK, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        assert r.status < 300, r.status

    posted[clip["id"]] = now
    STATE.write_text(json.dumps(state, indent=1))
    print("sent to Zapier:", title)


if __name__ == "__main__":
    # self-check of the picker: skips posted, low-view and too-long clips, then takes the most viewed
    t = [{"id": "a", "view_count": 5000, "duration": 30}, {"id": "b", "view_count": 9000, "duration": 30},
         {"id": "c", "view_count": 99999, "duration": 90}, {"id": "d", "view_count": 50, "duration": 20}]
    assert pick(t, {"b": 1})["id"] == "a" and pick(t, {"a": 1, "b": 1}) is None
    if not HOOK or not REPO:
        sys.exit("set ZAP_HOOK and GITHUB_REPOSITORY")
    main()
