"""Static description of canforge's 3-zone virtual CAN network.

canforge simulates a small in-vehicle network with three physically separate
CAN buses, plus a gateway ECU that bridges specific signals across them and a
safety-monitor ECU that has read-only visibility into all three.

IMPORTANT: the mapping of real HCRL dataset arbitration IDs to zones below is
a *frequency-based partition*, not a verified function mapping. There is no
public DBC file for the HCRL Car Hacking Dataset's IDs, so canforge has no
ground truth for what any given ID actually controls on the real vehicle it
was captured from. `scripts/prepare_drive_cycle.py` ranks IDs by observed
message-volume (frames/sec) into terciles and assigns:

    tier1 (highest frequency)  -> powertrain (vcan0)
    tier2 (mid frequency)      -> chassis/ADAS (vcan1)
    tier3 (lowest frequency)   -> body (vcan2)

This rests on a real but genuinely arbitrary premise: powertrain control
loops (engine, transmission) tend to run at the tightest periods on a real
vehicle bus, ADAS/chassis sensor fusion runs slower, and body/comfort
messages (doors, lights, HVAC) are the least frequent. It is a plausible
zone assignment, not a confirmed one -- see README Limitations.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Zone(StrEnum):
    POWERTRAIN = "powertrain"
    CHASSIS = "chassis"
    BODY = "body"


# Zone -> virtual/real CAN channel name. Also used verbatim as the SocketCAN
# interface name when --backend socketcan is used (see entrypoint.sh).
ZONE_CHANNELS: dict[Zone, str] = {
    Zone.POWERTRAIN: "vcan0",
    Zone.CHASSIS: "vcan1",
    Zone.BODY: "vcan2",
}

CHANNEL_ZONES: dict[str, Zone] = {v: k for k, v in ZONE_CHANNELS.items()}

ALL_CHANNELS: list[str] = list(ZONE_CHANNELS.values())

# --- Synthetic heartbeat IDs -------------------------------------------------
# One synthetic heartbeat message per zone, carrying a 1-byte rolling
# sequence counter in byte 0. These IDs are chosen well outside the observed
# HCRL ID range (all observed IDs in normal_run_data.txt are <= 0x5ff) so
# they never collide with real replayed traffic on the same bus.
HEARTBEAT_IDS: dict[Zone, int] = {
    Zone.POWERTRAIN: 0x700,
    Zone.CHASSIS: 0x710,
    Zone.BODY: 0x720,
}

HEARTBEAT_PERIOD_S: float = 0.050  # 50ms nominal period, all zones
HEARTBEAT_DLC: int = 8

# --- Gateway relay rules ------------------------------------------------------
# The gateway relays two real (replayed) signals from vcan0/vcan1 onto vcan2
# under brand-new gateway-owned IDs -- it never reuses the source arbitration
# ID on the destination bus, so a monitor watching vcan2 can tell a
# gateway-relayed frame apart from a native body-zone frame by ID alone.
#
# "adas_object_list" and "battery_soc_status" are illustrative labels for
# the specific tier2/tier1 IDs picked as the relay's source signals -- see
# the frequency-partition disclaimer above. They are not verified to carry
# those semantics in the real vehicle the HCRL dataset was captured from.


@dataclass(frozen=True)
class RelayRule:
    name: str
    source_zone: Zone
    source_id: int
    dest_zone: Zone
    dest_id: int


# Gateway-owned destination IDs, also chosen outside the observed HCRL range
# and outside the heartbeat ID range above, so they never collide with either.
GATEWAY_ADAS_OBJECT_LIST_DEST_ID = 0x7A0
GATEWAY_BATTERY_SOC_STATUS_DEST_ID = 0x7A1

# Populated at runtime by orchestrator.py once id_profiles.json is loaded,
# since the actual source IDs depend on the processed drive-cycle data.
# build_relay_rules() below is the real constructor used everywhere.


def build_relay_rules(id_profiles: dict) -> list[RelayRule]:
    """Build the two gateway relay rules from a loaded id_profiles.json.

    Picks the single highest-volume tier2 (chassis) ID as the
    "adas_object_list" source and the single highest-volume tier1
    (powertrain) ID as the "battery_soc_status" source -- the two most
    frequently-transmitted signals in each source zone, on the theory that
    a gateway is most interesting to model when relaying a signal other
    zones would actually care about seeing promptly.
    """
    chassis_ids = [
        (hex_id, p) for hex_id, p in id_profiles.items() if p["zone"] == Zone.CHASSIS.value
    ]
    powertrain_ids = [
        (hex_id, p) for hex_id, p in id_profiles.items() if p["zone"] == Zone.POWERTRAIN.value
    ]
    if not chassis_ids or not powertrain_ids:
        raise ValueError("id_profiles.json must contain both chassis and powertrain IDs")

    adas_source_hex = max(chassis_ids, key=lambda kv: kv[1]["count"])[0]
    battery_source_hex = max(powertrain_ids, key=lambda kv: kv[1]["count"])[0]

    return [
        RelayRule(
            name="adas_object_list",
            source_zone=Zone.CHASSIS,
            source_id=int(adas_source_hex, 16),
            dest_zone=Zone.BODY,
            dest_id=GATEWAY_ADAS_OBJECT_LIST_DEST_ID,
        ),
        RelayRule(
            name="battery_soc_status",
            source_zone=Zone.POWERTRAIN,
            source_id=int(battery_source_hex, 16),
            dest_zone=Zone.BODY,
            dest_id=GATEWAY_BATTERY_SOC_STATUS_DEST_ID,
        ),
    ]


# --- Bus-off "owner groups" ---------------------------------------------------
# vcan has no physical-layer error model, so canforge's bus-off fault targets
# a group of IDs treated as owned by one logical ECU per zone: that zone's
# heartbeat ID plus the two highest-volume real IDs in that zone. Silencing
# all IDs in a group simultaneously is the externally-observable signature of
# a real bus-off event (ISO 11898-1: a bus-off node stops all transmission).
def build_owner_groups(id_profiles: dict) -> dict[Zone, list[int]]:
    groups: dict[Zone, list[int]] = {}
    for zone in Zone:
        zone_real_ids = [
            (hex_id, p) for hex_id, p in id_profiles.items() if p["zone"] == zone.value
        ]
        zone_real_ids.sort(key=lambda kv: kv[1]["count"], reverse=True)
        top_two = [int(hex_id, 16) for hex_id, _ in zone_real_ids[:2]]
        groups[zone] = [HEARTBEAT_IDS[zone], *top_two]
    return groups


# --- Monitor tunables (stated as chosen, not derived) -------------------------
MONITOR_TICK_S = 0.010  # 10ms sweep tick
DEADLINE_MULTIPLIER = 1.5  # deadline-miss if now - last_seen > 1.5x nominal period
BUS_OFF_CORRELATION_WINDOW_S = 0.200  # 200ms sliding window for bus-off escalation
BUS_OFF_MIN_DISTINCT_IDS = 3
SPOOF_PERIOD_TOLERANCE = 0.30  # 30% relative deviation from learned period
