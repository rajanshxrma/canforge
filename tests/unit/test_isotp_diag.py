import asyncio
import json

import pytest

from canforge.isotp_diag import (
    DIAG_RESPONSE_ID,
    IsoTpDecoder,
    IsoTpDiagResponder,
    build_request_frame,
    encode_isotp,
)
from canforge.monitor import SafetyMonitor
from canforge.topology import HEARTBEAT_IDS, HEARTBEAT_PERIOD_S
from canforge.transport import get_bus


def test_single_frame_round_trip():
    payload = b"\x01\x02\x03"
    frames = encode_isotp(payload)
    assert len(frames) == 1
    assert frames[0][0] == len(payload)  # PCI type 0 nibble is 0, length in low nibble

    decoder = IsoTpDecoder()
    result = decoder.feed(frames[0])
    assert result == payload


def test_multi_frame_round_trip():
    payload = bytes(range(50))  # forces first-frame + consecutive frames
    frames = encode_isotp(payload)
    assert len(frames) > 1
    assert frames[0][0] >> 4 == 0x1  # first frame PCI type

    decoder = IsoTpDecoder()
    result = None
    for f in frames:
        result = decoder.feed(f) or result
    assert result == payload


def test_multi_frame_sequence_numbers_wrap_correctly():
    payload = bytes(range(200))  # forces > 16 consecutive frames -> seq wraps
    frames = encode_isotp(payload)
    decoder = IsoTpDecoder()
    result = None
    for f in frames:
        out = decoder.feed(f)
        if out is not None:
            result = out
    assert result == payload


@pytest.mark.asyncio
async def test_diag_responder_answers_fault_summary_request():
    channel = "vcan_test_diag"
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmpdir:
        monitor = SafetyMonitor(
            channels=[channel],
            id_profiles={},
            heartbeat_ids=HEARTBEAT_IDS,
            heartbeat_period_s=HEARTBEAT_PERIOD_S,
            relay_rules=[],
            backend="virtual",
            log_path=Path(tmpdir) / "faults.jsonl",
        )
        responder = IsoTpDiagResponder(channel, monitor, backend="virtual")
        stop_event = asyncio.Event()
        task = asyncio.create_task(responder.run(duration_s=2.0, stop_event=stop_event))

        tx = get_bus(channel, "virtual")
        rx = get_bus(channel, "virtual")
        await asyncio.sleep(0.05)
        tx.send(build_request_frame())

        decoder = IsoTpDecoder()
        result = None
        for _ in range(10):
            msg = await asyncio.to_thread(rx.recv, 0.3)
            if msg is None:
                continue
            if msg.arbitration_id != DIAG_RESPONSE_ID:
                continue
            result = decoder.feed(bytes(msg.data)) or result
            if result is not None:
                break

        stop_event.set()
        await asyncio.wait_for(task, timeout=1.0)
        tx.shutdown()
        rx.shutdown()
        monitor._log_fh.close()

        assert result is not None
        summary = json.loads(result.decode("utf-8"))
        assert "total_faults" in summary
        assert "monitored_signals" in summary
        assert responder.responses_sent == 1
