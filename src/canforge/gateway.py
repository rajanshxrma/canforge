"""The gateway ECU: relays specific real signals across zone buses.

Listens on the source channel(s) named in its `RelayRule`s, and for every
frame whose arbitration ID matches a rule, re-transmits it on the rule's
destination channel under the rule's dest_id -- a brand-new, gateway-owned
ID, never the original source ID. That's deliberate: it's what lets a
monitor watching the destination bus tell a gateway-relayed frame apart
from a native frame on that bus by ID alone.
"""

from __future__ import annotations

import asyncio
import logging

import can

from .topology import RelayRule
from .transport import Backend, get_bus

logger = logging.getLogger(__name__)


class GatewayNode:
    def __init__(
        self,
        relay_rules: list[RelayRule],
        backend: Backend = "virtual",
        recv_timeout_s: float = 0.02,
        buses: dict[str, can.BusABC] | None = None,
    ):
        self.relay_rules = relay_rules
        self.backend = backend
        self.recv_timeout_s = recv_timeout_s
        self._external_buses = buses or {}
        self.relayed_count = 0

        self._rules_by_source: dict[tuple[str, int], list[RelayRule]] = {}
        for rule in relay_rules:
            key = (self._channel_for(rule.source_zone), rule.source_id)
            self._rules_by_source.setdefault(key, []).append(rule)

    @staticmethod
    def _channel_for(zone) -> str:
        from .topology import ZONE_CHANNELS

        return ZONE_CHANNELS[zone]

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        source_channels = {src_channel for (src_channel, _) in self._rules_by_source}
        dest_channels = {self._channel_for(rule.dest_zone) for rule in self.relay_rules}

        owned: list[can.BusABC] = []
        recv_buses: dict[str, can.BusABC] = {}
        send_buses: dict[str, can.BusABC] = {}
        try:
            for ch in source_channels:
                bus = self._external_buses.get(ch) or get_bus(ch, self.backend)
                if ch not in self._external_buses:
                    owned.append(bus)
                recv_buses[ch] = bus
            for ch in dest_channels:
                bus = self._external_buses.get(ch) or get_bus(ch, self.backend)
                if ch not in self._external_buses:
                    owned.append(bus)
                send_buses[ch] = bus

            tasks = [
                asyncio.create_task(self._pump(ch, bus, send_buses, stop_event))
                for ch, bus in recv_buses.items()
            ]
            await asyncio.gather(*tasks)
        finally:
            for bus in owned:
                bus.shutdown()

    async def _pump(
        self,
        source_channel: str,
        bus: can.BusABC,
        send_buses: dict[str, can.BusABC],
        stop_event: asyncio.Event | None,
    ) -> None:
        while stop_event is None or not stop_event.is_set():
            msg = await asyncio.to_thread(bus.recv, self.recv_timeout_s)
            if msg is None:
                continue
            rules = self._rules_by_source.get((source_channel, msg.arbitration_id))
            if not rules:
                continue
            for rule in rules:
                dest_channel = self._channel_for(rule.dest_zone)
                dest_bus = send_buses[dest_channel]
                relayed = can.Message(
                    arbitration_id=rule.dest_id,
                    data=msg.data,
                    dlc=msg.dlc,
                    is_extended_id=False,
                )
                dest_bus.send(relayed)
                self.relayed_count += 1
                logger.debug(
                    "gateway relayed %s: %s:0x%03x -> %s:0x%03x",
                    rule.name,
                    source_channel,
                    rule.source_id,
                    dest_channel,
                    rule.dest_id,
                )
