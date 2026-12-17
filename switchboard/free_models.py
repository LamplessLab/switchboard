"""Maintain free models in the pool: discover, diff, apply.

Free capacity is the cheapest upstream there is, but it drifts: a CLI's
free lineup rotates, a model id disappears, a quota runs out. This module
keeps the configured pool in step with what the upstreams actually list,
so the router's free-tier preference (and its ε-greedy exploration among
free candidates) always has a real, current set to choose from.

* ``is_free_model`` / ``parse_model_listing`` turn raw model lists (CLI
  stdout or an OpenAI ``/models`` payload) into free model ids.
* ``plan_sync`` diffs a listing against the configured pool: what to add,
  what went missing.
* ``apply_sync`` mutates the config document; the caller validates the
  result with the same schema the server boots with before writing.

Nothing here writes a file, so a dry run is the default and a bad plan can
never corrupt the config.
"""

from __future__ import annotations

import fnmatch
import json
import re
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from switchboard.providers import Provider

# A free id ends in "free" after a separator: ``.../free``, ``...-free``,
# ``...:free``, or is exactly ``free``. Case-sensitive on purpose: prose like
# "Free usage limit reached" must not match.
_FREE_ID = re.compile(r"(?:^|[:/_-])free$")

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)")

# One token that can be a model id. Banners ("", "> build", "Provider:") are
# rejected by the leading-alphanumeric rule or by not ending in "free".
_ID_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+@-]*$")


def is_free_model(model_id: str) -> bool:
    """True when a model id is marked free (``...:free``, ``...-free``, ...)."""
    return bool(_FREE_ID.search(model_id.strip()))


def parse_model_listing(text: str) -> list[str]:
    """Model ids from a CLI model listing: first token of every line, deduped.

    Tolerates banners, ANSI color, and prose: only clean id-shaped tokens
    survive, in the order the CLI printed them.
    """
    ids: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = _ANSI.sub("", raw_line).strip()
        if not line:
            continue
        token = line.split()[0]
        if not _ID_TOKEN.match(token) or token in seen:
            continue
        seen.add(token)
        ids.append(token)
    return ids


def free_models(text: str) -> list[str]:
    """The free model ids in a CLI model listing, in listing order."""
    return [model_id for model_id in parse_model_listing(text) if is_free_model(model_id)]


FetchFn = Callable[[str, Mapping[str, str], float], bytes]


def _fetch(url: str, headers: Mapping[str, str], timeout: float) -> bytes:
    request = urllib.request.Request(url, headers=dict(headers))  # noqa: S310
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        return bytes(response.read())


def http_model_ids(
    base_url: str,
    key: str | None,
    timeout: float = 10.0,
    *,
    fetch: FetchFn | None = None,
) -> list[str]:
    """Model ids an OpenAI-compatible endpoint lists at ``GET /models``."""
    url = base_url.rstrip("/") + "/models"
    headers = {"User-Agent": "switchboard-free-models/1.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    raw = (fetch or _fetch)(url, headers, timeout)
    payload: Any = json.loads(raw.decode("utf-8", "replace"))
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    ids: list[str] = []
    for entry in data:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            ids.append(entry["id"])
    return ids


@dataclass(frozen=True)
class ProviderPlan:
    """What one provider's listing implies for its configured models."""

    provider: str
    add: tuple[str, ...]
    missing: tuple[str, ...]
    disabled: tuple[str, ...]
    ignored: tuple[str, ...] = ()


def plan_sync(
    providers: Sequence[Provider],
    listings: Mapping[str, Sequence[str]],
    ignore_patterns: Sequence[str] = (),
) -> list[ProviderPlan]:
    """Diff each provider's listed models against its configured ones.

    ``add``: listed but not configured. ``missing``: configured+enabled but
    no longer listed. ``disabled``: configured but disabled and no longer
    listed (already parked, reported so it is not lost silently).
    Providers without a listing are skipped.
    """
    plans: list[ProviderPlan] = []
    for provider in providers:
        if provider.name not in listings:
            continue
        listed = set(listings[provider.name])
        ignored = {
            name
            for name in listed
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in ignore_patterns)
        }
        configured = {model.name: model for model in provider.models}
        plans.append(
            ProviderPlan(
                provider=provider.name,
                add=tuple(
                    sorted(
                        name for name in listed if name not in configured and name not in ignored
                    )
                ),
                missing=tuple(
                    sorted(
                        name
                        for name, model in configured.items()
                        if name not in listed and model.enabled
                    )
                ),
                disabled=tuple(
                    sorted(
                        name
                        for name, model in configured.items()
                        if name not in listed and not model.enabled
                    )
                ),
                ignored=tuple(sorted(ignored)),
            )
        )
    return plans


def apply_sync(
    doc: dict[str, Any], plans: Sequence[ProviderPlan], *, disable_missing: bool = False
) -> dict[str, int]:
    """Mutate a config document: add new free models, optionally disable gone ones.

    Added models are chat models (``[text, default]``) marked ``cost_tier:
    free`` so a mixed provider still routes them as free. The caller must
    validate the document before writing it.
    """
    by_name = {
        provider.get("name"): provider
        for provider in doc.get("providers") or []
        if isinstance(provider, dict)
    }
    added = 0
    disabled = 0
    for plan in plans:
        provider = by_name.get(plan.provider)
        if provider is None:
            continue
        models = provider.get("models")
        if not isinstance(models, list):
            continue
        existing = {model.get("name") for model in models if isinstance(model, dict)}
        for name in plan.add:
            if name in existing:
                continue
            models.append({"name": name, "capabilities": ["text", "default"], "cost_tier": "free"})
            added += 1
        if disable_missing:
            gone = set(plan.missing)
            for model in models:
                if isinstance(model, dict) and model.get("name") in gone:
                    model["enabled"] = False
                    disabled += 1
    return {"added": added, "disabled": disabled}
