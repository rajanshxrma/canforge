import json

import can

from canforge.monitor import SafetyMonitor
from canforge.topology import HEARTBEAT_IDS, HEARTBEAT_PERIOD_S, Zone

SYNTH_PROFILES = {
    "0100": {
        "zone": "powertrain",
        "count": 1000,
        "median_period_s": 0.010,
        "dlc": 8,
        "value_envelope": {"0": [0, 10], "1": [100, 200]},
    }
}


def make_monitor(tmp_path, profiles=None, relay_rules=None):
    return SafetyMonitor(
        channels=["vcan0", "vcan1", "vcan2"],
        id_profiles=profiles if profiles is not None else SYNTH_PROFILES,
        heartbeat_ids=HEARTBEAT_IDS,
        heartbeat_period_s=HEARTBEAT_PERIOD_S,
        relay_rules=relay_rules or [],
        backend="virtual",
        log_path=tmp_path / "faults.jsonl",
    )


def read_log(path):
    return [json.loads(line) for line in path.read_text().strip().splitlines() if line]


def test_builds_signal_table_from_profiles_and_heartbeats(tmp_path):
    mon = make_monitor(tmp_path)
    assert ("vcan0", 0x100) in mon.signals
    for zone, hb_id in HEARTBEAT_IDS.items():
        from canforge.topology import ZONE_CHANNELS

        assert (ZONE_CHANNELS[zone], hb_id) in mon.signals


def test_heartbeat_sequence_gap_detected(tmp_path):
    log_path = tmp_path / "faults.jsonl"
    mon = make_monitor(tmp_path)
    mon.set_sim_start(0.0)
    hb_channel = "vcan0"
    hb_id = HEARTBEAT_IDS[Zone.POWERTRAIN]

    msg0 = can.Message(arbitration_id=hb_id, data=bytes([0] + [0] * 7), is_extended_id=False)
    mon.on_receive(hb_channel, msg0, wall_now=1.0)
    # skip seq 1 entirely -> gap
    msg2 = can.Message(arbitration_id=hb_id, data=bytes([2] + [0] * 7), is_extended_id=False)
    mon.on_receive(hb_channel, msg2, wall_now=1.02)
    mon._log_fh.close()

    records = read_log(log_path)
    spoof_records = [r for r in records if r["fault_class"] == "spoofed_id"]
    assert any("sequence collision" in r["detail"] for r in spoof_records)


def test_value_envelope_violation_detected(tmp_path):
    log_path = tmp_path / "faults.jsonl"
    mon = make_monitor(tmp_path)
    mon.set_sim_start(0.0)
    msg = can.Message(
        arbitration_id=0x100, data=bytes([255, 150, 0, 0, 0, 0, 0, 0]), is_extended_id=False
    )
    mon.on_receive("vcan0", msg, wall_now=1.0)
    mon._log_fh.close()

    records = read_log(log_path)
    assert any("outside learned envelope" in r["detail"] for r in records)


def test_deadline_miss_detected_on_sweep(tmp_path):
    log_path = tmp_path / "faults.jsonl"
    mon = make_monitor(tmp_path)
    mon.set_sim_start(0.0)
    msg = can.Message(
        arbitration_id=0x100, data=bytes([5, 150, 0, 0, 0, 0, 0, 0]), is_extended_id=False
    )
    mon.on_receive("vcan0", msg, wall_now=1.0)
    # period=10ms, deadline multiplier 1.5x -> deadline at 15ms; sweep far past it
    mon.sweep(wall_now=1.5)
    mon._log_fh.close()

    records = read_log(log_path)
    dropped = [r for r in records if r["fault_class"] == "dropped_frame"]
    assert len(dropped) == 1
    assert dropped[0]["arbitration_id"] == "0100"


def test_deadline_miss_not_flagged_twice_without_new_receipt(tmp_path):
    log_path = tmp_path / "faults.jsonl"
    mon = make_monitor(tmp_path)
    mon.set_sim_start(0.0)
    msg = can.Message(
        arbitration_id=0x100, data=bytes([5, 150, 0, 0, 0, 0, 0, 0]), is_extended_id=False
    )
    mon.on_receive("vcan0", msg, wall_now=1.0)
    mon.sweep(wall_now=1.5)
    mon.sweep(wall_now=1.6)
    mon.sweep(wall_now=1.7)
    mon._log_fh.close()

    records = read_log(log_path)
    dropped = [r for r in records if r["fault_class"] == "dropped_frame"]
    assert len(dropped) == 1  # only flagged once until it's seen again


def test_bus_off_correlation_escalates_after_three_distinct_ids(tmp_path):
    log_path = tmp_path / "faults.jsonl"
    profiles = {
        "0100": {
            "zone": "powertrain",
            "count": 1000,
            "median_period_s": 0.010,
            "dlc": 8,
            "value_envelope": {},
        },
        "0110": {
            "zone": "powertrain",
            "count": 900,
            "median_period_s": 0.010,
            "dlc": 8,
            "value_envelope": {},
        },
    }
    mon = make_monitor(tmp_path, profiles=profiles)
    mon.set_sim_start(0.0)

    for arb_id in (0x100, 0x110, HEARTBEAT_IDS[Zone.POWERTRAIN]):
        msg = can.Message(arbitration_id=arb_id, data=bytes(8), is_extended_id=False)
        mon.on_receive("vcan0", msg, wall_now=1.0)

    # all three go silent; sweep well past their deadlines within the 200ms window
    mon.sweep(wall_now=1.1)
    mon._log_fh.close()

    records = read_log(log_path)
    bus_off = [r for r in records if r["fault_class"] == "bus_off"]
    assert len(bus_off) == 1
    assert "bus_off_suspected" in bus_off[0]["detail"]


def test_gateway_relay_dest_id_is_monitored(tmp_path):
    from canforge.topology import RelayRule

    rule = RelayRule(
        name="adas_object_list",
        source_zone=Zone.CHASSIS,
        source_id=0x0200,
        dest_zone=Zone.BODY,
        dest_id=0x7A0,
    )
    profiles = {
        "0200": {
            "zone": "chassis",
            "count": 500,
            "median_period_s": 0.02,
            "dlc": 8,
            "value_envelope": {},
        },
    }
    mon = make_monitor(tmp_path, profiles=profiles, relay_rules=[rule])
    assert ("vcan2", 0x7A0) in mon.signals
    assert mon.signals[("vcan2", 0x7A0)].kind == "gateway_relay"
