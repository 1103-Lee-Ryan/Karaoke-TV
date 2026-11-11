'use strict';
// Karaoke Controller server. No dependencies: needs Node 18+.
const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const PORT = process.env.PORT || 3000;
const API_KEY = process.env.YOUTUBE_API_KEY || '';
const PUBLIC_DIR = path.join(__dirname, 'public');
const MAX_QUEUE = 200;
const ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
const CODE_RE = /^[A-Z0-9]{5}$/;

const rooms = new Map();

function newCode() {
  let code;
  do {
    code = '';
    for (let i = 0; i < 5; i++) code += ALPHABET[crypto.randomInt(ALPHABET.length)];
  } while (rooms.has(code));
  return code;
}

function getRoom(code, create) {
  code = String(code || '').toUpperCase();
  if (!CODE_RE.test(code)) return null;
  let room = rooms.get(code);
  if (!room && create) {
    room = {
      code,
      queue: [],          // queue[0] is the song currently playing
      playing: true,
      volume: 80,
      muted: false,
      notice: null,
      seek: null,         // { id, uid, delta } - TV seeks when id changes
      clients: new Set(),
      touched: Date.now(),
    };
    rooms.set(code, room);
  }
  return room || null;
}

function publicState(room) {
  let tvs = 0;
  for (const c of room.clients) if (c.role === 'tv') tvs++;
  return {
    code: room.code,
    queue: room.queue,
    playing: room.playing,
    volume: room.volume,
    muted: room.muted,
    notice: room.notice,
    seek: room.seek,
    tvConnected: tvs > 0,
  };
}

function broadcast(room) {
  const data = `data: ${JSON.stringify(publicState(room))}\n\n`;
  for (const c of room.clients) c.res.write(data);
}

function applyAction(room, a) {
  const q = room.queue;
  switch (a.type) {
    case 'add': {
      const v = a.video || {};
      if (!/^[\w-]{11}$/.test(v.videoId || '')) return 'Bad video';
      if (q.length >= MAX_QUEUE) return 'Queue is full';
      if (q.some((s) => s.videoId === v.videoId)) return 'Already in the queue';
      q.push({
        uid: crypto.randomBytes(6).toString('hex'),
        videoId: v.videoId,
        title: String(v.title || '').slice(0, 200),
        channel: String(v.channel || '').slice(0, 100),
        thumb: String(v.thumb || '').slice(0, 300),
      });
      if (q.length === 1) room.playing = true;
      break;
    }
    case 'remove': {
      const i = q.findIndex((s) => s.uid === a.uid);
      if (i < 0) break;
      q.splice(i, 1);
      if (i === 0) room.playing = true;
      break;
    }
    case 'move': {
      // Index 0 is the song playing now and stays put; only upcoming songs move.
      const i = q.findIndex((s) => s.uid === a.uid);
      const to = Math.max(1, Math.min(q.length - 1, parseInt(a.to, 10)));
      if (i < 1 || !Number.isFinite(to) || to === i) break;
      const [song] = q.splice(i, 1);
      q.splice(to, 0, song);
      break;
    }
    case 'skip':
    case 'ended': {
      // uid guards against double skips (two phones tapping, or TV "ended" racing a skip)
      if (a.uid && (!q[0] || q[0].uid !== a.uid)) break;
      q.shift();
      room.playing = true;
      break;
    }
    case 'error': {
      if (!q[0] || q[0].uid !== a.uid) break;
      room.notice = { id: Date.now(), text: `Couldn't play "${q[0].title}" (probably embedding is disabled). Skipped.` };
      q.shift();
      room.playing = true;
      break;
    }
    case 'seek': {
      const d = Number(a.delta);
      if (!q[0] || !Number.isFinite(d)) break;
      room.seek = {
        id: (room.seek ? room.seek.id : 0) + 1,
        uid: q[0].uid,
        delta: Math.max(-30, Math.min(30, d)),
      };
      break;
    }
    case 'play':
      room.playing = !!a.value;
      break;
    case 'toggle':
      room.playing = !room.playing;
      break;
    case 'volume': {
      const n = Math.round(Number(a.value));
      if (!Number.isFinite(n)) return 'Bad volume';
      room.volume = Math.max(0, Math.min(100, n));
      room.muted = false;
      break;
    }
    case 'mute':
      room.muted = !room.muted;
      break;
    default:
      return 'Unknown action';
  }
  return null;
}

// ---- YouTube search (official Data API v3), cached to save quota ----
const NAMED = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'" };
function decodeEntities(s) {
  return String(s || '').replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (m, e) => {
    try {
      if (e[0] === '#') {
        const n = e[1].toLowerCase() === 'x' ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10);
        return String.fromCodePoint(n);
      }
    } catch (_) { return m; }
    return NAMED[e.toLowerCase()] || m;
  });
}

