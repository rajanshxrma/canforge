"""System-level coverage: a full `Orchestrator.run()` end to end -- every
component (3 drive-cycle replayers, 3 heartbeats, the gateway, the fault
injector's interceptor + active-transmitter paths, the safety monitor) run
concurrently against synthetic fixture data, then `canforge.report` scores
the resulting logs. Backend defaults to `virtual` but honors
`CANFORGE_TEST_BACKEND=socketcan` -- see tests/fixtures/__init__.py. Asserts
the report's shape and that real detections happened -- not exact numbers,
which depend on real-time asyncio scheduling jitter (see report.py / README)
and would make this test flaky by construction.

Kept short (a handful of sim-seconds) so it's fast in CI; the actual
--seed 42 measurement run behind the committed results/report.json uses
the real HCRL drive-cycle data and runs far longer -- see README Quickstart.
"""

from __future__ import annotations

import pytest

from canforge.orchestrator import Orchestrator
from canforge.report import generate_report
from tests.fixtures import TEST_BACKEND
from tests.fixtures.synthetic_frames import write_synthetic_drive_cycles


@pytest.mark.asyncio
async def test_full_run_produces_a_well_shaped_report_with_real_detections(tmp_path):
    data_dir = tmp_path / "data"
    logs_dir = tmp_path / "logs"
    write_synthetic_drive_cycles(data_dir, duration_s=15.0)

    orchestrator = Orchestrator(
        backend=TEST_BACKEND,
        seed=42,
        duration_s=9.0,  # > warmup(5) + cooldown(2) + 1, kept small for CI speed
        speed=1.0,
        events_per_cell=2,
        data_dir=data_dir,
        logs_dir=logs_dir,
    )
    result = await orchestrator.run()

    # every component actually ran and moved real traffic
    assert sum(result.replay_sent.values()) > 0
    assert sum(result.heartbeat_sent.values()) > 0
    assert result.monitor_summary["monitored_signals"] > 0

    report = generate_report(
        schedule_path=result.schedule_path,
        detected_path=result.detected_log_path,
        injected_path=result.injected_log_path,
        meta={"seed": 42, "duration_s": 9.0, "backend": TEST_BACKEND},
    )

    assert report["totals"]["scheduled_events"] > 0
    assert report["totals"]["detections_logged"] > 0

    expected_classes = {"dropped_frame", "bus_off", "spoof_fabricated", "spoof_replay"}
    assert expected_classes == set(report["by_fault_class"].keys())

    for fault_class, by_id_type in report["by_fault_class"].items():
        for id_type, cell in by_id_type.items():
            assert cell["injected"] == cell["true_positive"] + cell["false_negative"]
            assert 0.0 <= cell["detection_rate"] <= 1.0

    # the central ablation this project exists to measure: heartbeat IDs
    # (sequence-counter protected) must have SOME detections recorded, same
    # as real/replayed IDs -- both id-types are exercised by this run.
    dropped = report["by_fault_class"]["dropped_frame"]
    assert dropped["heartbeat"]["injected"] > 0
    assert dropped["real"]["injected"] > 0
