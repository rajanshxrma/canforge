"""The transport abstraction: the ONE place canforge ever calls `can.Bus(...)`.

Every other module in this project calls `get_bus()` and nothing else.
That single chokepoint is what lets the exact same application code run
against two completely different CAN transports:

- ``backend="socketcan"``: real Linux kernel SocketCAN, talking to real
  vcan0/vcan1/vcan2 interfaces brought up by `ip link`. This is what
  GitHub Actions' `ubuntu-latest` runners use (real Linux, real vcan kernel
  module) and what `docker/entrypoint.sh` uses when it succeeds.

- ``backend="virtual"``: python-can's in-process `VirtualBus`. Multiple
  `VirtualBus` instances constructed with the same `channel` string inside
  one Python process share an in-memory broadcast, so this is a fully
  functional CAN bus simulation with zero kernel involvement -- what
  `docker/entrypoint.sh` falls back to on this project's dev machine
  (macOS + Docker Desktop, whose LinuxKit VM kernel has no CAN module at
  all), and what every non-CI local run on that machine uses.

No other module should ever import `can` and construct a `Bus` directly.
"""

from __future__ import annotations

import logging
from typing import Literal

import can

logger = logging.getLogger(__name__)

Backend = Literal["socketcan", "virtual"]


def get_bus(channel: str, backend: Backend = "virtual", **kwargs) -> can.BusABC:
    """Construct a python-can Bus for `channel` on the given backend.

    Args:
        channel: interface name, e.g. "vcan0". Used as the SocketCAN
            interface name under backend="socketcan", and as the shared
            in-process channel key under backend="virtual".
        backend: "socketcan" (real kernel vcan) or "virtual" (in-process,
            no kernel support required).
        **kwargs: forwarded to `can.Bus`.
    """
    if backend == "socketcan":
        logger.debug("opening socketcan bus on channel=%s", channel)
        return can.Bus(channel=channel, interface="socketcan", **kwargs)
    elif backend == "virtual":
        logger.debug("opening virtual bus on channel=%s", channel)
        kwargs.setdefault("receive_own_messages", False)
        return can.Bus(channel=channel, interface="virtual", **kwargs)
    else:
        raise ValueError(f"unknown transport backend: {backend!r}")
