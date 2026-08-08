"""Scores the safety monitor's detections against the fault injector's
ground truth and writes `results/report.json`.

Reads three artifacts a completed `Orchestrator.run()` leaves behind:

- `logs/fault_schedule.json` -- the exact ground-truth event windows the
  run injected against (persisted by the orchestrator itself, not
  reverse-engineered from the noisier per-suppressed-frame log below --
  see `orchestrator.py`'s comment on why).
- `logs/injected_faults.jsonl` -- kept for totals/debugging, not used for
  matching.
- `logs/faults.jsonl` -- the monitor's detections.

For each scheduled fault event, the matching detection log is searched for
an entry of a compatible `fault_class` (same channel, plus same
arbitration ID for everything except bus_off, which always targets a whole
owner group at once -- see `topology.build_owner_groups`) whose timestamp
falls in `[event.start_s, event.end_s + match_window_s]`. Each real
detection can only satisfy one event. A matched event is a true positive
(latency = detection.ts - event.start_s); an unmatched event is a false
negative; a detection nothing claims is a false positive.

Results are broken down by (fault_class x id_type), where id_type is
"heartbeat" (sequence-counter-protected synthetic signal) or "real"
(replayed HCRL traffic, no sequence counter) -- "combined" for bus_off,
which by construction always silences a heartbeat ID and its zone's
top-2 real IDs together, not one id_type at a time.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

from .topology import HEARTBEAT_IDS

HEARTBEAT_ID_HEX = {f"{v:04x}" for v in HEARTBEAT_IDS.values()}

# How long after a scheduled fault window closes a detection can still
# arrive and count as having caught it. Generous relative to this dataset's
# real nominal periods (max ~1.0s, see id_profiles.json) and the monitor's
# own deadline math (1.5x nominal period + a 10ms sweep tick) -- see README.
DEFAULT_MATCH_WINDOW_S = 2.0

# Small negative slack: a detection timestamped a hair before an event's
# recorded start_s (clock-read ordering jitter between the injector logging
# a suppression and the monitor's own sim-clock read) still counts.
_EARLY_SLACK_S = 0.05

# injected fault_class -> the monitor's own fault_class taxonomy for a
# detection that could legitimately be scoring it. The monitor has no
# ground truth for *why* a frame looked spoofed, so both spoof variants
# score against the same "spoofed_id" detections.
_DETECTS_FOR = {
    "dropped_frame": ("dropped_frame",),
    "bus_off": ("bus_off",),
    "spoof_fabricated": ("spoofed_id",),
    "spoof_replay": ("spoofed_id",),
}


def _id_type(fault_class: str, target_ids: list[str]) -> str:
    if fault_class == "bus_off":
        return "combined"
    return "heartbeat" if target_ids[0] in HEARTBEAT_ID_HEX else "real"


def _load_jsonl(path: Path) -> list[dict]:
    path = Path(path)
    if not path.exists():
        return []
    records = []
    with path.open() as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * pct
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def _latency_stats(latencies_ms: list[float]) -> dict:
    return {
        "n": len(latencies_ms),
        "mean_ms": round(statistics.fmean(latencies_ms), 3) if latencies_ms else None,
        "p95_ms": round(_percentile(latencies_ms, 0.95), 3) if latencies_ms else None,
    }


def generate_report(
    schedule_path: str | Path,
    detected_path: str | Path,
    injected_path: str | Path | None = None,
    meta: dict | None = None,
    match_window_s: float = DEFAULT_MATCH_WINDOW_S,
) -> dict:
    schedule = json.loads(Path(schedule_path).read_text())
    detected = _load_jsonl(detected_path)
    injected = _load_jsonl(injected_path) if injected_path is not None else []

    detections_by_class: dict[str, list[dict]] = defaultdict(list)
    for d in detected:
        detections_by_class[d["fault_class"]].append(d)
    for lst in detections_by_class.values():
        lst.sort(key=lambda d: d["ts"])
    claimed: dict[str, set[int]] = defaultdict(set)

    cells: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"injected": 0, "true_positive": 0, "false_negative": 0, "latencies_ms": []}
    )

    for event in schedule:
        fault_class = event["fault_class"]
        id_type = _id_type(fault_class, event["target_ids"])
        key = (fault_class, id_type)
        cells[key]["injected"] += 1

        best: tuple[int, str, float] | None = None
        for det_class in _DETECTS_FOR[fault_class]:
            for idx, d in enumerate(detections_by_class.get(det_class, [])):
                if idx in claimed[det_class]:
                    continue
                # detections carry `zone`, not `channel` -- zone is unique
                # per channel in this topology, so it's an equivalent filter.
                if d["zone"] != event["zone"]:
                    continue
                if fault_class != "bus_off" and d["arbitration_id"] not in event["target_ids"]:
                    continue
                dt = d["ts"] - event["start_s"]
                window = (event["end_s"] - event["start_s"]) + match_window_s
                if dt < -_EARLY_SLACK_S or dt > window:
                    continue
                if best is None or dt < best[2]:
                    best = (idx, det_class, dt)

        if best is not None:
            idx, det_class, dt = best
            claimed[det_class].add(idx)
            cells[key]["true_positive"] += 1
            cells[key]["latencies_ms"].append(max(dt, 0.0) * 1000.0)
        else:
            cells[key]["false_negative"] += 1

    total_detections = len(detected)
    total_claimed = sum(len(s) for s in claimed.values())
    false_positives = total_detections - total_claimed

    by_fault_class: dict[str, dict] = defaultdict(dict)
    for (fault_class, id_type), cell in cells.items():
        n = cell["injected"]
        tp = cell["true_positive"]
        by_fault_class[fault_class][id_type] = {
            "injected": n,
            "true_positive": tp,
            "false_negative": cell["false_negative"],
            "detection_rate": round(tp / n, 4) if n else None,
            "latency_ms": _latency_stats(cell["latencies_ms"]),
        }

    return {
        "meta": meta or {},
        "totals": {
            "scheduled_events": len(schedule),
            "injected_log_lines": len(injected),
            "detections_logged": total_detections,
            "detections_matched": total_claimed,
            "false_positives": false_positives,
            "match_window_s": match_window_s,
        },
        "by_fault_class": dict(sorted(by_fault_class.items())),
    }


def write_report(report: dict, out_path: str | Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return out_path
