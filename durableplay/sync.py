"""Sync engine: host and peer roles.

Host owns the authoritative timeline:
    {paused, anchor_position_ms, anchor_host_time_ms}
Peers receive scheduled commands and keep their player aligned via
periodic position reports + soft drift correction.

Drift regimes (ms):
  < 150        ignore
  150 - 1000   nudge with set_time
  >= 1000 sustained over 3 samples   log "out of sync" and stop nudging
                                     (could be a different file)
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field

from .clock import (
    PeerOffset,
    PeerRtt,
    now_ms,
    room_buffer_ms,
)
from .nostr import IncomingMessage, NostrRoom
from .player import sleep_until_local
from .protocol import (
    DRIFT_IGNORE_MS,
    DRIFT_NUDGE_MS,
    DRIFT_SUSTAINED_SAMPLES,
    KIND_HELLO,
    KIND_PAUSE,
    KIND_PING,
    KIND_PLAY,
    KIND_PONG,
    KIND_REPORT,
    KIND_REQUEST,
    KIND_SEEK,
    KIND_TRACK,
    PING_INTERVAL_S,
    REPORT_INTERVAL_S,
    Hello,
    Pause,
    Ping,
    Play,
    Pong,
    Report,
    Request,
    Seek,
    Track,
    to_json_dict,
)

log = logging.getLogger(__name__)


@dataclass
class Timeline:
    """Authoritative playback state — host's view of where the room is."""

    paused: bool = True
    anchor_position_ms: int = 0
    anchor_host_time_ms: int = 0

    def expected_position_ms(self, host_time_ms: int) -> int:
        if self.paused:
            return self.anchor_position_ms
        return self.anchor_position_ms + (host_time_ms - self.anchor_host_time_ms)

    def play_at(self, position_ms: int, host_time_ms: int) -> None:
        self.paused = False
        self.anchor_position_ms = position_ms
        self.anchor_host_time_ms = host_time_ms

    def pause_at(self, position_ms: int, host_time_ms: int) -> None:
        self.paused = True
        self.anchor_position_ms = position_ms
        self.anchor_host_time_ms = host_time_ms


# ---------------------------------------------------------------------------
# Host
# ---------------------------------------------------------------------------


@dataclass
class HostPeerState:
    rtt: PeerRtt = field(default_factory=PeerRtt)
    last_report_drift_ms: int = 0
    sustained_drift_samples: int = 0
    last_seen_ms: int = field(default_factory=now_ms)


