"""The safety-monitor node: a read-only anomaly-detection ECU.

`SafetyMonitor` opens one python-can `Bus` handle per channel (via
`transport.get_bus`), builds a `MonitoredSignal` table from
`id_profiles.json` (real/replayed IDs) plus the fixed heartbeat and
gateway-relay ID definitions, and runs two concurrent detection paths:

- **On receipt** (per-frame, in the channel listener): sequence-gap check
  for heartbeat IDs, value-envelope check for real/gateway IDs, and a
  timing-deviation check against the signal's learned nominal period —
  applies to every monitored signal.
- **On a periodic sweep** (every `MONITOR_TICK_S`): deadline-miss check for
  every monitored signal, and bus-off correlation across the sweep's own
  deadline-miss history.

The monitor never transmits, except through `isotp_diag.py`'s diagnostic
responder (composed separately, sharing this monitor's in-memory state).

Every detection is appended to `logs/faults.jsonl` as one JSON line:
`{ts, zone, arbitration_id, fault_class, detail, detection_latency_ms}`.
`detection_latency_ms` here is a monitor-local, self-referential estimate
(time past the expected deadline for deadline-miss; 0.0 for detections that
trigger instantly on receipt of an anomalous frame) — the AUTHORITATIVE
detection-latency numbers reported in `results/report.json` are computed by
`canforge.report`, which joins this log against the fault injector's
`logs/injected_faults.jsonl` by real injection timestamps.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import can

from .topology import (
    BUS_OFF_CORRELATION_WINDOW_S,
    BUS_OFF_MIN_DISTINCT_IDS,
    DEADLINE_MULTIPLIER,
    MONITOR_TICK_S,
    SPOOF_PERIOD_TOLERANCE,
    ZONE_CHANNELS,
    RelayRule,
    Zone,
    build_owner_groups,
)
from .transport import Backend, get_bus

logger = logging.getLogger(__name__)

SignalKind = Literal["heartbeat", "real", "gateway_relay"]
FaultClass = Literal["dropped_frame", "bus_off", "spoofed_id"]


@dataclass
class MonitoredSignal:
    channel: str
    arbitration_id: int
    zone: str
    kind: SignalKind
    nominal_period_s: float
    dlc: int
    value_envelope: dict[str, list[int]] | None = None

    # mutable runtime state
    last_seen_ts: float | None = None
    prev_receipt_ts: float | None = None
    last_seq: int | None = None
    deadline_miss_flagged: bool = False


class SafetyMonitor:
    def __init__(
        self,
        channels: list[str],
        id_profiles: dict[str, dict],
        heartbeat_ids: dict[Zone, int],
        heartbeat_period_s: float,
        relay_rules: list[RelayRule],
        backend: Backend = "virtual",
        log_path: str | Path = "logs/faults.jsonl",
        tick_s: float = MONITOR_TICK_S,
    ):
        self.channels = channels
        self.backend = backend
        self.tick_s = tick_s
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = self.log_path.open("w")
        self._sim_start: float | None = None

        self.signals: dict[tuple[str, int], MonitoredSignal] = {}
        self._id_to_owner: dict[tuple[str, int], str] = {}

        for hex_id, profile in id_profiles.items():
            zone = profile["zone"]
            channel = ZONE_CHANNELS[Zone(zone)]
            arb_id = int(hex_id, 16)
            period = profile["median_period_s"] or 0.1
            self.signals[(channel, arb_id)] = MonitoredSignal(
                channel=channel,
                arbitration_id=arb_id,
                zone=zone,
                kind="real",
                nominal_period_s=period,
                dlc=profile["dlc"],
                value_envelope=profile.get("value_envelope"),
            )

        for zone, hb_id in heartbeat_ids.items():
            channel = ZONE_CHANNELS[zone]
            self.signals[(channel, hb_id)] = MonitoredSignal(
                channel=channel,
                arbitration_id=hb_id,
                zone=zone.value,
                kind="heartbeat",
                nominal_period_s=heartbeat_period_s,
                dlc=8,
            )

        for rule in relay_rules:
            dest_channel = ZONE_CHANNELS[rule.dest_zone]
            source_profile = id_profiles.get(f"{rule.source_id:04x}")
            period = (source_profile or {}).get("median_period_s") or 0.1
            self.signals[(dest_channel, rule.dest_id)] = MonitoredSignal(
                channel=dest_channel,
                arbitration_id=rule.dest_id,
                zone=rule.dest_zone.value,
                kind="gateway_relay",
                nominal_period_s=period,
                dlc=8,
            )

        owner_groups = build_owner_groups(id_profiles)
        for zone, ids in owner_groups.items():
            channel = ZONE_CHANNELS[zone]
            owner_name = f"{zone.value}_ecu"
            for arb_id in ids:
                self._id_to_owner[(channel, arb_id)] = owner_name

        self._deadline_miss_events: list[tuple[float, str, int, str]] = []
        self._last_escalated: dict[str, float] = {}
        self.fault_counts: dict[str, int] = defaultdict(int)

    def _sim_now(self, wall_now: float) -> float:
        if self._sim_start is None:
            self._sim_start = wall_now
        return wall_now - self._sim_start

    def set_sim_start(self, monotonic_start: float) -> None:
        self._sim_start = monotonic_start

    def _log_fault(
        self,
        sim_now: float,
        zone: str,
        arbitration_id: int,
        fault_class: FaultClass,
        detail: str,
        detection_latency_ms: float,
    ) -> None:
        record = {
            "ts": sim_now,
            "zone": zone,
            "arbitration_id": f"{arbitration_id:04x}",
            "fault_class": fault_class,
            "detail": detail,
            "detection_latency_ms": detection_latency_ms,
        }
        self._log_fh.write(json.dumps(record) + "\n")
        self._log_fh.flush()
        self.fault_counts[fault_class] += 1

    def get_summary(self) -> dict:
        return {
            "total_faults": sum(self.fault_counts.values()),
            "by_class": dict(self.fault_counts),
            "monitored_signals": len(self.signals),
        }

    # --- receipt path -----------------------------------------------------
    def on_receive(self, channel: str, msg: can.Message, wall_now: float) -> None:
        sig = self.signals.get((channel, msg.arbitration_id))
        if sig is None:
            return  # unmonitored id: out of scope for this project's detection table

        sim_now = self._sim_now(wall_now)
        data = bytes(msg.data)

        if sig.kind == "heartbeat":
            seq = data[0] if data else 0
            if sig.last_seq is not None:
                expected = (sig.last_seq + 1) % 256
                if seq != expected:
                    self._log_fault(
                        sim_now,
                        sig.zone,
                        sig.arbitration_id,
                        "spoofed_id",
                        detail=f"heartbeat sequence collision: expected {expected}, got {seq}",
                        detection_latency_ms=0.0,
                    )
            sig.last_seq = seq
        elif sig.value_envelope:
            for i, b in enumerate(data):
                bounds = sig.value_envelope.get(str(i))
                if bounds is None:
                    continue
                lo, hi = bounds
                if b < lo or b > hi:
                    self._log_fault(
                        sim_now,
                        sig.zone,
                        sig.arbitration_id,
                        "spoofed_id",
                        detail=f"byte[{i}]={b} outside learned envelope [{lo},{hi}]",
                        detection_latency_ms=0.0,
                    )
                    break

        if sig.prev_receipt_ts is not None and sig.nominal_period_s > 0:
            interval = sim_now - sig.prev_receipt_ts
            deviation = abs(interval - sig.nominal_period_s) / sig.nominal_period_s
            if deviation > SPOOF_PERIOD_TOLERANCE:
                self._log_fault(
                    sim_now,
                    sig.zone,
                    sig.arbitration_id,
                    "spoofed_id",
                    detail=(
                        f"timing deviation {deviation:.0%} exceeds "
                        f"{SPOOF_PERIOD_TOLERANCE:.0%} tolerance "
                        f"(interval={interval * 1000:.2f}ms, "
                        f"nominal={sig.nominal_period_s * 1000:.2f}ms)"
                    ),
                    detection_latency_ms=0.0,
                )

        sig.last_seen_ts = sim_now
        sig.prev_receipt_ts = sim_now
        sig.deadline_miss_flagged = False

    # --- sweep path ---------------------------------------------------------
    def sweep(self, wall_now: float) -> None:
        sim_now = self._sim_now(wall_now)
        for (channel, arb_id), sig in self.signals.items():
            if sig.last_seen_ts is None:
                continue  # never seen yet: avoid startup false positives
            deadline = sig.nominal_period_s * DEADLINE_MULTIPLIER
            if sim_now - sig.last_seen_ts > deadline and not sig.deadline_miss_flagged:
                sig.deadline_miss_flagged = True
                latency_ms = (sim_now - sig.last_seen_ts - deadline) * 1000.0
                self._log_fault(
                    sim_now,
                    sig.zone,
                    arb_id,
                    "dropped_frame",
                    detail=(
                        f"deadline miss: {(sim_now - sig.last_seen_ts) * 1000:.2f}ms "
                        f"since last seen (deadline={deadline * 1000:.2f}ms)"
                    ),
                    detection_latency_ms=latency_ms,
                )
                owner = self._id_to_owner.get((channel, arb_id))
                if owner is not None:
                    self._deadline_miss_events.append((sim_now, channel, arb_id, owner))

        self._check_bus_off_correlation(sim_now)

    def _check_bus_off_correlation(self, sim_now: float) -> None:
        self._deadline_miss_events = [
            e for e in self._deadline_miss_events if sim_now - e[0] <= BUS_OFF_CORRELATION_WINDOW_S
        ]
        by_owner: dict[str, set[int]] = defaultdict(set)
        by_owner_zone: dict[str, str] = {}
        for _, channel, arb_id, owner in self._deadline_miss_events:
            by_owner[owner].add(arb_id)
            by_owner_zone[owner] = self.signals[(channel, arb_id)].zone

        for owner, ids in by_owner.items():
            if len(ids) < BUS_OFF_MIN_DISTINCT_IDS:
                continue
            last = self._last_escalated.get(owner)
            if last is not None and sim_now - last <= BUS_OFF_CORRELATION_WINDOW_S:
                continue  # already escalated for this correlated silence
            self._last_escalated[owner] = sim_now
            self._log_fault(
                sim_now,
                by_owner_zone[owner],
                next(iter(ids)),
                "bus_off",
                detail=f"bus_off_suspected: {len(ids)} distinct IDs owned by {owner} all "
                f"deadline-missed within {BUS_OFF_CORRELATION_WINDOW_S * 1000:.0f}ms window: "
                f"{sorted(f'{i:04x}' for i in ids)}",
                detection_latency_ms=0.0,
            )

    # --- run loop -------------------------------------------------------
    async def run(self, duration_s: float, stop_event: asyncio.Event | None = None) -> None:
        loop = asyncio.get_event_loop()
        if self._sim_start is None:
            self.set_sim_start(loop.time())

        buses: dict[str, can.BusABC] = {ch: get_bus(ch, self.backend) for ch in self.channels}
        try:
            listen_tasks = [
                asyncio.create_task(self._listen(ch, bus, duration_s, stop_event))
                for ch, bus in buses.items()
            ]
            sweep_task = asyncio.create_task(self._sweep_loop(duration_s, stop_event))
            await asyncio.gather(*listen_tasks, sweep_task)
        finally:
            for bus in buses.values():
                bus.shutdown()
            self._log_fh.close()

    async def _listen(
        self,
        channel: str,
        bus: can.BusABC,
        duration_s: float,
        stop_event: asyncio.Event | None,
    ) -> None:
        loop = asyncio.get_event_loop()
        start = loop.time()
        while loop.time() - start < duration_s:
            if stop_event is not None and stop_event.is_set():
                break
            msg = await asyncio.to_thread(bus.recv, 0.02)
            if msg is None:
                continue
            self.on_receive(channel, msg, loop.time())

    async def _sweep_loop(self, duration_s: float, stop_event: asyncio.Event | None) -> None:
        loop = asyncio.get_event_loop()
        start = loop.time()
        while loop.time() - start < duration_s:
            if stop_event is not None and stop_event.is_set():
                break
            self.sweep(loop.time())
            await asyncio.sleep(self.tick_s)
