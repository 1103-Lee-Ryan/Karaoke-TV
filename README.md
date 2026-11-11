# Karaoke Controller

TV screen (Fire Stick Silk browser or PC browser) plays YouTube. Phones join by QR code, search songs, and control the queue and volume.

- `/` (also `/tv`) is the screen that plays video. It shows a QR code for phones to scan.
- `/remote?room=CODE` is the phone remote (what the QR opens).
- No npm packages. Needs Node 18 or newer.

## 1. Get a YouTube API key (free)

1. Go to https://console.cloud.google.com and create a project.
2. APIs & Services > Library > enable "YouTube Data API v3".
3. APIs & Services > Credentials > Create credentials > API key.
4. Optional: restrict the key to YouTube Data API v3.

The free quota is 10,000 units per day and each search costs 100, so about 100 searches per day. Results are cached for 24 hours to save quota. If you outgrow it, Google has a quota-extension request form for the YouTube Data API.

## 2. Test on your PC

```
YOUTUBE_API_KEY=your_key node server.js
```
(Windows PowerShell: `$env:YOUTUBE_API_KEY="your_key"; node server.js`)

Open http://localhost:3000/tv, press Start, then open the remote link in another tab. The QR code will point at localhost, so phones only work once it is hosted.

## 3. Host it (so phones and the Fire Stick can reach it)

Any Node host works. On Render (render.com):

1. Put this folder in a GitHub repo.
2. New > Web Service > pick the repo.
3. Build command: leave blank (or `npm install`). Start command: `node server.js`.
4. Environment variable: `YOUTUBE_API_KEY` = your key.
5. Deploy, then open `https://your-app.onrender.com/tv`.

Free Render services sleep after about 15 minutes idle, so the first load can take a minute. Open the TV page a few minutes before the party. Room state is kept in memory, so a server restart empties the queue (the TV reconnects on its own).

## Fire Stick

Open the Silk browser, go to `your-app.onrender.com/tv`, and press Select on Start (browsers need one click before they allow sound). Bookmark the page.

## Keep the free Render service awake

Free Render services sleep after about 15 minutes without traffic. A free uptime monitor pings the app so it stays up during a party:

1. Make a free account at uptimerobot.com.
2. Add New Monitor > Monitor Type: HTTP(s).
3. URL: `https://your-app.onrender.com/healthz`
4. Monitoring interval: 5 minutes (the free plan's shortest). Create the monitor.

`/healthz` answers any request with "ok". Check Render's current free-tier hour limits if you plan to leave it on around the clock. The queue lives in memory, so it still resets if the service restarts or you deploy a new version.

## Notes

- A song already in the queue can't be added again. Its Add button reads "In queue".

- Volume is the YouTube player's volume. It is multiplied by the TV or Fire Stick system volume, so set that to a comfortable max first.
- Songs whose owners disabled embedding cannot play. The app skips them and shows a notice on the remotes. Search already filters for embeddable videos.
- Anyone who scans the QR code (or has the remote link) can control everything.
