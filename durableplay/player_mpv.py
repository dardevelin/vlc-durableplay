"""mpv-based Player backend.

Spawns mpv as a subprocess with `--input-ipc-server=<socket>`. mpv opens
its own native window with full chrome (scrubber, buttons, fullscreen).
Our process talks to it over a Unix-domain socket using mpv's JSON IPC,
observing `pause` and `time-pos` so user-driven control inside mpv flows
back to us as `user_events` for the sync engine.

Same public surface as `LibVLCPlayer`, so `sync.py` doesn't care which
backend it got.

Requires `mpv` on $PATH (`brew install mpv`, `apt install mpv`, etc.).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)


SUPPRESS_WINDOW_S = 0.6
USER_SEEK_THRESHOLD_MS = 1500


class UserEvent:
    PAUSE = "pause"
    PLAY = "play"
    SEEK = "seek"


class MpvPlayer:
    def __init__(self, path: Path, loop: asyncio.AbstractEventLoop | None = None):
        if shutil.which("mpv") is None:
            raise RuntimeError("mpv not found on $PATH (try `brew install mpv`)")
        if not path.exists():
            raise FileNotFoundError(path)

        self._loop = loop or asyncio.get_event_loop()
        self._user_events: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
        self._suppress_until = 0.0
        self._expected_position_fn = None

        # Cached observed properties (kept in sync by the reader thread).
        self._cached_paused = True
        self._cached_time_ms = 0
        self._cached_length_ms = 0

        # Per-request response correlation.
        self._req_lock = threading.Lock()
        self._next_request_id = 1
        self._pending: dict[int, threading.Event] = {}
        self._responses: dict[int, dict] = {}

        # Spawn mpv with an IPC socket. --idle=yes + --keep-open=always keep
        # mpv alive after playback ends so we still receive events.
        self._socket_path = os.path.join(
            tempfile.gettempdir(), f"durableplay-mpv-{os.getpid()}-{int(time.time())}.sock"
        )
        try:
            os.unlink(self._socket_path)
        except FileNotFoundError:
            pass

        cmd = [
            "mpv",
            f"--input-ipc-server={self._socket_path}",
            "--idle=yes",
            "--force-window=yes",
            "--keep-open=always",
            "--pause",
            "--osc=yes",  # on-screen controller (scrubber + buttons)
            "--title=durableplay",
            str(path),
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        self._sock = self._connect_socket(timeout_s=5.0)
        self._reader_thread = threading.Thread(
            target=self._reader_loop, daemon=True, name="mpv-reader"
        )
        self._reader_thread.start()

        # Subscribe to the properties we care about.
        self._send_no_wait({"command": ["observe_property", 1, "pause"]})
        self._send_no_wait({"command": ["observe_property", 2, "time-pos"]})
        self._send_no_wait({"command": ["observe_property", 3, "duration"]})

    # --- public API (matches LibVLCPlayer) ---------------------------------

    def play(self) -> None:
        self._suppress()
        self._send_no_wait({"command": ["set_property", "pause", False]})

    def pause(self) -> None:
        self._suppress()
        self._send_no_wait({"command": ["set_property", "pause", True]})

    def set_time(self, ms: int) -> None:
        self._suppress()
        self._send_no_wait(
            {"command": ["seek", max(0, int(ms)) / 1000.0, "absolute", "exact"]}
        )

    def get_time(self) -> int:
        return int(self._cached_time_ms)

    def is_paused(self) -> bool:
        return bool(self._cached_paused)

    def get_length(self) -> int:
        return int(self._cached_length_ms)

    def set_expected_position_fn(self, fn) -> None:
        self._expected_position_fn = fn

    @property
    def user_events(self) -> "asyncio.Queue[tuple[str, int]]":
        return self._user_events

    def release(self) -> None:
        try:
            self._send_no_wait({"command": ["quit"]})
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=2)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        try:
            os.unlink(self._socket_path)
        except FileNotFoundError:
            pass

    # mpv-specific niceties: aspect/fit are local viewer preferences, same as
    # libVLC backend. mpv's own UI also provides these in its menu.
    def set_video_fit(self) -> None:
        self._send_no_wait({"command": ["set_property", "video-unscaled", False]})
        self._send_no_wait({"command": ["set_property", "video-zoom", 0]})

    def set_video_fill(self, win_w: int, win_h: int) -> None:
        # mpv crops via panscan: 1.0 = fully fill, no letterboxing.
        self._send_no_wait({"command": ["set_property", "panscan", 1.0]})

    # --- internals ---------------------------------------------------------

    def _connect_socket(self, timeout_s: float) -> socket.socket:
        deadline = time.monotonic() + timeout_s
        last_err = None
        while time.monotonic() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(self._socket_path)
                return s
            except (FileNotFoundError, ConnectionRefusedError) as e:
                last_err = e
                time.sleep(0.05)
        raise RuntimeError(f"mpv ipc socket never appeared: {last_err}")

    def _suppress(self) -> None:
        self._suppress_until = time.monotonic() + SUPPRESS_WINDOW_S

    def _is_suppressed(self) -> bool:
        return time.monotonic() < self._suppress_until

    def _send_no_wait(self, command: dict) -> None:
        """Fire-and-forget. Adds a request_id but doesn't wait for the reply."""
        with self._req_lock:
            rid = self._next_request_id
            self._next_request_id += 1
        command = dict(command)
        command["request_id"] = rid
        line = (json.dumps(command) + "\n").encode()
        try:
            self._sock.sendall(line)
        except Exception as e:
            log.warning("mpv send failed: %s", e)

    def _reader_loop(self) -> None:
        buf = b""
        while True:
            try:
                chunk = self._sock.recv(4096)
            except Exception:
                return
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                self._handle_ipc_msg(msg)

    def _handle_ipc_msg(self, msg: dict) -> None:
        # Property change events come as {"event":"property-change","name":...,"data":...}
        ev = msg.get("event")
        if ev == "property-change":
            self._handle_property(msg.get("name"), msg.get("data"))
            return
        if ev == "seek":
            # mpv emits a "seek" event when a seek begins. We use the next
            # time-pos property change to decide whether it was user or us.
            return
        # Command responses we don't track here (we use _send_no_wait).

    def _handle_property(self, name: str, value) -> None:
        if name == "pause":
            new_paused = bool(value) if value is not None else True
            old_paused = self._cached_paused
            self._cached_paused = new_paused
            if self._is_suppressed():
                return
            if new_paused != old_paused:
                event = UserEvent.PAUSE if new_paused else UserEvent.PLAY
                self._loop.call_soon_threadsafe(
                    self._user_events.put_nowait, (event, self._cached_time_ms)
                )
        elif name == "time-pos":
            new_ms = int(float(value) * 1000) if value is not None else 0
            old_ms = self._cached_time_ms
            self._cached_time_ms = new_ms
            if self._is_suppressed() or self._expected_position_fn is None:
                return
            try:
                expected = int(self._expected_position_fn())
            except Exception:
                return
            if abs(new_ms - expected) > USER_SEEK_THRESHOLD_MS:
                # Looks like a user seek (jumped, not a natural increment).
                self._loop.call_soon_threadsafe(
                    self._user_events.put_nowait, (UserEvent.SEEK, new_ms)
                )
        elif name == "duration":
            self._cached_length_ms = int(float(value) * 1000) if value is not None else 0
