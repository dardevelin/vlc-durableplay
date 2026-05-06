"""End-to-end test: two clients on a public Nostr relay.

Skips VLC by injecting a FakePlayer. Exercises the full network +
protocol path: connect, encrypt, sign, fan-out, decrypt, verify,
schedule, drift-correct.

Run:
    .venv/bin/python -m tests.test_e2e
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

from durableplay.crypto import derive_key, salted_fingerprint
from durableplay.fingerprint import fingerprint_file
from durableplay.nostr import NostrRoom, gen_keypair
from durableplay.protocol import KIND_TRACK, Hello, to_json_dict
from durableplay.roomname import generate_room_name, room_name_to_tag
from durableplay.sync import Host, Peer

RELAY = "wss://nos.lol"


class FakePlayer:
    """Stand-in for VLC. Records every command + simulates a clock."""

    def __init__(self, start_paused: bool = True):
        import asyncio as _aio
        self._paused = start_paused
        self._anchor_pos = 0
        self._anchor_real = time.time()
        self.events: list[tuple[str, int]] = []  # (op, position_ms_at_event)
        self.user_events: _aio.Queue[tuple[str, int]] = _aio.Queue()

    def _now_pos(self) -> int:
        if self._paused:
            return self._anchor_pos
        return self._anchor_pos + int((time.time() - self._anchor_real) * 1000)

    def play(self):
        if self._paused:
            self._anchor_real = time.time()
            self._paused = False
        self.events.append(("play", self._now_pos()))

    def pause(self):
        if not self._paused:
            self._anchor_pos = self._now_pos()
            self._paused = True
        self.events.append(("pause", self._now_pos()))

    def set_time(self, ms: int):
        self._anchor_pos = max(0, int(ms))
        self._anchor_real = time.time()
        self.events.append(("set_time", self._anchor_pos))

    def get_time(self) -> int:
        return self._now_pos()

    def is_paused(self) -> bool:
        return self._paused

    def get_length(self) -> int:
        return 0

    def set_expected_position_fn(self, fn) -> None:
        pass

    def release(self):
        pass


async def run() -> int:
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)
    log = logging.getLogger("e2e")

    # Set up a tiny "media" file so we have a real fingerprint to ship.
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    media = tmp / "movie.mkv"
    media.write_bytes(b"X" * 200_000)

    room_name = generate_room_name()
    password = "e2e-secret"
    room_tag = room_name_to_tag(room_name)
    room_key = derive_key(room_name, password)
    raw_fp = fingerprint_file(media)
    sfp = salted_fingerprint(raw_fp, room_key)

    log.info("room=%s tag=%s", room_name, room_tag)

    # --- HOST ---
    sk_h, pk_h = gen_keypair()
    host_player = FakePlayer(start_paused=True)
    host_room = NostrRoom([RELAY], room_tag, sk_h, room_key, on_message=_noop)
    await host_room.connect()
    host = Host(room=host_room, player=host_player, salted_fp=sfp)
    await host.start()

    # --- PEER ---
    sk_p, pk_p = gen_keypair()
    peer_room = NostrRoom([RELAY], room_tag, sk_p, room_key, on_message=_noop)
    await peer_room.connect()
    peer = Peer(room=peer_room, host_pubkey=pk_h)
    peer_task = asyncio.create_task(peer.wait_for_track(timeout_s=20))

    # Host announces TRACK; peer should receive it.
    await asyncio.sleep(0.5)  # let subscriptions settle
    from durableplay.protocol import Track
    await host_room.publish(to_json_dict(Track(salted_fp=sfp)))

    received_sfp = await peer_task
    assert received_sfp == sfp, f"peer got {received_sfp}, expected {sfp}"
    log.info("✓ peer received TRACK and salted_fp matches")

    # Peer attaches its own fake player and joins formally
    peer_player = FakePlayer(start_paused=True)
    peer.attach_player(peer_player)
    await peer_room.publish(to_json_dict(Hello(pubkey=peer_room.pubkey)))

    # Give the host a moment to PING the peer and accumulate an RTT sample
    await asyncio.sleep(2.0)
    rtt_samples = host.peers.get(pk_p)
    if rtt_samples and rtt_samples.rtt.rtts:
        log.info("✓ host has %d RTT samples for peer (median=%dms)",
                 len(rtt_samples.rtt.rtts), rtt_samples.rtt.p95())
    else:
        log.warning("⚠ no RTT samples yet (may take longer; ping interval is 5s)")

    # --- HOST issues PLAY ---
    log.info("host: cmd_play")
    await host.cmd_play()
    # Wait for the scheduled execution + a bit for the peer to apply
    await asyncio.sleep(4.0)
    assert any(op == "play" for op, _ in host_player.events), f"host never played: {host_player.events}"
    assert any(op == "play" for op, _ in peer_player.events), f"peer never played: {peer_player.events}"
    log.info("✓ both host and peer received PLAY")

    # --- HOST issues SEEK ---
    log.info("host: cmd_seek(60000)")
    await host.cmd_seek(60000, paused=False)
    await asyncio.sleep(4.0)
    peer_seeks = [pos for op, pos in peer_player.events if op == "set_time" and pos >= 60000]
    assert peer_seeks, f"peer never seeked to 60000: {peer_player.events}"
    log.info("✓ peer applied SEEK to >=60000ms")

    # --- PEER requests PAUSE ---
    log.info("peer: request pause")
    await peer.request("pause", peer_player.get_time())
    await asyncio.sleep(4.0)
    assert any(op == "pause" for op, _ in host_player.events[-5:]), \
        f"host didn't honor peer's pause request: {host_player.events}"
    assert any(op == "pause" for op, _ in peer_player.events[-5:]), \
        f"peer never paused: {peer_player.events}"
    log.info("✓ peer's pause REQUEST → host scheduled → both peers paused")

    # --- Cleanup ---
    await host.stop()
    await peer.stop()
    await host_room.close()
    await peer_room.close()
    host_player.release()
    peer_player.release()

    print()
    print("=" * 60)
    print("E2E TEST PASSED")
    print("=" * 60)
    print(f"host events: {host_player.events}")
    print(f"peer events: {peer_player.events}")
    return 0


async def _noop(_msg):
    return


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
