#!/usr/bin/env python3
"""Chronos Engine — deterministic multi-agent macro-economy sandbox.

Pure Python stdlib. Same seed + same parameters => bit-identical final
state hash (replayable). Heterogeneous agents produce, consume and trade
a single good through a sorted order-book (asks vs bids) each tick.
Shocks (inflation / trust collapse / black swan) can be injected at a
chosen tick to stress-test the economy.

This is a toy research sandbox, not a calibrated economic model.
"""
import argparse, csv, hashlib, io, itertools, json, math, random, statistics, sys, time
from dataclasses import dataclass


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


SHOCK_KINDS = ("inflation", "trust", "blackswan")


def _validate_shock(tick, kind, magnitude):
    if not _is_int(tick) or tick < 0:
        raise ValueError(f"shock tick must be a non-negative int, got {tick!r}")
    if kind not in SHOCK_KINDS:
        raise ValueError(f"unknown shock kind: {kind} (want {SHOCK_KINDS})")
    if not _finite(magnitude) or not 0 <= magnitude <= 1:
        raise ValueError(f"shock magnitude must be finite in [0, 1], got {magnitude!r}")
    return (tick, kind, float(magnitude))


@dataclass
class Agent:
    aid: int
    wealth: float          # cash
    goods: float           # inventory of the traded good
    productivity: float    # goods produced per tick
    need: float            # goods consumed per tick
    risk: float            # 0..1, willingness to bid aggressively
    hoard: float           # 0..1, reluctance to sell surplus


def gini(values):
    vals = list(values)
    if any(not _finite(v) for v in vals):
        raise ValueError("gini values must be finite numbers")
    xs = sorted(max(0.0, v) for v in vals)
    n = len(xs)
    if n == 0 or sum(xs) == 0:
        return 0.0
    cum = sum((i + 1) * x for i, x in enumerate(xs))
    return (2 * cum) / (n * sum(xs)) - (n + 1) / n


