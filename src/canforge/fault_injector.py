"""Fault injection: dropped frames, bus-off silence, and spoofed/replayed IDs.

`FaultInjector` plays two roles at once:

1. **Interceptor.** `replay.py` and `heartbeat.py` call `intercept(channel,
   arbitration_id, now)` before every scheduled `send()`. If the injector
   has an active drop or bus-off event covering that (channel, id) at that
   moment, it returns True (the caller must skip the send) and logs the
   ground-truth injection event.
2. **Active transmitter.** For spoofed/replayed-ID faults, the injector owns
   its own bus handle per channel and directly transmits frames using IDs it
   doesn't own -- there's no "scheduled send" to intercept, because the
   whole point of a spoof is that it isn't part of the legitimate schedule.

Every fault the injector actually causes -- whether by suppression or by
direct transmission -- is logged to `logs/injected_faults.jsonl` with an
exact timestamp, which `canforge.report` later joins against the monitor's
`logs/faults.jsonl` to compute detection ground truth.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import can

from .transport import Backend, get_bus

logger = logging.getLogger(__name__)

FaultClass = Literal["dropped_frame", "bus_off", "spoof_fabricated", "spoof_replay"]


@dataclass
class FaultEvent:
    """One entry in a fault-injection schedule.

    `start_s` / `end_s` are seconds relative to the simulation's own clock
    (the same clock `orchestrator.py` uses to start replayers/heartbeats),
    already scaled for whatever replay `speed` the run uses.
    """

    fault_class: FaultClass
    zone: str
    channel: str
    target_ids: list[int]
    start_s: float
    end_s: float
    # dropped_frame only: fraction of transmissions to suppress, 0..1
    drop_fraction: float = 1.0
    # spoof_fabricated only: raw payload bytes to transmit
    fabricated_payload: bytes = b""


@dataclass
class _ActiveSuppression:
    channel: str
    ids: set[int]
    start_s: float
    end_s: float
    drop_fraction: float
    fault_class: FaultClass


class FaultInjector:
    def __init__(
        self,
        schedule: list[FaultEvent],
        log_path: str | Path,
        seed: int = 42,
        backend: Backend = "virtual",
    ):
        self.schedule = schedule
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self.log_path.open("w")
        self._rng = random.Random(seed)
        self.backend = backend
        self._sim_start: float | None = None
        self._suppressions: list[_ActiveSuppression] = [
            _ActiveSuppression(
                channel=e.channel,
                ids=set(e.target_ids),
                start_s=e.start_s,
                end_s=e.end_s,
                drop_fraction=e.drop_fraction,
                fault_class=e.fault_class,
            )
            for e in schedule
            if e.fault_class in ("dropped_frame", "bus_off")
        ]
        self._spoof_events = [e for e in schedule if e.fault_class.startswith("spoof")]
        self._last_seen_payload: dict[tuple[str, int], bytes] = {}

    def set_sim_start(self, monotonic_start: float) -> None:
        self._sim_start = monotonic_start

    def _sim_now(self, wall_now: float) -> float:
        if self._sim_start is None:
            self._sim_start = wall_now
        return wall_now - self._sim_start

    def _log(self, record: dict) -> None:
        self._log_fh.write(json.dumps(record) + "\n")
        self._log_fh.flush()

    # --- interceptor path -----------------------------------------------
    def intercept(self, channel: str, arbitration_id: int, now: float) -> bool:
        sim_now = self._sim_now(now)
        for sup in self._suppressions:
            if sup.channel != channel or arbitration_id not in sup.ids:
                continue
            if not (sup.start_s <= sim_now <= sup.end_s):
                continue
            if sup.fault_class == "bus_off":
                should_drop = True
            else:
                should_drop = self._rng.random() < sup.drop_fraction
            if should_drop:
                self._log(
                    {
                        "ts": sim_now,
                        "fault_class": sup.fault_class,
                        "channel": channel,
                        "arbitration_id": f"{arbitration_id:04x}",
                        "detail": (
                            f"suppressed scheduled send (drop_fraction={sup.drop_fraction})"
                            if sup.fault_class == "dropped_frame"
                            else "silenced for bus_off simulation"
                        ),
                    }
                )
                return True
        return False

    # --- active transmitter path ------------------------------------------
    def record_observed(self, channel: str, arbitration_id: int, data: bytes) -> None:
        """Called by a passive listener to feed the replay-variant spoof cache."""
        self._last_seen_payload[(channel, arbitration_id)] = data

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        if not self._spoof_events:
            return
        loop = asyncio.get_event_loop()
        if self._sim_start is None:
            self.set_sim_start(loop.time())

        buses: dict[str, can.BusABC] = {}
        try:
            for event in sorted(self._spoof_events, key=lambda e: e.start_s):
                target_time = event.start_s
                now = loop.time() - self._sim_start
                delay = target_time - now
                if delay > 0:
                    await asyncio.sleep(delay)
                if stop_event is not None and stop_event.is_set():
                    break

                bus = buses.get(event.channel)
                if bus is None:
                    bus = get_bus(event.channel, self.backend)
                    buses[event.channel] = bus

                target_id = event.target_ids[0]
                if event.fault_class == "spoof_fabricated":
                    payload = event.fabricated_payload or bytes(8)
                    detail = "fabricated payload, id not owned by injector"
                else:
                    cached = self._last_seen_payload.get((event.channel, target_id))
                    payload = cached if cached is not None else bytes(8)
                    detail = (
                        "replayed most-recently-observed legitimate payload"
                        if cached is not None
                        else "no observed payload cached yet, fell back to zero payload"
                    )

                msg = can.Message(
                    arbitration_id=target_id,
                    data=payload,
                    is_extended_id=False,
                    dlc=len(payload),
                )
                bus.send(msg)
                sim_now = loop.time() - self._sim_start
                self._log(
                    {
                        "ts": sim_now,
                        "fault_class": event.fault_class,
                        "channel": event.channel,
                        "arbitration_id": f"{target_id:04x}",
                        "detail": detail,
                    }
                )
        finally:
            for bus in buses.values():
                bus.shutdown()

    def close(self) -> None:
        self._log_fh.close()

    async def run_passive_listener(
        self, channel: str, stop_event: asyncio.Event | None = None, poll_timeout_s: float = 0.02
    ) -> None:
        """Passively records observed payloads on `channel` for the replay
        spoof variant's "recently-seen legitimate payload" cache.

        Read-only: opens its own bus handle and only calls `recv()`, never
        `send()`. Safe to run alongside the safety monitor's own listener on
        the same channel -- python-can virtual/socketcan buses support
        multiple independent listeners.
        """
        bus = get_bus(channel, self.backend)
        try:
            while stop_event is None or not stop_event.is_set():
                msg = await asyncio.to_thread(bus.recv, poll_timeout_s)
                if msg is None:
                    continue
                self.record_observed(channel, msg.arbitration_id, bytes(msg.data))
        finally:
            bus.shutdown()
