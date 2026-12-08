"""Loopback port picker restricted to this task's range (19900-19999); never port 0."""
from __future__ import annotations

import secrets
import socket

PORT_LO, PORT_HI = 19900, 19999


def free_port(exclude: set[int] | None = None) -> int:
    span = PORT_HI - PORT_LO + 1
    start = secrets.randbelow(span)
    for i in range(span):
        p = PORT_LO + (start + i) % span
        if exclude and p in exclude:
            continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("no free port in 19900-19999")
