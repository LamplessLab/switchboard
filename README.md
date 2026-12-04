# Lampless Switchboard

**An adaptive LLM switchboard: capability-aware routing with live failover.**

Status: **design** — no code yet. This document is the spec I'm building against.

---

## Problem

Free and cheap LLM providers are unstable, heterogeneous, and constantly changing. You end up writing the same glue over and over: try provider A, if it 429s try B, if the request has an image skip C, if the context is 200k skip everything but D.

You also end up making bad decisions by hand — routing a text request to an expensive model because it happened to be the only one online, when a vision model was cheaper and idle.

Switchboard is one endpoint that answers that question for you: *given this request, which live provider should serve it, and what does it cost?*

## Model

Every provider is described by four axes, and routing is a constrained optimization over them:

```python
Provider(
    capabilities = {"modalities": {"text", "image"}, "context": 128_000},
    health       = {"p95_ms": 1400, "failure_rate": 0.02, "cooldown_until": None},
    price        = {"in": 0.27, "out": 1.10},   # USD / Mtok
    quality      = 0.71,                         # 0..1, from a nightly eval set
)
```

A request declares its requirements (modalities, context length, task class). The switchboard minimizes expected cost over providers whose capabilities are a **superset** of the requirements, whose health clears a floor, and whose quality clears a floor for that task class.

Superset — not equality — is the important part: a vision model is a valid fallback for a pure-text request. It just usually loses on price.

## Two orthogonal layers

**1. Capability routing.** Requirements → model class. Image present → `vision`. Context > 128k → `long`. Background job → `fast`. Everything else → `default`.

Start with rules. Add a learned classifier only after there is routing data to train it on.

**2. Availability routing.** Within a class, pick a live deployment: ordered by health and price, with cooldown on failure and key rotation for rate-limited providers.

Keeping these separate matters. If they collapse into one, a provider outage silently degrades model quality, and you can't tell which one happened.

## This is not MoE

Mixture-of-Experts gates are trained end-to-end with gradients. There are no gradients here — the feedback is bandit-style: did the request succeed, how long did it take, what did it cost, was the answer any good.

So the learning mechanism is honest about what it is:

1. **v0** — explicit scoring, cheapest-healthy-first, ε-greedy exploration.
2. **v1** — per-task-class Thompson sampling over providers.

Anything that claims to "self-evolve" without a reward signal is just a config file with extra steps.

## The quality problem

Cost, latency, and failure rate are measurable. Quality is not.

Without a quality signal, self-tuning converges to *cheap and fast and bad*. The only defense is a small golden set — 20–30 representative prompts per task class, run nightly, scored by a judge model — that produces the `quality` axis above.

No eval set, no adaptive routing. That's a hard prerequisite, not a nice-to-have.

## Non-goals

- Not a hosted service. Single user, single machine, one bearer token.
- Not a model trainer or a fine-tuning pipeline.
- Not a benchmark suite.
- Not a replacement for an agent's own fallback chain — the switchboard is the first hop, the local chain is the last resort.

## Prior art

[LiteLLM](https://github.com/BerriAI/litellm) (deployment groups, cooldowns, latency routing), [OpenRouter](https://openrouter.ai) (the hosted version of the availability layer), [New API](https://github.com/Calcium-Ion/new-api) (channel priority and auto-disable), [RouteLLM](https://github.com/lm-sys/RouteLLM) (difficulty routing), [FrugalGPT](https://arxiv.org/abs/2305.05176) (cascades), [claude-code-router](https://github.com/musistudio/claude-code-router) (scenario routing for a single CLI).

The switchboard's contribution is narrow and specific: **capability superset routing and availability routing as separate layers, with a logged health ledger feeding both.**

## License

MIT
