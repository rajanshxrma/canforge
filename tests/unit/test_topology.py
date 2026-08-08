from canforge.topology import (
    ALL_CHANNELS,
    CHANNEL_ZONES,
    HEARTBEAT_IDS,
    ZONE_CHANNELS,
    Zone,
    build_owner_groups,
    build_relay_rules,
)

FAKE_PROFILES = {
    "0350": {"zone": "powertrain", "count": 5000},
    "0100": {"zone": "powertrain", "count": 3000},
    "02c0": {"zone": "chassis", "count": 2000},
    "0200": {"zone": "chassis", "count": 1500},
    "0430": {"zone": "body", "count": 500},
    "0440": {"zone": "body", "count": 400},
}


def test_zone_channel_bijection():
    assert set(ZONE_CHANNELS.keys()) == set(Zone)
    assert set(CHANNEL_ZONES.values()) == set(Zone)
    assert len(ALL_CHANNELS) == 3
    for zone, channel in ZONE_CHANNELS.items():
        assert CHANNEL_ZONES[channel] == zone


def test_heartbeat_ids_dont_collide_with_observed_hcrl_range():
    # every real HCRL normal_run_data.txt arbitration ID is <= 0x5ff
    for hb_id in HEARTBEAT_IDS.values():
        assert hb_id > 0x5FF


def test_build_relay_rules_never_reuses_source_id_on_dest():
    rules = build_relay_rules(FAKE_PROFILES)
    assert len(rules) == 2
    for rule in rules:
        assert rule.source_id != rule.dest_id
        assert rule.dest_zone == Zone.BODY

    adas_rule = next(r for r in rules if r.name == "adas_object_list")
    assert adas_rule.source_zone == Zone.CHASSIS
    assert adas_rule.source_id == 0x02C0  # highest-count chassis id in fixture

    battery_rule = next(r for r in rules if r.name == "battery_soc_status")
    assert battery_rule.source_zone == Zone.POWERTRAIN
    assert battery_rule.source_id == 0x0350  # highest-count powertrain id in fixture


def test_build_owner_groups_has_at_least_three_ids_per_zone():
    groups = build_owner_groups(FAKE_PROFILES)
    for zone in Zone:
        assert len(groups[zone]) >= 3
        assert HEARTBEAT_IDS[zone] in groups[zone]
