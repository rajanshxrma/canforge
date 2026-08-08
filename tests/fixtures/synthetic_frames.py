"""Synthetic CAN traffic fixtures for tests.

These are NOT the real HCRL Car Hacking Dataset. `data/raw/normal_run_data.txt`
is registration-gated at the source and gitignored in this repo, so CI never
touches it. Every automated test (unit/integration/system, including on
GitHub Actions' `ubuntu-latest` runners) exercises this module's small,
clearly-synthetic, hand-specified frames instead -- realistic automotive
ID ranges, periods, and DLCs, generated deterministically, not recorded from
any real vehicle.
"""

from __future__ import annotations

import json
from pathlib import Path

# 3 IDs per zone, in the same tier1/tier2/tier3 -> powertrain/chassis/body
# shape `scripts/prepare_drive_cycle.py` produces from the real dataset, but
# with small round-number periods chosen for fast, readable tests.
SYNTHETIC_ZONE_IDS: dict[str, list[str]] = {
    "powertrain": ["0100", "0110", "0120"],
    "chassis": ["0200", "0210", "0220"],
    "body": ["0300", "0310", "0320"],
}

SYNTHETIC_PERIODS_S: dict[str, float] = {
    "0100": 0.010,
    "0110": 0.010,
    "0120": 0.020,
    "0200": 0.020,
    "0210": 0.050,
    "0220": 0.050,
    "0300": 0.100,
    "0310": 0.100,
    "0320": 0.200,
}


def build_synthetic_id_profiles() -> dict[str, dict]:
    """A small, hand-specified id_profiles.json-shaped dict for tests."""
    profiles: dict[str, dict] = {}
    rank = 0
    for tier, zone in enumerate(("powertrain", "chassis", "body"), start=1):
        for arb_id in SYNTHETIC_ZONE_IDS[zone]:
            period = SYNTHETIC_PERIODS_S[arb_id]
            count = int(60.0 / period)  # as if from a 60s synthetic capture
            profiles[arb_id] = {
                "zone": zone,
                "tier": tier,
                "rank": rank,
                "count": count,
                "median_period_s": period,
                "jitter_s": period * 0.01,
                "dlc": 8,
                "dlc_is_constant": True,
                "value_envelope": {str(i): [0, 255] for i in range(8)},
            }
            rank += 1
    return profiles


def build_synthetic_drive_cycle(zone: str, duration_s: float = 5.0) -> list[dict]:
    """Deterministic synthetic frames for one zone, timestamps relative to 0."""
    frames = []
    for arb_id in SYNTHETIC_ZONE_IDS[zone]:
        period = SYNTHETIC_PERIODS_S[arb_id]
        ts = 0.0
        counter = 0
        while ts < duration_s:
            data = bytes([counter % 256, 0xAA, 0xBB, 0xCC, 0x00, 0x00, 0x00, 0x00])
            frames.append({"ts": round(ts, 6), "id": arb_id, "dlc": 8, "data": data.hex()})
            ts += period
            counter += 1
    frames.sort(key=lambda r: r["ts"])
    return frames


def write_synthetic_drive_cycles(out_dir: Path, duration_s: float = 5.0) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for zone in SYNTHETIC_ZONE_IDS:
        frames = build_synthetic_drive_cycle(zone, duration_s=duration_s)
        path = out_dir / f"drive_cycle_{zone}.jsonl"
        with path.open("w") as f:
            for rec in frames:
                f.write(json.dumps(rec) + "\n")
    profiles_path = out_dir / "id_profiles.json"
    profiles_path.write_text(json.dumps(build_synthetic_id_profiles(), indent=2, sort_keys=True))
