"""Wormhole-style human-readable room codes.

Format: `NN-adjective-noun` (e.g. `42-velvet-otter`). The wire-level
Nostr tag is sha256(room_name) truncated to 32 hex chars, so two rooms
with the same human-readable name (e.g. two simultaneous movie nights
that happened to roll the same words) get distinct tags only if the
names actually differ. Pick a fresh name per session.
"""

from __future__ import annotations

import hashlib
import secrets

# Short, easy-to-say wordlist. Kept small on purpose — a 4-character
# code space with ~100x100 words = 1M combinations is plenty for a
# session-scoped room.
ADJECTIVES = [
    "amber", "azure", "bright", "brave", "calm", "clever", "crisp", "cosmic",
    "dapper", "deft", "eager", "early", "easy", "electric", "fancy", "fierce",
    "frosty", "gentle", "giant", "golden", "happy", "hidden", "humble", "jolly",
    "keen", "kind", "lively", "lucky", "merry", "mighty", "noble", "nimble",
    "olive", "open", "polar", "proud", "quick", "quiet", "royal", "rapid",
    "silver", "silent", "sunny", "swift", "tall", "tame", "tiny", "tidal",
    "urban", "valid", "velvet", "vivid", "warm", "wild", "witty", "wise",
    "young", "zesty", "alpine", "arctic", "autumn", "boreal", "breezy", "candid",
    "coral", "dawn", "dusty", "ember", "fluffy", "frothy", "glassy", "grassy",
    "hazel", "ivory", "jaded", "lemon", "lunar", "marble", "minty", "misty",
    "neon", "ocean", "orchid", "pearl", "plum", "prairie", "raven", "ruby",
    "sandy", "shady", "snowy", "solar", "spruce", "stormy", "summer", "thunder",
    "topaz", "violet", "winter", "woven",
]

NOUNS = [
    "otter", "panda", "fox", "lynx", "hawk", "raven", "owl", "wolf",
    "bear", "tiger", "puma", "lion", "eagle", "falcon", "heron", "crane",
    "dolphin", "whale", "orca", "seal", "shark", "trout", "salmon", "carp",
    "mouse", "shrew", "vole", "hare", "rabbit", "deer", "elk", "moose",
    "horse", "pony", "donkey", "goat", "sheep", "ox", "yak", "bison",
    "river", "creek", "lake", "pond", "ocean", "bay", "cove", "reef",
    "forest", "meadow", "valley", "ridge", "peak", "slope", "trail", "path",
    "ember", "spark", "flame", "torch", "lantern", "candle", "beacon", "comet",
    "planet", "moon", "star", "nova", "orbit", "tide", "wave", "current",
    "garden", "orchard", "grove", "thicket", "marsh", "fen", "moor", "dune",
    "anchor", "compass", "harbor", "lighthouse", "mast", "sail", "rudder", "tiller",
    "harp", "flute", "drum", "horn", "bell", "chime", "echo", "hum",
    "kite", "lantern", "mosaic", "puzzle", "ribbon", "spindle", "tapestry", "thread",
]


def generate_room_name() -> str:
    n = secrets.randbelow(100)
    adj = ADJECTIVES[secrets.randbelow(len(ADJECTIVES))]
    noun = NOUNS[secrets.randbelow(len(NOUNS))]
    return f"{n:02d}-{adj}-{noun}"


def room_name_to_tag(name: str) -> str:
    """Deterministic mapping from human-readable name to wire-level tag."""
    return hashlib.sha256(name.strip().lower().encode()).hexdigest()[:32]
