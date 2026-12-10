"""Tools for the clip-editor agent: list candidates, prep a clip for review, cut an edited Short, post it.

  python edit.py list                      top clips of the last 24h, posted ones flagged
  python edit.py prep <clip url>           download + loudness per second + frame sheet (+ transcript)
  python edit.py cut <id> --start S --end E --hook "TEXT" [--captions]
  python edit.py send <id> --title T --description D --tags A,B --why W   hand it to JunkOh for approval
  python edit.py pending [--all]           (JunkOh) Shorts waiting: pending = not reviewed, picked = chosen, waiting to post
  python edit.py review <id> picked|posted|rejected [--note N]                  (JunkOh) record the decision
  python edit.py upload <id>               (JunkOh) host the edited Short on the repo's `clips` release, print its URL
  python edit.py mark <id>                 (JunkOh) record the clip as posted so Clip Bot never reposts it
"""
import argparse, json, math, re, subprocess, sys, time
from pathlib import Path

import clipbot

HERE = Path(__file__).parent
WORK = HERE / "work"
QUEUE = WORK / "queue.json"  # Shorts waiting for JunkOh's approval
REPO = "pucstopr30jr-code/clip-bot"
FONT = "C\\:/Windows/Fonts/arialbd.ttf"  # drawtext needs ':' escaped in filter args


def sh(*cmd, cwd=None):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, cwd=cwd).stdout


def ytdlp(*args):
    return sh(sys.executable, "-m", "yt_dlp", *args)


def meta(cid):
    d = WORK / cid
    if not (d / "meta.json").exists():
        sys.exit(f"run `prep` first: {d / 'meta.json'} missing")
    return d, json.loads((d / "meta.json").read_text(encoding="utf-8"))


def cmd_list(a):
    posted = json.loads(clipbot.STATE.read_text())["posted"]
    clips = [c for login in clipbot.STREAMERS for c in clipbot.top_clips(login)]
    for c in sorted(clips, key=lambda c: -(c.get("view_count") or 0)):
        row = {k: c.get(k) for k in ("id", "login", "title", "view_count", "duration", "url")}
        print(json.dumps(row | {"posted": c["id"] in posted}, ensure_ascii=False))


def loudness(src):
    # RMS level per 1 s window (8 kHz, 8000 samples), in dB; the hype moments are the loud ones.
    err = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", src, "-af",
         "aresample=8000,asetnsamples=n=8000,astats=metadata=1:reset=1,"
         "ametadata=print:key=lavfi.astats.Overall.RMS_level", "-f", "null", "-"],
        capture_output=True, text=True).stderr
    vals = re.findall(r"RMS_level=(-?[\d.]+|-inf)", err)
    return [-99.0 if v == "-inf" else round(float(v), 1) for v in vals]


def transcribe(src, out):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None
    import numpy as np
    # Decode with ffmpeg ourselves: faster-whisper's PyAV loader breaks on PyAV 19.
    pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(src), "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    audio = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768
    segs, _ = WhisperModel("base", device="cpu", compute_type="int8").transcribe(audio, word_timestamps=True, vad_filter=True)  # VAD: word timing crashes on non-speech stretches without it
    words = [{"t0": w.start, "t1": w.end, "w": w.word.strip()} for s in segs for w in (s.words or [])]
    out.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")  # Windows default codepage crashes on emoji/accents
    return words