class Host:
    def __init__(self, room: NostrRoom, player, salted_fp: str):
        self.room = room
        self.player = player
        self.salted_fp = salted_fp
        self.timeline = Timeline()
        self.peers: dict[str, HostPeerState] = defaultdict(HostPeerState)
        self._tasks: list[asyncio.Task] = []
        # Host also runs as a participant: it has its own offset (always 0)
        # and obeys the same scheduled commands.
        self._self_offset = PeerOffset()

    async def start(self) -> None:
        self.room.on_message = self._on_message  # type: ignore[assignment]
        # Tell the player how to compute "expected" position so it can
        # tell user-seeks apart from natural playback.
        if hasattr(self.player, "set_expected_position_fn"):
            self.player.set_expected_position_fn(
                lambda: self.timeline.expected_position_ms(now_ms())
            )
        self._tasks.append(asyncio.create_task(self._ping_loop()))
        self._tasks.append(asyncio.create_task(self._self_report_loop()))
        self._tasks.append(asyncio.create_task(self._ui_loop()))
        log.info("host started; pubkey=%s", self.room.pubkey)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()

    # --- public command API (called by the host's CLI) ---

    async def cmd_play(self) -> None:
        # Use the host's player position so any local scrubber drag while
        # paused is honored. (Peer drift defense lives in _handle_request,
        # which is what *peers'* requests come through.)
        await self._schedule_play(self.player.get_time())

    async def cmd_pause(self) -> None:
        await self._schedule_pause(self.player.get_time())

    async def cmd_seek(self, position_ms: int, paused: bool | None = None) -> None:
        if paused is None:
            paused = self.timeline.paused
        await self._schedule_seek(position_ms, paused)

    # --- scheduling ---

    def _buffer_ms(self) -> int:
        return room_buffer_ms({pk: s.rtt for pk, s in self.peers.items()})

    async def _schedule_play(self, position_ms: int) -> None:
        execute_at = now_ms() + self._buffer_ms()
        self.timeline.play_at(position_ms, execute_at)
        msg = Play(execute_at_ms=execute_at, media_position_ms=position_ms)
        await self.room.publish(to_json_dict(msg))
        asyncio.create_task(self._apply_play_locally(execute_at, position_ms))

    async def _schedule_pause(self, position_ms: int) -> None:
        execute_at = now_ms() + self._buffer_ms()
        self.timeline.pause_at(position_ms, execute_at)
        msg = Pause(execute_at_ms=execute_at, media_position_ms=position_ms)
        await self.room.publish(to_json_dict(msg))
        asyncio.create_task(self._apply_pause_locally(execute_at, position_ms))

    async def _schedule_seek(self, position_ms: int, paused: bool) -> None:
        execute_at = now_ms() + self._buffer_ms()
        if paused:
            self.timeline.pause_at(position_ms, execute_at)
        else:
            self.timeline.play_at(position_ms, execute_at)
        msg = Seek(execute_at_ms=execute_at, media_position_ms=position_ms, paused=paused)
        await self.room.publish(to_json_dict(msg))
        asyncio.create_task(self._apply_seek_locally(execute_at, position_ms, paused))

    async def _apply_play_locally(self, execute_at_ms: int, position_ms: int) -> None:
        await sleep_until_local(execute_at_ms, now_ms)
        self.player.set_time(position_ms)
        self.player.play()

    async def _apply_pause_locally(self, execute_at_ms: int, position_ms: int) -> None:
        await sleep_until_local(execute_at_ms, now_ms)
        self.player.pause()
        self.player.set_time(position_ms)

    async def _apply_seek_locally(self, execute_at_ms: int, position_ms: int, paused: bool) -> None:
        await sleep_until_local(execute_at_ms, now_ms)
        self.player.set_time(position_ms)
        if paused:
            self.player.pause()
        else:
            self.player.play()

    # --- event loop ---

    async def _ping_loop(self) -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            ping = Ping(host_time_ms=now_ms())
            await self.room.publish(to_json_dict(ping))

    async def _ui_loop(self) -> None:
        """Drain VLC user-driven events (pause/play/seek in the VLC window)
        and turn them into authoritative scheduled commands."""
        q = getattr(self.player, "user_events", None)
        if q is None:
            return
        while True:
            event, position_ms = await q.get()
            if event == "pause":
                await self._schedule_pause(self.timeline.expected_position_ms(now_ms()))
            elif event == "play":
                await self._schedule_play(self.timeline.expected_position_ms(now_ms()))
            elif event == "seek":
                await self._schedule_seek(position_ms, self.timeline.paused)

    async def _self_report_loop(self) -> None:
        while True:
            await asyncio.sleep(REPORT_INTERVAL_S)
            # Host only logs its own deviation; doesn't auto-correct itself
            # since the host *is* the timeline.
            expected = self.timeline.expected_position_ms(now_ms())
            actual = self.player.get_time()
            drift = actual - expected
            if abs(drift) > DRIFT_NUDGE_MS:
                log.debug("host self-drift %dms (expected=%d actual=%d)", drift, expected, actual)

    async def _on_message(self, msg: IncomingMessage) -> None:
        kind = msg.payload.get("kind")
        if kind == KIND_PONG:
            self._handle_pong(msg)
        elif kind == KIND_REPORT:
            self._handle_report(msg)
        elif kind == KIND_REQUEST:
            await self._handle_request(msg)
        elif kind == KIND_HELLO:
            log.info("peer joined: %s", msg.sender_pubkey[:12])
            # Tell late joiners which file to load, then ping for an RTT sample.
            await self.room.publish(to_json_dict(Track(salted_fp=self.salted_fp)))
            await self.room.publish(to_json_dict(Ping(host_time_ms=now_ms())))

    def _handle_pong(self, msg: IncomingMessage) -> None:
        p = msg.payload
        # Host knows the original send time = p["host_time_ms"]; total RTT =
        # now - send. We subtract client processing time (replied - received)
        # to tighten the estimate.
        rtt = (now_ms() - p["host_time_ms"]) - (p["client_replied_ms"] - p["client_received_ms"])
        rtt = max(0, rtt)
        self.peers[msg.sender_pubkey].rtt.record(rtt)
        self.peers[msg.sender_pubkey].last_seen_ms = now_ms()
        log.debug("peer %s rtt=%dms", msg.sender_pubkey[:12], rtt)

    def _handle_report(self, msg: IncomingMessage) -> None:
        p = msg.payload
        expected = self.timeline.expected_position_ms(p["host_time_ms"])
        drift = p["media_position_ms"] - expected
        state = self.peers[msg.sender_pubkey]
        state.last_report_drift_ms = drift
        state.last_seen_ms = now_ms()
        if abs(drift) >= DRIFT_NUDGE_MS:
            state.sustained_drift_samples += 1
        else:
            state.sustained_drift_samples = 0
        if state.sustained_drift_samples >= DRIFT_SUSTAINED_SAMPLES:
            log.warning(
                "peer %s sustained drift %dms — possibly different file",
                msg.sender_pubkey[:12],
                drift,
            )

    async def _handle_request(self, msg: IncomingMessage) -> None:
        p = msg.payload
        action = p.get("action")
        if action == "play":
            # Caller's position is irrelevant — host knows where playback is.
            await self._schedule_play(self.timeline.expected_position_ms(now_ms()))
        elif action == "pause":
            # Pause is a sync barrier: snap everyone to the authoritative position,
            # not whatever the requester's possibly-drifted player reported.
            await self._schedule_pause(self.timeline.expected_position_ms(now_ms()))
        elif action == "seek":
            position = int(p.get("media_position_ms", 0))
            await self._schedule_seek(position, self.timeline.paused)


