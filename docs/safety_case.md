# canforge Safety Case

**Generated 2026-08-08 04:59 UTC from `results/report.json`** (seed=42,
duration=500.0s, speed=1.0x, backend=virtual).
Regenerate with `uv run python scripts/render_safety_case.py`.

## Scope and Disclaimer

This is **not** a certified or independently audited ISO 26262 safety case. It is
one engineer's single-session artifact, written to demonstrate the *shape* of
automotive safety-case reasoning -- item definition, hazard analysis, safety
mechanisms, and residual risk -- against a real (if small) measured system,
not to satisfy any actual functional-safety process. No formal HARA was
performed, no independent assessor reviewed this, and no part of canforge has
been qualified for use in a real vehicle. Every quantitative claim below is a
number this project's own test harness actually measured on `--backend
virtual`, not an estimate, an industry benchmark, or a number carried over
from a different run.

## Item Definition

**Item:** a 3-zone simulated in-vehicle CAN network (`powertrain` / `chassis`
/ `body`, see `src/canforge/topology.py`), a gateway ECU relaying two
cross-zone signals under gateway-owned arbitration IDs, and a read-only
safety-monitor ECU with anomaly-detection coverage over every signal on all
three buses. Traffic is real 2017 HCRL Car Hacking Dataset attack-free
captures (`data/raw/normal_run_data.txt`), replayed with original inter-frame
timing, plus one synthetic sequence-counted heartbeat per zone. The item's
function under test is the safety monitor's ability to detect four
adversary-modeled fault classes -- dropped frames, bus-off silence,
fabricated-payload spoofing, and replayed-payload spoofing -- injected by a
seeded, scheduled fault injector (`src/canforge/fault_injector.py`,
`src/canforge/orchestrator.py`) against both the synthetic heartbeat IDs and
real replayed IDs.

**Out of scope:** ECU hardware, the physical CAN transceiver/bus layer
(canforge runs entirely over `python-can`'s SocketCAN or in-process virtual
backends -- see `src/canforge/transport.py`), any actuation or control logic
downstream of a detected fault, and any of ISO 26262's process requirements
(work products, independent confirmation review, tool qualification).

## HARA-lite

*Illustrative, not a rigorous HARA.* Three hazards, one per zone, chosen to
be representative of the kind of reasoning a real HARA would formalize --
not derived from any actual vehicle risk assessment, and the ASIL letters
below are illustrative placements on the standard S/E/C scale, not a
computed or reviewed rating.

| # | Zone | Hazard | Severity | Exposure | Controllability | Illustrative ASIL |
|---|------|--------|:---:|:---:|:---:|:---:|
| H1 | Powertrain | A spoofed or corrupted high-frequency powertrain signal (this project's top-volume replayed ID) reaches a downstream consumer as if genuine | S2 | E4 | C2 | B |
| H2 | Chassis/ADAS | The gateway-relayed chassis signal (`adas_object_list`, see `topology.build_relay_rules`) is dropped or delayed, so the body zone acts on stale perception-adjacent data | S3 | E3 | C3 | C |
| H3 | Body | A bus-off event silences a body-zone ECU's full owned ID group without any other zone noticing | S1 | E2 | C1 | A |

## Item's Safety Mechanism: The Safety Monitor

`src/canforge/monitor.py`'s `SafetyMonitor` is the item's only safety
mechanism under test. It runs two concurrent detection paths against every
monitored signal (heartbeat, real/replayed, and gateway-relay-destination
IDs): a **per-receipt** check (sequence-gap for heartbeats, value-envelope
and timing-deviation for everything with a value envelope) and a **periodic
sweep** (deadline-miss, and bus-off correlation across >=3 owned IDs
deadline-missing within a 200ms window). Tunables
(`DEADLINE_MULTIPLIER=1.5`, `SPOOF_PERIOD_TOLERANCE=30%`,
`BUS_OFF_MIN_DISTINCT_IDS=3`) are stated choices in `topology.py`, not
derived from any calibration process -- see Residual Risk.

### Measured Detection Performance

Scored by `src/canforge/report.py`, joining 192 scheduled
fault-injection events (`logs/fault_schedule.json`) against 107487
monitor detections (`logs/faults.jsonl`) within a 2.0s match window.
191 detections matched a scheduled event; 107296
did not (see Residual Risk).

| Fault Class | ID Type | Detection Mechanism | Injected | Detected | Detection Rate | Mean Latency | p95 Latency |
|---|---|---|---:|---:|---:|---:|---:|
| Dropped frame | Heartbeat (sequence-counted) | Deadline-miss sweep (silence > 1.5x nominal period) | 24 | 24 | 100.0% | 76.48 ms | 79.11 ms |
| Dropped frame | Real/replayed | Deadline-miss sweep (silence > 1.5x nominal period) | 48 | 48 | 100.0% | 72.23 ms | 580.37 ms |
| Bus-off | Combined (whole owner group) | Correlated deadline-miss across >=3 owned IDs within 200ms | 24 | 24 | 100.0% | 60.72 ms | 84.92 ms |
| Spoof (fabricated payload) | Heartbeat (sequence-counted) | Value-envelope + timing-deviation check on receipt | 24 | 24 | 100.0% | 17.55 ms | 7.33 ms |
| Spoof (fabricated payload) | Real/replayed | Value-envelope + timing-deviation check on receipt | 24 | 24 | 100.0% | 56.85 ms | 199.65 ms |
| Spoof (replayed real payload) | Heartbeat (sequence-counted) | Timing-deviation check on receipt (envelope inherently passes) | 24 | 23 | 95.8% | 4.92 ms | 3.89 ms |
| Spoof (replayed real payload) | Real/replayed | Timing-deviation check on receipt (envelope inherently passes) | 24 | 24 | 100.0% | 116.51 ms | 606.47 ms |

**Residual-risk statement per fault class:**

- **dropped_frame** -- deadline-based detection is inherent to the mechanism (silence past 1.5x nominal period always eventually crosses the threshold); residual risk is bounded by the measured latency above, not an open detection gap.
- **bus_off** -- detection requires >=3 distinct owned IDs to deadline-miss inside one 200ms window; a bus-off event affecting fewer than 3 owned IDs, or spread across a longer silence, would not correlate and would only surface as individual dropped_frame detections instead.
- **spoof_fabricated** -- a fabricated payload only needs to violate the learned per-byte value envelope OR the id's timing schedule to be caught; both checks are independent, so evasion requires forging a value inside the observed range *and* landing inside the timing tolerance simultaneously.
- **spoof_replay** -- see [Limitations & Roadmap](../README.md#limitations--roadmap) in the README: a replayed real payload passes the value-envelope check by construction (it *is* a previously-observed legitimate value), so it can only be caught by the timing-deviation check. Because canforge's spoof fault classes always transmit an *extra* frame rather than suppressing the original, this residual risk is genuinely id-frequency-dependent -- see the README for the measured latency gap between spoof_fabricated and spoof_replay on this dataset's slowest per-zone real ID, and why the fastest real IDs don't show the same gap at all (the additive-frame timing perturbation alone saturates detection there, regardless of payload).

## Residual Risk / Open Items

1. **False-positive volume.** 107296 of 107487 logged detections (99.8%) did not correspond to any scheduled fault. The dominant driver, per manual inspection during development, is the timing-deviation check's fixed 30%-of-nominal-period tolerance being too tight for this dataset's real jitter on high-frequency IDs (~10ms period) under this project's non-hard-real-time `asyncio`+virtual-bus execution -- a real, disclosed limitation of a single fixed tolerance across every signal, not a tuned per-ID model. See README Limitations.
2. **No sender authentication.** Every detection mechanism here is anomaly-based (timing, value range, sequence counter). None of them can distinguish a legitimate retransmission from a malicious one carrying an authentic-looking payload -- the fundamental reason `spoof_replay` against real IDs is harder to catch than `spoof_fabricated`. A real mitigation needs message authentication (e.g. AUTOSAR SecOC / CAN-FD MACsec-style per-frame MACs), which is out of scope for this project.
3. **Untuned monitor tunables.** `DEADLINE_MULTIPLIER`, `SPOOF_PERIOD_TOLERANCE`, and `BUS_OFF_MIN_DISTINCT_IDS` (`topology.py`) are stated, reasonable-sounding choices, not the output of any calibration sweep against this dataset's actual jitter distribution.
4. **No physical-layer fault model.** canforge has no analog/electrical fault model (bit errors, bus arbitration loss, clock drift) -- `bus_off` here is a scheduled silence, the *externally observable signature* of a real bus-off condition, not a simulation of the underlying error-counter state machine ISO 11898-1 actually specifies.
5. **Frequency-partitioned zone assignment.** The powertrain/chassis/body split is a frequency-tercile partition of observed arbitration IDs (`topology.py` docstring), not a verified function mapping -- there is no public DBC for the HCRL dataset. Every "zone" and "signal name" claim in this document inherits that uncertainty.
6. **Run-to-run variance.** The fault *schedule* is fully deterministic for a given seed, but exact detection counts/latencies are not bit-reproducible across runs: the monitor and injector share a sim-clock origin, but real messages are delivered by real `asyncio` + OS thread-pool scheduling, so real-world jitter differs run to run. Re-running `canforge run --seed 42` will not reproduce this exact report byte-for-byte, though the qualitative findings above have been stable across the runs performed during development.