class Chronos:
    def __init__(self, seed=42, agents=200, ticks=300, volatility=0.5, shocks=None,
                 collector=None, schedule=None, network=None, contagion=0.0):
        if not _is_int(seed):
            raise ValueError(f"seed must be an int, got {seed!r}")
        if not _is_int(agents) or agents < 1:
            raise ValueError(f"agents must be a positive int, got {agents!r}")
        if not _is_int(ticks) or ticks < 0:
            raise ValueError(f"ticks must be a non-negative int, got {ticks!r}")
        if not _finite(volatility) or volatility < 0:
            raise ValueError(f"volatility must be finite and >= 0, got {volatility!r}")
        if not _finite(contagion) or not 0 <= contagion <= 1:
            raise ValueError(f"contagion must be finite in [0, 1], got {contagion!r}")
        if contagion and network is None:
            raise ValueError("contagion > 0 needs an AgentNetwork")
        if network is not None and len(network) != agents:
            raise ValueError(f"network has {len(network)} nodes, agents={agents}")
        self.seed, self.ticks, self.volatility = seed, ticks, float(volatility)
        try:
            self.shocks = [_validate_shock(*s) for s in (shocks or [])]
        except TypeError as e:
            raise ValueError(f"shocks must be (tick, kind, magnitude) triples: {e}") from e
        self.collector = collector          # optional DataCollector (observe-only)
        self.schedule = schedule            # optional EventSchedule
        self.network = network              # optional AgentNetwork (opt-in)
        self.contagion = float(contagion)
        self._ran = False
        rng = random.Random(seed)
        self.rng = rng
        self.agents = [
            Agent(i,
                  wealth=round(rng.uniform(50, 500), 2),
                  goods=rng.uniform(0, 5),
                  productivity=rng.uniform(0.5, 2.5),
                  need=rng.uniform(0.8, 1.6),
                  risk=rng.random(),
                  hoard=rng.random())
            for i in range(agents)
        ]
        self.price = 10.0
        self.history = []                   # per-tick metrics dicts
        self.total_trades = 0

    # -- one tick ---------------------------------------------------------
    def _apply_shock(self, kind, mag):
        rng = self.rng
        if kind == "inflation":             # cash loses value, price jumps
            for a in self.agents:
                a.wealth *= (1 - mag)
            self.price *= (1 + mag * 2)
        elif kind == "trust":               # agents hoard, stop selling
            for a in self.agents:
                a.hoard = min(1.0, a.hoard + mag)
        elif kind == "blackswan":           # random subset loses wealth+goods
            for a in self.agents:
                if rng.random() < mag:
                    a.wealth *= 0.3
                    a.goods *= 0.5
        else:
            raise ValueError(f"unknown shock: {kind}")

    def step(self, tick):
        rng, vol = self.rng, self.volatility
        for (t, kind, mag) in self.shocks:
            if t == tick:
                self._apply_shock(kind, mag)
        if self.schedule is not None:
            for ev in self.schedule.events_at(tick):
                self._apply_shock(ev.kind, ev.magnitude)
        # produce & consume
        for a in self.agents:
            a.goods += a.productivity * rng.uniform(0.8, 1.2)
            eaten = min(a.goods, a.need)
            a.goods -= eaten
            if eaten < a.need * 0.5:        # hunger: pay premium later (bid up)
                a.risk = min(1.0, a.risk + 0.05)
        if self.network is not None and self.contagion:
            # Hoarding spreads along social ties (trust contagion). Pure
            # arithmetic on current state: consumes no RNG, so a network
            # run is still bit-reproducible from its seed.
            spread = self.network.contagion_step(
                [a.hoard for a in self.agents], self.contagion)
            for a, h in zip(self.agents, spread):
                a.hoard = min(1.0, max(0.0, h))
        # build order book
        asks, bids = [], []                 # (price, agent_id, qty)
        for a in self.agents:
            surplus = a.goods - a.need      # keep one tick of buffer
            if surplus > 0.1 and rng.random() > a.hoard * 0.8:
                ask = self.price * rng.uniform(0.9, 1.0 + 0.3 * vol)
                asks.append((ask, a.aid, surplus * rng.uniform(0.5, 1.0)))
            deficit = a.need * 1.5 - a.goods
            if deficit > 0.1 and a.wealth > 1:
                bid = self.price * rng.uniform(0.95, 1.0 + 0.5 * a.risk * (0.5 + vol))
                qty = min(deficit, a.wealth / max(bid, 0.01))
                if qty > 0.01:
                    bids.append((bid, a.aid, qty))
        asks.sort(key=lambda x: (x[0], x[1]))
        bids.sort(key=lambda x: (-x[0], x[1]))
        # match: cheapest ask vs highest bid while bid >= ask
        trades, volume, value = 0, 0.0, 0.0
        ai = bi = 0
        asks = [list(x) for x in asks]
        bids = [list(x) for x in bids]
        while ai < len(asks) and bi < len(bids):
            ask_p, seller_id, ask_q = asks[ai]
            bid_p, buyer_id, bid_q = bids[bi]
            if bid_p < ask_p or seller_id == buyer_id:
                if seller_id == buyer_id:
                    bi += 1
                    continue
                break
            qty = min(ask_q, bid_q)
            price = (ask_p + bid_p) / 2
            seller, buyer = self.agents[seller_id], self.agents[buyer_id]
            qty = min(qty, seller.goods, buyer.wealth / price)
            if qty <= 0.001:
                ai += 1
                continue
            seller.goods -= qty; seller.wealth += qty * price
            buyer.goods += qty;  buyer.wealth -= qty * price
            asks[ai][2] -= qty;  bids[bi][2] -= qty
            trades += 1; volume += qty; value += qty * price
            if asks[ai][2] <= 0.001: ai += 1
            if bids[bi][2] <= 0.001: bi += 1
        if volume > 0:                      # price discovery: VWAP, damped
            vwap = value / volume
            self.price = round(0.7 * self.price + 0.3 * vwap, 4)
        self.total_trades += trades
        wealths = [a.wealth for a in self.agents]
        self.history.append({
            "tick": tick, "price": round(self.price, 4), "trades": trades,
            "volume": round(volume, 2), "gini": round(gini(wealths), 4),
            "median_wealth": round(statistics.median(wealths), 2),
            "bankrupt": sum(1 for w in wealths if w < 1.0),
        })
        if self.collector is not None:      # observe-only: never touches rng
            self.collector.collect(self, tick)

    def run(self):
        if self._ran or self.history:
            raise RuntimeError(
                "this Chronos instance already ran; create a fresh one to "
                "replay (re-running would silently continue from mutated state)")
        self._ran = True
        for t in range(self.ticks):
            self.step(t)
        return self.summary()

    def state_hash(self):
        canon = json.dumps(
            [[a.aid, round(a.wealth, 4), round(a.goods, 4)] for a in self.agents]
            + [round(self.price, 4)],
            separators=(",", ":")).encode()
        return hashlib.sha256(canon).hexdigest()

    def summary(self):
        last = self.history[-1] if self.history else {}
        out = {
            "seed": self.seed, "agents": len(self.agents), "ticks": self.ticks,
            "volatility": self.volatility, "shocks": self.shocks,
            "final_price": round(self.price, 4),
            "final_gini": last.get("gini"), "bankrupt": last.get("bankrupt"),
            "median_wealth": last.get("median_wealth"),
            "total_trades": self.total_trades,
            "state_hash": self.state_hash(),
        }
        if self.network is not None:
            out["network"] = self.network.stats()
            out["contagion"] = self.contagion
        return out


