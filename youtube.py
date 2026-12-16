"""
YouTube upload for one publish task from WordPress.

The WordPress plugin hands out the OAuth client + refresh token inside the task (never stored here).
Order matters: WordPress must answer OK to yt_state=uploading BEFORE any byte goes to YouTube, so a
video is never uploaded twice.
"""
import datetime as dt
import json
import os
import time

import requests

TOKEN_URL = os.environ.get("YT_TOKEN_URL", "https://oauth2.googleapis.com/token")
API = os.environ.get("YT_API_BASE", "https://www.googleapis.com")


class YouTubeError(Exception):
    pass


def access_token(creds):
    r = requests.post(TOKEN_URL, data={
        "client_id": creds["client_id"], "client_secret": creds["client_secret"],
        "refresh_token": creds["refresh_token"], "grant_type": "refresh_token",
    }, timeout=30)
    d = r.json() if r.content else {}
    if r.status_code >= 400 or "access_token" not in d:
        raise YouTubeError("Google sign-in failed: " + str(d.get("error_description") or d.get("error") or r.status_code)
                           + " (connect YouTube again on the API keys page)")
    return d["access_token"]


def _err(r):
    try:
        e = r.json().get("error", {})
        return f"HTTP {r.status_code}: {e.get('message') or e}"
    except ValueError:
        return f"HTTP {r.status_code}: {r.text[:300]}"


def metadata(task):
    title = (task.get("title") or "SingleDebt").strip()[:100]
    desc = (task.get("description") or "").replace("<", "‹").replace(">", "›")[:4900]
    tags, used = [], 0
    for t in task.get("tags") or []:
        t = str(t).replace("#", "").strip()
        if t and used + len(t) + 3 <= 480:
            tags.append(t)
            used += len(t) + 3
    status = {
        "selfDeclaredMadeForKids": bool(task.get("made_for_kids", False)),
        "containsSyntheticMedia": bool(task.get("synthetic", True)),
        "embeddable": True,
    }
    privacy = task.get("privacy") or "public"
    when = task.get("publish_at_utc") or ""
    future = False
    try:
        t = dt.datetime.strptime(when[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
        future = t > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=10)
    except ValueError:
        pass
    if privacy == "public" and future:
        status["privacyStatus"] = "private"  # YouTube switches it to public at publishAt
        status["publishAt"] = when[:19] + ".000Z"
    else:
        status["privacyStatus"] = privacy
    lang = task.get("language") or "hi"
    return {
        "snippet": {"title": title, "description": desc, "tags": tags, "categoryId": str(task.get("category_id") or "22"),
                    "defaultLanguage": lang, "defaultAudioLanguage": lang},
        "status": status,
    }


def upload(task, video_path, wp_update):
    """wp_update(**fields) -> dict from WordPress. Returns (video_id, auth headers for the follow-up calls)."""
    token = access_token(task["youtube"])
    h = {"Authorization": f"Bearer {token}"}
    size = os.path.getsize(video_path)
    body = metadata(task)

    ok = wp_update(yt_state="uploading", message="YouTube upload starting")
    if not ok.get("ok"):
        raise YouTubeError("WordPress did not allow the upload: " + str(ok.get("error")))

    r = requests.post(f"{API}/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
                      headers={**h, "Content-Type": "application/json; charset=UTF-8",
                               "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
                      data=json.dumps(body), timeout=60)
    if r.status_code >= 400 or "Location" not in r.headers:
        raise YouTubeError("Could not start the upload: " + _err(r))
    loc = r.headers["Location"]
    sent = 0
    for attempt in range(6):
        with open(video_path, "rb") as f:
            f.seek(sent)
            hdr = {**h, "Content-Type": "video/mp4", "Content-Length": str(size - sent)}
            if sent:
                hdr["Content-Range"] = f"bytes {sent}-{size - 1}/{size}"
            try:
                r = requests.put(loc, headers=hdr, data=f, timeout=900)
            except requests.RequestException as e:
                r = None
                print("  ! upload interrupted:", e)
        if r is not None and r.status_code in (200, 201):
            vid = r.json().get("id")
            if not vid:
                raise YouTubeError("YouTube did not return a video id.")
            break
        if r is not None and r.status_code < 500 and r.status_code != 308:
            raise YouTubeError("Upload refused: " + _err(r))
        time.sleep(5 * (attempt + 1))
        q = requests.put(loc, headers={**h, "Content-Range": f"bytes */{size}", "Content-Length": "0"}, timeout=60)
        if q.status_code in (200, 201):
            vid = q.json().get("id")
            break
        rng = q.headers.get("Range", "")
        sent = int(rng.split("-")[-1]) + 1 if rng else 0
    else:
        raise YouTubeError("Upload failed after several retries.")
    return vid, h


def thumbnail(vid, h, cover_path):
    with open(cover_path, "rb") as f:
        r = requests.post(f"{API}/upload/youtube/v3/thumbnails/set?videoId={vid}",
                          headers={**h, "Content-Type": "image/jpeg"}, data=f.read(), timeout=120)
    if r.status_code >= 400:
        return "error", _err(r)
    return "set", ""


def extras(vid, h, ex, srt_path=None):
    notes = []
    if srt_path and ex.get("srt_url"):
        meta = {"snippet": {"videoId": vid, "language": ex.get("caption_lang") or "hi",
                            "name": ex.get("caption_name") or "Hindi", "isDraft": False}}
        boundary = "srtboundary8341"
        with open(srt_path, "rb") as f:
            srt = f.read()
        payload = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
                   f"--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n").encode() + srt + f"\r\n--{boundary}--".encode()
        r = requests.post(f"{API}/upload/youtube/v3/captions?part=snippet&uploadType=multipart",
                          headers={**h, "Content-Type": f"multipart/related; boundary={boundary}"}, data=payload, timeout=120)
        notes.append("captions added" if r.status_code < 400 else "captions: " + _err(r))
    if ex.get("playlist"):
        try:
            pid = None
            r = requests.get(f"{API}/youtube/v3/playlists?part=snippet&mine=true&maxResults=50", headers=h, timeout=30)
            for p in (r.json().get("items") or []) if r.status_code < 400 else []:
                if (p.get("snippet") or {}).get("title", "").strip().lower() == ex["playlist"].strip().lower():
                    pid = p["id"]
            if not pid:
                r = requests.post(f"{API}/youtube/v3/playlists?part=snippet,status", headers=h, timeout=30,
                                  json={"snippet": {"title": ex["playlist"][:140]}, "status": {"privacyStatus": "public"}})
                pid = r.json().get("id") if r.status_code < 400 else None
            if pid:
                r = requests.post(f"{API}/youtube/v3/playlistItems?part=snippet", headers=h, timeout=30,
                                  json={"snippet": {"playlistId": pid, "resourceId": {"kind": "youtube#video", "videoId": vid}}})
                notes.append("added to playlist" if r.status_code < 400 else "playlist: " + _err(r))
        except (requests.RequestException, ValueError) as e:
            notes.append(f"playlist: {e}")
    if ex.get("comment"):
        r = requests.post(f"{API}/youtube/v3/commentThreads?part=snippet", headers=h, timeout=30,
                          json={"snippet": {"videoId": vid, "topLevelComment": {"snippet": {"textOriginal": ex["comment"][:500]}}}})
        notes.append("comment posted" if r.status_code < 400 else "comment (posts after the video is public): " + _err(r))
    return notes