def cmd_prep(a):
    info = json.loads(ytdlp("-j", a.url))
    cid = str(info["id"])
    d = WORK / cid
    d.mkdir(parents=True, exist_ok=True)
    login = a.url.split("twitch.tv/")[1].split("/")[0].lower()  # yt-dlp's uploader_id is numeric
    m = {"id": cid, "login": login, "title": info.get("title"), "url": a.url,
         "views": info.get("view_count"), "duration": info.get("duration")}
    (d / "meta.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    if not (d / "raw.mp4").exists():
        ytdlp("-q", "-f", "best[ext=mp4]/best", "-o", str(d / "raw.mp4"), a.url)
    dur = float(sh("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(d / "raw.mp4")))
    step = max(1, math.ceil(dur / 16))
    sh("ffmpeg", "-y", "-loglevel", "error", "-i", "raw.mp4", "-vf",
       f"fps=1/{step},scale=320:-1,tile=4x4", "-frames:v", "1", "sheet.jpg", cwd=d)
    print(json.dumps(m, ensure_ascii=False))
    print(f"duration {dur:.1f}s; frame sheet {d / 'sheet.jpg'} (4x4, left to right, one frame every {step}s from 0s)")
    print("loudness dB per second:", " ".join(f"{i}:{v}" for i, v in enumerate(loudness(str(d / "raw.mp4")))))
    words = transcribe(d / "raw.mp4", d / "words.json")
    if words is None:
        print("transcript: none (faster-whisper not installed, so --captions is unavailable)")
    else:
        print("transcript:", " ".join(f"[{w['t0']:.1f}]{w['w']}" for w in words))


def srt(words, start, end, path):
    # 3-word caption chunks, shifted so the cut starts at 0.
    ws = [w for w in words if w["t0"] >= start and w["t1"] <= end]
    ts = lambda t: f"{int(t // 3600):02}:{int(t % 3600 // 60):02}:{int(t % 60):02},{int(t * 1000 % 1000):03}"
    out = []
    for i in range(0, len(ws), 3):
        g = ws[i:i + 3]
        out.append(f"{len(out) + 1}\n{ts(g[0]['t0'] - start)} --> {ts(g[-1]['t1'] - start)}\n"
                   + " ".join(w["w"] for w in g).upper() + "\n")
    path.write_text("\n".join(out), encoding="utf-8")
    return bool(out)


def cmd_cut(a):
    d, m = meta(a.id)
    if a.end <= a.start or a.end - a.start > 60:
        sys.exit("--end must be after --start, and a Short is at most 60 s")
    (d / "hook.txt").write_text(a.hook.upper(), encoding="utf-8")
    vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:2[bg];"
          "[0:v]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,"
          f"drawtext=fontfile='{FONT}':textfile=hook.txt:fontsize=72:fontcolor=white:borderw=6:bordercolor=black:"
          "x=(w-text_w)/2:y=260")
    if a.captions:
        if not (d / "words.json").exists():
            sys.exit("no transcript: install faster-whisper and run prep again, or cut without --captions")
        if srt(json.loads((d / "words.json").read_text(encoding="utf-8")), a.start, a.end, d / "caps.srt"):
            vf += (",subtitles=caps.srt:force_style='FontName=Arial,FontSize=16,Bold=1,Outline=3,"
                   "Alignment=2,MarginV=70,PrimaryColour=&H0000FFFF'")
    sh("ffmpeg", "-y", "-loglevel", "error", "-ss", str(a.start), "-to", str(a.end), "-i", "raw.mp4",
       "-filter_complex", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
       "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "short.mp4", cwd=d)
    sh("ffmpeg", "-y", "-loglevel", "error", "-ss", "1", "-i", "short.mp4", "-frames:v", "1",
       "-vf", "scale=360:-1", "preview.jpg", cwd=d)
    print(f"made {d / 'short.mp4'} ({a.end - a.start:.1f}s); look at {d / 'preview.jpg'}")


def load_queue():
    return json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else {}


def save_queue(q):
    QUEUE.write_text(json.dumps(q, indent=1, ensure_ascii=False), encoding="utf-8")


def cmd_send(a):
    # Clip editor -> JunkOh: hand a finished Short over for approval. Nothing is posted here.
    d, m = meta(a.id)
    if not (d / "short.mp4").exists():
        sys.exit("run `cut` first")
    q = load_queue()
    q[a.id] = {"status": "pending", "title": a.title, "description": a.description, "tags": a.tags,
               "streamer": m["login"], "clip_url": m["url"], "clip_views": m["views"],
               "short": str(d / "short.mp4"), "preview": str(d / "preview.jpg"),
               "why": a.why, "sent": time.strftime("%Y-%m-%d %H:%M")}
    save_queue(q)
    print("sent to JunkOh for approval:", a.id)


def cmd_pending(a):
    for cid, e in load_queue().items():
        if a.all or e["status"] in ("pending", "picked"):  # picked = JunkOh chose it; waiting for a free posting slot
            print(json.dumps({"id": cid} | e, ensure_ascii=False))


def cmd_review(a):
    q = load_queue()
    if a.id not in q:
        sys.exit(f"{a.id} is not in the queue")
    q[a.id] |= {"status": a.status, "note": a.note, "reviewed": time.strftime("%Y-%m-%d %H:%M")}
    save_queue(q)
    print(a.id, "->", a.status)


def cmd_upload(a):
    d, m = meta(a.id)
    name = f"{m['login']}_{m['id']}_edit.mp4"
    (d / name).write_bytes((d / "short.mp4").read_bytes())
    sh("gh", "release", "upload", "clips", str(d / name), "--clobber", "-R", REPO)
    print(f"https://github.com/{REPO}/releases/download/clips/{name}")


def cmd_cap(a):
    """How many posts today (since midnight Eastern) and how many slots are left."""
    posted = json.loads(clipbot.STATE.read_text())["posted"]
    n = clipbot.posts_today(posted)
    print(json.dumps({"posted_today": n, "limit": clipbot.MAX_PER_DAY, "slots_left": max(0, clipbot.MAX_PER_DAY - n)}))


def cmd_mark(a):
    # Pull first: the scheduled bot also writes state.json.
    sh("git", "pull", "-q", "--rebase", cwd=HERE)
    state = json.loads(clipbot.STATE.read_text())
    state["posted"][a.id] = time.time()
    clipbot.STATE.write_text(json.dumps(state, indent=1))
    sh("git", "-c", "user.name=clip-bot", "-c", "user.email=clip-bot@users.noreply.github.com", "commit", "-qm", f"posted edited clip {a.id}", "state.json", cwd=HERE)
    sh("git", "push", "-q", cwd=HERE)
    print("marked", a.id)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # clip titles carry emoji; the Windows console default can't print them
    # self-check: captions chunk 3 words and shift to the cut's start
    import tempfile
    p = Path(tempfile.gettempdir()) / "edit_selfcheck.srt"
    w = [{"t0": 10 + i, "t1": 10.5 + i, "w": f"w{i}"} for i in range(4)]
    assert srt(w, 10, 20, p) and p.read_text().startswith("1\n00:00:00,000 --> 00:00:02,500\nW0 W1 W2")

    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("prep").add_argument("url")
    c = sub.add_parser("cut")
    c.add_argument("id"); c.add_argument("--start", type=float, required=True)
    c.add_argument("--end", type=float, required=True); c.add_argument("--hook", required=True)
    c.add_argument("--captions", action="store_true")
    s = sub.add_parser("send")
    s.add_argument("id"); s.add_argument("--title", required=True); s.add_argument("--description", required=True)
    s.add_argument("--tags", required=True); s.add_argument("--why", required=True)
    sub.add_parser("pending").add_argument("--all", action="store_true")
    r = sub.add_parser("review")
    r.add_argument("id"); r.add_argument("status", choices=["picked", "posted", "rejected"]); r.add_argument("--note", default="")
    sub.add_parser("upload").add_argument("id")
    sub.add_parser("mark").add_argument("id")
    sub.add_parser("cap")
    a = ap.parse_args()
    {"list": cmd_list, "prep": cmd_prep, "cut": cmd_cut, "send": cmd_send, "pending": cmd_pending,
     "review": cmd_review, "upload": cmd_upload, "mark": cmd_mark, "cap": cmd_cap}[a.cmd](a)