const searchCache = new Map();
async function searchYouTube(q, pageToken) {
  if (!API_KEY) throw new Error('Server is missing YOUTUBE_API_KEY');
  const key = q.toLowerCase() + '|' + (pageToken || '');
  const hit = searchCache.get(key);
  if (hit && Date.now() - hit.t < 24 * 60 * 60 * 1000) return hit.result; // 24h: karaoke results rarely change, quota is tight

  const u = new URL('https://www.googleapis.com/youtube/v3/search');
  const sp = new URLSearchParams({
    part: 'snippet',
    type: 'video',
    videoEmbeddable: 'true',
    videoSyndicated: 'true',
    maxResults: '10',
    q,
    key: API_KEY,
  });
  if (pageToken) sp.set('pageToken', pageToken);
  u.search = sp.toString();
  const r = await fetch(u);
  const j = await r.json();
  if (!r.ok) throw new Error((j.error && j.error.message) || 'YouTube search failed');
  const items = (j.items || [])
    .filter((it) => it.id && it.id.videoId)
    .map((it) => ({
      videoId: it.id.videoId,
      title: decodeEntities(it.snippet.title),
      channel: decodeEntities(it.snippet.channelTitle),
      thumb: (it.snippet.thumbnails.medium || it.snippet.thumbnails.default || {}).url || '',
    }));
  const result = { items, next: j.nextPageToken || null, prev: j.prevPageToken || null };
  if (searchCache.size > 500) searchCache.clear();
  searchCache.set(key, { t: Date.now(), result });
  return result;
}

// ---- HTTP plumbing ----
const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
};

function send(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(body);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let b = '';
    req.on('data', (c) => {
      b += c;
      if (b.length > 20000) { reject(new Error('Too large')); req.destroy(); }
    });
    req.on('end', () => {
      try { resolve(b ? JSON.parse(b) : {}); } catch (e) { reject(new Error('Bad JSON')); }
    });
    req.on('error', reject);
  });
}

function serveStatic(p, res) {
  if (p === '/') p = '/tv.html'; // the main address is the TV screen
  else if (p === '/tv' || p === '/remote') p += '.html';
  const file = path.normalize(path.join(PUBLIC_DIR, p));
  if (!file.startsWith(PUBLIC_DIR + path.sep)) { res.writeHead(403); return res.end('Forbidden'); }
  fs.readFile(file, (err, data) => {
    if (err) { res.writeHead(404, { 'Content-Type': 'text/plain' }); return res.end('Not found'); }
    res.writeHead(200, {
      'Content-Type': MIME[path.extname(file)] || 'application/octet-stream',
      'Cache-Control': 'no-cache',
    });
    res.end(data);
  });
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  const p = url.pathname;
  try {
    if (p === '/healthz') { res.writeHead(200); return res.end('ok'); }

    if (req.method === 'POST' && p === '/api/room') {
      const room = getRoom(newCode(), true);
      return send(res, 200, { code: room.code });
    }

    if (req.method === 'GET' && p === '/api/search') {
      const q = (url.searchParams.get('q') || '').trim().slice(0, 150);
      if (!q) return send(res, 400, { error: 'Empty search' });
      const token = url.searchParams.get('pageToken') || '';
      if (token && !/^[\w-]{1,100}$/.test(token)) return send(res, 400, { error: 'Bad page token' });
      try {
        return send(res, 200, await searchYouTube(q, token));
      } catch (e) {
        return send(res, 502, { error: e.message });
      }
    }

    let m = p.match(/^\/api\/room\/([A-Za-z0-9]+)\/events$/);
    if (req.method === 'GET' && m) {
      const role = url.searchParams.get('role') === 'tv' ? 'tv' : 'remote';
      const room = getRoom(m[1], role === 'tv'); // only a TV can (re)create a room
      if (!room) return send(res, 404, { error: 'Room not found' });
      res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache, no-transform',
        Connection: 'keep-alive',
        'X-Accel-Buffering': 'no',
      });
      res.write('retry: 2000\n\n');
      const client = { res, role };
      room.clients.add(client);
      room.touched = Date.now();
      broadcast(room);
      req.on('close', () => {
        room.clients.delete(client);
        room.touched = Date.now();
        broadcast(room);
      });
      return;
    }

    m = p.match(/^\/api\/room\/([A-Za-z0-9]+)\/action$/);
    if (req.method === 'POST' && m) {
      const room = getRoom(m[1], false);
      if (!room) return send(res, 404, { error: 'Room not found' });
      const err = applyAction(room, await readBody(req));
      room.touched = Date.now();
      if (err) return send(res, 400, { error: err });
      broadcast(room);
      return send(res, 200, { ok: true });
    }

    if (req.method === 'GET') return serveStatic(p, res);
    res.writeHead(405); res.end();
  } catch (e) {
    if (!res.headersSent) send(res, 500, { error: e.message });
  }
});

// Keep SSE connections alive through proxies; clean up abandoned rooms.
setInterval(() => {
  for (const r of rooms.values()) for (const c of r.clients) c.res.write(': ping\n\n');
}, 20000);
setInterval(() => {
  const cutoff = Date.now() - 24 * 60 * 60 * 1000;
  for (const [code, r] of rooms) if (r.clients.size === 0 && r.touched < cutoff) rooms.delete(code);
}, 60 * 60 * 1000);

server.listen(PORT, () => {
  console.log(`Karaoke controller on http://localhost:${PORT}`);
  if (!API_KEY) console.log('Warning: YOUTUBE_API_KEY is not set, so search will not work.');
});
