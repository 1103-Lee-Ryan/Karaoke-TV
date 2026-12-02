"""SmartTube driver for the karaoke server.

Pairs with SmartTube (the ad-free YouTube client for Android TV / Fire TV) through YouTube's
TV-code ("lounge") protocol and plays the karaoke queue on it.

What the pairing tests showed about SmartTube, and how this file deals with it:
  * It sends no "ended" event. When a song finishes, SmartTube's autoplay starts some other video
    about 3 seconds later, and that new video id is the only sign.
    -> We start the next song a little BEFORE the current one ends (timer built from the length and
       position SmartTube reports), and we also switch to the next song if an unexpected video shows
       up anyway, or if SmartTube reports "stopped" near the end.
  * The first position report after a video starts can be bogus (position == duration).
    -> Those are ignored.
  * A command takes about 3 seconds to take effect.
    -> SWITCH_LEAD_SECONDS (default 3.5; measured start latency 2.7-5.3s) is how early the next song is sent.
  * After a long idle the link can drop silently, and commands then return False.
    -> We check the link when a command fails and reconnect automatically.
  * Autoplay cannot be switched off remotely, and the position only arrives with events.
    -> Relative seeks (+/-5s) first ask SmartTube for the live position ("now playing").
"""
import asyncio
import json
import logging
import os
import time
from contextlib import AsyncExitStack

from pyytlounge import EventListener, YtLoungeApi

log = logging.getLogger('smarttube')

DEVICE_NAME = os.environ.get('SMARTTUBE_DEVICE_NAME', 'Karaoke')
SWITCH_LEAD = float(os.environ.get('SWITCH_LEAD_SECONDS', '3.5'))    # send the next song this long before the current one ends
FINAL_LEAD = float(os.environ.get('FINAL_LEAD_SECONDS', '0.7'))      # after the LAST song: pause this long before its end
CUTOVER = os.environ.get('CUTOVER', '1') != '0'                       # CUTOVER=0 turns the timer off (for testing)
START_TIMEOUT = float(os.environ.get('START_TIMEOUT_SECONDS', '12'))  # resend a song that never started on the TV
HOLD_AFTER_DOWN = float(os.environ.get('HOLD_AFTER_DOWN_SECONDS', '300'))  # link down this long: don't auto-play the old queue on return
END_WINDOW = 15.0                                                      # "near the end" for the fallback checks, seconds

BUFFERING, PLAYING, PAUSED, STARTING, STOPPED, AD = 0, 1, 2, 3, -1, 1081


def sval(state):
    """Numeric value of a pyytlounge State (or None)."""
    try:
        return int(getattr(state, 'value', state))
    except (TypeError, ValueError):
        return None


class _Listener(EventListener):
    owner = None

    def _call(self, name, event):
        try:
            getattr(self.owner, name)(event)
        except Exception:
            log.exception('error handling %s', name)

    async def now_playing_changed(self, event):
        self._call('on_now_playing', event)

    async def playback_state_changed(self, event):
        self._call('on_playback_state', event)

    async def volume_changed(self, event):
        self._call('on_volume', event)

    async def disconnected(self, event):
        self._call('on_disconnected', event)

    async def ad_playing_changed(self, event):
        log.info('SmartTube reported an ad state change: %r', event)


