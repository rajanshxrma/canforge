import json

import pytest

from canforge.fault_injector import FaultEvent, FaultInjector
from canforge.transport import get_bus


def test_dropped_frame_intercept_suppresses_within_window(tmp_path):
    log_path = tmp_path / "injected_faults.jsonl"
    schedule = [
        FaultEvent(
            fault_class="dropped_frame",
            zone="powertrain",
            channel="vcan0",
            target_ids=[0x100],
            start_s=0.0,
            end_s=10.0,
            drop_fraction=1.0,
        )
    ]
    injector = FaultInjector(schedule, log_path, seed=1)
    injector.set_sim_start(0.0)

    assert injector.intercept("vcan0", 0x100, now=1.0) is True
    assert injector.intercept("vcan0", 0x999, now=1.0) is False  # different id
    assert injector.intercept("vcan1", 0x100, now=1.0) is False  # different channel
    injector.close()

    lines = log_path.read_text().strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["fault_class"] == "dropped_frame"
    assert rec["arbitration_id"] == "0100"


def test_dropped_frame_respects_fraction_probabilistically(tmp_path):
    schedule = [
        FaultEvent(
            fault_class="dropped_frame",
            zone="powertrain",
            channel="vcan0",
            target_ids=[0x100],
            start_s=0.0,
            end_s=10.0,
            drop_fraction=0.5,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "log.jsonl", seed=7)
    injector.set_sim_start(0.0)
    results = [injector.intercept("vcan0", 0x100, now=1.0 + i * 0.001) for i in range(200)]
    injector.close()
    drop_rate = sum(results) / len(results)
    assert 0.3 < drop_rate < 0.7  # roughly 0.5, not exactly deterministic


def test_dropped_frame_outside_window_not_suppressed(tmp_path):
    schedule = [
        FaultEvent(
            fault_class="dropped_frame",
            zone="powertrain",
            channel="vcan0",
            target_ids=[0x100],
            start_s=5.0,
            end_s=6.0,
            drop_fraction=1.0,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "log.jsonl", seed=1)
    injector.set_sim_start(0.0)
    assert injector.intercept("vcan0", 0x100, now=1.0) is False
    injector.close()


def test_bus_off_silences_all_owned_ids(tmp_path):
    schedule = [
        FaultEvent(
            fault_class="bus_off",
            zone="body",
            channel="vcan2",
            target_ids=[0x720, 0x300, 0x310],
            start_s=0.0,
            end_s=1.0,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "log.jsonl", seed=1)
    injector.set_sim_start(0.0)
    for owned_id in (0x720, 0x300, 0x310):
        assert injector.intercept("vcan2", owned_id, now=0.5) is True
    injector.close()


@pytest.mark.asyncio
async def test_spoof_fabricated_transmits_with_target_id(tmp_path):
    rx = get_bus("vcan_test_spoof_fab", "virtual")
    schedule = [
        FaultEvent(
            fault_class="spoof_fabricated",
            zone="chassis",
            channel="vcan_test_spoof_fab",
            target_ids=[0x0200],
            start_s=0.0,
            end_s=0.0,
            fabricated_payload=b"\xde\xad\xbe\xef",
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "log.jsonl", seed=1, backend="virtual")
    try:
        await injector.run()
        msg = rx.recv(timeout=1.0)
        assert msg is not None
        assert msg.arbitration_id == 0x0200
        assert bytes(msg.data) == b"\xde\xad\xbe\xef"
    finally:
        injector.close()
        rx.shutdown()

    lines = (tmp_path / "log.jsonl").read_text().strip().splitlines()
    rec = json.loads(lines[0])
    assert rec["fault_class"] == "spoof_fabricated"


@pytest.mark.asyncio
async def test_spoof_replay_uses_cached_observed_payload(tmp_path):
    rx = get_bus("vcan_test_spoof_replay", "virtual")
    schedule = [
        FaultEvent(
            fault_class="spoof_replay",
            zone="chassis",
            channel="vcan_test_spoof_replay",
            target_ids=[0x0200],
            start_s=0.0,
            end_s=0.0,
        )
    ]
    injector = FaultInjector(schedule, tmp_path / "log.jsonl", seed=1, backend="virtual")
    injector.record_observed("vcan_test_spoof_replay", 0x0200, b"\x01\x02\x03")
    try:
        await injector.run()
        msg = rx.recv(timeout=1.0)
        assert msg is not None
        assert bytes(msg.data) == b"\x01\x02\x03"
    finally:
        injector.close()
        rx.shutdown()
