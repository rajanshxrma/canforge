# canforge

Canforge replays captured automotive CAN traffic on three simulated buses and scores an anomaly monitor against scheduled faults. In the checked-in 500-second run, the monitor matched 191 of 192 events, but 107,296 of its 107,487 alerts went unmatched. That alert volume limits the value of the high event detection rate. [Run report](results/report.json)

## Trace a dropped frame

The [integration test](tests/integration/test_replay_injector_monitor_pipeline.py) uses a synthetic stream with a nominal 10 ms period. During a scheduled gap, the injector suppresses sends and the [monitor](src/canforge/monitor.py) logs a deadline miss once the ID goes quiet for more than 1.5 expected periods. In a full run, the [scorer](src/canforge/report.py) pairs detections in `logs/faults.jsonl` with events in `logs/fault_schedule.json` using the detection class, zone, target ID where applicable, and time window. Each detection can match at most one event.

The [topology](src/canforge/topology.py) assigns the 27 captured IDs to three frequency bands called powertrain, chassis, and body. There is no DBC mapping those IDs to verified vehicle functions. Each bus also carries a synthetic 50 ms heartbeat with a rolling sequence counter. The [gateway](src/canforge/gateway.py) relays two captured signals to the body bus under gateway-owned IDs.

## Read the alert counts

| Scheduled event | Detected / injected | Mean latency | p95 latency |
|---|---:|---:|---:|
| Dropped frame, heartbeat | 24 / 24 | 76.5 ms | 79.1 ms |
| Dropped frame, captured ID | 48 / 48 | 72.2 ms | 580.4 ms |
| Bus-off, owner group | 24 / 24 | 60.7 ms | 84.9 ms |
| Fabricated payload, heartbeat | 24 / 24 | 17.6 ms | 7.3 ms |
| Fabricated payload, captured ID | 24 / 24 | 56.8 ms | 199.6 ms |
| Replayed payload, heartbeat | 23 / 24 | 4.9 ms | 3.9 ms |
| Replayed payload, captured ID | 24 / 24 | 116.5 ms | 606.5 ms |

A previously observed payload can pass the learned value envelope, leaving timing deviations as evidence. For captured IDs, mean latency was about twice as high for replayed payloads as for fabricated ones. The distinction was clearest on the body bus, which contains the slowest IDs. The simulation adds spoofed frames alongside original traffic. Its fixed 30% timing tolerance also flags ordinary capture jitter and asynchronous scheduling delays, especially on high-frequency IDs.

Bus-off models silence across a group of IDs. Its scope excludes physical-layer error counters. The monitor uses anomaly checks and has no sender authentication. The [ISO-TP responder](src/canforge/isotp_diag.py) omits flow control. The generated [safety case](docs/safety_case.md) describes residual risk and applies to the simulation only. It carries no ISO 26262 certification.

## Replay the capture

Use Python 3.11 or newer and `uv`. Request the attack-free capture from the Hacking and Countermeasure Research Lab at Korea University and save it as `data/raw/normal_run_data.txt`. The gated download contains 988,871 frames covering about 506 seconds. [HCRL Car Hacking Dataset](https://ocslab.hksecurity.net/Datasets/car-hacking-dataset)

```bash
uv sync
uv run python scripts/prepare_drive_cycle.py
uv run canforge run --seed 42 --duration 500 --events-per-cell 8
uv run canforge report
uv run python scripts/render_safety_case.py
```

The run writes the scored report automatically. `canforge report` scores existing logs again. Use `--duration 60` for a shorter run and keep replay speed at `1.0` so timestamps and the learned nominal periods agree. The seed determines the schedule. Detection counts and latencies vary with asynchronous delivery.

## Run the synthetic tests

```bash
uv sync
uv run pytest
uv run ruff check src/ tests/ scripts/
uv run black --check src/ tests/ scripts/
```

The fixture suite needs no capture download and defaults to an in-process virtual bus. CI also exercises Linux SocketCAN on virtual interfaces with `CANFORGE_TEST_BACKEND=socketcan`. The Docker entrypoint falls back to the in-process backend if kernel CAN support is unavailable. [CI](.github/workflows/ci.yml)

```bash
docker compose -f docker/docker-compose.yml up --build
```

If this was useful to you, a star on the repo helps other people find it.

[MIT license](LICENSE)
