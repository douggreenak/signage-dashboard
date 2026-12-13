#!/usr/bin/env python3
"""Real-time reclocking relay + self-healing ffmpeg/Icecast uplink.

librespot's `pipe` backend writes decoded PCM as fast as the reader drains it,
not paced to real time. This relay sits between librespot (stdin) and Icecast,
emitting exactly RATE * FRAME bytes per wall-clock second:

  - each tick, pull up to the "should have been emitted by now" byte budget
    from stdin *without blocking*, leaving any surplus buffered in the OS pipe
    (that surplus back-pressures librespot so it decodes at 1x instead of
    racing ahead);
  - write real audio when available, or pad digital silence on underrun
    (paused / idle / between tracks), always frame-aligned so an L/R sample
    pair is never split;
  - on EOF from librespot, flush and exit so systemd restarts the pipeline.

The relay also OWNS the ffmpeg encoder that feeds Icecast (it used to be a
separate pipeline stage). That is what makes the stream survive an Icecast
restart or hiccup: if ffmpeg dies, stalls or loses its source connection, the
relay keeps draining/reclocking librespot (so playback position stays truthful
and librespot never sees a broken pipe) and respawns ffmpeg with a capped
back-off until the mount is back. Icecast itself is never touched.
"""
import json
import os
import select
import signal
import subprocess
import sys
import time

FRAME = 4           # 2 channels x 2 bytes (S16LE)
RATE = 44100
BPS = RATE * FRAME  # 176400 bytes/sec
TICK = 0.010        # 10 ms
STALL_SECS = 6      # ffmpeg not accepting audio for this long => it is wedged, kill + respawn
BACKOFF_MIN = 1.0
BACKOFF_MAX = 15.0
HEALTHY_AFTER = 20  # an ffmpeg that stayed up this long resets the back-off
STATS_FILE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "signage-relay.json")


def write_stats(enc, last_audio, started):
    """Tiny status file the dashboard reads: is real audio arriving from librespot, and is the encoder up?"""
    try:
        tmp = STATS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"ts": time.time(), "started": started, "last_audio": last_audio,
                       "encoder_up": enc.proc is not None and enc.proc.poll() is None,
                       "pid": os.getpid()}, f)
        os.replace(tmp, STATS_FILE)
    except OSError:
        pass


def log(msg):
    print("[relay] " + msg, file=sys.stderr, flush=True)


class Encoder:
    """ffmpeg PCM -> MP3 -> Icecast, restarted on demand, written to without blocking."""

    def __init__(self):
        host = os.environ.get("ICECAST_HOST", "localhost")
        port = os.environ.get("ICECAST_PORT", "8000")
        mount = os.environ.get("ICECAST_MOUNT", "/spotify.mp3")
        pw = os.environ.get("ICECAST_SOURCE_PW", "")
        br = os.environ.get("STREAM_BITRATE", "128")
        self.cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin",
            "-f", "s16le", "-ar", str(RATE), "-ac", "2", "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", br + "k",
            "-reservoir", "0", "-flush_packets", "1",
            "-content_type", "audio/mpeg",
            "-ice_name", os.environ.get("STREAM_NAME", "Signage"),
            "-ice_description", "Spotify signage stream",
            "-f", "mp3", "icecast://source:%s@%s:%s%s" % (pw, host, port, mount),
        ]
        self.proc = None
        self.started = 0.0
        self.next_try = 0.0
        self.backoff = BACKOFF_MIN
        self.buf = bytearray()
        self.blocked_since = None

    def _spawn(self):
        try:
            self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE)
        except OSError as e:
            log("cannot start ffmpeg: %s" % e)
            self.proc = None
            self._schedule_retry()
            return
        os.set_blocking(self.proc.stdin.fileno(), False)
        self.started = time.monotonic()
        self.buf = bytearray()
        self.blocked_since = None
        log("ffmpeg started (pid %d)" % self.proc.pid)

    def _schedule_retry(self):
        self.next_try = time.monotonic() + self.backoff
        self.backoff = min(BACKOFF_MAX, self.backoff * 2)

    def _drop(self, why):
        p, self.proc = self.proc, None
        if p is not None:
            log("ffmpeg dropped (%s); reconnecting" % why)
            try:
                p.stdin.close()
            except Exception:
                pass
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=2)
            except Exception:
                pass
            if time.monotonic() - self.started >= HEALTHY_AFTER:
                self.backoff = BACKOFF_MIN
        self.buf = bytearray()
        self.blocked_since = None
        self._schedule_retry()

    def write(self, data):
        """Hand `data` to ffmpeg if it is up; otherwise discard it (the stream is live, not queued)."""
        now = time.monotonic()
        if self.proc is None:
            if now >= self.next_try:
                self._spawn()
            if self.proc is None:
                return
        if self.proc.poll() is not None:
            return self._drop("exited with %s" % self.proc.returncode)
        self.buf += data
        fd = self.proc.stdin.fileno()
        while self.buf:
            try:
                n = os.write(fd, self.buf)
            except BlockingIOError:
                break
            except (BrokenPipeError, OSError):
                return self._drop("pipe closed")
            del self.buf[:n]
        if self.buf:
            if self.blocked_since is None:
                self.blocked_since = now
            if now - self.blocked_since > STALL_SECS or len(self.buf) > STALL_SECS * BPS:
                return self._drop("stalled %.0fs" % (now - self.blocked_since))
        else:
            self.blocked_since = None

    def close(self):
        p, self.proc = self.proc, None
        if p is not None:
            try:
                p.stdin.close()
            except Exception:
                pass
            try:
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


def main():
    stdin_fd = sys.stdin.buffer.fileno()
    enc = Encoder()
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))

    os.set_blocking(stdin_fd, False)

    start = time.monotonic()
    emitted = 0
    pending = b""
    started = time.time()
    last_audio = 0.0        # wall-clock time real PCM last arrived from librespot (0 = none yet)
    next_stats = 0.0

    try:
        while True:
            now = time.monotonic()
            target = int((now - start) * BPS)
            target -= target % FRAME  # align to frame boundary
            need = target - emitted

            if need > 0:
                # Top up `pending` without blocking, then drain up to `need`.
                while len(pending) < need:
                    r, _, _ = select.select([stdin_fd], [], [], 0)
                    if not r:
                        break
                    chunk = os.read(stdin_fd, max(need - len(pending), 65536))
                    if chunk == b"":
                        # EOF: librespot is gone. Flush what we owe, then exit so systemd restarts everything.
                        if pending:
                            enc.write((pending + b"\x00" * (need - len(pending)))[:need])
                        return
                    pending += chunk
                    last_audio = time.time()

                if len(pending) >= need:
                    out = pending[:need]
                    pending = pending[need:]
                else:
                    # underrun: pad the shortfall with silence, frame-aligned
                    out = pending + b"\x00" * (need - len(pending))
                    pending = b""

                enc.write(out)
                emitted += need

            if now >= next_stats:
                write_stats(enc, last_audio, started)
                next_stats = now + 1.0

            time.sleep(TICK)
    finally:
        enc.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
