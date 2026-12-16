"""
Render one SingleDebt Reels video from a WordPress render task.

Input  : the task from GET /wp-json/ai-reels/v2/tasks/next (script, studio, brand)
Output : final.mp4 (1080x1920, H.264/AAC, -14 LUFS), cover.jpg, captions.srt, report dict

Pipeline (all ffmpeg, no other tools):
  1. download pictures / clips / voice / music
  2. voice track: each scene's part of the voice-over, padded to the scene length
  3. one short clip per scene (picture with a slow pan, or stock / Magnific clip), colour grade
  4. join the scenes with short cross-fades, burn in subtitles + headline + watermark (ASS / libass,
     correct Hindi shaping), progress bar
  5. music under the voice (ducked), soft whooshes at scene changes, loudness to -14 LUFS
"""
import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import requests

W, H, FPS = 1080, 1920, 30
XFADE = 0.3
HERE = Path(__file__).resolve().parent
FONTS = HERE / "fonts" if (HERE / "fonts").is_dir() else HERE


class RenderError(Exception):
    pass


# ------------------------------------------------------------------ helpers

def run(cmd, timeout=1800):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RenderError("ffmpeg failed: " + " ".join(cmd[:6]) + " ... " + p.stderr[-1500:])
    return p


def probe_duration(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0.0


def download(url, dest, max_mb=200):
    if not url:
        return None
    for attempt in range(3):
        try:
            with requests.get(url, stream=True, timeout=120, headers={"User-Agent": "SingleDebtReelsWorker/1.0"}) as r:
                if r.status_code >= 400:
                    raise RenderError(f"HTTP {r.status_code}")
                size = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        size += len(chunk)
                        if size > max_mb * 1024 * 1024:
                            raise RenderError("file too large")
                        f.write(chunk)
            if os.path.getsize(dest) > 1000:
                return dest
        except Exception as e:  # noqa: BLE001 - retried, then reported
            last = e
            time.sleep(2 + attempt * 3)
    print(f"  ! download failed {url[:90]}: {last}")
    return None


def hex_to_ass(hex_color, alpha=0):
    h = (hex_color or "#ffffff").lstrip("#")
    if len(h) != 6:
        h = "ffffff"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_escape(t):
    return (t or "").replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def ts(t):
    t = max(0.0, t)
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def srt_ts(t):
    ms = int(round(max(0.0, t) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


# ------------------------------------------------------------------ main entry

def render(task, brand, workdir):
    t0 = time.time()
    wd = Path(workdir)
    if wd.exists():
        shutil.rmtree(wd)
    wd.mkdir(parents=True)
    sc = task.get("script") or {}
    st = task.get("studio") or {}
    scenes = sc.get("scenes") or []
    if not scenes:
        raise RenderError("The script has no scenes.")
    n = len(scenes)
    warnings = []
    colors = (brand or {}).get("colors") or ["#c8102e", "#111111", "#0b0b0b"]
    accent = colors[0] if colors else "#c8102e"
    dark = colors[2] if len(colors) > 2 else "#0b0b0b"

    # ---------------- 1. voice per scene
    timing = st.get("timing") or {}
    gap = float(timing.get("gap", 0.25) or 0.25)
    items = ((st.get("voice") or {}).get("items")) or []
    cache = {}
    voice_files = []
    for i in range(n):
        it = items[i] if i < len(items) and isinstance(items[i], dict) else {}
        url = it.get("url") or ""
        if not url:
            raise RenderError(f"Scene {i + 1} has no voice-over.")
        if url not in cache:
            cache[url] = download(url, wd / f"voice_src_{len(cache)}{Path(url.split('?')[0]).suffix or '.wav'}")
            if not cache[url]:
                raise RenderError(f"Could not download the voice-over of scene {i + 1}.")
        src = cache[url]
        out = wd / f"v{i}.wav"
        frm, to = float(it.get("from", 0) or 0), float(it.get("to", 0) or 0)
        cmd = ["ffmpeg", "-y", "-v", "error"]
        if to > frm:
            cmd += ["-ss", f"{frm:.3f}", "-to", f"{to:.3f}"]
        cmd += ["-i", str(src), "-ac", "1", "-ar", "48000", str(out)]
        run(cmd)
        voice_files.append(out)
    vdur = [max(0.4, probe_duration(f)) for f in voice_files]
    dur = [vdur[i] + gap for i in range(n)]
    dur[0] = max(dur[0], 1.6)
    dur[-1] += 0.8  # breathing room at the end
    starts = [sum(dur[:i]) for i in range(n)]
    total = sum(dur)

    voice_track = wd / "voice.wav"
    lst = wd / "voice_list.txt"
    with open(lst, "w") as f:
        for i in range(n):
            p = wd / f"vp{i}.wav"
            run(["ffmpeg", "-y", "-v", "error", "-i", str(voice_files[i]), "-af", f"apad=whole_dur={dur[i]:.3f}",
                 "-ac", "1", "-ar", "48000", str(p)])
            f.write(f"file '{p.name}'\n")
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(voice_track)])

    # ---------------- 2. visuals per scene
    images = st.get("images") or []
    broll = st.get("broll") or {}
    fill = st.get("fill") or {}
    if isinstance(broll, list):
        broll = {str(i): b for i, b in enumerate(broll) if b}
    if isinstance(fill, list):
        fill = {str(i): b for i, b in enumerate(fill) if b is not None}

    def visual_for(i):
        b = broll.get(str(i)) or {}
        if isinstance(b, dict) and b.get("url"):
            return "clip", b["url"]
        img = images[i] if i < len(images) else ""
        if img:
            return "image", img
        return None, None

    grade = grade_filter(st.get("grade") or {})
    clips = []
    for i in range(n):
        kind, url = visual_for(i)
        offset_crop = 0
        if not kind and str(i) in fill:
            kind, url = visual_for(int(fill[str(i)]))
            offset_crop = 1
        length = dur[i] + (XFADE if i < n - 1 else 0)
        out = wd / f"s{i}.mp4"
        src = None
        if kind:
            ext = ".mp4" if kind == "clip" else (Path(url.split("?")[0]).suffix or ".jpg")
            src = download(url, wd / f"src{i}{ext}")
        if not src:
            warnings.append(f"Scene {i + 1}: no picture - brand background used.")
            run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                 f"color=c={dark}:s={W}x{H}:r={FPS}:d={length:.3f}",
                 "-vf", f"drawbox=x=0:y=0:w=iw:h=ih:color={accent}@0.12:t=fill,format=yuv420p",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", str(out)])
        elif kind == "clip":
            vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},"
                  f"{grade}setsar=1,format=yuv420p")
            run(["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(src), "-t", f"{length:.3f}",
                 "-vf", vf, "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", str(out)])
        else:
            d = (i + offset_crop) % 4  # alternate pan directions, a filled scene moves differently
            sw, sh = int(W * 1.16) // 2 * 2, int(H * 1.16) // 2 * 2
            ease = f"(1-cos(PI*t/{length:.3f}))/2"
            x = {0: f"(iw-ow)*{ease}", 1: "(iw-ow)/2", 2: f"(iw-ow)*(1-{ease})", 3: "(iw-ow)/2"}[d]
            y = {0: "(ih-oh)/2", 1: f"(ih-oh)*{ease}", 2: "(ih-oh)/2", 3: f"(ih-oh)*(1-{ease})"}[d]
            vf = (f"scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={sw}:{sh},"
                  f"crop={W}:{H}:x='{x}':y='{y}',fps={FPS},{grade}setsar=1,format=yuv420p")
            run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", str(FPS), "-i", str(src),
                 "-t", f"{length:.3f}", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", str(out)])
        clips.append(out)

    # ---------------- 3. subtitles, headline, watermark, CTA (ASS)
    subs = st.get("subs") or {}
    ass_path = wd / "subs.ass"
    srt_path = wd / "captions.srt"
    write_ass(ass_path, srt_path, scenes, starts, vdur, total, subs, brand or {}, st, accent, dark)

    # ---------------- 4. join scenes + overlays
    joined = wd / "joined.mp4"
    inputs = []
    for c in clips:
        inputs += ["-i", str(c)]
    fc = []
    last = "[0:v]"
    for i in range(1, n):
        off = sum(dur[:i])
        trans = ["fade", "slideleft", "fade", "smoothup"][i % 4]
        fc.append(f"{last}[{i}:v]xfade=transition={trans}:duration={XFADE}:offset={off:.3f}[x{i}]")
        last = f"[x{i}]"
    fontsdir = str(FONTS).replace("\\", "/").replace(":", "\\:")
    assf = str(ass_path).replace("\\", "/").replace(":", "\\:")
    fc.append(f"color=c={accent}:s={W}x10:r={FPS}:d={total:.3f}[bar]")
    fc.append(f"{last}[bar]overlay=x='-w+w*t/{total:.3f}':y=H-h:shortest=1[vb]")
    fc.append(f"[vb]ass='{assf}':fontsdir='{fontsdir}',format=yuv420p[vout]")
    run(["ffmpeg", "-y", "-v", "error"] + inputs + ["-filter_complex", ";".join(fc), "-map", "[vout]",
         "-t", f"{total:.3f}", "-r", str(FPS), "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
         "-maxrate", "8M", "-bufsize", "16M", "-pix_fmt", "yuv420p", "-an", str(joined)], timeout=3600)

    # ---------------- 5. audio: voice + music (ducked) + whooshes, loudness
    music = st.get("music") or {}
    mix = wd / "mix.wav"
    a_in = ["-i", str(voice_track)]
    afc = []
    music_note = "none"
    mfile = None
    if music.get("url") and music.get("source") not in ("none",):
        ext = Path(music["url"].split("?")[0]).suffix or ".mp3"
        mfile = download(music["url"], wd / f"music{ext}")
        if mfile and probe_duration(mfile) < 3:
            mfile = None
            warnings.append("Music file could not be read - soft background pad used.")
        elif not mfile:
            warnings.append("Music could not be downloaded - soft background pad used.")
    mvol = float(music.get("volume", 0.18) or 0.18)
    if mfile:
        a_in += ["-stream_loop", "-1", "-i", str(mfile)]
        music_note = music.get("title") or "track"
    else:
        a_in += ["-f", "lavfi", "-i",
                 f"sine=f=220:d={total:.2f},volume=0.5[a];sine=f=277.18:d={total:.2f}[b];sine=f=329.63:d={total:.2f}[c];"
                 f"[a][b][c]amix=3,tremolo=f=0.15:d=0.4,lowpass=f=900"]
        mvol = min(mvol, 0.08)
        music_note = "soft pad"
    afc.append(f"[1:a]atrim=0:{total:.3f},asetpts=N/SR/TB,volume={mvol:.3f},afade=t=in:d=0.6,"
               f"afade=t=out:st={max(0.0, total - 1.8):.3f}:d=1.8,aresample=48000,aformat=channel_layouts=stereo[m]")
    afc.append("[0:a]aresample=48000,aformat=channel_layouts=stereo,asplit=2[v1][v2]")
    afc.append(f"[m][v2]sidechaincompress=threshold=0.04:ratio={6 if mfile else 3}:attack=20:release=350[md]")
    mix_inputs = "[v1][md]"
    count = 2
    if st.get("sfx", 1) and n > 1:
        a_in += ["-f", "lavfi", "-i", "anoisesrc=d=0.5:c=pink:a=0.6"]
        afc.append("[2:a]highpass=f=600,lowpass=f=5000,afade=t=in:d=0.18,afade=t=out:st=0.2:d=0.3,volume=0.22,"
                   f"aresample=48000,aformat=channel_layouts=stereo,asplit={n - 1}" + "".join(f"[w{i}]" for i in range(1, n)))
        for i in range(1, n):
            ms = int(max(0, starts[i] - 0.2) * 1000)
            afc.append(f"[w{i}]adelay={ms}|{ms}[wd{i}]")
            mix_inputs += f"[wd{i}]"
            count += 1
    afc.append(f"{mix_inputs}amix=inputs={count}:normalize=0:duration=first,"
               "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]")
    run(["ffmpeg", "-y", "-v", "error"] + a_in + ["-filter_complex", ";".join(afc), "-map", "[aout]",
         "-t", f"{total:.3f}", "-ac", "2", str(mix)])

    final = wd / "final.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(joined), "-i", str(mix), "-map", "0:v", "-map", "1:a",
         "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart", str(final)])

    lufs = measure_lufs(final)
    seconds = round(probe_duration(final), 1)
    if seconds > 180:
        warnings.append(f"Video is {seconds} s - longer than a YouTube Short (3 min).")

    # ---------------- 6. cover
    cover = wd / "cover.jpg"
    try:
        make_cover(cover, clips[0], sc, st, brand or {}, accent, wd)
    except RenderError as e:
        print("  ! cover:", str(e)[:300])
        cover = None

    credits = []
    if music.get("credit"):
        credits.append("Music: " + str(music["credit"]))
    for c in st.get("visual_credits") or []:
        credits.append(str(c))
    report = {
        "renderer": "worker",
        "worker": "github",
        "seconds": seconds,
        "size_mb": round(os.path.getsize(final) / 1048576, 1),
        "loudness_lufs": lufs,
        "voice": ((st.get("voice") or {}).get("engine") or "gemini"),
        "scenes": n,
        "render_seconds": int(time.time() - t0),
        "music": {"source": music.get("source", ""), "title": music_note},
        "warnings": warnings[:10],
        "description_credits": credits[:20],
    }
    return {"video": final, "cover": cover, "srt": srt_path, "report": report}


