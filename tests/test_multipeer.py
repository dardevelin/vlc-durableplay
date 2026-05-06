"""Multi-peer E2E: host + 2 peers, all sync to identical authoritative positions.

Run:
    .venv/bin/python -m tests.test_multipeer
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
from pathlib import Path

from durableplay.crypto import derive_key, salted_fingerprint
from durableplay.fingerprint import fingerprint_file
from durableplay.nostr import NostrRoom, gen_keypair
from durableplay.protocol import Hello, Track, to_json_dict
from durableplay.relays import DEFAULT_POOL, pick_primary
from durableplay.roomname import generate_room_name, room_name_to_tag
from durableplay.sync import Host, Peer
from tests.test_e2e import FakePlayer


async def _noop(_msg):
    return


async def make_peer(relays, room_tag, room_key, host_pubkey, label):
    sk, pk = gen_keypair()
    room = NostrRoom(relays, room_tag, sk, room_key, on_message=_noop)
    await room.connect()
    peer = Peer(room=room, host_pubkey=host_pubkey)
    track_task = asyncio.create_task(peer.wait_for_track(timeout_s=20))
    return room, peer, track_task, sk, pk, label


async def run() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("websockets").setLevel(logging.WARNING)
    log = logging.getLogger("multipeer")

    tmp = Path(tempfile.mkdtemp())
    media = tmp / "movie.mkv"
    media.write_bytes(b"X" * 200_000)

    room_name = generate_room_name()
    password = "multi-pw"
    room_tag = room_name_to_tag(room_name)
    room_key = derive_key(room_name, password)
    sfp = salted_fingerprint(fingerprint_file(media), room_key)
    relays = pick_primary(room_name, DEFAULT_POOL)
    log.info("room=%s primary=%s", room_name, relays[0])

    # Host
    sk_h, pk_h = gen_keypair()
    host_player = FakePlayer(start_paused=True)
    host_room = NostrRoom(relays, room_tag, sk_h, room_key, on_message=_noop)
    await host_room.connect()
    host = Host(room=host_room, player=host_player, salted_fp=sfp)
    await host.start()

    # 2 peers
    peer_a_room, peer_a, ta, sk_a, pk_a, _ = await make_peer(
        relays, room_tag, room_key, pk_h, "A"
    )
    peer_b_room, peer_b, tb, sk_b, pk_b, _ = await make_peer(
        relays, room_tag, room_key, pk_h, "B"
    )
    await asyncio.sleep(0.5)
    await host_room.publish(to_json_dict(Track(salted_fp=sfp)))

    sfp_a = await ta
    sfp_b = await tb
    assert sfp_a == sfp == sfp_b
    log.info("✓ both peers received the same TRACK fingerprint")

    player_a = FakePlayer(start_paused=True)
    player_b = FakePlayer(start_paused=True)
    peer_a.attach_player(player_a)
    peer_b.attach_player(player_b)
    await peer_a_room.publish(to_json_dict(Hello(pubkey=peer_a_room.pubkey)))
    await peer_b_room.publish(to_json_dict(Hello(pubkey=peer_b_room.pubkey)))

    # Let RTT samples accumulate
    await asyncio.sleep(6.0)

    # Host: play
    await host.cmd_play()
    await asyncio.sleep(4.0)
    for label, p in (("host", host_player), ("A", player_a), ("B", player_b)):
        assert any(op == "play" for op, _ in p.events), f"{label} never played: {p.events}"
    log.info("✓ host + 2 peers all played")

    # Host: seek to 90s
    await host.cmd_seek(90_000, paused=False)
    await asyncio.sleep(4.0)
    for label, p in (("host", host_player), ("A", player_a), ("B", player_b)):
        assert any(op == "set_time" and pos >= 90_000 for op, pos in p.events), \
            f"{label} never seeked: {p.events}"
    log.info("✓ host + 2 peers all seeked to >=90000ms")

    # Peer A: pause request — must propagate to host AND peer B
    await peer_a.request("pause")
    await asyncio.sleep(4.0)

    # Pull each player's last set_time after the pause to verify they all
    # snapped to the same authoritative position.
    def last_settime_after_pause(player):
        seen_pause = False
        last_st = None
        for op, pos in player.events:
            if op == "pause":
                seen_pause = True
            elif op == "set_time" and seen_pause:
                last_st = pos
        return last_st

    pos_h = last_settime_after_pause(host_player)
    pos_a = last_settime_after_pause(player_a)
    pos_b = last_settime_after_pause(player_b)

    assert pos_h is not None, f"host never set_time after pause: {host_player.events}"
    assert pos_a is not None, f"peer A never set_time after pause: {player_a.events}"
    assert pos_b is not None, f"peer B never set_time after pause: {player_b.events}"
    # All three should be identical — pause uses authoritative timeline.
    assert pos_h == pos_a == pos_b, f"diverged: host={pos_h} A={pos_a} B={pos_b}"
    log.info("✓ all three landed on identical authoritative position %dms after pause", pos_h)

    await host.stop()
    await peer_a.stop()
    await peer_b.stop()
    await host_room.close()
    await peer_a_room.close()
    await peer_b_room.close()

    print()
    print("=" * 60)
    print("MULTIPEER E2E PASSED")
    print("=" * 60)
    print(f"host events:   {host_player.events}")
    print(f"peer A events: {player_a.events}")
    print(f"peer B events: {player_b.events}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
