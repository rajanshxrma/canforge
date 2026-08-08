import json

import pytest

from canforge.replay import DriveCycleReplayer
from canforge.transport import get_bus


@pytest.mark.asyncio
async def test_replay_sends_all_frames_in_order(tmp_path):
    frames = [
        {"ts": 0.0, "id": "0100", "dlc": 8, "data": "0000000000000000"},
        {"ts": 0.01, "id": "0110", "dlc": 8, "data": "0100000000000000"},
        {"ts": 0.02, "id": "0100", "dlc": 8, "data": "0200000000000000"},
    ]
    jsonl_path = tmp_path / "drive_cycle_powertrain.jsonl"
    with jsonl_path.open("w") as f:
        for rec in frames:
            f.write(json.dumps(rec) + "\n")

    rx = get_bus("vcan_test_replay", "virtual")
    replayer = DriveCycleReplayer("vcan_test_replay", jsonl_path, backend="virtual", speed=50.0)
    try:
        await replayer.run()
        received = []
        while True:
            msg = rx.recv(timeout=0.5)
            if msg is None:
                break
            received.append(msg)
        assert len(received) == 3
        assert [m.arbitration_id for m in received] == [0x100, 0x110, 0x100]
        assert replayer.sent_count == 3
    finally:
        rx.shutdown()


@pytest.mark.asyncio
async def test_replay_respects_max_ts_truncation(tmp_path):
    frames = [{"ts": t, "id": "0100", "dlc": 1, "data": "00"} for t in (0.0, 1.0, 2.0, 3.0)]
    jsonl_path = tmp_path / "drive_cycle_powertrain.jsonl"
    with jsonl_path.open("w") as f:
        for rec in frames:
            f.write(json.dumps(rec) + "\n")

    replayer = DriveCycleReplayer(
        "vcan_test_replay_trunc", jsonl_path, backend="virtual", speed=1000.0, max_ts=1.5
    )
    await replayer.run()
    assert replayer.sent_count == 2  # ts=0.0 and ts=1.0 only


class _AlwaysDrop:
    def intercept(self, channel: str, arbitration_id: int, now: float) -> bool:
        return True


@pytest.mark.asyncio
async def test_replay_honors_fault_injector_interception(tmp_path):
    frames = [{"ts": 0.0, "id": "0100", "dlc": 1, "data": "00"}]
    jsonl_path = tmp_path / "drive_cycle_powertrain.jsonl"
    with jsonl_path.open("w") as f:
        f.write(json.dumps(frames[0]) + "\n")

    rx = get_bus("vcan_test_replay_drop", "virtual")
    replayer = DriveCycleReplayer(
        "vcan_test_replay_drop",
        jsonl_path,
        backend="virtual",
        speed=1000.0,
        fault_injector=_AlwaysDrop(),
    )
    try:
        await replayer.run()
        assert replayer.sent_count == 0
        assert replayer.dropped_count == 1
        assert rx.recv(timeout=0.2) is None
    finally:
        rx.shutdown()