# ------------------------------------------------------------------ pieces

def grade_filter(g):
    p = (g.get("preset") or "none").lower()
    f = {
        "warm": "eq=saturation=1.08:contrast=1.04,colorbalance=rs=0.04:gs=0.01:bs=-0.04,",
        "cinematic": "eq=contrast=1.07:saturation=1.04:brightness=-0.01,colorbalance=rs=0.02:bs=0.03:rh=0.03:bh=-0.02,",
        "vivid": "eq=saturation=1.22:contrast=1.06,",
        "cool": "eq=saturation=1.03,colorbalance=rs=-0.03:bs=0.05,",
        "mono": "hue=s=0,eq=contrast=1.1,",
    }.get(p, "")
    if g.get("vignette", 1) and p != "none":
        f += "vignette=PI/5,"
    return f


def words_timed(text, start, length):
    words = [w for w in re.split(r"\s+", text.strip()) if w]
    if not words:
        return []
    weights = [len(w) + 2 for w in words]
    tot = sum(weights)
    out, t = [], start
    for w, wt in zip(words, weights):
        d = length * wt / tot
        out.append((w, t, t + d))
        t += d
    return out


def write_ass(path, srt_path, scenes, starts, vdur, total, subs, brand, st, accent, dark):
    font = subs.get("font") or "Baloo 2"
    size = int(subs.get("size") or 88)
    color = hex_to_ass(subs.get("color") or "#ffffff")
    hl = subs.get("hl") or "#ffd400"
    preset = (subs.get("preset") or "box").lower()
    per = max(2, min(7, int(subs.get("words") or 4)))
    upper = bool(subs.get("upper"))
    box = preset in ("box", "pop", "kinetic")
    margin_v = 520
    pos = subs.get("pos") or "auto"
    if pos == "center":
        margin_v = 860
    elif pos == "top":
        margin_v = 1350
    # BorderStyle 3 = opaque box (libass draws it in OutlineColour)
    sub_style = (f"Style: Sub,{font},{size},{color},{color},{hex_to_ass(accent if box else '#000000')},"
                 f"{hex_to_ass('#000000', 0x60)},-1,0,0,0,100,100,0,0,{3 if box else 1},{14 if box else 6},"
                 f"{0 if box else 3},2,70,70,{margin_v},1")
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0",
        "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        sub_style,
        f"Style: Head,{font},66,&H00FFFFFF,&H00FFFFFF,{hex_to_ass(dark, 0x20)},&H80000000,-1,0,0,0,100,100,0,0,3,18,0,8,80,80,190,1",
        f"Style: Series,{font},40,&H00FFFFFF,&H00FFFFFF,{hex_to_ass(accent)},&H80000000,-1,0,0,0,100,100,1,0,3,10,0,8,80,80,110,1",
        f"Style: Mark,{font},34,&H50FFFFFF,&H50FFFFFF,&H90000000,&H00000000,-1,0,0,0,100,100,1,0,1,2,0,9,40,46,70,1",
        f"Style: Cta,{font},58,&H00FFFFFF,&H00FFFFFF,{hex_to_ass(accent)},&H80000000,-1,0,0,0,100,100,0,0,3,16,0,2,90,90,{margin_v + 230},1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    hl_ass = hex_to_ass(hl)
    srt = []
    k = 1
    for i, s in enumerate(scenes):
        text = str(s.get("text") or "").strip()
        if upper:
            text = text.upper()
        t0, d = starts[i], vdur[i]
        ws = words_timed(text, t0 + 0.05, max(0.3, d - 0.05))
        for g in range(0, len(ws), per):
            grp = ws[g:g + per]
            for j, (w, a, b) in enumerate(grp):
                end = grp[j + 1][1] if j + 1 < len(grp) else (b + 0.12 if g + per < len(ws) else starts[i] + vdur[i] + 0.2)
                parts = []
                for jj, (ww, _, _) in enumerate(grp):
                    ww = ass_escape(ww)
                    parts.append("{\\c" + hl_ass + "}" + ww + "{\\c" + color + "}" if jj == j else ww)
                lines.append(f"Dialogue: 1,{ts(a)},{ts(end)},Sub,,0,0,0,,{' '.join(parts)}")
            srt.append(f"{k}\n{srt_ts(grp[0][1])} --> {srt_ts(grp[-1][2])}\n{' '.join(w for w, _, _ in grp)}\n")
            k += 1
        head = str(s.get("headline") or "").strip()
        if subs.get("headline", 1) and head:
            lines.append(f"Dialogue: 2,{ts(t0)},{ts(t0 + min(d + 0.2, 4.0))},Head,,0,0,0,,{{\\fad(180,120)}}{ass_escape(head)}")
    if st.get("series"):
        lines.append(f"Dialogue: 3,{ts(0)},{ts(min(3.0, total))},Series,,0,0,0,,{ass_escape(str(st['series']))}")
    mark = str((brand or {}).get("url") or "").strip()
    if subs.get("brand", 1) and mark:
        lines.append(f"Dialogue: 0,{ts(0)},{ts(total)},Mark,,0,0,0,,{ass_escape(mark)}")
    cta = str(st.get("cta") or "").strip()
    if cta:
        lines.append(f"Dialogue: 3,{ts(starts[-1])},{ts(total)},Cta,,0,0,0,,{{\\fad(250,0)}}{ass_escape(cta)}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    Path(srt_path).write_text("\n".join(srt), encoding="utf-8")


def make_cover(cover, first_clip, sc, st, brand, accent, wd):
    words = str(sc.get("thumb_dev") or sc.get("thumb") or (sc.get("auto") or {}).get("thumb") or sc.get("title") or "").strip()
    font = ((st.get("subs") or {}).get("font")) or "Baloo 2"
    ass = wd / "cover.ass"
    name = str((brand or {}).get("name") or "")
    ass.write_text("\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        f"Style: Big,{font},118,&H00FFFFFF,&H00FFFFFF,{hex_to_ass(accent)},&H80000000,-1,0,0,0,100,100,0,0,3,26,0,5,90,90,0,1",
        f"Style: Brand,{font},48,&H00FFFFFF,&H00FFFFFF,&H40000000,&H80000000,-1,0,0,0,100,100,2,0,3,14,0,2,80,80,170,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        f"Dialogue: 0,0:00:00.00,0:00:05.00,Big,,0,0,0,,{ass_escape(words)}",
        f"Dialogue: 0,0:00:00.00,0:00:05.00,Brand,,0,0,0,,{ass_escape(name)}" if name else "",
    ]) + "\n", encoding="utf-8")
    fontsdir = str(FONTS).replace("\\", "/").replace(":", "\\:")
    assf = str(ass).replace("\\", "/").replace(":", "\\:")
    run(["ffmpeg", "-y", "-v", "error", "-ss", "0.4", "-i", str(first_clip), "-frames:v", "1",
         "-vf", f"eq=brightness=-0.06:saturation=1.1,ass='{assf}':fontsdir='{fontsdir}'", "-q:v", "3", str(cover)])
    if os.path.getsize(cover) > 1_900_000:  # YouTube thumbnail limit is 2 MB
        run(["ffmpeg", "-y", "-v", "error", "-i", str(cover), "-q:v", "7", str(cover) + ".jpg"])
        os.replace(str(cover) + ".jpg", cover)


def measure_lufs(path):
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=framelog=quiet",
                        "-f", "null", "-"], capture_output=True, text=True)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", p.stderr)
    return float(m[-1]) if m else None
