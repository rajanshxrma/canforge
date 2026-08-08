"""Integration coverage for the real/replayed-ID path: drive-cycle replay,
the fault injector's interceptor AND active-transmitter roles, and the
safety monitor, wired together the way `orchestrator.py` wires them (minus
the gateway and heartbeats, to keep this focused). Backend defaults to
`virtual` (works on this project's macOS dev machine and every CI runner,
real vcan or not) but honors `CANFORGE_TEST_BACKEND=socketcan` -- see
tests/fixtures/__init__.py and README Development section.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from canforge.fault_injector import FaultEvent, FaultInjector
from canforge.monitor import SafetyMonitor
from canforge.replay import DriveCycleReplayer
from canforge.topology import HEARTBEAT_IDS, HEARTBEAT_PERIOD_S, ZONE_CHANNELS, Zone
from tests.fixtures import TEST_BACKEND
from tests.fixtures.synthetic_frames import (
    build_synthetic_id_profiles,
    write_synthetic_drive_cycles,
)

# SafetyMonitor keys every real-ID signal by ZONE_CHANNELS[Zone(profile["zone"])],
# not by whatever channel string its constructor is given -- so the replayer
# and injector in these tests have to actually publish on the real zone
# channel for the monitor to ever see them as a monitored signal.
CHANNEL = ZONE_CHANNELS[Zone.POWERTRAIN]


def _read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_replayed_id_deadline_miss_is_detected_end_to_end(tmp_path):
    write_synthetic_drive_cycles(tmp_path / "data", duration_s=3.0)
    profiles = build_synthetic_id_profiles()
    channel = CHANNEL
    target_id = 0x0100  # powertrain, 10ms nominal period

    schedule = [
        FaultEvent(
            fault_class="dropped_frame",
            zone="powertrain",
            channel=channel,
            target_ids=[target_id],
            start_s=1.0,
            end_s=1.2,
            drop_fraction=1.0,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "injected.jsonl", seed=3, backend=TEST_BACKEND)
    monitor = SafetyMonitor(
        channels=[channel],
        id_profiles=profiles,
        heartbeat_ids=HEARTBEAT_IDS,
        heartbeat_period_s=HEARTBEAT_PERIOD_S,
        relay_rules=[],
        backend=TEST_BACKEND,
        log_path=tmp_path / "detected.jsonl",
        tick_s=0.005,
    )
    loop = asyncio.get_event_loop()
    sim_start = loop.time()
    injector.set_sim_start(sim_start)
    monitor.set_sim_start(sim_start)

    replayer = DriveCycleReplayer(
        channel,
        tmp_path / "data" / "drive_cycle_powertrain.jsonl",
        backend=TEST_BACKEND,
        speed=1.0,
        fault_injector=injector,
    )

    await asyncio.gather(replayer.run(), monitor.run(duration_s=2.0))
    injector.close()

    assert replayer.dropped_count > 0, "the injector should have suppressed at least one send"
    detected = _read_jsonl(tmp_path / "detected.jsonl")
    dropped = [
        d for d in detected if d["fault_class"] == "dropped_frame" and d["arbitration_id"] == "0100"
    ]
    assert dropped, "monitor should have flagged the deadline miss on the replayed id"


@pytest.mark.asyncio
async def test_replay_variant_spoof_uses_passively_observed_real_payload(tmp_path):
    """The replay spoof variant's whole point is that it retransmits an
    actual, previously-observed legitimate payload rather than a fabricated
    one -- exercised here through the real passive-listener cache path
    (`FaultInjector.run_passive_listener`), not by pre-seeding the cache
    directly the way the unit test does.
    """
    write_synthetic_drive_cycles(tmp_path / "data", duration_s=3.0)
    profiles = build_synthetic_id_profiles()
    channel = CHANNEL
    target_id = 0x0100

    schedule = [
        FaultEvent(
            fault_class="spoof_replay",
            zone="powertrain",
            channel=channel,
            target_ids=[target_id],
            start_s=1.0,
            end_s=1.0,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "injected.jsonl", seed=3, backend=TEST_BACKEND)
    monitor = SafetyMonitor(
        channels=[channel],
        id_profiles=profiles,
        heartbeat_ids=HEARTBEAT_IDS,
        heartbeat_period_s=HEARTBEAT_PERIOD_S,
        relay_rules=[],
        backend=TEST_BACKEND,
        log_path=tmp_path / "detected.jsonl",
        tick_s=0.005,
    )
    loop = asyncio.get_event_loop()
    sim_start = loop.time()
    injector.set_sim_start(sim_start)
    monitor.set_sim_start(sim_start)

    replayer = DriveCycleReplayer(
        channel,
        tmp_path / "data" / "drive_cycle_powertrain.jsonl",
        backend=TEST_BACKEND,
        speed=1.0,
        fault_injector=injector,
    )
    stop_event = asyncio.Event()

    async def _stop_after(duration_s: float) -> None:
        await asyncio.sleep(duration_s)
        stop_event.set()

    await asyncio.gather(
        replayer.run(),
        monitor.run(duration_s=2.0, stop_event=stop_event),
        injector.run_passive_listener(channel, stop_event=stop_event),
        injector.run(stop_event=stop_event),
        _stop_after(2.0),
    )
    injector.close()

    injected = _read_jsonl(tmp_path / "injected.jsonl")
    spoof_events = [e for e in injected if e["fault_class"] == "spoof_replay"]
    assert spoof_events, "expected the injector to have transmitted the spoof_replay event"
    # by ts=1.0 the passive listener has had a full second (100 real frames
    # at the synthetic 10ms period) to observe and cache a legitimate
    # payload for this id, so the spoof must have used it, not the
    # zero-payload fallback for a never-observed id.
    assert spoof_events[0]["detail"] == "replayed most-recently-observed legitimate payload"
