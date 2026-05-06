"""Embedded relay pool + deterministic per-room primary selection.

Both host and joiners hash the room name to pick the same primary out
of a shared ranked list — no out-of-band coordination needed. Different
rooms hash to different primaries, naturally spreading load across the
pool. Fallback ordering is also deterministic: primary, then primary+1,
primary+2, ... wrapping the list.
"""

from __future__ import annotations

import hashlib

# Free public Nostr relays that accept unauthenticated low-volume writes.
# Avoid restricted/paid relays (e.g. nostr.wine requires signup) — they
# accept connections but reject EVENTs. Order is not significant; per-room
# primary is chosen by `pick_primary`.
DEFAULT_POOL = [
    "wss://nos.lol",
    "wss://relay.damus.io",
    "wss://relay.primal.net",
    "wss://nostr-pub.wellorder.net",
    "wss://offchain.pub",
]


def pick_primary(room_name: str, pool: list[str] | None = None) -> list[str]:
    """Return relays ordered with this room's deterministic primary first.

    Joiners using the same room name and the same pool will pick the same
    primary, so they all subscribe to the same place for clock sync. The
    rest of the list is the fallback chain in deterministic order.
    """
    p = pool or DEFAULT_POOL
    if not p:
        raise ValueError("relay pool is empty")
    digest = hashlib.sha256(room_name.strip().lower().encode()).digest()
    idx = int.from_bytes(digest[:4], "big") % len(p)
    return p[idx:] + p[:idx]
