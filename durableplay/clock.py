"""Clock offset estimation and adaptive scheduling buffer.

Peer side: tracks offset from the host's clock using PING/PONG round trips.
Median of recent samples for stability.

Host side: tracks RTT and jitter per connected peer. The room scheduling
buffer is sized off the worst recent RTT (not the median — using the
median would mean half the commands fire late).
"""

from __future__ import annotations

import statistics
import time
from collections import deque
from dataclasses import dataclass, field

from .protocol import (
    DEFAULT_BUFFER_CAP_MS,
    DEFAULT_BUFFER_FLOOR_MS,
    DEFAULT_JITTER_MULTIPLIER,
    RTT_WINDOW,
)


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class PeerOffset:
    """Peer-side: tracks our offset from the host's clock."""

    samples: deque = field(default_factory=lambda: deque(maxlen=RTT_WINDOW))

    def record(self, host_time_ms: int, client_sent_ms: int, client_received_ms: int) -> None:
        rtt = client_received_ms - client_sent_ms
        # offset = host_time_at_midpoint - our_clock_at_midpoint
        offset = host_time_ms - (client_sent_ms + rtt // 2)
        self.samples.append((offset, rtt))

    @property
    def offset_ms(self) -> int:
        if not self.samples:
            return 0
        return int(statistics.median(s[0] for s in self.samples))

    @property
    def rtt_ms(self) -> int:
        if not self.samples:
            return 0
        return int(statistics.median(s[1] for s in self.samples))

    def host_time(self) -> int:
        """Return our best estimate of the host's clock right now."""
        return now_ms() + self.offset_ms

    def local_time_for(self, host_time_ms: int) -> int:
        """Convert a host timestamp to our local clock."""
        return host_time_ms - self.offset_ms


@dataclass
class PeerRtt:
    """Host-side: rolling RTT samples for one connected peer."""

    rtts: deque = field(default_factory=lambda: deque(maxlen=RTT_WINDOW))

    def record(self, rtt_ms: int) -> None:
        self.rtts.append(max(0, rtt_ms))

    def p95(self) -> int:
        if not self.rtts:
            return 0
        sorted_rtts = sorted(self.rtts)
        # cheap p95 on a small window: pick index ceil(0.95*n)-1
        idx = max(0, int(0.95 * len(sorted_rtts)) - 1)
        return sorted_rtts[idx] if idx < len(sorted_rtts) else sorted_rtts[-1]

    def jitter(self) -> int:
        if len(self.rtts) < 2:
            return 0
        return int(statistics.stdev(self.rtts))


def room_buffer_ms(
    peer_rtts: dict[str, PeerRtt],
    floor: int = DEFAULT_BUFFER_FLOOR_MS,
    cap: int = DEFAULT_BUFFER_CAP_MS,
    jitter_mult: float = DEFAULT_JITTER_MULTIPLIER,
) -> int:
    """Pick a scheduling buffer that the slowest non-pathological peer can hit.

    A peer above the cap is left to drift-correct rather than dragging the room
    down. floor handles the empty/cold-start case.
    """
    if not peer_rtts:
        return floor
    candidates = []
    for prtt in peer_rtts.values():
        one_way = prtt.p95() // 2
        candidates.append(one_way + int(jitter_mult * prtt.jitter()))
    raw = max(candidates) if candidates else floor
    return max(floor, min(cap, raw))
