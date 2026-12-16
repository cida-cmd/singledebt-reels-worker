"""
SingleDebt Reels worker (runs on GitHub Actions every few minutes, or on any PC with Python + ffmpeg).

Each run:
  1. checks in with WordPress
  2. YouTube uploads that are due
  3. production steps for planned videos (script, voice, pictures, music - done by WordPress, one step per call)
  4. renders approved videos and uploads the MP4, cover and subtitles back to WordPress
  5. once a day: YouTube statistics
It stops after MAX_MINUTES so a run never overlaps the next one for long.

Settings come from environment variables (GitHub: Settings -> Secrets and variables -> Actions):
  WP_URL       https://your-site.com          (required)
  WP_SECRET    the worker secret from WordPress -> SingleDebt Reels -> API keys (required)
  MAX_MINUTES  optional, default 20
  ANALYTICS_HOUR_UTC  optional, default 2 (07:30 India)
"""
import datetime as dt
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

import requests

import render
import youtube

WP_URL = os.environ.get("WP_URL", "").rstrip("/")
SECRET = os.environ.get("WP_SECRET", "")
MAX_MIN = float(os.environ.get("MAX_MINUTES", "20"))
ANALYTICS_HOUR = int(os.environ.get("ANALYTICS_HOUR_UTC", "2"))
WORKER = os.environ.get("WORKER_NAME") or ("github-" + os.environ.get("GITHUB_RUN_ID", "local"))
START = time.time()
API = f"{WP_URL}/wp-json/ai-reels/v2"
API_PLAIN = f"{WP_URL}/?rest_route=/ai-reels/v2"  # sites without pretty permalinks
HEAD = {"X-AI-Reels-Secret": SECRET, "User-Agent": "SingleDebtReelsWorker/1.0"}


API_MODE = {"plain": False}


def left():
    return MAX_MIN * 60 - (time.time() - START)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def wp(method, path, **kw):
    for attempt in range(3):
        try:
            url = API + path
            if API_MODE["plain"]:
                p, _, q = path.partition("?")
                url = API_PLAIN + p + ("&" + q if q else "")
            r = requests.request(method, url, headers=HEAD, timeout=kw.pop("timeout", 120), **kw)
            if r.status_code == 403:
                sys.exit("WordPress refused the secret (403). Copy WP_SECRET again from SingleDebt Reels -> API keys.")
            if r.status_code >= 500 and attempt < 2:
                time.sleep(5)
                continue
            try:
                return r.json()
            except ValueError:
                return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:200]}"}
        except requests.RequestException as e:
            if attempt == 2:
                return {"ok": False, "error": str(e)}
            time.sleep(5)
    return {"ok": False}


def update(job_id, claim, **fields):
    body = {"job_id": job_id, "claim": claim, **fields}  # JSON body: "report" arrives in WordPress as an array
    return wp("POST", "/tasks/update", json=body)


def upload_file(job_id, claim, kind, path):
    mime = {"video": "video/mp4", "cover": "image/jpeg", "srt": "text/plain"}[kind]
    name = {"video": f"reel-{job_id}.mp4", "cover": f"reel-{job_id}-cover.jpg", "srt": f"reel-{job_id}.srt"}[kind]
    with open(path, "rb") as f:
        r = wp("POST", "/upload", data={"job_id": job_id, "kind": kind, "claim": claim},
               files={"file": (name, f, mime)}, timeout=900)
    if not r.get("url"):
        raise render.RenderError(f"Upload of the {kind} failed: {r.get('message') or r.get('error') or r}")
    return r["url"]


def ensure_ffmpeg():
    if shutil.which("ffmpeg"):
        return
    log("installing ffmpeg ...")
    subprocess.run(["sudo", "apt-get", "update", "-qq"], check=False)
    subprocess.run(["sudo", "apt-get", "install", "-y", "-qq", "ffmpeg", "fonts-noto-core"], check=True)


# ------------------------------------------------------------------ tasks

