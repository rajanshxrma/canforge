# canforge

[![ci](https://github.com/rajanshxrma/canforge/actions/workflows/ci.yml/badge.svg)](https://github.com/rajanshxrma/canforge/actions/workflows/ci.yml)

A 3-zone virtual CAN bus simulation — real 2017 automotive traffic, a cross-zone gateway, a seeded fault injector, and a from-scratch safety-monitor IDS — measured against real ISO-11898-flavored dropped-frame, bus-off, and spoofing attacks, with an ISO-26262-shaped safety case generated directly from the measured numbers.

## Why This Exists

A vehicle's CAN bus has no built-in sender authentication: any node that can transmit on a bus can put any arbitration ID on the wire, and every other node has to decide for itself whether to believe it. That's the root of a whole category of real automotive attacks — frame injection, replay, bus-off denial-of-service — and the standard mitigation without a hardware/protocol change is a network-layer intrusion detection system watching for anomalies: broken sequence counters, values outside a learned range, timing that doesn't match the signal's normal cadence.

`canforge` builds one such IDS end to end — a 3-zone simulated vehicle network, a gateway ECU relaying real signals across zones, a fault injector that drops frames, forces bus-off silence, and spoofs both fabricated and replayed payloads, and a safety monitor scoring detection against all of it — on real captured automotive traffic, not synthetic stand-ins. The interesting result isn't "the IDS works" (it mostly does); it's *where* it doesn't: a replayed legitimate CAN frame is measurably harder to catch than a fabricated one, because an anomaly-only detector with no sender authentication has no way to tell a malicious retransmission from a real one — a real, literature-supported masquerade-attack finding, measured here rather than cited.

## Data

The real [HCRL Car Hacking Dataset](https://ocslab.hksecurity.net/Datasets/car-hacking-dataset) (Hacking and Countermeasure Research Lab, Korea University), attack-free run: 988,871 real CAN frames captured from an actual vehicle over ~506 seconds, 27 distinct arbitration IDs. Registration-gated at the source — you have to request access and download it yourself, which is real friction worth naming rather than hiding; it is not included in this repo (`data/raw/` is gitignored) and CI never touches it.

There is no public DBC file for this dataset's IDs — no ground truth for what any specific arbitration ID actually controls on the vehicle it was captured from. `scripts/prepare_drive_cycle.py` partitions all 27 IDs into three zones by observed transmission frequency (tercile split, 9 IDs per zone): the top tercile becomes `powertrain`, the middle `chassis`, the bottom `body` — a real but genuinely arbitrary premise (control loops run faster than sensor fusion runs faster than body/comfort signals), not a verified function mapping. See `src/canforge/topology.py`'s docstring for the full disclaimer; every "zone" and "signal" name in this README and in `docs/safety_case.md` inherits that uncertainty.

The dataset's own frequency distribution turned out to matter for the fault-schedule design (see [How It Works](#how-it-works)): `chassis` and `powertrain` don't contain a single genuinely low-frequency ID — their *slowest* real signal still repeats every ~10-20ms — while `body` has two IDs at a ~1s period. That's a real property of this specific capture, not a design choice.

Alongside the real data, one synthetic signal is added per zone: a heartbeat carrying a 1-byte rolling sequence counter, at IDs (`0x700`/`0x710`/`0x720`) chosen outside the dataset's observed range so it never collides with real traffic. Real CAN frames have no sequence counter — that's the whole reason the heartbeat exists, and it's the variable behind this project's central ablation (see Results).

## Quickstart

```bash
git clone https://github.com/rajanshxrma/canforge.git
cd canforge
uv sync

# real data (see Data section for the registration-gated source):
# place the downloaded file at data/raw/normal_run_data.txt, then:
uv run python scripts/prepare_drive_cycle.py

# run the full simulation -- 3 zones, gateway, fault injector, safety
# monitor, all wired together for `--duration` seconds of sim time
uv run canforge run --seed 42 --duration 60

# score an existing run's logs against its fault schedule (also runs
# automatically at the end of `canforge run` unless you pass --no-report)
uv run canforge report

# regenerate docs/safety_case.md from results/report.json
uv run python scripts/render_safety_case.py
```

No real data yet? Every test (`uv run pytest`) runs against small, clearly-synthetic fixtures (`tests/fixtures/synthetic_frames.py`) — realistic ID ranges and periods, generated deterministically, never recorded from any vehicle — so the whole pipeline is exercisable without the dataset.

## Results

All numbers below are exactly what's in the committed [`results/report.json`](results/report.json) — `uv run canforge run --seed 42 --duration 500 --events-per-cell 8` against the full real HCRL drive cycle (500 of ~506 real seconds, `speed=1.0`), scored by `canforge report`. Nothing here is hand-typed separately from that file, and `docs/safety_case.md` is rendered from the same source.

**Detection rate and latency**, per `(fault_class × id_type)`:

| Fault Class | ID Type | Injected | Detected | Rate | Mean Latency | p95 Latency |
|---|---|---:|---:|---:|---:|---:|
| Dropped frame | Heartbeat | 24 | 24 | 100.0% | 76.5 ms | 79.1 ms |
| Dropped frame | Real/replayed | 48 | 48 | 100.0% | 72.2 ms | 580.4 ms |
| Bus-off | Combined (owner group) | 24 | 24 | 100.0% | 60.7 ms | 84.9 ms |
| Spoof (fabricated) | Heartbeat | 24 | 24 | 100.0% | 17.6 ms | 7.3 ms |
| Spoof (fabricated) | Real/replayed | 24 | 24 | 100.0% | 56.8 ms | 199.6 ms |
| Spoof (replayed) | Heartbeat | 24 | 23 | 95.8% | 4.9 ms | 3.9 ms |
| Spoof (replayed) | Real/replayed | 24 | 24 | 100.0% | 116.5 ms | 606.5 ms |

**The finding this project exists to measure:** on real replayed IDs, `spoof_replay` and `spoof_fabricated` both land at 100% detection — but `spoof_replay`'s mean latency (116.5 ms) is ~2x `spoof_fabricated`'s (56.8 ms), and its p95 (606.5 ms) is ~3x (199.6 ms). A fabricated payload gets caught almost immediately because it usually violates the learned value envelope on receipt; a replayed real payload *is* a previously-observed legitimate value, so it passes that check by construction and can only be caught by the slower timing-deviation check on a later frame — a real, measured version of the standard masquerade-attack argument: an anomaly-only detector with no sender authentication cannot tell a malicious retransmission from a real one by content alone, only by timing, and timing is a weaker, slower signal. See [How It Works](#how-it-works) for why this gap only shows up cleanly on `body`, this dataset's one zone with a genuinely low-frequency real ID, and `docs/safety_case.md` for the full residual-risk writeup.

Heartbeat IDs (sequence-counter protected) are detected at or near 100% across every fault class, with `spoof_replay` the one exception (23/24, 95.8%) — even a sequence-counted signal isn't a perfect guarantee, though the gap here is one miss in twenty-four, not a systematic weakness.

**False positives.** Of 107,487 total detections logged over the 500-second run, only 191 corresponded to a scheduled fault — **107,296 (99.8%) were false positives.** This is the single most important honest number in this project, not a footnote: the monitor's timing-deviation check uses one fixed 30%-of-nominal-period tolerance for every signal, and this dataset's real jitter on its ~10ms-period IDs — combined with this project's own non-hard-real-time `asyncio` + virtual-bus execution — routinely exceeds that tolerance with no attack present at all. A real per-ID calibrated tolerance (fit to each signal's own observed jitter) is the natural fix; see [Limitations & Roadmap](#limitations--roadmap).

Full report: [`results/report.json`](results/report.json). Full reasoning and the ISO-26262-shaped writeup: [`docs/safety_case.md`](docs/safety_case.md).

## How It Works

**Topology** (`src/canforge/topology.py`). Three zones, each its own CAN channel (`vcan0`/`vcan1`/`vcan2` — real SocketCAN interface names under `--backend socketcan`, shared in-process channel keys under `--backend virtual`, see `transport.py`). A gateway relays the single highest-volume `chassis` signal and the single highest-volume `powertrain` signal onto the `body` bus, each under a brand-new gateway-owned destination ID (`0x7A0`/`0x7A1`) — never the original source ID, so a monitor watching the destination bus can tell a relayed frame from a native one by ID alone.

**Drive-cycle replay** (`replay.py`, `heartbeat.py`). Real per-zone traffic replays with its original inter-frame timing (optionally sped up/truncated — see the `speed` caveat in [Limitations](#limitations--roadmap)); the synthetic heartbeat sends independently at a fixed 50ms period, real wall-clock time regardless of replay speed.

**Fault injection** (`fault_injector.py`, `orchestrator.py`). A seeded, scheduled injector produces four fault classes: `dropped_frame` (suppresses scheduled sends within a time window), `bus_off` (silences a whole "owner group" — a zone's heartbeat plus its top-2 real IDs — simultaneously, the real externally-observable signature of a bus-off node per ISO 11898-1), `spoof_fabricated` (transmits an extra frame with random bytes under a real ID it doesn't own), and `spoof_replay` (transmits an extra frame with the most recently *actually observed* legitimate payload for that ID, via a passive listener cache). Every injected event is logged with an exact ground-truth timestamp to `logs/injected_faults.jsonl`.

Spoof targeting is deliberately different from drop targeting, and it's worth spelling out why: canforge's spoof classes always transmit an *extra* frame — they never suppress the real one they're impersonating. Inserting an extra frame onto one of this dataset's ~10ms-period IDs changes the local frequency enough that the monitor's timing-deviation check fires almost regardless of payload, saturating detection near 100% for *both* spoof variants and masking the actual question this project measures — does a replayed real payload evade the value-envelope check better than a fabricated one? So `dropped_frame` targets each zone's two fastest real IDs (most detection opportunities per unit time, payload-independent), while `spoof_fabricated`/`spoof_replay` target each zone's single *slowest* real ID, timed (when real timestamp data is available) to land near that ID's own next expected transmission — holding timing sophistication equal across both spoof classes so payload realism is the one variable that differs. `chassis` and `powertrain` don't have a genuinely slow ID in this dataset (see [Data](#data)), so that isolation only cleanly shows up for `body` — see Results and `docs/safety_case.md`'s residual-risk section for the honest, measured consequence of that.

**Safety monitor** (`monitor.py`). Two concurrent detection paths per monitored signal: on-receipt (sequence-gap for heartbeats, value-envelope and timing-deviation — a fixed 30%-of-nominal-period tolerance — for everything else with a learned envelope) and a periodic sweep (deadline-miss past 1.5x nominal period, and bus-off correlation across ≥3 owned IDs deadline-missing within one 200ms window). Every detection is logged to `logs/faults.jsonl`.

**Diagnostics** (`isotp_diag.py`). A minimal ISO 15765-2 (ISO-TP) single-frame/multi-frame responder, the one thing allowed to transmit from the monitor's side: answers a fixed diagnostic request with the monitor's live fault summary, ISO-TP-framed. No flow-control frames — a documented simplification, not a certified UDS stack.

**Scoring** (`report.py`). Joins the injector's exact ground-truth schedule (`logs/fault_schedule.json`, persisted by the orchestrator — not reverse-engineered from the noisier per-suppressed-frame log) against the monitor's detections by `(fault_class, id, time window)`, computing true positives, false negatives, false positives, and mean/p95 detection latency per `(fault_class × id_type)` cell, where id_type is `heartbeat` or `real` (`combined` for bus_off, which always targets a whole owner group at once).

## Limitations & Roadmap

- **Frequency-partitioned zones, no DBC.** Every zone/signal name is a frequency-tercile guess, not a verified mapping — see [Data](#data).
- **Additive-frame spoof model.** canforge's spoof classes transmit an extra frame rather than suppressing and replacing the original, which is why the spoof-vs-drop fault-target selection differs (see [How It Works](#how-it-works)) and why the payload-realism finding is genuinely id-frequency-dependent rather than universal on this dataset.
- **`speed != 1.0` desynchronizes timing detection.** The monitor's learned `nominal_period_s` values come from the *original, unscaled* HCRL capture timeline; `DriveCycleReplayer`'s `speed` parameter compresses/stretches wall-clock replay timing but canforge does not rescale the learned periods to match. Running with `speed != 1.0` will produce misleading timing-deviation/deadline-miss rates for real IDs (heartbeat detection is unaffected — its timing is synthetic, generated in real wall-clock time regardless of replay speed). The committed `results/report.json` always uses `speed=1.0`.
- **Fixed 30% timing tolerance, one number for every signal.** This is the single largest driver of the false-positive count in Results: this dataset's real jitter on ~10ms-period IDs, combined with this project's non-hard-real-time `asyncio` + virtual-bus execution, routinely exceeds a flat 30%-of-period tolerance. A per-ID calibrated tolerance (fit to that ID's own observed jitter distribution) is the natural fix, not implemented here.
- **No sender authentication.** Every detection mechanism is anomaly-based. None can distinguish a legitimate retransmission from a malicious one with an authentic-looking payload — the literal reason `spoof_replay` is harder to catch than `spoof_fabricated`. A real mitigation needs per-frame message authentication (AUTOSAR SecOC or similar), out of scope here.
- **No physical-layer fault model.** `bus_off` here is a scheduled silence — the externally observable signature of a real bus-off condition — not a simulation of ISO 11898-1's actual error-counter state machine.
- **Run-to-run variance.** The fault *schedule* is fully deterministic per seed, but exact detection counts/latencies aren't bit-reproducible: the injector and monitor share one sim-clock origin, but real message delivery goes through real `asyncio` + OS thread-pool scheduling. Re-running `canforge run --seed 42` reproduces the same fault schedule, not byte-identical detection numbers.
- **No ISO-TP flow control.** `isotp_diag.py` assumes the receiver's buffer is always ready; it never sends flow-control (PCI `0x3...`) frames.

Natural next steps: a per-ID calibrated timing tolerance (the single highest-leverage fix for the false-positive rate), a masquerade fault class that actually suppresses-and-replaces rather than adds a frame (closing the additive-frame gap above), and a real DBC (or a second labeled dataset) to replace the frequency-tercile zone guess with a verified signal mapping.

## Development

```bash
uv sync
uv run pytest                       # full suite: unit + integration + system
uv run ruff check src/ tests/ scripts/
uv run black --check src/ tests/ scripts/
```

Three real test layers:
1. **Unit** (`tests/unit/`) — pure logic, no vcan, ever.
2. **Integration** (`tests/integration/`) — multiple real components wired together (drive-cycle replay + fault injector + safety monitor, or the shared-sim-clock regression coverage), on `--backend virtual` by default.
3. **System** (`tests/system/`) — a full `Orchestrator.run()` against synthetic fixture data, scored end to end by `report.generate_report()`.

Integration and system tests read their backend from `CANFORGE_TEST_BACKEND` (default `virtual`), so the exact same test files run against real kernel SocketCAN in CI without duplication — see `tests/fixtures/__init__.py`.

**CI doesn't need Docker for the CAN tests because GitHub's `ubuntu-latest` runners are real Linux hosts with the vcan kernel module available.** Docker exists in this project only because the author's development machine is macOS, where Docker Desktop's LinuxKit VM has no CAN kernel support at all — not even a module to load. `.github/workflows/ci.yml` runs five jobs: `lint`, `unit-test`, `virtual-backend` (forces `--backend virtual` through the real CLI on a Linux host that could do real vcan, proving the macOS-forced fallback path itself works, deterministically, independent of the host), `test-vcan` (brings up real `vcan0`/`vcan1`/`vcan2` directly on the runner via `modprobe`/`ip link`, no Docker involved, and runs integration/system tests against them), and `docker-build` (builds the image and runs `docker compose up --abort-on-container-exit`, exercising `docker/entrypoint.sh`'s own real-vcan-then-fallback attempt inside the container).

Local `docker compose -f docker/docker-compose.yml up --build` on this project's own macOS dev machine will print the fallback explanation and run the test suite on `--backend virtual` — that's expected, not a bug.

## License

MIT — see [LICENSE](LICENSE).
