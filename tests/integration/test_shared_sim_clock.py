"""Regression coverage for the fault_injector/monitor shared sim-clock fix.

Before that fix, `FaultInjector` and `SafetyMonitor` each computed their own
`loop.time()` origin independently. Whatever gap existed between the two
objects being constructed and started would show up as a constant offset
between `logs/injected_faults.jsonl` and `logs/faults.jsonl` timestamps --
silently breaking `canforge.report`'s time-window join between the two
logs, which has no other way to tell "detected 40ms after injection" from
"detected 40 seconds after injection, but 40 seconds ahead on a differently
zeroed clock". This is exactly the kind of bug a fast unit test (which
tends to hand-construct sim_start=0.0 on both objects individually, see
tests/unit/test_fault_injector.py and test_monitor.py) can't catch: it only
shows up when both real components start their own clocks from a shared
origin passed in by an orchestrator, which is what this test exercises.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from canforge.fault_injector import FaultEvent, FaultInjector
from canforge.heartbeat import HeartbeatSender
from canforge.monitor import SafetyMonitor
from canforge.topology import HEARTBEAT_IDS, HEARTBEAT_PERIOD_S, ZONE_CHANNELS, Zone
from tests.fixtures import TEST_BACKEND

# SafetyMonitor keys every signal (heartbeat included) by the fixed
# ZONE_CHANNELS mapping, not by whatever channel string its constructor is
# given -- so a heartbeat test has to actually use the real zone channel
# name for messages to land on a monitored signal at all.
CHANNEL = ZONE_CHANNELS[Zone.POWERTRAIN]


def _read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_injected_and_detected_timestamps_share_one_clock_origin(tmp_path):
    channel = CHANNEL
    hb_id = HEARTBEAT_IDS[Zone.POWERTRAIN]

    schedule = [
        FaultEvent(
            fault_class="dropped_frame",
            zone=Zone.POWERTRAIN.value,
            channel=channel,
            target_ids=[hb_id],
            start_s=0.3,
            end_s=0.45,
            drop_fraction=1.0,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "injected.jsonl", seed=1, backend=TEST_BACKEND)
    monitor = SafetyMonitor(
        channels=[channel],
        id_profiles={},
        heartbeat_ids={Zone.POWERTRAIN: hb_id},
        heartbeat_period_s=HEARTBEAT_PERIOD_S,
        relay_rules=[],
        backend=TEST_BACKEND,
        log_path=tmp_path / "detected.jsonl",
        tick_s=0.01,
    )

    # This is the fix under test: ONE shared origin, set on both before
    # either component's run loop starts -- exactly what orchestrator.py
    # does, and exactly what regressed when each computed its own.
    loop = asyncio.get_event_loop()
    sim_start = loop.time()
    injector.set_sim_start(sim_start)
    monitor.set_sim_start(sim_start)

    sender = HeartbeatSender(
        channel, hb_id, HEARTBEAT_PERIOD_S, backend=TEST_BACKEND, fault_injector=injector
    )

    # monitor listed first: asyncio.gather() schedules tasks in argument
    # order, and each of these opens its bus as the first line of run()
    # -- listing the receiver first avoids a race where the sender's
    # very first frame goes out before anything is listening yet.
    await asyncio.gather(monitor.run(duration_s=1.0), sender.run(duration_s=1.0))
    injector.close()

    injected = _read_jsonl(tmp_path / "injected.jsonl")
    detected = _read_jsonl(tmp_path / "detected.jsonl")

    assert injected, "expected at least one suppressed heartbeat during the drop window"
    dropped_detections = [d for d in detected if d["fault_class"] == "dropped_frame"]
    assert dropped_detections, "expected the monitor to detect the resulting deadline miss"

    injected_ts0 = injected[0]["ts"]
    detected_ts0 = dropped_detections[0]["ts"]
    # On a shared clock, detection must land shortly AFTER the drop started
    # (deadline-miss detection is inherently reactive) -- never meaningfully
    # before it, and never offset by whatever setup-time gap a pair of
    # independently-zeroed clocks would have introduced.
    assert detected_ts0 >= injected_ts0 - 0.01
    assert detected_ts0 - injected_ts0 < 0.5


@pytest.mark.asyncio
async def test_unshared_clocks_would_have_produced_a_spurious_offset(tmp_path):
    """Not a test of the fix -- a demonstration of the bug it fixes, so the
    regression test above can't be mistaken for tautological. Simulates the
    old behavior (each component computing its own origin after a real
    setup delay between them) and shows the resulting timestamps land far
    apart, which is exactly what would break report.py's time-window join.
    """
    channel = CHANNEL
    hb_id = HEARTBEAT_IDS[Zone.POWERTRAIN]

    schedule = [
        FaultEvent(
            fault_class="dropped_frame",
            zone=Zone.POWERTRAIN.value,
            channel=channel,
            target_ids=[hb_id],
            start_s=0.05,
            end_s=0.5,
            drop_fraction=1.0,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "injected.jsonl", seed=1, backend=TEST_BACKEND)
    monitor = SafetyMonitor(
        channels=[channel],
        id_profiles={},
        heartbeat_ids={Zone.POWERTRAIN: hb_id},
        heartbeat_period_s=HEARTBEAT_PERIOD_S,
        relay_rules=[],
        backend=TEST_BACKEND,
        log_path=tmp_path / "detected.jsonl",
        tick_s=0.01,
    )

    loop = asyncio.get_event_loop()
    # deliberately give the two components DIFFERENT origins, one second
    # apart -- what used to happen whenever real setup work (e.g. loading
    # id_profiles.json) separated the two `start = loop.time()` calls. Both
    # are set before anything starts sending/listening (unlike the drop
    # window's start_s=0.05, which needs at least one successful receipt
    # to land before it so the monitor has a last_seen_ts baseline).
    injector.set_sim_start(loop.time())
    monitor.set_sim_start(loop.time() + 1.0)

    sender = HeartbeatSender(
        channel, hb_id, HEARTBEAT_PERIOD_S, backend=TEST_BACKEND, fault_injector=injector
    )
    # monitor listed first: asyncio.gather() schedules tasks in argument
    # order, and each of these opens its bus as the first line of run()
    # -- listing the receiver first avoids a race where the sender's
    # very first frame goes out before anything is listening yet.
    await asyncio.gather(monitor.run(duration_s=1.0), sender.run(duration_s=1.0))
    injector.close()

    injected = _read_jsonl(tmp_path / "injected.jsonl")
    detected = _read_jsonl(tmp_path / "detected.jsonl")
    dropped_detections = [d for d in detected if d["fault_class"] == "dropped_frame"]

    assert injected and dropped_detections
    # with the artificial 1s skew, the "detection" appears to have happened
    # a full second before the fault it's actually responding to -- the
    # exact failure mode report.py's [start_s, start_s + window] join can't
    # tolerate.
    offset = dropped_detections[0]["ts"] - injected[0]["ts"]
    assert offset < -0.5
