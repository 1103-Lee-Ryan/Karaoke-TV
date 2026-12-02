# Karaoke Controller

A phone remote for karaoke. You search YouTube on your phone and build a queue. The songs play on the
Fire TV through **SmartTube** (no ads), or in a browser tab if SmartTube isn't linked.

- `/` (or `/remote`) is the phone remote. One phone is in control at a time.
- `/tv` is an optional browser TV screen. It plays the queue in a browser tab (YouTube's embedded player, with ads) and shows a QR code.
- Needs Python 3.9+. The web server uses only the standard library. SmartTube support needs `pyytlounge` (see `requirements.txt`).

## 1. Get a YouTube API key (free)

1. Go to https://console.cloud.google.com and create a project.
2. APIs & Services > Library > enable "YouTube Data API v3".
3. APIs & Services > Credentials > Create credentials > API key. Restrict it to the YouTube Data API v3.

The free quota is about 100 searches a day (10,000 units, 100 per search). Results are cached for 24 hours.

## 2. Run it on your PC

```
pip install -r requirements.txt
set YOUTUBE_API_KEY=your_key        (PowerShell: $env:YOUTUBE_API_KEY="your_key")
python server.py
```
Open http://localhost:3000. Phones on the same Wi-Fi can use `http://<your PC's IP>:3000`.

## 3. Host it on Render

Render chooses the runtime when a service is created, so make a **new** Web Service for the repo (and delete the old Node one):

1. New > Web Service > pick the repo. Language: **Python 3**.
2. Build command: `pip install -r requirements.txt`. Start command: `python server.py`.
3. Environment variable: `YOUTUBE_API_KEY` = your key. (If the build complains about the Python version, add `PYTHON_VERSION` = `3.12`.)
4. Deploy, then open `https://your-app.onrender.com` on your phone. Bookmark it.

In the repo, remove the old Node files: `git rm server.js package.json`.

## 4. Link SmartTube (once)

1. Open SmartTube on the Fire TV. Settings > Remote control shows a TV code.
2. On the phone, open the site, expand **TV: link SmartTube** at the bottom, type the code, tap Link. The status line should say "SmartTube: connected".
3. In SmartTube's own settings on the TV, turn **autoplay off**. This can't be done from here.

SmartTube has to be open on the Fire TV. The server can't launch it.

The login is stored in `smarttube_auth.json`. On Render's free plan the disk is wiped on every restart or deploy, so you'd have to enter the TV code again. To avoid that, copy the contents of a working `smarttube_auth.json` (the pairing test script creates one) into an environment variable named `SMARTTUBE_AUTH`. Treat it like a password, since it can control your TV. If `SMARTTUBE_AUTH` is set, "Unlink" only lasts until the next restart.

## One phone in control

The first phone to open the page takes control. Other phones see "Another phone is controlling the queue" and a **Take over** button. Searching never needs control, but queue changes, volume and linking do.

## How songs change on SmartTube

SmartTube sends no "song ended" signal, and its autoplay starts a random video about 3 seconds after a song ends. So the server:

1. starts the next song slightly **before** the current one ends, using the length and position SmartTube reports;
2. switches to the next song if an unexpected video shows up anyway, or if SmartTube reports "stopped" near the end;
3. pauses the TV at the end of the last song so nothing random plays;
4. reconnects by itself if the link drops, and resends a song that never started (after 3 tries it skips it and tells the phone).

Tuning (environment variables):

- `SWITCH_LEAD_SECONDS` (default 3.5): how early the next song is sent. Measured start delays on a real Fire TV were 2.7 to 5.3 seconds. The server log has lines like "the TV started the song 3.1s after the command". Set the value close to that number. Too high cuts the end of songs, and too low leaves a short gap.
- `FINAL_LEAD_SECONDS` (default 0.7): how early the TV is paused after the last song.
- `CUTOVER=0`: turns the timer off (the fallbacks above still work).
- `START_TIMEOUT_SECONDS` (default 12): how long to wait for a song to start before resending it.

## Old queue on startup

- A queue left over from earlier does not start by itself. When SmartTube links or reconnects after the TV app was closed for more than 5 minutes (`HOLD_AFTER_DOWN_SECONDS`, default 300), the queue waits and the phone shows a notice. Press Play to start it.
- A queue nobody has touched for 30 minutes (`QUEUE_IDLE_MINUTES`) and that isn't playing is cleared automatically.
- The Queue tab has a **Clear queue** button.

## Keep the free Render service awake

Free Render services sleep after about 15 minutes without traffic. A free uptime monitor keeps the app up:

1. Make a free account at uptimerobot.com.
2. Add New Monitor > Monitor Type: HTTP(s).
3. URL: `https://your-app.onrender.com/healthz`, interval 5 minutes. Create the monitor.

The queue lives in memory, so it resets if the service restarts.

## Notes

- This uses YouTube's TV-code protocol, which Google doesn't document. It could stop working without warning. SmartTube is a third-party app, not endorsed by YouTube.
- In SmartTube mode songs play through the real YouTube player, so videos that block embedding should play too. In browser mode they are skipped.
- A song already in the queue can't be added again.
