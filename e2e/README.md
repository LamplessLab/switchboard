# Black-box e2e checks

End-to-end checks against a real `switchboard serve` process and a stub
OpenAI-compatible upstream (stdlib only, no network beyond 127.0.0.1).

```bash
pip install -e ".[dev]"
python e2e/e2e.py    # routing, failover, streaming, auth, keys, spend caps, concurrency
python e2e/leak.py   # RSS growth over 450 requests
```

Ports 8970-8973 must be free. Both scripts exit non-zero on failure.

- `sb.yaml` / `sb-tiny-cap.yaml` / `sb-keys.yaml` (generated): server configs.
- `stub_upstream.py`: fake upstream; `fail500`/`fail429`/`fail400` model names trigger errors.
- `stub.log`, `keys.db`: runtime artifacts, gitignored.
