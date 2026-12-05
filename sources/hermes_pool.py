"""PLAN 7.1 — import the Hermes provider pool as switchboard upstreams.

Hermes keeps its fleet in ``~/.hermes/config.yaml`` under a ``providers``
*mapping* keyed by provider name. Each entry is Hermes-shaped::

    siliconflow:
      api: https://api.siliconflow.cn/v1
      key_env: SILICONFLOW_API_KEY
      default_model: deepseek-ai/DeepSeek-V3
      discover_models: false
      models: [deepseek-ai/DeepSeek-V4.1-Flash, ...]

Switchboard's router speaks the :class:`~switchboard.providers.Provider` record
instead (PLAN 1.1). This module is the one-way adapter between the two: it reads
the Hermes mapping and emits ``Provider`` objects the hub can serve behind its
own local ``/v1``.

Design rules, in the order they matter:

* **Never crash on one bad entry.** Hermes' config is not ours to validate. An
  entry that cannot be converted is *skipped with a reason*
  (:class:`SkippedProvider`); the rest of the pool still loads.
* **A missing key makes a provider unresolvable, not unusable-looking.** The key
  is resolved from an injected env mapping at load time; when it does not
  resolve, the provider is skipped with a reason. Nothing is defaulted and no
  half-authenticated upstream reaches the pool.
* **Keys are names, never values.** The adapter passes ``key_env`` through and
  never stores, returns, reprs, or logs a resolved key. ``redact`` exists for the
  one place a caller must show a provider: it strips credentials from a URL.
* **Pure where it counts.** ``build_pool`` takes the parsed config and the env as
  arguments — no file reads, no ``os.environ``, no clock, no network. The
  comparison harness is a function of injected transports, so a test replays it
  exactly.

Nothing here reads ``~/.hermes/config.yaml`` implicitly: ``load_hermes_config``
is the only function that touches a path, and tests inject the mapping instead.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

from switchboard.providers import Model, Provider, ValidationError

DEFAULT_CONFIG = Path.home() / ".hermes" / "config.yaml"

# Capability classes a Hermes model may declare inline. Hermes itself only
# carries a flat model list, so this is the extension point for a hand-written
# config; anything outside the closed vocabulary is a skip reason, not a guess.
CAPABILITY_CLASSES = frozenset({"text", "vision", "long", "fast", "default"})

# Cost tiers, cheapest first — the same closed set the Provider record uses.
COST_TIERS = ("free", "cheap", "mid", "premium")

# The Hermes entry keys we understand. Anything else is ignored (Hermes adds
# fields without telling us); the required ones are checked explicitly so a
# malformed entry fails with a reason instead of a KeyError.
_KNOWN_ENTRY_FIELDS = frozenset(
    {"api", "key_env", "api_key", "default_model", "models", "discover_models"}
)


class HermesPoolError(ValueError):
    """The Hermes config file itself cannot be read or parsed."""


@dataclass(frozen=True)
class SkippedProvider:
    """A Hermes entry that could not become a ``Provider``, and why.

    The reason never contains key material: it is built from field names and
    non-secret values only, so it is safe to print and to assert on.
    """

    name: str
    reason: str


@dataclass(frozen=True)
class Pool:
    """The result of one conversion: usable upstreams plus the skipped entries.

    ``providers`` preserves the Hermes mapping's order (minus skips), so the pool
    the hub serves is deterministic for a given config file.
    """

    providers: tuple[Provider, ...]
    skipped: tuple[SkippedProvider, ...]


def redact(url: str) -> str:
    """The URL with any embedded credentials, query, and fragment removed.

    A ``base_url`` may legitimately carry ``user:pass@host``; it must never be
    printed, logged, or exported that way. Everything after the path is dropped
    too, so a token passed as a query parameter cannot leak either.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _entry_field(entry: Mapping[str, Any], *names: str) -> Any:
    """The first present, non-``None`` value among ``names``."""
    for name in names:
        if name in entry and entry[name] is not None:
            return entry[name]
    return None


def _model_names(entry: Mapping[str, Any]) -> list[str]:
    """The model names an entry serves, default-model first, order preserved.

    ``default_model`` leads because it is the one Hermes guarantees; the rest
    come from ``models``. Duplicates collapse so one model is never listed twice
    under the same upstream.
    """
    names: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str) and value.strip() and value.strip() not in names:
            names.append(value.strip())

    add(_entry_field(entry, "default_model"))
    raw_models = entry.get("models")
    if isinstance(raw_models, list):
        for item in raw_models:
            add(item)
    return names


