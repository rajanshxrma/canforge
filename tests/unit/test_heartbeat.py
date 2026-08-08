import pytest

from canforge.heartbeat import HeartbeatSender
from canforge.transport import get_bus


@pytest.mark.asyncio
async def test_heartbeat_sends_rolling_sequence_counter():
    rx = get_bus("vcan_test_hb", "virtual")
    sender = HeartbeatSender("vcan_test_hb", 0x700, period_s=0.01, backend="virtual")
    try:
        await sender.run(duration_s=0.05)
        received = []
        while True:
            msg = rx.recv(timeout=0.2)
            if msg is None:
                break
            received.append(msg)
        assert len(received) >= 3
        seqs = [m.data[0] for m in received]
        assert seqs == list(range(len(seqs)))  # 0, 1, 2, ... rolling counter
        assert sender.sent_count == len(received)
    finally:
        rx.shutdown()


class _DropEvery:
    """Drops every Nth transmission attempt, without affecting seq counting."""

    def __init__(self, n: int):
        self.n = n
        self.calls = 0

    def intercept(self, channel: str, arbitration_id: int, now: float) -> bool:
        self.calls += 1
        return self.calls % self.n == 0


@pytest.mark.asyncio
async def test_heartbeat_seq_still_increments_on_drop():
    rx = get_bus("vcan_test_hb_drop", "virtual")
    injector = _DropEvery(2)
    sender = HeartbeatSender(
        "vcan_test_hb_drop", 0x700, period_s=0.01, backend="virtual", fault_injector=injector
    )
    try:
        await sender.run(duration_s=0.05)
        received = []
        while True:
            msg = rx.recv(timeout=0.2)
            if msg is None:
                break
            received.append(msg)
        seqs = [m.data[0] for m in received]
        # every other sequence number should be missing (dropped), but the
        # ones that arrive should still show a gap, not a compacted 0,1,2...
        assert seqs == [s for s in range(len(seqs) * 2) if s % 2 == 0][: len(seqs)]
        assert sender.dropped_count > 0
    finally:
        rx.shutdown()