# ---------------------------------------------------------------------------
# Architecture borrowed (clean-room, no upstream code) from Mesa
# (mesa/mesa, Apache-2.0): Model/Agent split already existed here; the three
# pieces below adapt its DataCollector, batch-run and event-scheduling ideas
# to this sandbox's own deterministic, zero-dependency design. See README.
# ---------------------------------------------------------------------------

def _resolve(reporter, obj):
    """A reporter is a callable(obj)->value or an attribute name."""
    return reporter(obj) if callable(reporter) else getattr(obj, reporter)


class DataCollector:
    """Time-series collection at model level and/or agent level.

    Reporters map a column name to a callable or attribute name, e.g.
    DataCollector(model_reporters={"price": "price",
                                   "gini": lambda s: s.history[-1]["gini"]},
                  agent_reporters={"wealth": "wealth"}, interval=10)
    Attach via Chronos(..., collector=dc) or call dc.collect(sim, tick)
    manually. Collection is observe-only and never consumes the sim RNG,
    so attaching a collector cannot change the state hash.
    """

    def __init__(self, model_reporters=None, agent_reporters=None, interval=1):
        if not _is_int(interval) or interval < 1:
            raise ValueError("interval must be a positive int")
        self.model_reporters = dict(model_reporters) if model_reporters else {}
        self.agent_reporters = dict(agent_reporters) if agent_reporters else {}
        self.interval = interval
        self.model_rows = []
        self.agent_rows = []

    @classmethod
    def default(cls, interval=1):
        """Collectors for the built-in per-tick metrics + agent wealth/goods."""
        return cls(
            model_reporters={
                "price": "price",
                "gini": lambda s: s.history[-1]["gini"],
                "median_wealth": lambda s: s.history[-1]["median_wealth"],
                "bankrupt": lambda s: s.history[-1]["bankrupt"],
                "trades": lambda s: s.history[-1]["trades"],
                "volume": lambda s: s.history[-1]["volume"],
            },
            agent_reporters={"wealth": "wealth", "goods": "goods"},
            interval=interval)

    def collect(self, sim, tick):
        if tick % self.interval:
            return False
        if self.model_reporters:
            row = {"tick": tick}
            for name, rep in self.model_reporters.items():
                row[name] = _resolve(rep, sim)
            self.model_rows.append(row)
        if self.agent_reporters:
            for a in sim.agents:
                row = {"tick": tick, "agent_id": a.aid}
                for name, rep in self.agent_reporters.items():
                    row[name] = _resolve(rep, a)
                self.agent_rows.append(row)
        return True

    def series(self, name):
        return [row[name] for row in self.model_rows]

    def _csv_text(self, rows, leading):
        buf = io.StringIO()
        fields = leading + [k for k in (rows[0] if rows else {})
                            if k not in leading]
        writer = csv.DictWriter(buf, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
        return buf.getvalue()

    def model_csv(self):
        return self._csv_text(self.model_rows, ["tick"])

    def agent_csv(self):
        return self._csv_text(self.agent_rows, ["tick", "agent_id"])

    def export_csv(self, path, level="model"):
        if level not in ("model", "agent"):
            raise ValueError(f"unknown level: {level}")
        with open(path, "w", newline="") as f:
            f.write(self.model_csv() if level == "model" else self.agent_csv())
        return path

    def to_json(self, indent=2):
        return json.dumps({"model": self.model_rows, "agents": self.agent_rows},
                          indent=indent)

    def export_json(self, path):
        with open(path, "w") as f:
            f.write(self.to_json())
        return path


@dataclass
class ScheduledEvent:
    tick: int
    kind: str
    magnitude: float
    label: str = ""


class EventSchedule:
    """Explicit event table: what fires, at which tick, how hard.

    schedule = EventSchedule()
    schedule.add(150, "blackswan", 0.3, label="crash")
    schedule.add_recurring(50, 50, "inflation", 0.05, count=4)
    Chronos(..., schedule=schedule).run()
    Events at the same tick fire in insertion order, after legacy shocks.
    """

    def __init__(self, events=None):
        self._events = []
        for ev in events or []:
            self.add(*ev) if isinstance(ev, tuple) else self.add(
                ev.tick, ev.kind, ev.magnitude, ev.label)

    def add(self, tick, kind, magnitude, label=""):
        tick, kind, magnitude = _validate_shock(tick, kind, magnitude)
        ev = ScheduledEvent(tick, kind, magnitude, label)
        self._events.append(ev)
        return ev

    def add_recurring(self, start, interval, kind, magnitude, count, label=""):
        if not _is_int(interval) or not _is_int(count) or interval < 1 or count < 1:
            raise ValueError("interval and count must be positive ints")
        return [self.add(start + i * interval, kind, magnitude,
                         label or f"{kind}#{i + 1}") for i in range(count)]

    def events_at(self, tick):
        return [ev for ev in self._events if ev.tick == tick]

    def table(self):
        """All events as dicts, sorted by tick (insertion order within a tick)."""
        return [{"tick": ev.tick, "kind": ev.kind, "magnitude": ev.magnitude,
                 "label": ev.label}
                for ev in sorted(self._events, key=lambda e: e.tick)]

    def __len__(self):
        return len(self._events)


class BatchRunner:
    """Parameter sweep: cartesian product of sweep values over base params.

    BatchRunner.shock_sweep(seeds=[1, 2, 3], magnitudes=[0.0, 0.3, 0.6],
                            agents=100, ticks=200).run()
    Each run is a fresh Chronos; results keep the swept params next to the
    summary metrics so aggregate(group_by="shock_magnitude") can average
    final_price / final_gini / bankrupt / median_wealth / total_trades.
    Runs are sequential on purpose: deterministic and dependency-free.
    """

    METRICS = ("final_price", "final_gini", "bankrupt",
               "median_wealth", "total_trades")

    def __init__(self, base=None, sweep=None):
        self.base = {"seed": 42, "agents": 200, "ticks": 300, "volatility": 0.5,
                     "shock_kind": "blackswan", "shock_tick": 150,
                     "shock_magnitude": 0.0}
        unknown = set(base or {}) - set(self.base)
        if unknown:
            raise ValueError(f"unknown base params: {sorted(unknown)}")
        self.base.update(base or {})
        self.sweep = dict(sweep or {})
        unknown = set(self.sweep) - set(self.base)
        if unknown:
            raise ValueError(f"unknown sweep params: {sorted(unknown)}")
        for key, values in self.sweep.items():
            if not isinstance(values, (list, tuple)) or not values:
                raise ValueError(f"sweep {key!r} must be a non-empty list")
        self.results = []

    @classmethod
    def shock_sweep(cls, seeds, magnitudes, **base):
        return cls(base=base,
                   sweep={"seed": list(seeds),
                          "shock_magnitude": list(magnitudes)})

    def run(self):
        self.results = []
        keys = list(self.sweep)
        combos = itertools.product(*(self.sweep[k] for k in keys)) if keys else [()]
        for combo in combos:
            params = {**self.base, **dict(zip(keys, combo))}
            mag = params["shock_magnitude"]
            shocks = ([(params["shock_tick"], params["shock_kind"], mag)]
                      if mag else [])
            summary = Chronos(seed=params["seed"], agents=params["agents"],
                              ticks=params["ticks"],
                              volatility=params["volatility"],
                              shocks=shocks).run()
            self.results.append({**params,
                                 **{m: summary[m] for m in self.METRICS},
                                 "state_hash": summary["state_hash"]})
        return self.results

    def aggregate(self, group_by=None, metrics=None):
        """Mean/std/min/max/n per metric, optionally grouped by one param."""
        if not self.results:
            raise ValueError("no results yet: call run() first")
        if group_by is not None and group_by not in self.results[0]:
            raise ValueError(f"unknown group_by param: {group_by!r}")
        metrics = metrics or self.METRICS
        bad = [m for m in metrics if m not in self.METRICS]
        if bad:
            raise ValueError(f"unknown metrics: {bad} (want {self.METRICS})")
        if any(r[m] is None for r in self.results for m in metrics):
            raise ValueError("some runs have no value for a metric "
                             "(e.g. ticks=0); cannot aggregate")
        groups = {}
        for row in self.results:
            key = row[group_by] if group_by else "all"
            groups.setdefault(key, []).append(row)
        out = {}
        for key, rows in groups.items():
            stats = {"n": len(rows)}
            for m in metrics:
                vals = [r[m] for r in rows]
                stats[m] = {"mean": round(statistics.fmean(vals), 4),
                            "std": round(statistics.pstdev(vals), 4)
                            if len(vals) > 1 else 0.0,
                            "min": min(vals), "max": max(vals)}
            out[key] = stats
        return out


# ---------------------------------------------------------------------------
# Fusion round (clean-room, mechanism only, no upstream code):
#  * NetworkX (networkx/networkx, BSD-3-Clause): graph topology as a first-
#    class object + clustering coefficient / connected components metrics.
#    Here: a deterministic Watts-Strogatz-style small-world AgentNetwork and
#    hoarding ("trust") contagion along its edges, opt-in via
#    Chronos(network=..., contagion=...). Default off => old hashes unchanged.
#  * SALib (SALib/SALib, MIT): Morris elementary-effects sensitivity screening
#    (mu / mu_star / sigma per parameter) to rank which knob actually moves
#    an outcome, instead of eyeballing sweep tables.
#  * Own innovation: resilience_report() — drawdown + recovery-time + a
#    0..100 resilience score for a shocked run, from its own history.
# ---------------------------------------------------------------------------

class AgentNetwork:
    """Deterministic small-world social graph over agent ids 0..n-1.

    Ring lattice (each node wired to k/2 neighbours per side), then each
    lattice edge rewired with probability `rewire` using a private RNG, so
    the topology is reproducible from `seed` and never touches the sim RNG.
    """

    def __init__(self, n, k=4, rewire=0.1, seed=0):
        if not _is_int(n) or n < 1:
            raise ValueError(f"n must be a positive int, got {n!r}")
        if not _is_int(k) or k < 0 or k % 2 or k >= max(n, 1) and n > 1:
            raise ValueError(f"k must be an even int with 0 <= k < n, got {k!r}")
        if n == 1 and k:
            raise ValueError("a single node cannot have neighbours (k must be 0)")
        if not _finite(rewire) or not 0 <= rewire <= 1:
            raise ValueError(f"rewire must be finite in [0, 1], got {rewire!r}")
        self.n, self.k, self.rewire, self.seed = n, k, float(rewire), seed
        adj = [set() for _ in range(n)]
        for i in range(n):
            for j in range(1, k // 2 + 1):
                t = (i + j) % n
                adj[i].add(t); adj[t].add(i)
        rng = random.Random(seed)
        for i in range(n):
            for j in range(1, k // 2 + 1):
                t = (i + j) % n
                if t not in adj[i] or rng.random() >= rewire:
                    continue
                choices = [c for c in range(n) if c != i and c not in adj[i]]
                if not choices:
                    continue
                new = choices[rng.randrange(len(choices))]
                adj[i].discard(t); adj[t].discard(i)
                adj[i].add(new); adj[new].add(i)
        self._adj = [sorted(s) for s in adj]

    def __len__(self):
        return self.n

    def neighbors(self, i):
        if not _is_int(i) or not 0 <= i < self.n:
            raise ValueError(f"node {i!r} out of range 0..{self.n - 1}")
        return list(self._adj[i])

    def degree(self, i):
        return len(self.neighbors(i))

    def edges(self):
        return [(i, j) for i in range(self.n) for j in self._adj[i] if i < j]

    def clustering_coefficient(self):
        """Mean local clustering (NetworkX-style): share of neighbour pairs
        that are themselves linked. Isolated/low-degree nodes count 0."""
        total = 0.0
        for i in range(self.n):
            nb = self._adj[i]
            if len(nb) < 2:
                continue
            links = sum(1 for a in nb for b in nb
                        if a < b and b in self._adj[a])
            total += 2 * links / (len(nb) * (len(nb) - 1))
        return total / self.n if self.n else 0.0

    def components(self):
        seen, comps = set(), []
        for start in range(self.n):
            if start in seen:
                continue
            stack, comp = [start], []
            seen.add(start)
            while stack:
                u = stack.pop(); comp.append(u)
                for v in self._adj[u]:
                    if v not in seen:
                        seen.add(v); stack.append(v)
            comps.append(sorted(comp))
        return comps

    def stats(self):
        degrees = [len(a) for a in self._adj]
        return {"nodes": self.n, "edges": len(self.edges()),
                "mean_degree": round(statistics.fmean(degrees), 4) if degrees else 0.0,
                "clustering": round(self.clustering_coefficient(), 4),
                "components": len(self.components())}

    def contagion_step(self, values, strength):
        """One diffusion step: each node moves `strength` of the way toward
        its neighbours' mean. Isolated nodes are unchanged. Pure function."""
        if len(values) != self.n:
            raise ValueError(f"values has {len(values)} items, network has {self.n}")
        if not _finite(strength) or not 0 <= strength <= 1:
            raise ValueError(f"strength must be finite in [0, 1], got {strength!r}")
        out = []
        for i, v in enumerate(values):
            nb = self._adj[i]
            if not nb or not strength:
                out.append(v)
            else:
                out.append(v + strength * (statistics.fmean(values[j] for j in nb) - v))
        return out


class SensitivityAnalyzer:
    """Morris elementary-effects screening (SALib mechanism, clean-room).

    params: {name: (low, high)}. morris(evaluate) runs `trajectories`
    random walks on a `levels`-grid of the unit cube, stepping one
    parameter at a time; evaluate(dict_of_real_values) -> float.
    Returns per-parameter mu (signed mean effect), mu_star (mean |effect|,
    the ranking key) and sigma (spread => nonlinearity/interaction).
    """

    def __init__(self, params):
        if not isinstance(params, dict) or not params:
            raise ValueError("params must be a non-empty {name: (low, high)} dict")
        self.params = {}
        for name, bounds in params.items():
            lo, hi = bounds
            if not _finite(lo) or not _finite(hi) or not lo < hi:
                raise ValueError(f"param {name!r} needs finite low < high, got {bounds!r}")
            self.params[name] = (float(lo), float(hi))

    def morris(self, evaluate, trajectories=4, levels=4, seed=0):
        if not _is_int(trajectories) or trajectories < 1:
            raise ValueError("trajectories must be a positive int")
        if not _is_int(levels) or levels < 2:
            raise ValueError("levels must be an int >= 2")
        names = list(self.params)
        delta = 1.0 / (levels - 1)
        rng = random.Random(seed)
        effects = {name: [] for name in names}

        def real(unit):
            return {name: self.params[name][0]
                    + unit[name] * (self.params[name][1] - self.params[name][0])
                    for name in names}

        for _ in range(trajectories):
            unit = {name: rng.randrange(levels - 1) * delta for name in names}
            order = names[:]; rng.shuffle(order)
            y = evaluate(real(unit))
            for name in order:
                unit = dict(unit); unit[name] += delta
                y2 = evaluate(real(unit))
                effects[name].append((y2 - y) / delta)
                y = y2
        out = {}
        for name in names:
            ee = effects[name]
            out[name] = {
                "mu": round(statistics.fmean(ee), 6),
                "mu_star": round(statistics.fmean(abs(e) for e in ee), 6),
                "sigma": round(statistics.pstdev(ee), 6) if len(ee) > 1 else 0.0,
                "n_effects": len(ee),
            }
        out["_ranking"] = sorted(names, key=lambda n: -out[n]["mu_star"])
        return out

    @classmethod
    def chronos(cls, metric="final_gini", trajectories=3, agents=60, ticks=80,
                seed=42, shock_kind="blackswan"):
        """Rank volatility vs shock magnitude by their effect on `metric`."""
        if metric not in BatchRunner.METRICS:
            raise ValueError(f"metric must be one of {BatchRunner.METRICS}")
        analyzer = cls({"volatility": (0.0, 1.0), "shock_magnitude": (0.0, 0.8)})

        def evaluate(p):
            mag = p["shock_magnitude"]
            shocks = [(ticks // 2, shock_kind, mag)] if mag > 0 else []
            return Chronos(seed=seed, agents=agents, ticks=ticks,
                           volatility=p["volatility"], shocks=shocks).run()[metric]
        return analyzer.morris(evaluate, trajectories=trajectories, seed=seed)


def resilience_report(history, shock_tick, metric="median_wealth", tolerance=0.05):
    """Own innovation: how badly did a shock hurt, and did it recover?

    Baseline = metric just before `shock_tick`. For wealth/price higher is
    better; for gini/bankrupt lower is better (drawdown = worsening).
    Recovery = first tick after the worst point back within `tolerance`
    (relative) of baseline. Score 0..100 = 100*(1-drawdown) minus a
    recovery-time penalty (up to 30, scaled by share of post-shock window
    spent unrecovered; never recovering costs the full 30).
    """
    if not history:
        raise ValueError("history is empty")
    if metric not in history[0]:
        raise ValueError(f"metric {metric!r} not in history rows")
    if not _finite(tolerance) or tolerance < 0:
        raise ValueError("tolerance must be finite and >= 0")
    lower_better = metric in ("gini", "bankrupt")
    pre = [h for h in history if h["tick"] < shock_tick]
    post = [h for h in history if h["tick"] >= shock_tick]
    if not pre or not post:
        raise ValueError("shock_tick must split history into pre and post")
    baseline = pre[-1][metric]
    worst_row = (max if lower_better else min)(post, key=lambda h: h[metric])
    worst = worst_row[metric]
    denom = abs(baseline) or 1.0
    drawdown = max(0.0, (worst - baseline) / denom if lower_better
                   else (baseline - worst) / denom)
    recovered_tick = None
    for h in post:
        if h["tick"] < worst_row["tick"]:
            continue
        ok = (h[metric] <= baseline * (1 + tolerance) if lower_better
              else h[metric] >= baseline * (1 - tolerance))
        if ok:
            recovered_tick = h["tick"]; break
    window = max(1, post[-1]["tick"] - shock_tick)
    if recovered_tick is None:
        penalty = 30.0
    else:
        penalty = 30.0 * min(1.0, (recovered_tick - shock_tick) / window)
    score = max(0.0, min(100.0, 100.0 * (1 - min(drawdown, 1.0)) - penalty))
    return {"metric": metric, "shock_tick": shock_tick, "baseline": baseline,
            "worst": worst, "worst_tick": worst_row["tick"],
            "drawdown_pct": round(100 * drawdown, 2),
            "recovered_tick": recovered_tick,
            "recovery_ticks": (None if recovered_tick is None
                               else recovered_tick - shock_tick),
            "resilience_score": round(score, 2)}


def ascii_chart(series, label, width=60, height=8):
    if not _is_int(width) or not _is_int(height) or width < 1 or height < 1:
        raise ValueError("width and height must be positive ints")
    if any(not _finite(v) for v in series):
        raise ValueError("series values must be finite numbers")
    if not series:
        return ""
    lo, hi = min(series), max(series)
    span = (hi - lo) or 1.0
    step = max(1, len(series) // width)
    pts = series[::step][:width]
    rows = []
    for r in range(height, -1, -1):
        line = "".join("*" if (v - lo) / span * height >= r - 0.5 and
                       (v - lo) / span * height < r + 0.5 else " " for v in pts)
        rows.append(line.rstrip())
    return f"{label}  min={lo:.3f} max={hi:.3f}\n" + "\n".join(rows)


def parse_shock(s):
    try:
        tick, kind, mag = s.split(":")
        return _validate_shock(int(tick), kind.strip(), float(mag))
    except (ValueError, AttributeError) as e:
        raise ValueError(
            f"bad shock {s!r}: want tick:kind:magnitude with kind in "
            f"{SHOCK_KINDS} and magnitude in [0, 1] ({e})") from e


def main(argv=None):
    p = argparse.ArgumentParser(description="Chronos deterministic economy sandbox")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--agents", type=int, default=200)
    p.add_argument("--ticks", type=int, default=300)
    p.add_argument("--volatility", type=float, default=0.5)
    p.add_argument("--shock", action="append", default=[],
                   help="tick:kind:magnitude, kind=inflation|trust|blackswan")
    p.add_argument("--verify-hash", help="exit 0 only if final state hash matches")
    p.add_argument("--json", action="store_true", help="print summary as JSON only")
    p.add_argument("--event", action="append", default=[],
                   help="scheduled event tick:kind:magnitude (EventSchedule)")
    p.add_argument("--export-csv", help="write DataCollector model series to CSV")
    p.add_argument("--export-json", help="write DataCollector series to JSON")
    p.add_argument("--sweep-seeds", help="BatchRunner: comma list, e.g. 1,2,3")
    p.add_argument("--sweep-magnitudes",
                   help="BatchRunner: comma list of shock magnitudes, e.g. 0,0.3,0.6")
    p.add_argument("--sweep-shock-kind", default="blackswan")
    p.add_argument("--sweep-shock-tick", type=int, default=150)
    p.add_argument("--network-k", type=int, default=0,
                   help="small-world degree (even, >0 enables AgentNetwork)")
    p.add_argument("--contagion", type=float, default=0.0,
                   help="hoarding contagion strength 0..1 (needs --network-k)")
    p.add_argument("--sensitivity", action="store_true",
                   help="Morris sensitivity ranking (volatility vs shock)")
    args = p.parse_args(argv)
    try:
        return _main_inner(args, p)
    except ValueError as e:
        p.error(str(e))


def _main_inner(args, p):
    if args.sensitivity:
        print(json.dumps(SensitivityAnalyzer.chronos(
            agents=args.agents, ticks=args.ticks, seed=args.seed), indent=2))
        return 0
    if args.sweep_seeds or args.sweep_magnitudes:
        seeds = [int(x) for x in (args.sweep_seeds or str(args.seed)).split(",")]
        mags = [float(x) for x in (args.sweep_magnitudes or "0").split(",")]
        runner = BatchRunner.shock_sweep(
            seeds, mags, agents=args.agents, ticks=args.ticks,
            volatility=args.volatility, shock_kind=args.sweep_shock_kind,
            shock_tick=args.sweep_shock_tick)
        t0 = time.perf_counter()
        results = runner.run()
        print(json.dumps({"runs": len(results),
                          "aggregate_by_shock_magnitude":
                              runner.aggregate(group_by="shock_magnitude"),
                          "elapsed_s": round(time.perf_counter() - t0, 3)},
                         indent=2))
        return 0
    shocks = [parse_shock(s) for s in args.shock]
    schedule = EventSchedule([parse_shock(s) for s in args.event]) or None
    if schedule is not None and len(schedule) == 0:
        schedule = None
    collector = (DataCollector.default()
                 if (args.export_csv or args.export_json) else None)
    network = (AgentNetwork(args.agents, k=args.network_k, seed=args.seed)
               if args.network_k else None)
    t0 = time.perf_counter()
    sim = Chronos(args.seed, args.agents, args.ticks, args.volatility, shocks,
                  collector=collector, schedule=schedule,
                  network=network, contagion=args.contagion)
    summary = sim.run()
    first_shock = min([s[0] for s in shocks]
                      + [e.tick for e in (schedule._events if schedule else [])],
                      default=None)
    if first_shock:
        summary["resilience"] = resilience_report(sim.history, first_shock)
    elapsed = time.perf_counter() - t0
    if collector is not None:
        if args.export_csv:
            collector.export_csv(args.export_csv)
        if args.export_json:
            collector.export_json(args.export_json)
    if args.verify_hash:
        ok = summary["state_hash"] == args.verify_hash
        print(f"STATE_HASH {'MATCH' if ok else 'MISMATCH'}: {summary['state_hash']}")
        return 0 if ok else 1
    if args.json:
        print(json.dumps({**summary, "elapsed_s": round(elapsed, 3)}, indent=2))
        return 0
    print(f"=== Chronos Engine 时序引擎 === seed={args.seed} agents={args.agents} "
          f"ticks={args.ticks} volatility={args.volatility} shocks={shocks}")
    print(ascii_chart([h["price"] for h in sim.history], "price"))
    print(ascii_chart([h["gini"] for h in sim.history], "gini "))
    print(json.dumps({**summary, "elapsed_s": round(elapsed, 3)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