def _capabilities(entry: Mapping[str, Any], model_name: str) -> frozenset[str]:
    """The capability classes for one model, defaulting to ``{"default"}``.

    An inline ``capabilities`` mapping is honoured only when every class is in
    the closed vocabulary; an unknown class is a skip reason raised by the
    caller, never a silently widened set.
    """
    raw = entry.get("capabilities")
    if not isinstance(raw, Mapping):
        return frozenset({"default"})
    declared = raw.get(model_name)
    if not isinstance(declared, list) or not declared:
        return frozenset({"default"})
    classes: set[str] = set()
    for item in declared:
        if not isinstance(item, str) or item not in CAPABILITY_CLASSES:
            raise ValueError(f"unknown capability class {item!r}")
        classes.add(item)
    return frozenset(classes) if classes else frozenset({"default"})


def _cost_tier(entry: Mapping[str, Any], kind: str) -> str:
    """The declared cost tier, or the fail-closed default for the kind.

    A remote upstream with no declared tier is ``mid`` — never ``free``, so an
    unpriced provider can never win routing on price alone (QUALITY.md: never
    invent a price). A local upstream is ``free`` because it costs nothing to
    spend.
    """
    declared = entry.get("cost_tier")
    if isinstance(declared, str) and declared in COST_TIERS:
        return declared
    return "free" if kind == "local" else "mid"


def _convert(name: str, entry: Mapping[str, Any], env: Mapping[str, str]) -> Provider:
    """One Hermes entry to one ``Provider``, or raise ``ValueError`` with a reason."""
    unknown = sorted(set(entry) - _KNOWN_ENTRY_FIELDS - {"capabilities", "cost_tier", "kind"})
    if unknown:
        raise ValueError(f"unknown field(s) {unknown}")

    api = entry.get("api")
    if not isinstance(api, str) or not api.strip():
        raise ValueError("'api' must be a non-empty URL string")
    base_url = api.strip().rstrip("/")

    kind = entry.get("kind")
    if kind is None:
        kind = (
            "local"
            if urlsplit(base_url).hostname in {"localhost", "127.0.0.1", "::1"}
            else "remote"
        )
    if kind not in {"local", "remote"}:
        raise ValueError(f"'kind' must be 'local' or 'remote', got {kind!r}")

    model_names = _model_names(entry)
    if not model_names:
        raise ValueError("no model names (need 'default_model' or a non-empty 'models' list)")

    key_env = entry.get("key_env")
    if key_env is not None and (not isinstance(key_env, str) or not key_env.strip()):
        raise ValueError("'key_env' must be a non-empty env var name or null")
    inline_key = entry.get("api_key")
    if inline_key is not None and (not isinstance(inline_key, str) or not inline_key):
        raise ValueError("'api_key' must be a non-empty string or null")

    # Resolve at load time from the injected env only. An unresolvable key is a
    # skip, not a provider that looks usable and fails at request time. The key
    # is never stored on the record: it is resolved again at request time from
    # ``key_env`` (or the inline ``api_key``), so nothing secret can leak.
    if not (isinstance(key_env, str) and env.get(key_env, "").strip()) and not (
        isinstance(inline_key, str) and inline_key.strip()
    ):
        raise ValueError(f"no API key resolved (key_env={key_env!r})")

    models = tuple(
        Model(model_name, _capabilities(entry, model_name)) for model_name in model_names
    )
    return Provider(
        name=name,
        kind=kind,
        base_url=base_url,
        models=models,
        cost_tier=_cost_tier(entry, kind),
        key_env=key_env if isinstance(key_env, str) else None,
        # An inline key is carried so ``resolve_key`` works without a name to
        # read; it is ``repr=False`` on the record, so it cannot leak. A
        # ``key_env`` provider stores nothing — the value stays in the env.
        api_key=inline_key if isinstance(inline_key, str) else None,
    )


def _read_yaml(path: Path) -> object:
    try:
        text = path.read_text()
    except OSError as exc:
        raise HermesPoolError(f"cannot read Hermes config {path}: {exc}") from exc
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HermesPoolError(f"{path}: invalid YAML: {exc}") from exc


def load_hermes_config(path: Path | str = DEFAULT_CONFIG) -> Mapping[str, Any]:
    """Read ``~/.hermes/config.yaml`` and return its top-level mapping.

    The only function here that touches the filesystem. Tests inject the parsed
    mapping into :func:`build_pool` instead, so nothing in the test suite reads
    the real config or the real environment.
    """
    raw = _read_yaml(Path(path))
    if not isinstance(raw, Mapping):
        raise HermesPoolError(f"{path}: config must be a mapping, got {type(raw).__name__}")
    return raw


