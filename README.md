# SingleDebt Reels worker (GitHub)

This repository makes the videos for the **SingleDebt Reels Studio** WordPress plugin. It runs on GitHub
Actions every 5 minutes and:

1. uploads approved videos to YouTube (scheduled for their publish time)
2. runs the production steps of planned videos (script, voice, pictures, music are made by WordPress)
3. renders each finished plan into a 1080×1920 MP4 with subtitles, headline, music and a cover, and
   uploads it back to WordPress for review
4. once a day fetches YouTube statistics

No API keys live here. Only two secrets: the site address and the worker secret.

## Set up (10 minutes)

1. **Create the repository**: on github.com → **+** → **New repository** → name `singledebt-reels-worker`.
   - **Public** is recommended: GitHub Actions minutes are free and unlimited for public repositories.
     The secrets stay hidden; the code and run logs are visible.
   - **Private** works too, but the free plan has 2,000 Actions minutes a month. A run every 5 minutes
     uses more than that. Change the schedule in `.github/workflows/worker.yml` to `*/15` and expect fewer
     runs, or pay for extra minutes.
2. **Upload these files**: in the new repository click **uploading an existing file**, then drag in
   **everything from this folder**, including the `.github` folder (it is hidden on Mac / Windows:
   turn on "show hidden files", or create `.github/workflows/worker.yml` with **Add file → Create new file**
   and paste its content). Click **Commit changes**.
3. **Add the two secrets**: repository **Settings → Secrets and variables → Actions → New repository secret**:
   - `WP_URL` = `https://your-site.com` (no `/wp-admin`)
   - `WP_SECRET` = the value from WordPress → **SingleDebt Reels → API keys → Render worker**
4. **Start it**: open the **Actions** tab → enable workflows if asked → **SingleDebt Reels worker** →
   **Run workflow**.
5. **Check**: after the run is green, WordPress → **SingleDebt Reels → API keys → Render worker** shows
   "✔ seen … ago".

From then on it runs by itself every 5 minutes (GitHub sometimes starts scheduled runs a few minutes late).

## Optional settings

Repository **Settings → Secrets and variables → Actions → Variables**:

| Variable | Default | What it does |
|---|---|---|
| `MAX_MINUTES` | 25 | Longest time one run may work |
| `ANALYTICS_HOUR_UTC` | 2 | Hour (UTC) for the daily YouTube statistics (2 = 07:30 India) |

## When something goes wrong

- **Red run, "WordPress refused the secret (403)"**: copy `WP_SECRET` again from the API keys page. If you
  clicked "Make a new secret" in WordPress, the old one stops working.
- **"WordPress did not answer the worker ping"**: check `WP_URL`, and that the plugin is active. A security
  plugin or firewall (e.g. Cloudflare "Bot fight mode") may block GitHub: allow requests to `/wp-json/ai-reels/`.
- **"Upload of the video failed"**: ask the host to raise `upload_max_filesize` and `post_max_size` to 256M.
- **Runs stop after a while (public repositories)**: GitHub pauses scheduled workflows when a repository
  has no activity for 60 days. Open **Actions** and enable the workflow again.
- Every run's log is in the **Actions** tab; every step is also in WordPress → **Production log**.

## Run it on a computer instead (optional)

Needs Python 3.10+ and ffmpeg.

```
pip install -r requirements.txt
cp .env.example .env    # fill in WP_URL and WP_SECRET
export $(cat .env | xargs) && python worker.py
```

## Files

| File | What it is |
|---|---|
| `worker.py` | Talks to WordPress, picks up tasks, runs everything in order |
| `render.py` | Makes the video with ffmpeg (pictures with slow pans, clips, cross-fades, subtitles, music, loudness, cover) |
| `youtube.py` | Uploads to YouTube with the publish time, sets the thumbnail, captions, playlist, first comment |
| `.github/workflows/worker.yml` | The schedule (every 5 minutes) |
| `fonts/Baloo2.ttf` | Subtitle font for Hindi and Hinglish (SIL Open Font License, see `fonts/OFL.txt`) |
