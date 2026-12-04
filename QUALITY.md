# QUALITY.md — what "good" means here

The plan says *what* to build. This file says what the result has to be like.
Both are gates: a slice that works but is heavy, flaky, or off-plan does not land.

**Standing instruction from LamplessLab:** if a thing can be made fast and lightweight,
make it so — even when that costs extra effort during development. That effort
compounds; a slower design compounds too, in the wrong direction. Choose the
cheaper data structure, the smaller dependency, the fewer moving parts, now.
"Works fine" is not the bar while the codebase is still small enough to shape.

## Lightweight

- Runtime dependencies: at most 4, each justified in `DECISIONS.md`. Prefer stdlib.
  A dependency that saves twenty lines is not worth shipping.
- One process. sqlite only — no server DB, no queue server, no Node at runtime.
- Budgets: idle RSS < 80 MB, cold start < 1.5 s, p50 routing overhead < 5 ms
  (excluding the upstream call). Measure them; a budget without a number is a wish.
- Delete code no checked PLAN box needs. The repo should stay readable in one sitting.

## Reliable

- Every upstream call has a timeout and a request id. Every routing decision is logged.
- Fail closed on money: an unknown price is *estimated*, never free.
- Fallback is explicit and documented — never an accidental side effect of a bug.
- Tests are deterministic: injected clock, seeded RNG, no `sleep`, no network.
  A flaky test is a bug in the test; fix it, never skip it.
- Crash-only recovery: the process may die at any instant; restart resumes from the
  log, not from memory.

## No drift

- Work only on PLAN.md items. A new idea becomes a new PLAN item first — never code.
- No speculative abstraction: no plugin system, no second config format, no
  "framework" layer.
- Never invent data. A price, latency, or capability is `published` only if it was
  fetched during this session; otherwise it is `estimated`, and labelled as such.
  A router optimising against invented prices is worse than no router.