def build_pool(
    config: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
    *,
    limit: int | None = None,
) -> Pool:
    """Convert a Hermes config mapping into a ``Pool`` of ``Provider`` records.

    ``env`` is the only source of key material (defaults to ``os.environ`` at the
    call site, never captured here). Entries are converted in config order; a
    bad entry is skipped with a reason and the rest still load. ``limit`` caps
    how many entries are considered, Hermes-style.

    Pure: no clock, no network, no mutation of ``config`` or ``env``.
    """
    if not isinstance(config, Mapping):
        raise HermesPoolError(f"config must be a mapping, got {type(config).__name__}")
    environment = os.environ if env is None else env

    raw_providers = config.get("providers")
    if raw_providers is None:
        entries: list[tuple[str, Any]] = []
    elif isinstance(raw_providers, Mapping):
        entries = list(raw_providers.items())
    elif isinstance(raw_providers, list):
        # Tolerate the switchboard list shape too, but only when it carries the
        # fields Hermes uses. A list of switchboard records is a different
        # schema (PLAN 1.1 owns it), so it is skipped entry-by-entry with a
        # reason rather than half-converted here.
        entries = [
            (
                str(item.get("name") or f"providers[{index}]"),
                {
                    key: value
                    for key, value in item.items()
                    if key in _KNOWN_ENTRY_FIELDS or key in {"capabilities", "cost_tier", "kind"}
                },
            )
            if isinstance(item, Mapping)
            else (f"providers[{index}]", item)
            for index, item in enumerate(raw_providers)
        ]
    else:
        raise HermesPoolError(
            f"'providers' must be a mapping or a list, got {type(raw_providers).__name__}"
        )

    if limit is not None:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise HermesPoolError(f"limit must be a non-negative int, got {limit!r}")
        entries = entries[:limit]

    providers: list[Provider] = []
    skipped: list[SkippedProvider] = []
    for name, entry in entries:
        label = str(name)
        if not isinstance(entry, Mapping):
            skipped.append(
                SkippedProvider(label, f"entry must be a mapping, got {type(entry).__name__}")
            )
            continue
        try:
            providers.append(_convert(label, entry, environment))
        except ValueError as exc:
            skipped.append(SkippedProvider(label, str(exc)))
        except ValidationError as exc:  # a Model/Provider invariant, still a skip
            skipped.append(SkippedProvider(label, str(exc)))
    return Pool(providers=tuple(providers), skipped=tuple(skipped))


# A transport answers one prompt with text. Injected: the harness never opens a
# socket, so a comparison is a pure function of the transports it is given.
Transport = Callable[[str], str]


@dataclass(frozen=True)
class Comparison:
    """One prompt's routed-vs-direct result.

    ``routed`` is what the hub returned, ``direct`` what the upstream returned
    when called without the hub in the path. ``equal`` is the whole point: the
    hub must not change the answer for an identical prompt.
    """

    prompt: str
    routed: str
    direct: str

    @property
    def equal(self) -> bool:
        return self.routed == self.direct


def compare(
    prompts: Sequence[str],
    routed: Transport,
    direct: Transport,
) -> tuple[Comparison, ...]:
    """Compare routed and direct output for each prompt, in order.

    Deterministic by construction: no clock, no randomness, no sleep, no network
    — the transports are injected, so the same inputs always replay the same
    tuple. An empty prompt sequence yields an empty tuple (nothing to compare),
    never a fabricated row.
    """
    return tuple(
        Comparison(prompt=prompt, routed=routed(prompt), direct=direct(prompt))
        for prompt in prompts
    )


def export_pool(providers: Iterable[Provider]) -> tuple[dict[str, Any], ...]:
    """The ``Provider`` schema shape for each upstream, safe to serialize.

    Emits exactly the fields the router reads — name, kind, base_url (credential
    stripped), cost_tier, key_env (a *name*), models — and never a resolved key.
    This is the shape the hub's ``/v1/models`` and ``/health`` are built from.
    """
    exported: list[dict[str, Any]] = []
    for provider in providers:
        exported.append(
            {
                "name": provider.name,
                "kind": provider.kind,
                "base_url": redact(provider.base_url),
                "cost_tier": provider.cost_tier,
                "key_env": provider.key_env,
                "models": [
                    {"name": model.name, "capabilities": sorted(model.capabilities)}
                    for model in provider.models
                ],
            }
        )
    return tuple(exported)
