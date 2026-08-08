"""A minimal ISO 15765-2 (ISO-TP) diagnostic query/response service.

Real vehicles expose UDS-style diagnostics over CAN using ISO-TP to carry
payloads bigger than a single 8-byte frame. This module implements the two
framing types actually exercised by canforge's one diagnostic service --
single-frame (payload <= 7 bytes) and multi-frame (first-frame +
consecutive-frames) -- per ISO 15765-2's PCI (Protocol Control Information)
byte layout:

    single frame:      0x0L <data...>            L = length, 0..7
    first frame:        0x1L LL <data...>         12-bit length across 2 bytes
    consecutive frame:  0x2N <data...>             N = sequence nibble, wraps 0-15

This implementation does NOT send flow-control frames (PCI 0x3...) -- it
assumes the receiver's buffer is always ready, a documented simplification
(see README Limitations). Real ISO-TP stacks negotiate block size and
separation time via flow control; canforge's diagnostic payloads are small
JSON summaries that fit in a handful of frames, so this is a real but
deliberately simplified implementation, not a certified UDS/ISO-TP stack.

`IsoTpDiagResponder` is the only thing in this project allowed to transmit
from the safety-monitor's side: it answers a fixed single-frame diagnostic
request ("give me your current fault summary") with the monitor's live
`get_summary()` JSON, ISO-TP-framed.
"""

from __future__ import annotations

import asyncio
import json
import logging

import can

from .monitor import SafetyMonitor
from .transport import Backend, get_bus

logger = logging.getLogger(__name__)

DIAG_REQUEST_ID = 0x7A8
DIAG_RESPONSE_ID = 0x7A9
SERVICE_GET_FAULT_SUMMARY = 0x01


def encode_isotp(payload: bytes) -> list[bytes]:
    """Frame `payload` into a list of 8-byte CAN data fields, ISO-TP style."""
    if len(payload) <= 7:
        pci = bytes([len(payload)])
        return [(pci + payload).ljust(8, b"\x00")]

    frames = []
    total_len = len(payload)
    if total_len > 0xFFF:
        raise ValueError("payload too large for 12-bit ISO-TP length field")
    first_pci = bytes([0x10 | ((total_len >> 8) & 0x0F), total_len & 0xFF])
    frames.append((first_pci + payload[:6]).ljust(8, b"\x00"))

    remaining = payload[6:]
    seq = 1
    while remaining:
        chunk, remaining = remaining[:7], remaining[7:]
        cf_pci = bytes([0x20 | (seq & 0x0F)])
        frames.append((cf_pci + chunk).ljust(8, b"\x00"))
        seq += 1
    return frames


class IsoTpDecoder:
    """Reassembles a sequence of ISO-TP-framed CAN data fields back into bytes."""

    def __init__(self) -> None:
        self._buffer: bytearray | None = None
        self._expected_len: int = 0
        self._next_seq: int = 1

    def feed(self, data: bytes) -> bytes | None:
        """Feed one CAN frame's data bytes. Returns the full payload once
        reassembly completes, else None."""
        if not data:
            return None
        pci_type = data[0] >> 4
        if pci_type == 0x0:
            length = data[0] & 0x0F
            return bytes(data[1 : 1 + length])
        elif pci_type == 0x1:
            length = ((data[0] & 0x0F) << 8) | data[1]
            self._buffer = bytearray(data[2:8])
            self._expected_len = length
            self._next_seq = 1
            return None
        elif pci_type == 0x2:
            if self._buffer is None:
                return None  # consecutive frame with no first frame: ignore
            seq = data[0] & 0x0F
            if seq != (self._next_seq & 0x0F):
                logger.warning("isotp: out-of-order consecutive frame, resetting")
                self._buffer = None
                return None
            self._buffer.extend(data[1:8])
            self._next_seq += 1
            if len(self._buffer) >= self._expected_len:
                result = bytes(self._buffer[: self._expected_len])
                self._buffer = None
                return result
            return None
        return None


class IsoTpDiagResponder:
    """Listens for diagnostic requests on one channel and answers with the
    safety monitor's live fault summary, ISO-TP-framed. Never transmits
    anything else -- the one exception to "the monitor never transmits."
    """

    def __init__(
        self,
        channel: str,
        monitor: SafetyMonitor,
        backend: Backend = "virtual",
        request_id: int = DIAG_REQUEST_ID,
        response_id: int = DIAG_RESPONSE_ID,
    ):
        self.channel = channel
        self.monitor = monitor
        self.backend = backend
        self.request_id = request_id
        self.response_id = response_id
        self.responses_sent = 0

    async def run(self, duration_s: float, stop_event: asyncio.Event | None = None) -> None:
        bus = get_bus(self.channel, self.backend)
        loop = asyncio.get_event_loop()
        start = loop.time()
        try:
            while loop.time() - start < duration_s:
                if stop_event is not None and stop_event.is_set():
                    break
                msg = await asyncio.to_thread(bus.recv, 0.02)
                if msg is None or msg.arbitration_id != self.request_id:
                    continue
                data = bytes(msg.data)
                if not data or data[0] & 0x0F == 0:
                    continue
                service = data[1] if len(data) > 1 else None
                if service != SERVICE_GET_FAULT_SUMMARY:
                    continue

                payload = json.dumps(self.monitor.get_summary()).encode("utf-8")
                for frame_data in encode_isotp(payload):
                    response = can.Message(
                        arbitration_id=self.response_id,
                        data=frame_data,
                        is_extended_id=False,
                        dlc=8,
                    )
                    bus.send(response)
                self.responses_sent += 1
        finally:
            bus.shutdown()


def build_request_frame() -> can.Message:
    """A ready-to-send single-frame diagnostic request for
    SERVICE_GET_FAULT_SUMMARY, for clients/tests."""
    payload = bytes([SERVICE_GET_FAULT_SUMMARY])
    frame_data = encode_isotp(payload)[0]
    return can.Message(arbitration_id=DIAG_REQUEST_ID, data=frame_data, is_extended_id=False, dlc=8)
