"""IDs: ULIDs for new entities, deterministic IDs for crash-idempotent ones (tickets, waits)."""
from __future__ import annotations

import hashlib
import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _b32(n: int, length: int) -> str:
    out = []
    for _ in range(length):
        out.append(_CROCKFORD[n & 31])
        n >>= 5
    return "".join(reversed(out))


def ulid() -> str:
    """26-char Crockford ULID (48-bit ms time + 80 random bits)."""
    ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rnd = int.from_bytes(os.urandom(10), "big")
    return _b32((ms << 80) | rnd, 26)


def deterministic_ulid(*parts: str) -> str:
    """26 Crockford chars derived from sha256(parts): same inputs => same id (re-run safe)."""
    h = int.from_bytes(hashlib.sha256("|".join(parts).encode()).digest()[:17], "big")
    return _b32(h, 26)


def new_job_id() -> str:
    return "job_" + ulid()


def hitl_id_for(job_id: str, node_id: str, generation: int, key: str = "") -> str:
    return "hitl_" + deterministic_ulid("hitl", job_id, node_id, str(generation), key)


def wait_id_for(job_id: str, node_id: str, generation: int, key: str) -> str:
    return "wait_" + deterministic_ulid("wait", job_id, node_id, str(generation), key)


def span_id() -> str:
    return "span_" + ulid()