# ---------------------------------------------------------------------------
# Peer
# ---------------------------------------------------------------------------


class Peer:
    def __init__(self, room: NostrRoom, host_pubkey: str):
        self.room = room
        self.player = None
        self.host_pubkey = host_pubkey
        self.offset = PeerOffset()
        self._tasks: list[asyncio.Task] = []
        self._sustained_drift = 0
        self._track_event: asyncio.Event = asyncio.Event()
        self.salted_fp: str | None = None
        # Mirror of the host's timeline at the most recent applied command.
        self._tl_anchor_pos: int = 0
        self._tl_anchor_host_time: int | None = None
        self._tl_paused: bool = True

    async def wait_for_track(self, timeout_s: float = 30.0) -> str:
        """Wire up the message handler, send HELLO, wait for the host's TRACK.

        Returns the salted fingerprint the host announced. Caller resolves
        the local file and constructs a Player, then calls run().
        """
        self.room.on_message = self._on_message  # type: ignore[assignment]
        await self.room.publish(to_json_dict(Hello(pubkey=self.room.pubkey)))
        await asyncio.wait_for(self._track_event.wait(), timeout=timeout_s)
        assert self.salted_fp is not None
        return self.salted_fp

    def attach_player(self, player) -> None:
        self.player = player
        if hasattr(player, "set_expected_position_fn"):
            # Peer doesn't own the timeline — track our offset-adjusted view of it.
            # We don't have a Timeline of our own, so reuse the last anchor we saw.
            player.set_expected_position_fn(self._expected_local_position_ms)
        self._tasks.append(asyncio.create_task(self._report_loop()))
        self._tasks.append(asyncio.create_task(self._ui_loop()))
        log.info("peer ready; pubkey=%s host=%s", self.room.pubkey[:12], self.host_pubkey[:12])

    def _expected_local_position_ms(self) -> int:
        """Best-effort: where playback *should* be right now.

        We don't keep a full Timeline mirror; instead, when applying remote
        commands we record (anchor_pos, anchor_host_time, paused). If we
        haven't yet seen one, fall back to the player's own clock so the
        seek-detector sees no apparent drift.
        """
        if self._tl_anchor_host_time is None:
            return self.player.get_time() if self.player else 0
        if self._tl_paused:
            return self._tl_anchor_pos
        host_now = self.offset.host_time()
        return self._tl_anchor_pos + (host_now - self._tl_anchor_host_time)

    async def _ui_loop(self) -> None:
        """Drain VLC user-driven events and emit REQUESTs to the host."""
        q = getattr(self.player, "user_events", None)
        if q is None:
            return
        while True:
            event, position_ms = await q.get()
            if event == "pause":
                await self.request("pause")
            elif event == "play":
                await self.request("play")
            elif event == "seek":
                await self.request("seek", position_ms)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()

    async def request(self, action: str, position_ms: int | None = None) -> None:
        if position_ms is None:
            position_ms = self.player.get_time()
        await self.room.publish(to_json_dict(Request(action=action, media_position_ms=position_ms)))

    async def _report_loop(self) -> None:
        while True:
            await asyncio.sleep(REPORT_INTERVAL_S)
            host_time = self.offset.host_time()
            await self.room.publish(
                to_json_dict(
                    Report(
                        host_time_ms=host_time,
                        media_position_ms=self.player.get_time(),
                        paused=self.player.is_paused(),
                    )
                )
            )

    async def _on_message(self, msg: IncomingMessage) -> None:
        # Honor only events signed by the host (NIP-01 sig already verified
        # by NostrRoom; we additionally check pubkey).
        if msg.sender_pubkey != self.host_pubkey:
            log.debug("peer dropping non-host event from %s", msg.sender_pubkey[:12])
            return
        kind = msg.payload.get("kind")
        log.debug("peer received %s from host", kind)
        if kind == KIND_TRACK:
            self.salted_fp = msg.payload.get("salted_fp")
            self._track_event.set()
            return
        # Player-dependent kinds — drop until the player is attached.
        if self.player is None:
            return
        if kind == KIND_PING:
            await self._handle_ping(msg)
        elif kind == KIND_PLAY:
            asyncio.create_task(self._apply_play(msg.payload))
        elif kind == KIND_PAUSE:
            asyncio.create_task(self._apply_pause(msg.payload))
        elif kind == KIND_SEEK:
            asyncio.create_task(self._apply_seek(msg.payload))

    async def _handle_ping(self, msg: IncomingMessage) -> None:
        p = msg.payload
        received = msg.received_ms
        replied = now_ms()
        # Use this exchange to update our own offset estimate.
        self.offset.record(p["host_time_ms"], received, replied)
        await self.room.publish(
            to_json_dict(
                Pong(
                    host_time_ms=p["host_time_ms"],
                    client_received_ms=received,
                    client_replied_ms=replied,
                )
            )
        )

    async def _apply_play(self, payload: dict) -> None:
        local = self.offset.local_time_for(payload["execute_at_ms"])
        await sleep_until_local(local, now_ms)
        self.player.set_time(payload["media_position_ms"])
        self.player.play()
        self._tl_anchor_pos = payload["media_position_ms"]
        self._tl_anchor_host_time = payload["execute_at_ms"]
        self._tl_paused = False
        self._check_drift(payload["media_position_ms"])

    async def _apply_pause(self, payload: dict) -> None:
        local = self.offset.local_time_for(payload["execute_at_ms"])
        await sleep_until_local(local, now_ms)
        self.player.pause()
        self.player.set_time(payload["media_position_ms"])
        self._tl_anchor_pos = payload["media_position_ms"]
        self._tl_anchor_host_time = payload["execute_at_ms"]
        self._tl_paused = True

    async def _apply_seek(self, payload: dict) -> None:
        local = self.offset.local_time_for(payload["execute_at_ms"])
        await sleep_until_local(local, now_ms)
        self.player.set_time(payload["media_position_ms"])
        if payload["paused"]:
            self.player.pause()
        else:
            self.player.play()
        self._tl_anchor_pos = payload["media_position_ms"]
        self._tl_anchor_host_time = payload["execute_at_ms"]
        self._tl_paused = bool(payload["paused"])

    def _check_drift(self, expected_ms: int) -> None:
        # Detect-only during playback: a twitchy set_time every 2s is worse
        # than a few hundred ms of drift no one notices. Pause/seek/play
        # are the natural sync barriers — they each carry an authoritative
        # position and apply set_time there.
        actual = self.player.get_time()
        drift = actual - expected_ms
        if abs(drift) <= DRIFT_IGNORE_MS:
            self._sustained_drift = 0
            return
        self._sustained_drift += 1
        if self._sustained_drift >= DRIFT_SUSTAINED_SAMPLES:
            log.warning("out of sync by %dms — will resync at next pause/seek", drift)