def do_render(task, brand):
    jid, claim = task["id"], task["claim"]
    log(f"render #{jid}: {(task.get('script') or {}).get('title', '')[:70]}")
    ensure_ffmpeg()
    wd = Path(tempfile.gettempdir()) / f"reel_{jid}"
    try:
        out = render.render(task, brand, wd)
        upload_file(jid, claim, "video", out["video"])
        if out.get("cover"):
            try:
                upload_file(jid, claim, "cover", out["cover"])
            except render.RenderError as e:
                out["report"]["warnings"].append("Cover not uploaded: " + str(e)[:120])
        try:
            upload_file(jid, claim, "srt", out["srt"])
        except render.RenderError as e:
            log("  ! subtitles:", e)
        rep = out["report"]
        r = update(jid, claim, status="rendered", report=rep,
                   message=f"Rendered on GitHub: {rep['seconds']} s, {rep['size_mb']} MB, {rep.get('loudness_lufs')} LUFS, in {rep['render_seconds']} s")
        log("  done:", r)
    except Exception as e:  # noqa: BLE001 - reported to WordPress, which retries up to 3 times
        traceback.print_exc()
        update(jid, claim, task_failed="render", level="error", error=str(e)[:1800], message="Render failed: " + str(e)[:300])
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def do_youtube(task):
    jid, claim = task["id"], task["claim"]
    log(f"YouTube upload #{jid}: {task.get('title', '')[:70]}")
    wd = Path(tempfile.mkdtemp(prefix=f"yt_{jid}_"))
    started = False
    try:
        video = render.download(task["video_url"], wd / "video.mp4", max_mb=500)
        if not video:
            raise youtube.YouTubeError("Could not download the video from WordPress.")
        cover = render.download(task.get("cover_url"), wd / "cover.jpg", max_mb=5) if task.get("cover_url") else None
        ex = task.get("extras") or {}
        srt = render.download(ex.get("srt_url"), wd / "c.srt", max_mb=1) if ex.get("srt_url") else None

        def wpu(**f):
            return update(jid, claim, **f)

        started = True
        vid, h = youtube.upload(task, video, wpu)
        update(jid, claim, youtube_id=vid, youtube_url=f"https://youtube.com/shorts/{vid}",
               message=f"Uploaded to YouTube: {vid} (publishes {task.get('publish_at_utc')})")
        log("  uploaded:", vid)
        if cover:
            st, err = youtube.thumbnail(vid, h, cover)
            update(jid, claim, thumb=st, thumb_error=err, message=f"Thumbnail: {st} {err}".strip())
        notes = youtube.extras(vid, h, ex, srt)
        if notes:
            update(jid, claim, message="YouTube: " + "; ".join(notes))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        update(jid, claim, task_failed="publish_youtube", level="error", error=str(e)[:1800],
               message=("YouTube upload failed after it started - check YouTube Studio: " if started else "YouTube upload failed: ") + str(e)[:300])
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def tasks_loop(limit_left=120):
    while left() > limit_left:
        r = wp("GET", "/tasks/next", params={"worker": WORKER})
        task = (r or {}).get("task")
        if not task:
            return
        if task.get("type") == "publish_youtube":
            do_youtube(task)
        elif task.get("type") == "render":
            do_render(task, r.get("brand") or {})
        else:
            log("unknown task", task.get("type"))
            return


def autopilot_loop(budget_seconds):
    end = time.time() + budget_seconds
    steps = 0
    while time.time() < end and left() > 240 and steps < 80:
        r = wp("POST", "/autopilot/step", timeout=200)
        steps += 1
        if "stage" not in r:
            log("autopilot: no answer -", str(r.get("message") or r.get("error") or r)[:200])
            return
        stage, msg = r.get("stage", "?"), r.get("message") or ""
        log(f"autopilot [{stage}] {msg[:150]}")
        if r.get("done") and stage in ("off", "planned", "today_done", "queue_full"):
            return
        if r.get("done"):
            continue  # a video is ready (or held): maybe another one is waiting
        wait = int(r.get("wait") or 2)
        if wait > 90:
            return
        time.sleep(min(max(wait, 2), 60))


def main():
    if not WP_URL or not SECRET:
        sys.exit("Set WP_URL and WP_SECRET (GitHub: Settings -> Secrets and variables -> Actions).")
    p = wp("GET", "/ping")
    if not p.get("ok"):
        API_MODE["plain"] = True  # /wp-json/ not reachable (no pretty permalinks): use ?rest_route=
        p = wp("GET", "/ping")
    if not p.get("ok"):
        sys.exit("WordPress did not answer the worker ping: " + str(p.get("error") or p.get("message") or p)[:300]
                 + "\nCheck WP_URL (https://your-site.com, no /wp-admin) and that the plugin is active.")
    log("connected:", WP_URL, "plugin", p.get("version"), p.get("timezone"), "(plain REST URLs)" if API_MODE["plain"] else "")
    tasks_loop()                                 # due YouTube uploads first, renders of approved videos
    autopilot_loop(min(12 * 60, left() - 300))   # production steps for planned videos
    tasks_loop()                                 # anything that just became ready
    now = dt.datetime.now(dt.timezone.utc)
    if now.hour == ANALYTICS_HOUR and now.minute < 10:
        log("analytics:", wp("POST", "/autopilot/analytics", timeout=180))
    log(f"finished in {int(time.time() - START)} s")


if __name__ == "__main__":
    main()
