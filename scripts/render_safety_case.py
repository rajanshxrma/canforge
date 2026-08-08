#!/usr/bin/env python3
"""Renders docs/safety_case.md directly from results/report.json.

Every number in the rendered document is a Jinja2 variable read from the
report -- nothing in scripts/templates/safety_case.md.j2 is hand-typed data.
Re-run this after any new `canforge run` / `canforge report` to keep the
safety case in sync with the actual measured numbers.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

REPO_ROOT = Path(__file__).resolve().parent.parent

# (report key, human label, detection-mechanism description) -- the mechanism
# text is prose describing code that already exists in monitor.py, not a
# number, so it lives here rather than being computed from the report.
FAULT_CLASS_ROWS = [
    (
        "dropped_frame",
        "Dropped frame",
        "Deadline-miss sweep (silence > 1.5x nominal period)",
    ),
    (
        "bus_off",
        "Bus-off",
        "Correlated deadline-miss across >=3 owned IDs within 200ms",
    ),
    (
        "spoof_fabricated",
        "Spoof (fabricated payload)",
        "Value-envelope + timing-deviation check on receipt",
    ),
    (
        "spoof_replay",
        "Spoof (replayed real payload)",
        "Timing-deviation check on receipt (envelope inherently passes)",
    ),
]

ID_TYPE_LABELS = {
    "heartbeat": "Heartbeat (sequence-counted)",
    "real": "Real/replayed",
    "combined": "Combined (whole owner group)",
}


def render(report_path: Path, template_path: Path, out_path: Path) -> Path:
    report = json.loads(report_path.read_text())

    env = Environment(
        loader=FileSystemLoader(str(template_path.parent)),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template(template_path.name)

    rendered = template.render(
        meta=report.get("meta", {}),
        totals=report["totals"],
        by_fault_class=report["by_fault_class"],
        fault_class_rows=FAULT_CLASS_ROWS,
        id_type_labels=ID_TYPE_LABELS,
        generated_at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered)
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, default=REPO_ROOT / "results" / "report.json")
    parser.add_argument(
        "--template", type=Path, default=REPO_ROOT / "scripts" / "templates" / "safety_case.md.j2"
    )
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "docs" / "safety_case.md")
    args = parser.parse_args()

    if not args.report.exists():
        raise SystemExit(
            f"{args.report} not found. Run `canforge run` (writes results/report.json by "
            "default) before rendering the safety case."
        )

    out = render(args.report, args.template, args.out)
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
