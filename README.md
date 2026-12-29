# Chronos Engine

**Deterministic macro-economic simulation at machine speed.**

A deterministic multi-agent economic sandbox: heterogeneous agents produce,
consume, and trade through an order book; you can inject inflation,
trust-collapse, and black-swan shocks. Same seed + same parameters reproduce
the run bit-for-bit, and the final state carries a SHA-256 hash you can
verify. Pure Python standard library, zero dependencies.

中文文档: [README.zh-CN.md](README.zh-CN.md)

## Quick start

```bash
python3 chronos.py --seed 42 --agents 200 --ticks 300 --shock 150:blackswan:0.3
python3 chronos.py --seed 42 --agents 200 --ticks 300 --json
python3 chronos.py --seed 42 --agents 200 --ticks 300 --verify-hash <hash>
python3 chronos.py --event 100:inflation:0.1 --event 200:trust:0.3 --export-csv series.csv
python3 chronos.py --sweep-seeds 1,2,3,42 --sweep-magnitudes 0,0.3,0.6
python3 chronos.py --network-k 4 --contagion 0.3
python3 chronos.py --sensitivity
python3 -m unittest -v
```

Shock format: `tick:kind:magnitude`, kind ∈ `inflation|trust|blackswan`;
`--shock` / `--event` may be repeated.

## What's inside

- **DataCollector** — model-level and agent-level time-series collection;
  reporters may be attribute names or callables, with an optional interval;
  exports CSV (both levels) and JSON. Collection only observes and never
  touches the RNG, so attaching a collector leaves the state hash unchanged
  (locked in by tests).
- **EventSchedule** — explicit event table with one-off and recurring events,
  sorted `table()` export, and parameter validation. Coexists with legacy
  shocks: within a tick, legacy shocks run first, then scheduled events in
  insertion order.
- **BatchRunner** — Cartesian parameter sweeps (seed, shock magnitude,
  volatility, …) with a `shock_sweep(seeds, magnitudes)` shortcut; `aggregate`
  groups by any parameter and reports mean/std/min/max/n for final price,
  final Gini, bankruptcies, median wealth, and total trades. Runs sequentially
  to preserve determinism.
- **AgentNetwork** — deterministic small-world network (topology, clustering
  coefficient, connected components); hoarding/trust contagion spreads along
  edges. Opt-in via `Chronos(network=..., contagion=...)`, does not consume
  simulation RNG.
- **SensitivityAnalyzer** — Morris sensitivity screening (mu / mu_star / sigma
  ranking) with a Chronos-specific entry point and `--sensitivity` CLI flag.
- **resilience_report()** — shock resilience report: drawdown %, recovery
  tick, and a 0–100 resilience score; printed automatically by the CLI when a
  shock is present.
- Strict parameter validation: invalid inputs (zero agents, negative
  volatility, NaN magnitude, re-running a mutated instance, empty sweeps,
  unknown parameters) raise explicit `ValueError`/`RuntimeError`; bad CLI
  arguments exit 2.

## Measured results (2026-12-29, see DEMO.txt)

- 200 agents × 300 ticks, black swan at tick 150 (30% hit): 0.089s, 4,371
  trades, final price 5.0037, Gini 0.5025, 47/200 bankrupt, median wealth
  191.56.
- Replaying the same seed with `--verify-hash` prints `STATE_HASH MATCH`
  (exit 0).
- BatchRunner: 4 seeds × 3 shock magnitudes = 12 runs (200×300) in ~2.6s;
  as black-swan magnitude goes 0 → 0.3 → 0.6, mean median wealth falls
  274.74 → 161.28 → 111.07 and mean Gini rises 0.4915 → 0.5597 → 0.5927 —
  monotonic and in the expected direction.
- DataCollector `--export-csv` writes 301 lines (header + 300 ticks).
- 34/34 tests pass (`test_chronos.py` + `test_chronos_edge.py`): determinism,
  seed sensitivity, shock effects, Gini bounds, performance, collector
  round-trips and hash invariance, schedule ordering/recurrence/validation,
  sweep aggregation, network contagion, Morris ranking, resilience report,
  and edge-case validation.

## Inspiration and licenses

Clean-room reimplementation — concepts learned, no upstream code copied:

- [mesa/mesa](https://github.com/mesa/mesa) (Apache-2.0) — Model/Agent split,
  DataCollector-style two-level reporters, batch-run parameter sweeps, event
  scheduling. Differences: zero-dependency standard library only (Mesa pulls
  in pandas etc.; here CSV/JSON are strings and files), the collector
  deliberately never consumes RNG to keep bit-for-bit determinism and state
  hashing, BatchRunner is sequential (no multiprocessing), and the event
  table carries only this project's three shock kinds, not generic callbacks.
- [NetworkX](https://github.com/networkx/networkx) (BSD-3-Clause) — graph
  topology, clustering coefficient, connected components.
- [SALib](https://github.com/SALib/SALib) (MIT) — Morris sensitivity screening.

## Honest limitations

Toy model, not calibrated against real economic data; single good, single
market; the long-run price decline and high bankruptcy rate show parameters
are not tuned; no visualisation; pure Python will be slow at very large
scale (100k agents). A self-trading agent's bid is skipped (a matching
opportunity loss, kept for hash compatibility).

## License

MIT. See [LICENSE](LICENSE).
