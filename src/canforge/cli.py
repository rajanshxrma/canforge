"""canforge's command-line entry point.

    canforge run [--seed 42] [--duration 60] [--speed 1.0] [--backend virtual]
    canforge report [--schedule logs/fault_schedule.json] [--out results/report.json]

`run` drives the whole simulation via `orchestrator.Orchestrator` and, by
default, immediately scores it via `report.generate_report` too (pass
`--no-report` to skip). `report` re-scores an already-produced set of logs
on its own, e.g. to try a different `--match-window`.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import click

from . import __version__
from .orchestrator import DEFAULT_DATA_DIR, DEFAULT_LOGS_DIR
from .report import DEFAULT_MATCH_WINDOW_S, generate_report, write_report

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_REPORT_PATH = REPO_ROOT / "results" / "report.json"


@click.group()
@click.version_option(version=__version__, prog_name="canforge")
@click.option("-v", "--verbose", is_flag=True, help="Enable INFO-level logging.")
def main(verbose: bool) -> None:
    """canforge: a 3-zone virtual CAN bus simulation with fault injection and a safety-monitor
    IDS."""
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


@main.command()
@click.option("--seed", type=int, default=42, show_default=True, help="Fault-schedule RNG seed.")
@click.option(
    "--duration",
    "duration_s",
    type=float,
    default=60.0,
    show_default=True,
    help="Simulation duration in seconds (sim/wall-clock time, see --speed caveat).",
)
@click.option(
    "--speed",
    type=float,
    default=1.0,
    show_default=True,
    help=(
        "Drive-cycle replay speed multiplier. WARNING: id_profiles.json's nominal periods are "
        "learned from the real, unscaled HCRL capture timeline; speed != 1.0 desynchronizes the "
        "monitor's timing-deviation/deadline detectors for real IDs (heartbeat detection is "
        "unaffected). Committed results/report.json numbers always use speed=1.0."
    ),
)
@click.option(
    "--backend",
    type=click.Choice(["virtual", "socketcan"]),
    default="virtual",
    show_default=True,
)
@click.option(
    "--events-per-cell",
    type=int,
    default=6,
    show_default=True,
    help="Fault events per (zone x id-target x fault-class) cell, plus per-zone bus_off events.",
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path),
    default=DEFAULT_DATA_DIR,
    show_default=True,
    help="Directory with drive_cycle_<zone>.jsonl + id_profiles.json.",
)
@click.option(
    "--logs-dir",
    type=click.Path(path_type=Path),
    default=DEFAULT_LOGS_DIR,
    show_default=True,
)
@click.option("--report/--no-report", default=True, help="Also score the run afterward.")
@click.option(
    "--report-out",
    type=click.Path(path_type=Path),
    default=DEFAULT_REPORT_PATH,
    show_default=True,
)
def run(
    seed: int,
    duration_s: float,
    speed: float,
    backend: str,
    events_per_cell: int,
    data_dir: Path,
    logs_dir: Path,
    report: bool,
    report_out: Path,
) -> None:
    """Run the full 3-zone simulation once."""
    from .orchestrator import run_sync  # local import: keeps `canforge --help` fast

    result = run_sync(
        backend=backend,
        seed=seed,
        duration_s=duration_s,
        speed=speed,
        events_per_cell=events_per_cell,
        data_dir=data_dir,
        logs_dir=logs_dir,
    )
    click.echo(json.dumps(result.to_dict(), indent=2))

    if report:
        schedule_path = logs_dir / "fault_schedule.json"
        rep = generate_report(
            schedule_path=schedule_path,
            detected_path=result.detected_log_path,
            injected_path=result.injected_log_path,
            meta={"seed": seed, "duration_s": duration_s, "speed": speed, "backend": backend},
        )
        out = write_report(rep, report_out)
        click.echo(f"\nwrote report to {out}")
        click.echo(json.dumps(rep["totals"], indent=2))


@main.command()
@click.option(
    "--schedule",
    "schedule_path",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_LOGS_DIR / "fault_schedule.json",
    show_default=True,
)
@click.option(
    "--detected",
    "detected_path",
    type=click.Path(path_type=Path),
    default=DEFAULT_LOGS_DIR / "faults.jsonl",
    show_default=True,
)
@click.option(
    "--injected",
    "injected_path",
    type=click.Path(path_type=Path),
    default=DEFAULT_LOGS_DIR / "injected_faults.jsonl",
    show_default=True,
)
@click.option(
    "--out", type=click.Path(path_type=Path), default=DEFAULT_REPORT_PATH, show_default=True
)
@click.option("--match-window", type=float, default=DEFAULT_MATCH_WINDOW_S, show_default=True)
def report(
    schedule_path: Path, detected_path: Path, injected_path: Path, out: Path, match_window: float
) -> None:
    """Score an already-produced run's logs against its fault schedule."""
    rep = generate_report(
        schedule_path=schedule_path,
        detected_path=detected_path,
        injected_path=injected_path,
        match_window_s=match_window,
    )
    written = write_report(rep, out)
    click.echo(f"wrote report to {written}")
    click.echo(json.dumps(rep["totals"], indent=2))


if __name__ == "__main__":
    main()
