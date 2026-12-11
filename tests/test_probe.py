from __future__ import annotations

import json

from switchboard.probe import ProviderSpec, load_providers, ping, resolve_key, run_probe


def cfg(**providers: object) -> dict:
    return {"providers": {name: raw for name, raw in providers.items()}}


def test_load_providers_skips_malformed_entries():
    specs = load_providers(
        cfg(
            numes={"api": "https://api.numes.ai/api/v1", "default_model": "m1"},
            tokenhub="sk-literal-string",
            broken={"api": "https://x/v1"},
            ok={"api": "https://y/v1/", "default_model": "m2", "models": ["a", "b"]},
        )
    )
    assert [s.name for s in specs] == ["numes", "ok"]
    assert specs[0].api == "https://api.numes.ai/api/v1"  # trailing slash stripped
    assert specs[1].models == ("a", "b")


def test_resolve_key_env_first_then_literal():
    spec = ProviderSpec("p", "https://x/v1", "m", (), key_env="OPENAI_KEY")
    assert resolve_key(spec, {"OPENAI_KEY": "env-key"}) == "env-key"
    spec2 = ProviderSpec("p", "https://x/v1", "m", (), key_env="MISSING")
    assert resolve_key(spec2, {"OPENAI_KEY": "env-key"}) is None
    spec3 = ProviderSpec("p", "https://x/v1", "m", (), api_key="cfg-key")
    assert resolve_key(spec3, {}) == "cfg-key"


def test_ping_alive_record_shape():
    def http(url, model, auth, timeout):
        assert url.endswith("/chat/completions")
        assert model == "m"
        assert auth == "k"
        return True, ""

    rec = ping(ProviderSpec("p", "https://x/v1", "m", (), api_key="k"), "k", http=http)
    assert rec["provider"] == "p"
    assert rec["alive"] is True
    assert rec["error"] == ""
    assert isinstance(rec["latency_ms"], float)


def test_ping_error_never_raises():
    def http(url, model, auth, timeout):
        return False, "HTTP 401: Unauthorized"

    rec = ping(ProviderSpec("p", "https://x/v1", "m"), None, http=http)
    assert rec["alive"] is False
    assert rec["error"] == "HTTP 401: Unauthorized"


def test_run_probe_real(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "providers:\n  local-dead:\n    api: http://127.0.0.1:1/v1\n    default_model: m\n"
    )
    out = tmp_path / "probe.json"
    results = run_probe(config_path=cfg_path, out_path=out, timeout=1.0)
    assert [r["provider"] for r in results] == ["local-dead"]
    assert results[0]["alive"] is False
    assert results[0]["error"]

    raw = json.loads(out.read_text())
    assert raw == results
    # no key material may leak into the record
    assert all("cfg-key" not in json.dumps(r) for r in raw)
    assert all(
        v in ("p", "m", "http://x/v1") or isinstance(v, (bool, float, str))
        for r in raw
        for v in r.values()
    )


def test_load_providers_accepts_switchboard_list_form():
    specs = load_providers(
        {
            "providers": [
                {
                    "name": "p1",
                    "base_url": "https://one/v1",
                    "key_env": "P1_KEY",
                    "models": [
                        {"name": "m-fast", "capabilities": ["text", "fast"]},
                        {"name": "m-default", "capabilities": ["text", "default"]},
                        {"name": "m-off", "capabilities": ["text"], "enabled": False},
                    ],
                },
                {"name": "broken"},
                "not-a-dict",
            ]
        }
    )
    assert [s.name for s in specs] == ["p1"]
    assert specs[0].api == "https://one/v1"
    assert specs[0].default_model == "m-default"
    assert specs[0].models == ("m-fast", "m-default")  # disabled model skipped


def test_resolve_key_falls_back_to_literal_when_env_missing():
    spec = ProviderSpec("p", "https://x/v1", "m", (), key_env="MISSING", api_key="cfg-key")
    assert resolve_key(spec, {}) == "cfg-key"
