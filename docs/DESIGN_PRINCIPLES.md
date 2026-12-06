# Design principles

These are the invariants the project is built around. They are gates: a
change that violates one does not land.

## Data before policy

No routing logic until the provider pool is measured. A provider is
"vision-capable" when an image ping succeeds, not when a pricing page says so.

## No secrets in git

Keys are read from the environment at boot (`${VAR}` references resolved at
load time). `data/` is gitignored; anything with a key in it never leaves the
machine. Fail closed: a config that references an unset variable is an error,
not a silently half-loaded pool.

## Numbers come from runs, not docs

Costs, latencies, and capabilities are measured and logged. A model that has
never been probed is not trusted.

## Fail closed on money

A request that cannot be served under the spend ceiling returns an error; it
does not silently buy expensive tokens. An unknown price is *estimated*, never
free, and never zero.

## Fail closed on routing

An unroutable request is rejected before any upstream call. If a decision
model raises, times out, or answers outside the candidate set, it is discarded
and the deterministic fallback policy decides — a broken model can never make
routing random.

## Lightweight and observable

One process; sqlite only; no Node at runtime. Every upstream call has a
timeout and a request id; every routing decision is logged. Tests are
deterministic (injected clock, seeded RNG, no network, no `sleep`).
Crash-only recovery: restart resumes from the log, not from memory.
