"""Synthetic heartbeat messages: the sequence-counted signal class.

Real replayed/generated CAN IDs (`replay.py`) carry whatever bytes were in
the original capture -- no sequence counter, because classic CAN frames
don't have one. `HeartbeatSender` synthesizes one additional periodic
message per zone that DOES carry a 1-byte rolling sequence counter in byte
0, specifically so the safety monitor has a sequence-gap detection path
available for at least one signal class. That real/synthetic split is what
`canforge.report`'s ablation compares.
"""

from __future__ import annotations

import asyncio
import logging

import can

from .replay import FaultInterceptor
from .transport import Backend, get_bus

logger = logging.getLogger(__name__)


class HeartbeatSender:
    def __init__(
        self,
        channel: str,
        arbitration_id: int,
        period_s: float,
        backend: Backend = "virtual",
        dlc: int = 8,
        fault_injector: FaultInterceptor | None = None,
        bus: can.BusABC | None = None,
    ):
        self.channel = channel
        self.arbitration_id = arbitration_id
        self.period_s = period_s
        self.backend = backend
        self.dlc = dlc
        self.fault_injector = fault_injector
        self._bus = bus
        self._owns_bus = bus is None
        self.sent_count = 0
        self.dropped_count = 0

    async def run(self, duration_s: float, stop_event: asyncio.Event | None = None) -> None:
        bus = self._bus if self._bus is not None else get_bus(self.channel, self.backend)
        loop = asyncio.get_event_loop()
        start = loop.time()
        seq = 0
        try:
            while True:
                now = loop.time() - start
                if now >= duration_s:
                    break
                if stop_event is not None and stop_event.is_set():
                    break

                payload = bytes([seq]) + bytes(self.dlc - 1)
                now_wall = loop.time()
                if self.fault_injector is not None and self.fault_injector.intercept(
                    self.channel, self.arbitration_id, now_wall
                ):
                    self.dropped_count += 1
                else:
                    msg = can.Message(
                        arbitration_id=self.arbitration_id,
                        data=payload,
                        is_extended_id=False,
                        dlc=self.dlc,
                    )
                    bus.send(msg)
                    self.sent_count += 1

                seq = (seq + 1) % 256
                await asyncio.sleep(self.period_s)
        finally:
            if self._owns_bus:
                bus.shutdown()
        logger.info(
            "heartbeat 0x%03x on %s finished: sent=%d dropped=%d",
            self.arbitration_id,
            self.channel,
            self.sent_count,
            self.dropped_count,
        )
