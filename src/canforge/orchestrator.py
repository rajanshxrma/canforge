"""Wires the full 3-zone simulation together and runs it end to end.

`Orchestrator.run()` is the one place in canforge that:

1. loads the processed drive-cycle data + per-ID profiles built by
   `scripts/prepare_drive_cycle.py`,
2. builds the gateway's relay rules and a seeded fault-injection schedule
   from those profiles,
3. constructs the fault injector and safety monitor and gives them ONE
   shared simulation-clock origin (see the module docstrings on
   `fault_injector.py` / `monitor.py` for why that has to be shared, not
   independently computed by each), and
4. starts every component -- drive-cycle replayers, synthetic heartbeats,
   the gateway relay, the fault injector (both its interceptor path and its
   active spoof-transmitter path), and the safety monitor -- concurrently
   for a configured duration, then shuts everything down cleanly.

`canforge.report` reads the two JSONL logs this produces
(`logs/injected_faults.jsonl`, `logs/faults.jsonl`) after the fact; the
orchestrator itself does no scoring.

Timing note (a real, documented limitation, not an oversight): every
`nominal_period_s` the monitor learns from `id_profiles.json` was measured
on the ORIGINAL, unscaled HCRL capture timeline. `DriveCycleReplayer`'s
`speed` parameter compresses/stretches wall-clock replay timing but this
project does not rescale the learned nominal periods to match. Running
with `speed != 1.0` will desynchronize the monitor's timing-deviation and
deadline-miss detectors from the replay and produce misleading detection
rates for real/replayed IDs (heartbeat detection is unaffected, since
heartbeat timing is synthetic and generated in real wall-clock time
regardless of replay speed). `results/report.json`'s committed numbers are
always generated at speed=1.0; see README Limitations.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass, field
from pathlib import Path

from .fault_injector import FaultEvent, FaultInjector
from .gateway import GatewayNode
from .heartbeat import HeartbeatSender
from .monitor import SafetyMonitor
from .replay import DriveCycleReplayer
from .topology import (
    ALL_CHANNELS,
    HEARTBEAT_IDS,
    HEARTBEAT_PERIOD_S,
    ZONE_CHANNELS,
    Zone,
    build_owner_groups,
    build_relay_rules,
)
from .transport import Backend

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "processed"
DEFAULT_LOGS_DIR = REPO_ROOT / "logs"

# Reserve the first few seconds of the run so every replayer/heartbeat/the
# monitor has actually seen each signal at least once before any fault
# fires (the monitor deliberately ignores never-seen signals to avoid
# startup false positives -- see monitor.py's sweep()), and reserve the
# last couple seconds so even a fault injected near the very end has time
# to be observed and logged before shutdown.
_WARMUP_S = 5.0
_COOLDOWN_S = 2.0


def _fault_event_to_dict(event: FaultEvent) -> dict:
    return {
        "fault_class": event.fault_class,
        "zone": event.zone,
        "channel": event.channel,
        "target_ids": [f"{i:04x}" for i in event.target_ids],
        "start_s": event.start_s,
        "end_s": event.end_s,
        "drop_fraction": event.drop_fraction,
        "fabricated_payload": event.fabricated_payload.hex(),
    }


def _pick_top_real_ids(zone: Zone, id_profiles: dict, n: int = 2) -> list[int]:
    """The n highest-volume real/replayed IDs in a zone, as fault targets."""
    zone_ids = [(hex_id, p) for hex_id, p in id_profiles.items() if p["zone"] == zone.value]
    zone_ids.sort(key=lambda kv: kv[1]["count"], reverse=True)
    return [int(hex_id, 16) for hex_id, _ in zone_ids[:n]]


def _pick_slow_real_id(zone: Zone, id_profiles: dict) -> int:
    """The lowest-volume (slowest-period) real/replayed ID in a zone.

    Used for the spoof fault classes specifically -- see build_fault_schedule
    for why a fast id doesn't work for that comparison.
    """
    zone_ids = [(hex_id, p) for hex_id, p in id_profiles.items() if p["zone"] == zone.value]
    zone_ids.sort(key=lambda kv: kv[1]["count"])
    return int(zone_ids[0][0], 16)


def _load_real_timestamps(data_dir: Path, zone: Zone, target_id_hex: str) -> list[float]:
    """Scans one zone's drive-cycle file once for the real observed
    timestamps of a single target arbitration ID.

    Used to time spoof events against that id's own real cadence (see
    `build_fault_schedule`) instead of a uniformly random moment. A cheap
    substring pre-filter avoids `json.loads`-ing the ~99% of lines that
    can't match before checking.
    """
    path = Path(data_dir) / f"drive_cycle_{zone.value}.jsonl"
    if not path.exists():
        return []
    needle = f'"id": "{target_id_hex}"'
    out: list[float] = []
    with path.open() as f:
        for line in f:
            if needle not in line:
                continue
            rec = json.loads(line)
            if rec["id"] == target_id_hex:
                out.append(rec["ts"])
    return out


def _aligned_spoof_start(
    timestamps: list[float],
    nominal_period_s: float,
    window_start: float,
    window_end: float,
    rng: random.Random,
) -> float | None:
    """Picks a spoof start_s timed to land close to when the NEXT real
    transmission of the target id would be expected (one nominal period
    after a real observed one, +/- 10%), within [window_start, window_end).

    This -- not "immediately after" a real frame -- is what actually holds
    timing constant across spoof_fabricated and spoof_replay: landing right
    on top of a real transmission just creates a locally-doubled frequency
    that the interval check catches regardless of payload, which is the
    exact confound this alignment exists to remove. Returns None if no real
    timestamp for this id has room for a full period before window_end
    (falls back to a uniformly random start in that case -- see caller).
    """
    candidates = [t for t in timestamps if window_start <= t < window_end - nominal_period_s]
    if not candidates:
        return None
    base = rng.choice(candidates)
    jitter = rng.uniform(-0.1, 0.1) * nominal_period_s
    return min(max(base + nominal_period_s + jitter, window_start), window_end)


def build_fault_schedule(
    id_profiles: dict,
    duration_s: float,
    seed: int = 42,
    events_per_cell: int = 6,
    data_dir: Path | None = None,
) -> list[FaultEvent]:
    """Builds a seeded fault-injection schedule spanning `duration_s`.

    For each zone: dropped_frame targets the heartbeat id plus the zone's
    two highest-volume real/replayed ids (deadline-miss detection doesn't
    depend on payload, so the fastest ids -- most detection opportunities
    per unit time -- are the natural choice there); spoof_fabricated and
    spoof_replay target the heartbeat id plus the zone's single LOWEST-
    volume real id (see the timing note below for why); bus_off always
    silences the whole owner group (heartbeat + top-2 real ids) together,
    the real externally-observable signature of a bus-off node. Every cell
    gets `events_per_cell` events.

    This is the (fault_class x id_type) grid `canforge.report` scores
    detection against. Deterministic for a given seed.

    Spoof id/timing choice (a deliberate, disclosed experimental design
    choice, not an oversight): canforge's spoof fault classes always
    transmit an EXTRA frame -- they never suppress the real one they're
    impersonating (see fault_injector.py). Inserting an extra frame onto a
    ~10ms-period id (this dataset's fastest) changes the LOCAL frequency
    enough that the monitor's interval-based timing-deviation check fires
    almost regardless of payload, saturating detection near 100% for both
    spoof_fabricated and spoof_replay and masking the more interesting
    question this project exists to measure: does a replayed legitimate
    payload evade the VALUE-ENVELOPE check better than a fabricated one?
    Targeting the zone's slowest real id instead gives the timing check's
    30%-of-nominal-period tolerance real absolute room (hundreds of ms, not
    single-digit ms), and timing the spoof to land near that id's next
    expected transmission (rather than a uniformly random moment) holds
    timing sophistication equal across both spoof classes, so payload
    realism is the one variable that differs between them. Falls back to a
    uniformly random start when no real timestamp for that id has room in
    the usable window, or when `data_dir` is None (e.g. schedule-only unit
    tests with no real drive-cycle file to read).
    """
    rng = random.Random(seed)
    owner_groups = build_owner_groups(id_profiles)
    schedule: list[FaultEvent] = []

    window_start = _WARMUP_S
    window_end = max(duration_s - _COOLDOWN_S, _WARMUP_S + 1.0)
    usable = window_end - window_start
    if usable <= 0:
        raise ValueError(
            f"duration_s={duration_s} too short to build a fault schedule "
            f"(need > {_WARMUP_S + _COOLDOWN_S + 1.0}s)"
        )

    def _rand_start() -> float:
        return window_start + rng.random() * usable

    def _spoof_event(fault_class: str, target_id: int, start: float) -> FaultEvent:
        fabricated = (
            bytes(rng.randint(0, 255) for _ in range(8))
            if fault_class == "spoof_fabricated"
            else b""
        )
        return FaultEvent(
            fault_class=fault_class,
            zone=zone.value,
            channel=channel,
            target_ids=[target_id],
            start_s=start,
            end_s=start,
            fabricated_payload=fabricated,
        )

    for zone in Zone:
        channel = ZONE_CHANNELS[zone]
        hb_id = HEARTBEAT_IDS[zone]
        fast_real_ids = _pick_top_real_ids(zone, id_profiles, n=2)
        slow_real_id = _pick_slow_real_id(zone, id_profiles)
        slow_real_id_hex = f"{slow_real_id:04x}"
        slow_period_s = id_profiles[slow_real_id_hex]["median_period_s"] or 0.1

        slow_id_timestamps: list[float] = []
        if data_dir is not None:
            slow_id_timestamps = _load_real_timestamps(data_dir, zone, slow_real_id_hex)

        # dropped_frame: heartbeat + the two fastest real ids
        for target_id in (hb_id, *fast_real_ids):
            for _ in range(events_per_cell):
                start = _rand_start()
                schedule.append(
                    FaultEvent(
                        fault_class="dropped_frame",
                        zone=zone.value,
                        channel=channel,
                        target_ids=[target_id],
                        start_s=start,
                        end_s=min(start + 0.15, window_end),
                        drop_fraction=1.0,
                    )
                )

        # spoof_fabricated / spoof_replay: heartbeat (random timing -- its
        # detection doesn't depend on timing anyway) + the slowest real id
        # (cadence-aligned timing -- see docstring)
        for fault_class in ("spoof_fabricated", "spoof_replay"):
            for _ in range(events_per_cell):
                schedule.append(_spoof_event(fault_class, hb_id, _rand_start()))
            for _ in range(events_per_cell):
                aligned = _aligned_spoof_start(
                    slow_id_timestamps, slow_period_s, window_start, window_end, rng
                )
                start = aligned if aligned is not None else _rand_start()
                schedule.append(_spoof_event(fault_class, slow_real_id, start))

        for _ in range(events_per_cell):
            start = _rand_start()
            schedule.append(
                FaultEvent(
                    fault_class="bus_off",
                    zone=zone.value,
                    channel=channel,
                    target_ids=owner_groups[zone],
                    start_s=start,
                    end_s=min(start + 0.10, window_end),
                )
            )

    schedule.sort(key=lambda e: e.start_s)
    return schedule


@dataclass
class RunResult:
    seed: int
    duration_s: float
    speed: float
    backend: str
    wall_time_s: float
    injected_log_path: Path
    detected_log_path: Path
    schedule_path: Path
    replay_sent: dict[str, int] = field(default_factory=dict)
    replay_dropped: dict[str, int] = field(default_factory=dict)
    heartbeat_sent: dict[str, int] = field(default_factory=dict)
    heartbeat_dropped: dict[str, int] = field(default_factory=dict)
    relayed_count: int = 0
    monitor_summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "seed": self.seed,
            "duration_s": self.duration_s,
            "speed": self.speed,
            "backend": self.backend,
            "wall_time_s": self.wall_time_s,
            "injected_log_path": str(self.injected_log_path),
            "detected_log_path": str(self.detected_log_path),
            "schedule_path": str(self.schedule_path),
            "replay_sent": self.replay_sent,
            "replay_dropped": self.replay_dropped,
            "heartbeat_sent": self.heartbeat_sent,
            "heartbeat_dropped": self.heartbeat_dropped,
            "relayed_count": self.relayed_count,
            "monitor_summary": self.monitor_summary,
        }


class Orchestrator:
    def __init__(
        self,
        *,
        backend: Backend = "virtual",
        seed: int = 42,
        duration_s: float = 60.0,
        speed: float = 1.0,
        events_per_cell: int = 6,
        data_dir: Path = DEFAULT_DATA_DIR,
        logs_dir: Path = DEFAULT_LOGS_DIR,
    ):
        self.backend = backend
        self.seed = seed
        self.duration_s = duration_s
        self.speed = speed
        self.events_per_cell = events_per_cell
        self.data_dir = Path(data_dir)
        self.logs_dir = Path(logs_dir)

    def _load_id_profiles(self) -> dict:
        path = self.data_dir / "id_profiles.json"
        if not path.exists():
            raise FileNotFoundError(
                f"{path} not found. Run scripts/prepare_drive_cycle.py first (needs the real "
                "HCRL normal_run_data.txt -- see README Data section), or point --data-dir at a "
                "directory containing drive_cycle_<zone>.jsonl + id_profiles.json (e.g. a "
                "synthetic fixture dir for tests)."
            )
        return json.loads(path.read_text())

    async def run(self) -> RunResult:
        id_profiles = self._load_id_profiles()
        relay_rules = build_relay_rules(id_profiles)
        schedule = build_fault_schedule(
            id_profiles,
            self.duration_s,
            seed=self.seed,
            events_per_cell=self.events_per_cell,
            data_dir=self.data_dir,
        )
        logger.info("built fault schedule: %d events", len(schedule))

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        injected_log = self.logs_dir / "injected_faults.jsonl"
        detected_log = self.logs_dir / "faults.jsonl"
        schedule_path = self.logs_dir / "fault_schedule.json"
        # Persisted so canforge.report can score against the exact ground-
        # truth event windows this run used, rather than reverse-engineering
        # event boundaries from the (much noisier, one-line-per-suppressed-
        # frame) injected_faults.jsonl log.
        schedule_path.write_text(
            json.dumps([_fault_event_to_dict(e) for e in schedule], indent=2) + "\n"
        )

        injector = FaultInjector(schedule, injected_log, seed=self.seed, backend=self.backend)
        monitor = SafetyMonitor(
            channels=ALL_CHANNELS,
            id_profiles=id_profiles,
            heartbeat_ids=HEARTBEAT_IDS,
            heartbeat_period_s=HEARTBEAT_PERIOD_S,
            relay_rules=relay_rules,
            backend=self.backend,
            log_path=detected_log,
        )
        gateway = GatewayNode(relay_rules, backend=self.backend)

        replayers = {
            zone: DriveCycleReplayer(
                ZONE_CHANNELS[zone],
                self.data_dir / f"drive_cycle_{zone.value}.jsonl",
                backend=self.backend,
                speed=self.speed,
                max_ts=self.duration_s * self.speed,
                fault_injector=injector,
            )
            for zone in Zone
        }
        heartbeats = {
            zone: HeartbeatSender(
                ZONE_CHANNELS[zone],
                HEARTBEAT_IDS[zone],
                HEARTBEAT_PERIOD_S,
                backend=self.backend,
                fault_injector=injector,
            )
            for zone in Zone
        }

        stop_event = asyncio.Event()
        loop = asyncio.get_event_loop()

        wall_start = time.monotonic()
        # ONE shared sim-clock origin for the injector and the monitor,
        # captured right before anything starts -- this is the fix that
        # makes injected-fault and detected-fault timestamps in the two
        # JSONL logs directly comparable by canforge.report.
        sim_start = loop.time()
        injector.set_sim_start(sim_start)
        monitor.set_sim_start(sim_start)

        # Receiver-side tasks first, and a short grace period before any
        # sender starts producing: asyncio.create_task() only schedules a
        # coroutine, it doesn't run it, and each of these components opens
        # its receiving bus handle as the very first line of its own run()
        # -- so if a sender task happened to get its first turn on the
        # event loop before a receiver had taken its first turn, that
        # sender's very first frame would be sent onto a channel nothing
        # was listening on yet. The fault schedule's 5s warmup already
        # makes that harmless for detection (plenty of later frames
        # establish a baseline), but there's no reason to leave the race
        # in place when avoiding it costs one grace sleep.
        monitor_task = asyncio.create_task(monitor.run(self.duration_s, stop_event))
        gateway_task = asyncio.create_task(gateway.run(stop_event))
        passive_listener_tasks = [
            asyncio.create_task(injector.run_passive_listener(ch, stop_event))
            for ch in ALL_CHANNELS
        ]
        grace_s = min(0.05, self.duration_s / 4)
        await asyncio.sleep(grace_s)

        tasks: list[asyncio.Task] = list(passive_listener_tasks)
        tasks += [asyncio.create_task(r.run(stop_event)) for r in replayers.values()]
        tasks += [
            asyncio.create_task(h.run(self.duration_s, stop_event)) for h in heartbeats.values()
        ]
        injector_task = asyncio.create_task(injector.run(stop_event))

        logger.info(
            "orchestrator running: seed=%d duration_s=%.1f speed=%.1f backend=%s",
            self.seed,
            self.duration_s,
            self.speed,
            self.backend,
        )
        await asyncio.sleep(self.duration_s - grace_s)
        stop_event.set()

        all_tasks = [*tasks, gateway_task, injector_task, monitor_task]
        results = await asyncio.gather(*all_tasks, return_exceptions=True)
        for task, result in zip(all_tasks, results):
            if isinstance(result, Exception):
                logger.error("component task %s raised: %r", task.get_name(), result)
        injector.close()

        wall_time_s = time.monotonic() - wall_start
        logger.info("orchestrator finished in %.1fs wall time", wall_time_s)

        return RunResult(
            seed=self.seed,
            duration_s=self.duration_s,
            speed=self.speed,
            backend=self.backend,
            wall_time_s=wall_time_s,
            injected_log_path=injected_log,
            schedule_path=schedule_path,
            detected_log_path=detected_log,
            replay_sent={z.value: r.sent_count for z, r in replayers.items()},
            replay_dropped={z.value: r.dropped_count for z, r in replayers.items()},
            heartbeat_sent={z.value: h.sent_count for z, h in heartbeats.items()},
            heartbeat_dropped={z.value: h.dropped_count for z, h in heartbeats.items()},
            relayed_count=gateway.relayed_count,
            monitor_summary=monitor.get_summary(),
        )


def run_sync(**kwargs) -> RunResult:
    """Synchronous convenience wrapper around `Orchestrator.run()`, for the
    CLI and for tests that don't already have an event loop running."""
    orchestrator = Orchestrator(**kwargs)
    return asyncio.run(orchestrator.run())
