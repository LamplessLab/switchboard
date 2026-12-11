# Quickstart: Ollama (fully local)

Route to a local Ollama model with no provider keys and no cloud spend. This is
the shortest path to a working switchboard.

## 1. Install Ollama and pull a model

    brew install ollama            # macOS; see ollama.com for Linux/Windows
    ollama serve                   # listens on http://localhost:11434
    ollama pull qwen3:8b

Ollama exposes an OpenAI-compatible API at `/v1`. Confirm the model is there:

    curl -s http://localhost:11434/v1/models

## 2. Install switchboard

    pip install git+https://github.com/LamplessLab/switchboard
    switchboard --version

From a checkout instead:

    python -m pip wheel --no-deps --wheel-dir dist .
    pip install dist/switchboard-*.whl

## 3. Write the config

Save this as `switchboard-local.yaml`:

```yaml
providers:
  - name: ollama
    kind: local
    base_url: http://localhost:11434/v1
    cost_tier: free
    models:
      - name: qwen3:8b
        capabilities: [text, fast, default]

auth:
  mode: single

spend_caps:
  ceiling_usd: 1.0
  window_s: 3600
```

No `api_key` and no `key_env`: Ollama is keyless, so the proxy sends no
`Authorization` header upstream. `cost_tier: free` puts the local model first in
availability ranking for the classes it serves.

## 4. Set the client token and serve

    export SWITCHBOARD_AUTH_TOKEN="<a-long-random-token>"
    switchboard serve --config switchboard-local.yaml

The server listens on `127.0.0.1:8000`. Leave it running in this terminal.

## 5. Verify

In a second terminal:

    curl -s http://127.0.0.1:8000/health
    curl -s http://127.0.0.1:8000/v1/models \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN"
    curl -s http://127.0.0.1:8000/v1/chat/completions \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"model":"auto","messages":[{"role":"user","content":"Say hi in five words."}]}'

`model: "auto"` lets routing pick from the pool. To pin the local model, send
`"model": "qwen3:8b"` and `"x_switchboard_class": "text"`.

Point any OpenAI-compatible client at the same base URL:

    export OPENAI_BASE_URL=http://127.0.0.1:8000/v1
    export OPENAI_API_KEY=$SWITCHBOARD_AUTH_TOKEN

## Notes and limits

- Add a second local model with a `vision` capability if you need image input;
  otherwise a vision request fails closed with `no model available for class
  'vision'`.
- `ollama serve` must be running before `switchboard serve` handles a request. If it
  is down, the proxy returns `502 upstream_error`.
- Streaming is not forwarded; the switchboard always requests a single JSON
  response.
- The model id must be exactly what Ollama serves (`ollama list`). Qwen models
  are not in the packaged price sheet, so they are costed at an estimated tier;
  the spend cap still applies. A local model is not automatically free to the
  cost gate.

See [CONFIG.md](CONFIG.md) for every key and
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) when a request fails.