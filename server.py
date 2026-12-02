#!/usr/bin/env python3
"""Karaoke Controller server (Python 3.9+).

One phone controls the queue. Songs play either in a browser tab (/tv) or, once SmartTube is
linked, on the Fire TV through SmartTube (ad-free). The web layer uses only the standard library;
SmartTube support needs the pyytlounge package (see requirements.txt).
"""
import asyncio
import html
import json
import logging
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s: %(message)s')
log = logging.getLogger('karaoke')

try:
    from smarttube import SmartTube
except ImportError as _e:          # pyytlounge not installed: browser mode still works
    SmartTube = None
    log.info('SmartTube support is off (%s)', _e)

PORT = int(os.environ.get('PORT', '3000'))
API_KEY = os.environ.get('YOUTUBE_API_KEY', '')
AUTH_FILE = os.environ.get('SMARTTUBE_AUTH_FILE', 'smarttube_auth.json')
PUBLIC_DIR = (Path(__file__).resolve().parent / 'public').resolve()
ROOM_CODE = 'PARTY'                 # one room: the phone and the TV page both use it by default
MAX_QUEUE = 200
QUEUE_IDLE = float(os.environ.get('QUEUE_IDLE_MINUTES', '30')) * 60   # an untouched, not-playing queue is cleared after this long
SEARCH_TTL = 24 * 60 * 60

VIDEO_RE = re.compile(r'[A-Za-z0-9_-]{11}')
CLIENT_RE = re.compile(r'[A-Za-z0-9_-]{8,64}')
BUSY = 'Another phone is in control'

MIME = {
    '.html': 'text/html; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.png': 'image/png',
    '.ico': 'image/x-icon',
}
STATUS = {200: 'OK', 400: 'Bad Request', 403: 'Forbidden', 404: 'Not Found', 405: 'Method Not Allowed',
          413: 'Payload Too Large', 500: 'Internal Server Error', 502: 'Bad Gateway'}


def new_room():
    return {
        'code': ROOM_CODE,
        'queue': [],            # queue[0] is the song playing now
        'playing': True,
        'volume': 80,
        'muted': False,
        'notice': None,
        'touched': time.time(), # last time anyone changed the queue
        'seek': None,           # {id, uid, delta}: the browser TV page seeks when id changes
        'controller': None,     # client id of the one phone in control
    }


def apply_action(room, a, internal=False):
    """Change the queue/playback state. Returns an error string, or None on success."""
    q = room['queue']
    t = a.get('type')
    room['touched'] = time.time()
    if t == 'clear':
        q.clear()
        room['playing'] = True
    elif t == 'add':
        v = a.get('video')
        v = v if isinstance(v, dict) else {}
        vid = v.get('videoId')
        if not (isinstance(vid, str) and VIDEO_RE.fullmatch(vid)):
            return 'Bad video'
        if len(q) >= MAX_QUEUE:
            return 'Queue is full'
        if any(s['videoId'] == vid for s in q):
            return 'Already in the queue'
        q.append({
            'uid': secrets.token_hex(6),
            'videoId': vid,
            'title': str(v.get('title') or '')[:200],
            'channel': str(v.get('channel') or '')[:100],
            'thumb': str(v.get('thumb') or '')[:300],
        })
        if len(q) == 1:
            room['playing'] = True
    elif t == 'remove':
        i = next((k for k, s in enumerate(q) if s['uid'] == a.get('uid')), -1)
        if i >= 0:
            q.pop(i)
            if i == 0:
                room['playing'] = True
    elif t == 'move':
        # Index 0 is the song playing now and stays put; only upcoming songs move.
        i = next((k for k, s in enumerate(q) if s['uid'] == a.get('uid')), -1)
        try:
            to = max(1, min(len(q) - 1, int(a.get('to'))))
        except (TypeError, ValueError):
            return None
        if i >= 1 and to != i:
            q.insert(to, q.pop(i))
    elif t in ('skip', 'ended'):
        uid = a.get('uid')
        if uid and (not q or q[0]['uid'] != uid):
            return None         # guards against double skips and ended/skip races
        if q:
            q.pop(0)
        room['playing'] = True
    elif t == 'error':
        if not q or q[0]['uid'] != a.get('uid'):
            return None
        text = (a.get('text') if internal else None) or \
            'Couldn\'t play "%s" (probably embedding is disabled). Skipped.' % q[0]['title']
        room['notice'] = {'id': int(time.time() * 1000), 'text': text}
        q.pop(0)
        room['playing'] = True
    elif t == 'seek':
        try:
            d = float(a.get('delta'))
        except (TypeError, ValueError):
            return None
        if q and d == d and abs(d) != float('inf'):
            room['seek'] = {'id': (room['seek']['id'] if room['seek'] else 0) + 1,
                            'uid': q[0]['uid'], 'delta': max(-30.0, min(30.0, d))}
    elif t == 'play':
        room['playing'] = bool(a.get('value'))
    elif t == 'toggle':
        room['playing'] = not room['playing']
    elif t == 'volume':
        try:
            n = round(float(a.get('value')))
        except (TypeError, ValueError, OverflowError):
            return 'Bad volume'
        room['volume'] = max(0, min(100, n))
        room['muted'] = False
    elif t == 'mute':
        room['muted'] = not room['muted']
    else:
        return 'Unknown action'
    return None


