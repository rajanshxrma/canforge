"""Replays a zone's drive-cycle JSONL file onto a CAN bus.

Each line of a `drive_cycle_<zone>.jsonl` file is one real (or, in tests,
synthetic) CAN frame with a timestamp relative to the start of the capture.
`DriveCycleReplayer` schedules `bus.send()` calls to reproduce the original
inter-frame timing, optionally sped up by `speed` and/or truncated to the
first `max_ts` seconds of the recording (both are real, disclosed trade-offs
for keeping simulation wall-clock time reasonable -- see README).
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Protocol

import can

from .transport import Backend, get_bus

logger = logging.getLogger(__name__)


class FaultInterceptor(Protocol):
    """Structural type for anything that can veto an outgoing frame.

    `canforge.fault_injector.FaultInjector` is the real implementation;
    typed as a Protocol here so `replay.py` and `heartbeat.py` don't need
    to import the fault-injector module at all.
    """

    def intercept(self, channel: str, arbitration_id: int, now: float) -> bool: ...


class DriveCycleReplayer:
    def __init__(
        self,
        channel: str,
        jsonl_path: str | Path,
        backend: Backend = "virtual",
        speed: float = 1.0,
        max_ts: float | None = None,
        fault_injector: FaultInterceptor | None = None,
        bus: can.BusABC | None = None,
    ):
        self.channel = channel
        self.jsonl_path = Path(jsonl_path)
        self.backend = backend
        self.speed = speed
        self.max_ts = max_ts
        self.fault_injector = fault_injector
        self._bus = bus
        self._owns_bus = bus is None
        self.sent_count = 0
        self.dropped_count = 0

    def _load_frames(self) -> list[dict]:
        frames = []
        with self.jsonl_path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if self.max_ts is not None and rec["ts"] > self.max_ts:
                    break
                frames.append(rec)
        return frames

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        bus = self._bus if self._bus is not None else get_bus(self.channel, self.backend)
        frames = self._load_frames()
        logger.info("replaying %d frames on %s (speed=%sx)", len(frames), self.channel, self.speed)
        loop = asyncio.get_event_loop()
        start = loop.time()
        try:
            for rec in frames:
                if stop_event is not None and stop_event.is_set():
                    break
                target = rec["ts"] / self.speed
                now = loop.time() - start
                delay = target - now
                if delay > 0:
                    await asyncio.sleep(delay)

                arb_id = int(rec["id"], 16)
                now_wall = loop.time()
                if self.fault_injector is not None and self.fault_injector.intercept(
                    self.channel, arb_id, now_wall
                ):
                    self.dropped_count += 1
                    continue

                data = bytes.fromhex(rec["data"])
                msg = can.Message(
                    arbitration_id=arb_id, data=data, is_extended_id=False, dlc=rec["dlc"]
                )
                bus.send(msg)
                self.sent_count += 1
        finally:
            if self._owns_bus:
                bus.shutdown()
        logger.info(
            "replay finished on %s: sent=%d dropped=%d",
            self.channel,
            self.sent_count,
            self.dropped_count,
        )