class SmartTube:
    def __init__(self, app, auth_file):
        self.app = app                  # needs: app.room (dict), app.broadcast(), app.spawn_action(dict)
        self.auth_file = auth_file
        self.listener = _Listener()
        self.listener.owner = self
        self.loop = None
        self.api = None
        self.stack = None
        self.linked = False
        self.connected = False
        self.down_since = self._now()   # when the link was last lost
        self.hold_uid = None            # queue head that waits for the Play button after a long gap
        self.status = 'unlinked'        # unlinked | connecting | connected | reconnecting
        self.error = None
        self._task = None
        self._reconnect = None
        self._seek_lock = None
        self._runner = None
        self._dirty = False
        self._replay = False
        self._timer = None
        self._watchdog = None
        self._pending_now = None
        self.last_want = None           # last volume (0 when muted) we know the TV has
        self.last_vol_cmd = 0.0
        self.last_playcmd = 0.0
        self._reset_play()

    # ------------------------------------------------------------------ small helpers
    @staticmethod
    def _now():
        return time.monotonic()

    def _reset_play(self):
        self.loaded_uid = None          # queue item we last told the TV to play
        self.expected_vid = None
        self.started = False            # the TV confirmed it is playing expected_vid
        self.cmd_time = None
        self.start_mono = None
        self.anchor = None              # (monotonic time, position seconds, playing)
        self.duration = None
        self.tv_playing = True
        self.attempts = 0

    def _set_anchor(self, pos, playing):
        self.anchor = (self._now(), float(pos), bool(playing))

    def position_now(self):
        if not self.anchor:
            return None
        t, pos, playing = self.anchor
        return pos + (self._now() - t if playing else 0.0)

    def public(self):
        return {'available': True, 'linked': self.linked, 'status': self.status, 'error': self.error}

    # ------------------------------------------------------------------ saved login
    def _load_auth(self):
        try:
            if os.path.exists(self.auth_file):
                with open(self.auth_file, encoding='utf-8') as f:
                    return json.load(f)
        except (OSError, ValueError) as e:
            log.warning('could not read %s: %s', self.auth_file, e)
        env = os.environ.get('SMARTTUBE_AUTH')
        if env:
            try:
                return json.loads(env)
            except ValueError:
                log.warning('SMARTTUBE_AUTH is not valid JSON')
        return None

    def _save_auth(self, data):
        try:
            with open(self.auth_file, 'w', encoding='utf-8') as f:
                json.dump(data, f)
        except (OSError, TypeError, ValueError) as e:
            log.warning('could not save the TV login: %s', e)

    # ------------------------------------------------------------------ lifecycle
    async def start(self):
        self.loop = asyncio.get_running_loop()
        self._reconnect = asyncio.Event()
        self._seek_lock = asyncio.Lock()
        if self._load_auth() is not None:
            self._begin()

    def _begin(self):
        self.linked = True
        self.status = 'connecting'
        self.error = None
        self._task = asyncio.ensure_future(self._supervise())

    async def pair(self, code):
        code = ''.join(ch for ch in str(code) if ch.isalnum())
        if not code:
            raise RuntimeError('Enter the TV code shown in SmartTube.')
        try:
            async with YtLoungeApi(DEVICE_NAME) as api:
                ok = await asyncio.wait_for(api.pair(code), 25)
                if not ok:
                    raise RuntimeError("That code didn't work. Check it is current and that SmartTube is open on the TV.")
                data = api.store_auth_state()
        except asyncio.TimeoutError:
            raise RuntimeError('Pairing timed out. Try again.')
        await self._stop()
        self._reset_play()
        self.last_want = None
        self._save_auth(data)
        self._begin()
        self.app.broadcast()

    async def unlink(self):
        await self._stop()
        try:
            os.remove(self.auth_file)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning('could not delete %s: %s', self.auth_file, e)
        self.status = 'unlinked'
        self.error = None
        self._reset_play()
        self.last_want = None
        self.app.broadcast()

    async def _stop(self):
        self.linked = False
        self._cancel_timer()
        self._cancel_watchdog()
        task, self._task = self._task, None
        if task:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_api()
        self.connected = False

    async def _open(self):
        self.stack = AsyncExitStack()
        api = await self.stack.enter_async_context(YtLoungeApi(DEVICE_NAME, self.listener))
        self.api = api
        data = self._load_auth()
        if data is None:
            raise RuntimeError('No saved TV login. Link the TV again.')
        api.load_auth_state(data)
        if not api.linked():
            raise RuntimeError('The saved TV login is not valid. Link the TV again.')
        ok = await api.connect()
        if not ok:
            try:
                await api.refresh_auth()
            except Exception as e:
                log.info('refresh_auth failed: %r', e)
            ok = await api.connect()
        if not ok:
            raise RuntimeError('Could not reach SmartTube. Is it open on the TV?')
        try:
            self._save_auth(api.store_auth_state())
        except Exception:
            pass

    async def _close_api(self):
        stack, self.stack = self.stack, None
        self.api = None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:
                pass

    async def _supervise(self):
        backoff = 3.0
        try:
            while self.linked:
                started_at = self._now()
                try:
                    await self._open()
                    self.connected = True
                    self.status = 'connected'
                    self.error = None
                    log.info('connected to SmartTube')
                    self._reconnect.clear()
                    self._after_connect()
                    self.app.broadcast()
                    sub = asyncio.ensure_future(self.api.subscribe())
                    rec = asyncio.ensure_future(self._reconnect.wait())
                    done, pending = await asyncio.wait({sub, rec}, return_when=asyncio.FIRST_COMPLETED)
                    for p in pending:
                        p.cancel()
                    if sub in done and not sub.cancelled() and sub.exception():
                        raise sub.exception()
                    log.info('connection ended (%s); reconnecting', 'subscription ended' if sub in done else 'link looked dead')
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.error = (str(e) or e.__class__.__name__)[:200]
                    log.warning('SmartTube connection problem: %s', self.error)
                self.connected = False
                self.down_since = self._now()
                await self._close_api()
                if not self.linked:
                    break
                self.status = 'reconnecting'
                self.app.broadcast()
                if self._now() - started_at > 30:
                    backoff = 3.0
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
        finally:
            self.connected = False

    def _after_connect(self):
        self._replay = False
        self.last_want = None
        room = self.app.room
        q = room['queue']
        gap = self._now() - self.down_since if self.down_since is not None else 0
        if q and (self.loaded_uid is None or gap > HOLD_AFTER_DOWN):
            # Songs left over from earlier (the TV app was closed, or this is a fresh link). Don't start
            # them by surprise: wait until someone presses Play.
            self._reset_play()
            self._cancel_timer()
            self._cancel_watchdog()
            self.hold_uid = q[0]['uid']
            room['playing'] = False
            room['notice'] = {'id': int(time.time() * 1000),
                              'text': 'The queue from earlier is waiting. Press Play to start it, or clear it in the Queue tab.'}
        if self.loaded_uid is not None:
            # A song was playing when the link dropped. If it should have ended meanwhile, move on.
            pos, dur = self.position_now(), self.duration
            if dur and pos is not None and self.anchor and self.anchor[2] and pos >= dur + 2:
                self._song_ended('ended while the link was down')
            else:
                self.started = False       # wait for the TV to tell us what it is playing now
                self.cmd_time = None
                self._arm_watchdog()
        self.kick()

    # ------------------------------------------------------------------ commands
    async def _cmd(self, coro, what):
        try:
            ok = await asyncio.wait_for(coro, 15)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning('%s failed: %r', what, e)
            ok = False
        if ok is False:
            log.warning('%s returned False', what)
            await self._check_link()
        return ok

    async def _check_link(self):
        api = self.api
        if api is None:
            return
        try:
            available = await asyncio.wait_for(api.is_available(), 10)
        except Exception:
            available = False
        if not available:
            log.warning('the TV link looks dead; reconnecting')
            self._reconnect.set()

    # ------------------------------------------------------------------ keeping the TV in step with the queue
    def kick(self):
        """Ask for a reconcile pass (safe to call from anywhere; passes are coalesced)."""
        self._dirty = True
        if self.loop is not None and (self._runner is None or self._runner.done()):
            self._runner = self.loop.create_task(self._reconcile_loop())

    async def _reconcile_loop(self):
        while self._dirty:
            self._dirty = False
            try:
                await self._reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception('reconcile failed')

    async def _reconcile_once(self):
        if not (self.linked and self.connected and self.api):
            return
        room = self.app.room
        q = room['queue']
        head = q[0] if q else None
        if head is None:
            if self.loaded_uid is not None:
                # The queue ran dry (last song finished, or it was removed): stop whatever the TV shows.
                self._reset_play()
                self._cancel_timer()
                self._cancel_watchdog()
                await self._cmd(self.api.pause(), 'pause (queue empty)')
        elif head['uid'] != self.loaded_uid:
            if self.hold_uid == head['uid'] and not room['playing']:
                return                      # leftover queue: wait for Play
            self.hold_uid = None
            self.attempts = 0
            await self._play_head(head)
        elif self._replay:
            self._replay = False
            await self._play_head(head)
        elif self.started and room['playing'] != self.tv_playing:
            self.tv_playing = bool(room['playing'])
            self.last_playcmd = self._now()
            if room['playing']:
                await self._cmd(self.api.play(), 'play')
            else:
                self._cancel_timer()
                await self._cmd(self.api.pause(), 'pause')

        want = 0 if room['muted'] else int(room['volume'])
        if self.last_want is None:
            self.last_want = want           # first pass after connecting: the TV tells us its volume, we don't push ours
        elif want != self.last_want:
            self.last_want = want
            self.last_vol_cmd = self._now()
            await self._cmd(self.api.set_volume(want), 'set_volume')

        self._reschedule()

    async def _play_head(self, head):
        self.loaded_uid = head['uid']
        self.expected_vid = head['videoId']
        self.started = False
        self.anchor = None
        self.duration = None
        self.start_mono = None
        self.tv_playing = True
        self.cmd_time = self._now()
        self.last_playcmd = self.cmd_time
        self._cancel_timer()
        log.info('playing on the TV: %s (%s)', head.get('title'), head['videoId'])
        await self._cmd(self.api.play_video(head['videoId']), 'play_video')
        self._arm_watchdog()

    # ------------------------------------------------------------------ seek (+/- seconds)
    async def seek(self, delta):
        async with self._seek_lock:
            if not (self.connected and self.started and self.loaded_uid and self.api):
                return
            pos = await self._fetch_position()
            if pos is None:
                pos = self.position_now()
            if pos is None:
                return
            target = max(0.0, pos + float(delta))
            if self.duration:
                target = min(target, max(0.0, self.duration - 1.0))
            ok = await self._cmd(self.api.seek_to(target), 'seek_to')
            if ok is not False:
                self._set_anchor(target, self.tv_playing)
                self._reschedule()

    async def _fetch_position(self):
        fut = self.loop.create_future()
        self._pending_now = fut
        try:
            await self._cmd(self.api.get_now_playing(), 'get_now_playing')
            return await asyncio.wait_for(fut, 2.5)
        except asyncio.TimeoutError:
            return None
        finally:
            self._pending_now = None

    # ------------------------------------------------------------------ events from the TV
    def on_now_playing(self, ev):
        if self.loaded_uid is None:
            return                          # idle: the TV is doing its own thing
        vid = getattr(ev, 'video_id', None)
        if vid is None:
            return                          # the TV sends an empty "now playing" when idle
        sv = sval(getattr(ev, 'state', None))
        pos = getattr(ev, 'current_time', None)
        dur = getattr(ev, 'duration', None)
        if vid == self.expected_vid:
            self._confirm_started()
            if dur:
                self.duration = float(dur)
            self._update_position(pos, sv)
            self._sync_playing(sv)
            fut = self._pending_now
            if fut is not None and not fut.done() and pos is not None:
                fut.set_result(float(pos))
            self._reschedule()
        else:
            self._on_unexpected(vid)

    def on_playback_state(self, ev):
        if self.loaded_uid is None or not self.started:
            return                          # may still describe the previous video
        sv = sval(getattr(ev, 'state', None))
        dur = getattr(ev, 'duration', None)
        if dur:
            self.duration = float(dur)
        if sv == STOPPED:
            if self._plausible_end():
                self._song_ended('the TV reported stopped')
            return
        self._update_position(getattr(ev, 'current_time', None), sv)
        self._sync_playing(sv)
        self._reschedule()

    def on_volume(self, ev):
        vol = getattr(ev, 'volume', None)
        if vol is None or self._now() - self.last_vol_cmd < 1.5:
            return                          # ignore the echo of our own command
        room = self.app.room
        if room['muted']:
            return
        try:
            vol = max(0, min(100, int(vol)))
        except (TypeError, ValueError):
            return
        if vol != room['volume']:
            room['volume'] = vol            # someone used the TV remote: mirror it on the phone
            self.app.broadcast()
        self.last_want = room['volume']

    def on_disconnected(self, ev):
        log.warning('SmartTube disconnected: %r', ev)
        if self._reconnect is not None:
            self._reconnect.set()

    # ------------------------------------------------------------------ playback bookkeeping
    def _confirm_started(self):
        if self.started:
            return
        self.started = True
        self.start_mono = self._now()
        self._cancel_watchdog()
        self.attempts = 0
        if self.cmd_time is not None:
            log.info('the TV started the song %.1fs after the command', self.start_mono - self.cmd_time)

    def _update_position(self, pos, sv):
        if pos is None or sv == AD:
            return
        pos = float(pos)
        recent = self.cmd_time is not None and self._now() - self.cmd_time < 10
        if recent and sv == PLAYING and self.duration and pos >= self.duration - 1:
            log.info('ignoring a bogus position report (%.0f of %.0f) right after the song started', pos, self.duration)
            return
        self._set_anchor(pos, sv == PLAYING)

    def _sync_playing(self, sv):
        if sv == PLAYING:
            self.tv_playing = True
        elif sv == PAUSED:
            self.tv_playing = False
        else:
            return
        if self.started and self._now() - self.last_playcmd > 2.0:
            room = self.app.room
            if room['playing'] != self.tv_playing:
                room['playing'] = self.tv_playing     # paused/resumed with the TV remote
                self.app.broadcast()

    def _plausible_end(self):
        pos, dur = self.position_now(), self.duration
        if dur and pos is not None:
            return pos >= dur - END_WINDOW
        return self.start_mono is not None and self._now() - self.start_mono > 30

    def _on_unexpected(self, vid):
        if not self.started:
            return                          # our own command is still in flight
        if self._plausible_end():
            self._song_ended('another video started: %s' % vid)
        else:
            log.info('the TV switched to a different video mid-song (%s); leaving it alone', vid)

    def _song_ended(self, reason):
        uid = self.loaded_uid
        if uid is None:
            return
        log.info('song finished (%s)', reason)
        self._cancel_timer()
        self.app.spawn_action({'type': 'ended', 'uid': uid})

    # ------------------------------------------------------------------ timers
    def _cancel_timer(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _reschedule(self):
        """Arm the cut-over timer: send the next song just before the current one ends."""
        self._cancel_timer()
        if not CUTOVER or not self.started or not self.duration or self.loop is None:
            return
        room = self.app.room
        q = room['queue']
        if not q or q[0]['uid'] != self.loaded_uid or not room['playing']:
            return
        if not self.anchor or not self.anchor[2]:
            return
        remaining = self.duration - self.position_now()
        lead = SWITCH_LEAD if len(q) > 1 else FINAL_LEAD
        self._timer = self.loop.call_later(max(0.0, remaining - lead), self._cutover, self.loaded_uid)

    def _cutover(self, uid):
        self._timer = None
        if uid == self.loaded_uid:
            self._song_ended('timer')

    def _cancel_watchdog(self):
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None

    def _arm_watchdog(self):
        self._cancel_watchdog()
        if self.loop is not None:
            self._watchdog = self.loop.call_later(START_TIMEOUT, self._watchdog_fire, self.loaded_uid)

    def _watchdog_fire(self, uid):
        self._watchdog = None
        if uid != self.loaded_uid or self.started:
            return
        self.attempts += 1
        if self.attempts >= 3:
            q = self.app.room['queue']
            title = q[0]['title'] if q and q[0]['uid'] == uid else 'that song'
            log.warning('the TV never started %s; skipping it', title)
            self.app.spawn_action({'type': 'error', 'uid': uid, 'text': 'Couldn\'t start "%s" on the TV. Skipped.' % title})
            return
        log.warning('the TV has not started the song after %.0fs; sending it again (attempt %d)', START_TIMEOUT, self.attempts + 1)
        self._replay = True
        self.kick()