class Client:
    __slots__ = ('writer', 'role', 'client_id')

    def __init__(self, writer, role, client_id):
        self.writer = writer
        self.role = role
        self.client_id = client_id


class App:
    def __init__(self):
        self.room = new_room()
        self.clients = set()
        self.driver = None
        self.cache = {}
        self._tasks = set()

    # ---------------------------------------------------------------- helpers
    def spawn(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)

        def done(t):
            self._tasks.discard(t)
            if not t.cancelled() and t.exception():
                log.error('background task failed: %r', t.exception())
        task.add_done_callback(done)

    def spawn_action(self, a):
        self.spawn(self.do_action(a, internal=True))

    def state_for(self, client):
        r = self.room
        tvs = sum(1 for c in self.clients if c.role == 'tv')
        smarttube = self.driver.public() if self.driver else \
            {'available': False, 'linked': False, 'status': 'unlinked', 'error': None}
        return {
            'code': r['code'], 'queue': r['queue'], 'playing': r['playing'], 'volume': r['volume'],
            'muted': r['muted'], 'notice': r['notice'], 'seek': r['seek'], 'tvConnected': tvs > 0,
            'smarttube': smarttube,
            'hasController': r['controller'] is not None,
            'isController': bool(client and client.client_id and client.client_id == r['controller']),
        }

    def _send(self, c, text):
        try:
            if c.writer.transport.is_closing():
                raise ConnectionError
            c.writer.write(text.encode('utf-8'))
        except Exception:
            self.clients.discard(c)

    def broadcast(self):
        for c in list(self.clients):
            self._send(c, 'data: %s\n\n' % json.dumps(self.state_for(c)))

    async def pinger(self):
        while True:
            await asyncio.sleep(min(20.0, max(1.0, QUEUE_IDLE / 3)))
            for c in list(self.clients):
                self._send(c, ': ping\n\n')
            self.expire_idle_queue()

    def expire_idle_queue(self):
        """Forget an old queue nobody has touched, so it doesn't start playing by surprise later."""
        r = self.room
        if not r['queue'] or time.time() - r['touched'] < QUEUE_IDLE:
            return
        d = self.driver
        if d and d.linked:
            active = d.connected and d.started and r['playing']   # a very long song is not "idle"
        else:
            active = r['playing'] and any(c.role == 'tv' for c in self.clients)
        if active:
            return
        log.info('queue untouched for %d minutes and not playing; clearing it', QUEUE_IDLE // 60)
        apply_action(r, {'type': 'clear'}, True)
        self.broadcast()
        if d:
            d.kick()

    # ---------------------------------------------------------------- actions
    def _control(self, t, cid):
        r = self.room
        if t == 'claim':
            if not cid:
                return 'Missing client id'
            if r['controller'] in (None, cid):
                r['controller'] = cid
                return None
            return BUSY
        if t == 'takeover':
            if not cid:
                return 'Missing client id'
            r['controller'] = cid
            return None
        return None if cid and cid == r['controller'] else BUSY

    async def do_action(self, a, internal=False):
        """Run one action. Returns an error string, or None on success."""
        if not isinstance(a, dict):
            return 'Bad request'
        t = a.get('type')
        cid = a.get('clientId')
        cid = cid if isinstance(cid, str) and CLIENT_RE.fullmatch(cid) else None

        if not internal:
            if t in ('ended', 'error'):
                # Sent by the browser TV page. With SmartTube linked, the server decides when songs end.
                if self.driver and self.driver.linked:
                    return 'Not used while SmartTube is linked'
            else:
                err = self._control(t, cid)
                if err:
                    return err
                if t in ('claim', 'takeover'):
                    self.broadcast()
                    return None

        if t == 'tv_pair':
            if not self.driver:
                return 'SmartTube support is not installed on the server'
            try:
                await self.driver.pair(a.get('code', ''))
            except Exception as e:
                return str(e) or 'Pairing failed'
            return None
        if t == 'tv_unpair':
            if self.driver:
                await self.driver.unlink()
            return None

        err = apply_action(self.room, a, internal)
        if err:
            return err
        if t == 'seek' and self.driver and self.driver.linked:
            self.spawn(self.driver.seek(float(a['delta'])))
        self.broadcast()
        if self.driver:
            self.driver.kick()
        return None

    # ---------------------------------------------------------------- YouTube search
    async def search(self, q, token):
        if not API_KEY:
            raise RuntimeError('Server is missing YOUTUBE_API_KEY')
        key = '%s|%s' % (q.lower(), token)
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < SEARCH_TTL:
            return hit[1]
        params = {'part': 'snippet', 'type': 'video', 'videoEmbeddable': 'true', 'videoSyndicated': 'true',
                  'maxResults': '10', 'q': q, 'key': API_KEY}
        if token:
            params['pageToken'] = token
        url = 'https://www.googleapis.com/youtube/v3/search?' + urllib.parse.urlencode(params)

        def fetch():
            try:
                with urllib.request.urlopen(url, timeout=10) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    j = json.load(e)
                except Exception:
                    j = {}
                raise RuntimeError((j.get('error') or {}).get('message') or 'YouTube search failed')
            except (urllib.error.URLError, OSError, ValueError):
                raise RuntimeError('YouTube search failed')

        j = await asyncio.to_thread(fetch)
        items = []
        for it in j.get('items') or []:
            vid = (it.get('id') or {}).get('videoId')
            if not vid:
                continue
            sn = it.get('snippet') or {}
            th = sn.get('thumbnails') or {}
            items.append({
                'videoId': vid,
                'title': html.unescape(sn.get('title') or ''),
                'channel': html.unescape(sn.get('channelTitle') or ''),
                'thumb': (th.get('medium') or th.get('default') or {}).get('url') or '',
            })
        result = {'items': items, 'next': j.get('nextPageToken'), 'prev': j.get('prevPageToken')}
        if len(self.cache) > 500:
            self.cache.clear()
        self.cache[key] = (time.time(), result)
        return result

    # ---------------------------------------------------------------- HTTP
    async def _raw(self, writer, status, body, ctype, head_only=False):
        head = ('HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n'
                'Cache-Control: no-store\r\nConnection: close\r\n\r\n'
                % (status, STATUS.get(status, 'OK'), ctype, len(body)))
        writer.write(head.encode('latin-1') + (b'' if head_only else body))
        await writer.drain()

    async def _json(self, writer, status, obj):
        await self._raw(writer, status, json.dumps(obj).encode('utf-8'), 'application/json; charset=utf-8')

    async def _static(self, writer, path, head_only):
        if path == '/' or path == '/remote':
            path = '/remote.html'
        elif path == '/tv':
            path = '/tv.html'
        target = (PUBLIC_DIR / path.lstrip('/')).resolve()
        if PUBLIC_DIR not in target.parents or not target.is_file():
            return await self._raw(writer, 404, b'Not found', 'text/plain', head_only)
        data = target.read_bytes()
        head = ('HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Length: %d\r\n'
                'Cache-Control: no-cache\r\nConnection: close\r\n\r\n'
                % (MIME.get(target.suffix, 'application/octet-stream'), len(data)))
        writer.write(head.encode('latin-1') + (b'' if head_only else data))
        await writer.drain()

    async def _events(self, reader, writer, code, qs):
        if code.upper() != ROOM_CODE:
            return await self._json(writer, 404, {'error': 'Room not found'})
        role = 'tv' if qs.get('role', [''])[0] == 'tv' else 'remote'
        cid = qs.get('client', [''])[0]
        client = Client(writer, role, cid if CLIENT_RE.fullmatch(cid) else None)
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n'
                     b'Cache-Control: no-cache, no-transform\r\nConnection: close\r\n'
                     b'X-Accel-Buffering: no\r\n\r\nretry: 2000\r\n\r\n')
        self.clients.add(client)
        self.broadcast()
        try:
            while client in self.clients:
                try:
                    data = await asyncio.wait_for(reader.read(1024), 30)
                except asyncio.TimeoutError:
                    continue
                if not data:
                    break
        finally:
            self.clients.discard(client)
            self.broadcast()

    async def _handle(self, reader, writer):
        head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 15)
        lines = head.decode('latin-1').split('\r\n')
        try:
            method, target, _ = lines[0].split(' ', 2)
        except ValueError:
            return await self._json(writer, 400, {'error': 'Bad request'})
        headers = {}
        for ln in lines[1:]:
            if ':' in ln:
                k, v = ln.split(':', 1)
                headers[k.strip().lower()] = v.strip()
        u = urllib.parse.urlsplit(target)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        try:
            length = int(headers.get('content-length') or 0)
        except ValueError:
            length = -1
        if length < 0 or length > 20000:
            return await self._json(writer, 413, {'error': 'Too large'})
        body = await asyncio.wait_for(reader.readexactly(length), 15) if length else b''

        if path == '/healthz':
            return await self._raw(writer, 200, b'ok', 'text/plain', head_only=(method == 'HEAD'))

        if method == 'GET' and path == '/api/search':
            q = (qs.get('q', [''])[0]).strip()[:150]
            token = qs.get('pageToken', [''])[0]
            if not q:
                return await self._json(writer, 400, {'error': 'Empty search'})
            if token and not re.fullmatch(r'[\w-]{1,100}', token):
                return await self._json(writer, 400, {'error': 'Bad page token'})
            try:
                return await self._json(writer, 200, await self.search(q, token))
            except Exception as e:
                return await self._json(writer, 502, {'error': str(e)})

        m = re.fullmatch(r'/api/room/([A-Za-z0-9]+)/events', path)
        if method == 'GET' and m:
            return await self._events(reader, writer, m.group(1), qs)

        m = re.fullmatch(r'/api/room/([A-Za-z0-9]+)/action', path)
        if method == 'POST' and m:
            if m.group(1).upper() != ROOM_CODE:
                return await self._json(writer, 404, {'error': 'Room not found'})
            try:
                a = json.loads(body or b'{}')
            except ValueError:
                return await self._json(writer, 400, {'error': 'Bad JSON'})
            err = await self.do_action(a)
            if err:
                return await self._json(writer, 403 if err == BUSY else 400, {'error': err})
            return await self._json(writer, 200, {'ok': True})

        if method in ('GET', 'HEAD'):
            return await self._static(writer, path, method == 'HEAD')
        await self._json(writer, 405, {'error': 'Method not allowed'})

    async def handle(self, reader, writer):
        try:
            await self._handle(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            pass
        except Exception:
            log.exception('request failed')
            try:
                await self._json(writer, 500, {'error': 'Server error'})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


async def main():
    app = App()
    if SmartTube:
        app.driver = SmartTube(app, AUTH_FILE)
        await app.driver.start()
    server = await asyncio.start_server(app.handle, '0.0.0.0', PORT, limit=65536)
    app.spawn(app.pinger())
    log.info('Karaoke controller on http://localhost:%s', PORT)
    if not API_KEY:
        log.warning('YOUTUBE_API_KEY is not set, so search will not work.')
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
