"""PLAN 5.1 — per-user API keys: hashed at rest, revoke, fail-closed modes.

Table-driven, deterministic, no network. Every case is an in-memory store
(``":memory:"``) or a ``tmp_path`` file; the clock is injected, never read.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from switchboard.auth import (
    AUTH_MODE_KEYS,
    AUTH_MODE_SINGLE,
    AUTH_MODES,
    AuthKeyError,
    KeyStore,
    hash_key,
    load_store,
    validate_auth,
)
from switchboard.config import load_config
from switchboard.providers import ValidationError

# --------------------------------------------------------------------------
# KeyStore: issue / resolve / revoke
# --------------------------------------------------------------------------


_OPEN_STORES: list[KeyStore] = []


def _store() -> KeyStore:
    store = KeyStore(":memory:", clock=lambda: 1000.0)
    _OPEN_STORES.append(store)
    return store


@pytest.fixture(autouse=True)
def _close_stores() -> Iterator[None]:
    yield
    while _OPEN_STORES:
        _OPEN_STORES.pop().close()


def test_issue_returns_plaintext_once_and_stores_only_hash() -> None:
    store = _store()
    issued = store.issue("alice", key_id="k1")

    assert issued.plaintext
    assert issued.key_id == "k1"
    assert issued.user_id == "alice"
    assert issued.created_ts == 1000.0
    # the stored representation is the sha256 hex, never the plaintext
    assert issued.key_hash == hash_key(issued.plaintext)
    assert store.lookup_hash("k1") == issued.key_hash
    assert issued.plaintext not in store.lookup_hash("k1")
    # the plaintext is not recoverable from any accessor
    assert store.resolve(issued.plaintext) == "alice"


def test_stored_rows_are_hashes_only(tmp_path: Path) -> None:
    path = tmp_path / "keys.sqlite"
    store = KeyStore(path)
    issued = store.issue("bob", key_id="k1")
    store.close()

    raw = path.read_bytes()
    assert issued.plaintext.encode() not in raw
    assert issued.key_hash.encode() in raw
    assert b"bob" in raw  # identity is not a secret


def test_two_keys_same_user_both_resolve() -> None:
    store = _store()
    first = store.issue("alice", key_id="a")
    second = store.issue("alice", key_id="b")

    assert store.resolve(first.plaintext) == "alice"
    assert store.resolve(second.plaintext) == "alice"
    assert first.key_hash != second.key_hash


def test_revoke_by_id_closes_the_key() -> None:
    store = _store()
    issued = store.issue("alice", key_id="k1")

    assert store.revoke("k1") is True
    assert store.resolve(issued.plaintext) is None
    assert store.is_revoked("k1") is True


def test_revoke_unknown_id_is_false_and_harmless() -> None:
    store = _store()
    assert store.revoke("nope") is False


def test_revoke_by_hash_lookup_closes_the_key() -> None:
    store = _store()
    issued = store.issue("alice", key_id="k1")

    assert store.revoke_by_hash(issued.key_hash) is True
    assert store.resolve(issued.plaintext) is None


def test_revoked_key_stays_revoked_after_reissue_of_other_key() -> None:
    store = _store()
    old = store.issue("alice", key_id="old")
    store.revoke("old")
    new = store.issue("alice", key_id="new")

    assert store.resolve(old.plaintext) is None
    assert store.resolve(new.plaintext) == "alice"


def test_delete_removes_row() -> None:
    store = _store()
    store.issue("alice", key_id="k1")
    assert store.count() == 1
    assert store.delete("k1") is True
    assert store.count() == 0
    assert store.delete("k1") is False


# --------------------------------------------------------------------------
# KeyStore: fail-closed resolution
# --------------------------------------------------------------------------

_BAD_PRESENTED: list[Any] = [None, "", "   ", 123, b"bytes", ["list"], {"k": "v"}]


@pytest.mark.parametrize("presented", _BAD_PRESENTED)
def test_resolve_bad_presented_returns_none(presented: Any) -> None:
    store = _store()
    store.issue("alice", key_id="k1")
    assert store.resolve(presented) is None


def test_resolve_unknown_key_returns_none() -> None:
    store = _store()
    store.issue("alice", key_id="k1")
    assert store.resolve("sk-not-issued") is None


def test_empty_store_resolves_nothing() -> None:
    assert _store().resolve("anything") is None


def test_resolve_is_not_confused_by_hash_of_other_key() -> None:
    store = _store()
    one = store.issue("alice", key_id="a")
    two = store.issue("bob", key_id="b")
    assert store.resolve(one.plaintext) == "alice"
    assert store.resolve(two.plaintext) == "bob"
    # presenting the stored hash of a key is not the key
    assert store.resolve(one.key_hash) is None


# --------------------------------------------------------------------------
# KeyStore: injection safety and id validation
# --------------------------------------------------------------------------

_INJECTION_IDS = [
    "k1'; DROP TABLE api_keys; --",
    'k1" OR "1"=="1',
    "k1\x00",
    "k1\nk2",
    "../etc/passwd",
    "k1 " + "x" * 100,
    "",
]


@pytest.mark.parametrize("key_id", _INJECTION_IDS)
def test_issue_rejects_injection_shaped_key_id(key_id: str) -> None:
    store = _store()
    with pytest.raises(AuthKeyError):
        store.issue("alice", key_id=key_id)
    assert store.count() == 0


@pytest.mark.parametrize("key_id", _INJECTION_IDS)
def test_revoke_rejects_injection_shaped_key_id(key_id: str) -> None:
    store = _store()
    with pytest.raises(AuthKeyError):
        store.revoke(key_id)


def test_injection_shaped_user_id_is_bound_not_executed() -> None:
    store = _store()
    evil = "alice'); DROP TABLE api_keys; --"
    issued = store.issue(evil, key_id="k1")
    # the table survives and the weird id round-trips as data
    assert store.count() == 1
    assert store.resolve(issued.plaintext) == evil


@pytest.mark.parametrize("user_id", ["", "   ", 42, None, "x" * 300, "a\x00b"])
def test_issue_rejects_bad_user_id(user_id: Any) -> None:
    store = _store()
    with pytest.raises(AuthKeyError):
        store.issue(user_id, key_id="k1")


def test_duplicate_key_id_rejected() -> None:
    store = _store()
    store.issue("alice", key_id="k1")
    with pytest.raises(AuthKeyError, match="already exists"):
        store.issue("bob", key_id="k1")


def test_random_key_ids_are_unique() -> None:
    store = _store()
    ids = {store.issue("alice").key_id for _ in range(20)}
    assert len(ids) == 20


# --------------------------------------------------------------------------
# load_store: fail closed on unusable paths
# --------------------------------------------------------------------------


def test_load_store_rejects_empty_path() -> None:
    with pytest.raises(AuthKeyError, match="keys_file must be a non-empty path"):
        load_store("")


def test_load_store_rejects_directory(tmp_path: Path) -> None:
    with pytest.raises(AuthKeyError, match="is a directory"):
        load_store(tmp_path)


def test_load_store_rejects_missing_parent(tmp_path: Path) -> None:
    with pytest.raises(AuthKeyError, match="does not exist"):
        load_store(tmp_path / "nope" / "keys.sqlite")


def test_load_store_creates_file(tmp_path: Path) -> None:
    store = load_store(tmp_path / "keys.sqlite")
    store.issue("alice", key_id="k1")
    store.close()
    assert (tmp_path / "keys.sqlite").exists()


# --------------------------------------------------------------------------
# validate_auth: closed vocabulary, fail closed
# --------------------------------------------------------------------------

_ENV_SINGLE = {"SWITCHBOARD_AUTH_TOKEN": "test-token"}


def test_auth_modes_vocabulary_is_closed() -> None:
    assert frozenset({AUTH_MODE_SINGLE, AUTH_MODE_KEYS}) == AUTH_MODES


def test_validate_single_ok() -> None:
    assert validate_auth({"mode": "single"}, _ENV_SINGLE) == "single"


def test_validate_single_requires_token() -> None:
    with pytest.raises(AuthKeyError, match="SWITCHBOARD_AUTH_TOKEN must be set"):
        validate_auth({"mode": "single"}, {})


@pytest.mark.parametrize("mode", ["none", "multi", "Keys", "", None, 1])
def test_validate_rejects_unknown_mode(mode: Any) -> None:
    with pytest.raises(AuthKeyError, match=r"auth\.mode must be one of"):
        validate_auth({"mode": mode}, _ENV_SINGLE)


def test_validate_rejects_extra_auth_field() -> None:
    with pytest.raises(AuthKeyError, match="unknown field"):
        validate_auth({"mode": "single", "tokens": 2}, _ENV_SINGLE)


def test_validate_rejects_non_mapping() -> None:
    with pytest.raises(AuthKeyError, match=r"auth must be a mapping"):
        validate_auth("single", _ENV_SINGLE)


def test_validate_keys_requires_file(tmp_path: Path) -> None:
    with pytest.raises(AuthKeyError, match="requires a keys_file path"):
        validate_auth({"mode": "keys"}, {})


def test_validate_keys_ok_with_file(tmp_path: Path) -> None:
    path = tmp_path / "keys.sqlite"
    assert validate_auth({"mode": "keys"}, {}, keys_file=path) == "keys"


def test_validate_keys_ok_with_env_file(tmp_path: Path) -> None:
    path = tmp_path / "keys.sqlite"
    env = {"SWITCHBOARD_KEYS_FILE": str(path)}
    assert validate_auth({"mode": "keys"}, env) == "keys"


def test_validate_keys_rejects_unusable_file(tmp_path: Path) -> None:
    with pytest.raises(AuthKeyError):
        validate_auth({"mode": "keys"}, {}, keys_file=tmp_path / "no" / "k.sqlite")


# --------------------------------------------------------------------------
# config.load_config: auth.mode single|keys, fail-closed validation
# --------------------------------------------------------------------------

VALID_SINGLE: dict[str, Any] = {
    "providers": [
        {
            "name": "local",
            "kind": "local",
            "base_url": "http://localhost:11434/v1",
            "models": [{"name": "model-a", "capabilities": ["text"]}],
            "cost_tier": "free",
        }
    ],
    "auth": {"mode": "single"},
    "spend_caps": {"ceiling_usd": 3.0, "window_s": 3600},
}


def _write(tmp_path: Path, config: object) -> Path:
    path = tmp_path / "switchboard.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def _load(tmp_path: Path, config: object, env: dict[str, str] | None = None) -> Any:
    return load_config(_write(tmp_path, config), env=_ENV_SINGLE if env is None else env)


def test_config_single_mode_loads(tmp_path: Path) -> None:
    config = _load(tmp_path, VALID_SINGLE)
    assert config.auth_mode == "single"
    assert config.keys_file is None
    assert config.env == _ENV_SINGLE


def test_config_keys_mode_loads(tmp_path: Path) -> None:
    key_path = tmp_path / "keys.sqlite"
    config = {
        **VALID_SINGLE,
        "auth": {"mode": "keys", "keys_file": str(key_path)},
    }
    loaded = _load(tmp_path, config, env={})
    assert loaded.auth_mode == "keys"
    assert loaded.keys_file == str(key_path)
    assert loaded.env == {}


@pytest.mark.parametrize("mode", ["none", "multi", "Keys", ""])
def test_config_rejects_unknown_auth_mode(tmp_path: Path, mode: str) -> None:
    config = {**VALID_SINGLE, "auth": {"mode": mode}}
    with pytest.raises(ValidationError, match=r"auth\.mode must be one of"):
        _load(tmp_path, config)


def test_config_keys_mode_requires_file(tmp_path: Path) -> None:
    config = {**VALID_SINGLE, "auth": {"mode": "keys"}}
    with pytest.raises(ValidationError, match="requires a keys_file path"):
        _load(tmp_path, config, env={})


def test_config_rejects_unknown_auth_field(tmp_path: Path) -> None:
    config = {**VALID_SINGLE, "auth": {"mode": "single", "nope": 1}}
    with pytest.raises(ValidationError, match=r"auth: unknown field"):
        _load(tmp_path, config)


def test_config_rejects_empty_keys_file(tmp_path: Path) -> None:
    config = {**VALID_SINGLE, "auth": {"mode": "keys", "keys_file": "  "}}
    with pytest.raises(ValidationError, match=r"auth\.keys_file must be a non-empty path"):
        _load(tmp_path, config, env={})


def test_config_rejects_non_mapping_auth(tmp_path: Path) -> None:
    path = _write(tmp_path, {**VALID_SINGLE, "auth": "single"})
    with pytest.raises(ValidationError, match=r"auth must be a mapping"):
        load_config(path, env=_ENV_SINGLE)


def test_config_single_still_requires_token(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="SWITCHBOARD_AUTH_TOKEN must be set"):
        _load(tmp_path, VALID_SINGLE, env={})


# --------------------------------------------------------------------------
# End-to-end: keys mode through the HTTP server, fail closed before upstream
# --------------------------------------------------------------------------


def _start_keys_server(tmp_path: Path, store: KeyStore, transport: Any) -> tuple[Any, str]:
    import threading

    from switchboard.prices import Price
    from switchboard.providers import Model, Provider
    from switchboard.server import ProxyConfig, make_server

    sheet = {"cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04")}
    providers = [
        Provider(
            name="bravo",
            kind="remote",
            base_url="https://bravo.example/v1",
            models=(Model("cheap-model", frozenset({"text", "fast"})),),
            cost_tier="free",
            key_env="BRAVO_KEY",
        )
    ]
    config = ProxyConfig(
        providers=providers,
        sheet=sheet,  # type: ignore[arg-type]
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={"BRAVO_KEY": "sk-bravo"},
        timeout_s=10.0,
        auth_mode=AUTH_MODE_KEYS,
        key_store=store,
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


class _FakeTransport:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    def __call__(self, url: str, headers: dict, body: dict, timeout: float) -> tuple[int, dict]:
        self.calls.append((url, dict(headers), dict(body)))
        return 200, {"id": "x", "object": "chat.completion", "choices": []}


def _get(url: str, auth: str | None) -> tuple[int, dict]:
    import json
    import urllib.error
    import urllib.request

    headers = {"Content-Type": "application/json"}
    if auth is not None:
        headers["Authorization"] = auth
    req = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read().decode())
        exc.close()
        return exc.code, body


def test_keys_mode_unknown_key_is_401_before_upstream(tmp_path: Path) -> None:
    store = KeyStore(":memory:")
    transport = _FakeTransport()
    server, base = _start_keys_server(tmp_path, store, transport)
    try:
        status, payload = _get(f"{base}/v1/models", "Bearer sk-unknown")
        assert status == 401
        assert payload["error"]["code"] == "invalid_api_key"
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_keys_mode_valid_key_is_200(tmp_path: Path) -> None:
    store = KeyStore(":memory:")
    issued = store.issue("alice", key_id="k1")
    transport = _FakeTransport()
    server, base = _start_keys_server(tmp_path, store, transport)
    try:
        status, payload = _get(f"{base}/v1/models", f"Bearer {issued.plaintext}")
        assert status == 200
        assert payload["object"] == "list"
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_keys_mode_revoked_key_is_401(tmp_path: Path) -> None:
    store = KeyStore(":memory:")
    issued = store.issue("alice", key_id="k1")
    store.revoke("k1")
    transport = _FakeTransport()
    server, base = _start_keys_server(tmp_path, store, transport)
    try:
        status, _payload = _get(f"{base}/v1/models", f"Bearer {issued.plaintext}")
        assert status == 401
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_keys_mode_missing_header_is_401(tmp_path: Path) -> None:
    store = KeyStore(":memory:")
    store.issue("alice", key_id="k1")
    transport = _FakeTransport()
    server, base = _start_keys_server(tmp_path, store, transport)
    try:
        status, _payload = _get(f"{base}/v1/models", None)
        assert status == 401
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_keys_mode_no_secret_leakage_in_error_body(tmp_path: Path) -> None:
    import json

    store = KeyStore(":memory:")
    issued = store.issue("alice", key_id="k1")
    transport = _FakeTransport()
    server, base = _start_keys_server(tmp_path, store, transport)
    try:
        for auth in (None, "Bearer sk-wrong", f"Bearer {issued.plaintext}x"):
            status, payload = _get(f"{base}/v1/models", auth)
            assert status == 401
            body = json.dumps(payload)
            assert issued.plaintext not in body
            assert "sk-" not in body
            assert issued.key_hash not in body
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_keys_mode_health_is_public_and_labelled(tmp_path: Path) -> None:
    store = KeyStore(":memory:")
    transport = _FakeTransport()
    server, base = _start_keys_server(tmp_path, store, transport)
    try:
        status, payload = _get(f"{base}/health", None)
        assert status == 200
        assert payload["auth_mode"] == "keys"
    finally:
        server.shutdown()
        server.server_close()
        store.close()
