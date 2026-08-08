#!/usr/bin/env python3
"""Build per-zone drive-cycle replay files from the real HCRL normal_run_data.

Input:  data/raw/normal_run_data.txt (real HCRL Car Hacking Dataset,
        attack-free run, downloaded from
        https://ocslab.hksecurity.net/Datasets/car-hacking-dataset)

Output: data/processed/drive_cycle_<zone>.jsonl  (one JSON object per frame,
        one file per zone, sorted by relative timestamp)
        data/processed/id_profiles.json          (per-ID timing/value profile
        used by the safety monitor and the gateway relay rules)

Zone assignment: every distinct arbitration ID observed in the raw file is
ranked by message count (proxy for transmission frequency) and split into
terciles. This is a FREQUENCY-BASED PARTITION, not a verified function
mapping -- there is no public DBC for this dataset's IDs. See
canforge.topology module docstring and README Limitations for the full
disclaimer.

    tier1 (highest count tercile) -> powertrain
    tier2 (middle count tercile)  -> chassis
    tier3 (lowest count tercile)  -> body

Raw line format (one real example):

    Timestamp: 1479121434.850202        ID: 0350    000    DLC: 8    05 28 84 66 6d 00 00 a2

parsed as: unix timestamp, hex arbitration ID, a constant flags field
(always "000" in this file -- standard-frame, not remote-frame), DLC, then
that many hex data bytes.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path

LINE_RE = re.compile(
    r"Timestamp:\s+(?P<ts>[\d.]+)\s+ID:\s+(?P<id>[0-9a-fA-F]+)\s+\d+\s+"
    r"DLC:\s+(?P<dlc>\d+)\s*(?P<data>.*)"
)

ZONE_BY_TIER = {1: "powertrain", 2: "chassis", 3: "body"}


def parse_raw_file(path: Path):
    """Yield (timestamp: float, arb_id: int, dlc: int, data: bytes) tuples."""
    n_total = 0
    n_parsed = 0
    with path.open("r", encoding="utf-8", errors="strict") as f:
        for line in f:
            n_total += 1
            m = LINE_RE.match(line)
            if not m:
                continue
            ts = float(m.group("ts"))
            arb_id = int(m.group("id"), 16)
            dlc = int(m.group("dlc"))
            data_str = m.group("data").strip()
            data_bytes = bytes.fromhex(data_str.replace(" ", "")) if data_str else b""
            n_parsed += 1
            yield ts, arb_id, dlc, data_bytes
    print(f"parsed {n_parsed}/{n_total} lines ({n_total - n_parsed} skipped as malformed)")


def build_profiles(frames: list[tuple[float, int, int, bytes]]) -> dict[int, dict]:
    by_id: dict[int, list[tuple[float, int, bytes]]] = defaultdict(list)
    for ts, arb_id, dlc, data in frames:
        by_id[arb_id].append((ts, dlc, data))

    # Rank by message count, descending, then split into terciles.
    counts = {arb_id: len(rows) for arb_id, rows in by_id.items()}
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    n = len(ranked)
    tier_boundaries = (n // 3, 2 * (n // 3))

    profiles: dict[int, dict] = {}
    for rank, (arb_id, count) in enumerate(ranked):
        if rank < tier_boundaries[0]:
            tier = 1
        elif rank < tier_boundaries[1]:
            tier = 2
        else:
            tier = 3
        zone = ZONE_BY_TIER[tier]

        rows = sorted(by_id[arb_id], key=lambda r: r[0])
        timestamps = [r[0] for r in rows]
        inter_arrivals = (
            [b - a for a, b in zip(timestamps, timestamps[1:])] if len(rows) > 1 else []
        )

        median_period = statistics.median(inter_arrivals) if inter_arrivals else None
        jitter = (
            statistics.median([abs(x - median_period) for x in inter_arrivals])
            if inter_arrivals and median_period is not None
            else 0.0
        )

        # DLC is expected constant per ID in a real bus; take the mode, but
        # record if it genuinely varies (don't silently assume).
        dlc_values = [r[1] for r in rows]
        dlc_mode = statistics.mode(dlc_values)
        dlc_is_constant = len(set(dlc_values)) == 1

        # Value-envelope proxy: per-byte-position observed min/max across
        # every frame for this ID, up to the modal DLC. This is a coarse
        # anomaly-detection reference, not a decoded-signal range -- we have
        # no DBC, so we don't know which bits/bytes are counters, checksums,
        # or physical signals.
        envelope: dict[int, list[int]] = {}
        for _, dlc_val, data in rows:
            for i, b in enumerate(data[:dlc_mode]):
                if i not in envelope:
                    envelope[i] = [b, b]
                else:
                    envelope[i][0] = min(envelope[i][0], b)
                    envelope[i][1] = max(envelope[i][1], b)

        profiles[arb_id] = {
            "zone": zone,
            "tier": tier,
            "rank": rank,
            "count": count,
            "median_period_s": median_period,
            "jitter_s": jitter,
            "dlc": dlc_mode,
            "dlc_is_constant": dlc_is_constant,
            "value_envelope": {str(k): v for k, v in sorted(envelope.items())},
        }
    return profiles


def write_outputs(
    frames: list[tuple[float, int, int, bytes]],
    profiles: dict[int, dict],
    out_dir: Path,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    t0 = min(ts for ts, *_ in frames)

    zone_files = {
        zone: (out_dir / f"drive_cycle_{zone}.jsonl").open("w") for zone in ZONE_BY_TIER.values()
    }
    zone_counts = defaultdict(int)
    try:
        for ts, arb_id, dlc, data in sorted(frames, key=lambda f: f[0]):
            zone = profiles[arb_id]["zone"]
            record = {
                "ts": round(ts - t0, 6),
                "id": f"{arb_id:04x}",
                "dlc": dlc,
                "data": data.hex(),
            }
            zone_files[zone].write(json.dumps(record) + "\n")
            zone_counts[zone] += 1
    finally:
        for fh in zone_files.values():
            fh.close()

    for zone, count in zone_counts.items():
        print(f"wrote {count} frames to {out_dir / f'drive_cycle_{zone}.jsonl'}")

    id_profiles_out = {f"{arb_id:04x}": p for arb_id, p in profiles.items()}
    profiles_path = out_dir / "id_profiles.json"
    profiles_path.write_text(json.dumps(id_profiles_out, indent=2, sort_keys=True))
    print(f"wrote {len(id_profiles_out)} ID profiles to {profiles_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--raw",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "data" / "raw" / "normal_run_data.txt",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "data" / "processed",
    )
    args = parser.parse_args()

    if not args.raw.exists():
        raise SystemExit(
            f"raw dataset not found at {args.raw}. This script requires the real HCRL "
            "normal_run_data.txt (see README Data section for the download source); "
            "CI never runs this script (registration-gated, not CI-automatable)."
        )

    frames = list(parse_raw_file(args.raw))
    if not frames:
        raise SystemExit("no frames parsed from raw file -- check the format assumption in LINE_RE")

    profiles = build_profiles(frames)
    write_outputs(frames, profiles, args.out_dir)


if __name__ == "__main__":
    main()
