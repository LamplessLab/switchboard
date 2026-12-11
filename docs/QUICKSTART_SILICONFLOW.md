# Quickstart: SiliconFlow

SiliconFlow serves open-weight models behind an OpenAI-compatible API. It is a
good default remote upstream: cheap tiers, many text models, and a base URL the
switchboard can route to without adapters.

## 1. Get an API key

Create a key in the SiliconFlow console (account / API keys). Then export it —
never put it in the YAML:

    export SILICONFLOW_API_KEY="<your-siliconflow-key>"

## 2. Install switchboard

    pip install git+https://github.com/LamplessLab/switchboard
    switchboard --version

## 3. Write the config

Save this as `switchboard-siliconflow.yaml`:

```yaml
providers:
  - name: siliconflow
    kind: remote
    base_url: https://api.siliconflow.cn/v1
    cost_tier: cheap
    api_key: ${SILICONFLOW_API_KEY}
    models:
      - name: deepseek-ai/DeepSeek-V3
        capabilities: [text, long]
      - name: Qwen/Qwen3-8B
        capabilities: [text, fast]

auth:
  mode: single

spend_caps:
  ceiling_usd: 5.0
  window_s: 3600
```

`api_key: ${SILICONFLOW_API_KEY}` is resolved once at load time. If the variable
is unset or empty, boot fails before the listener opens.

Model names must be the exact ids SiliconFlow serves; `/v1/models` on the
upstream lists them. Pricing is keyed by normalized name: the vendor prefix and
a trailing date suffix are stripped, so `deepseek-ai/DeepSeek-V3` matches the
`deepseek-v3` row in the packaged sheet. Models not in the sheet are booked at
an estimated tier, never at zero.

## 4. Serve

    export SWITCHBOARD_AUTH_TOKEN="<a-long-random-token>"
    switchboard serve --config switchboard-siliconflow.yaml

## 5. Verify

    curl -s http://127.0.0.1:8000/health
    curl -s http://127.0.0.1:8000/v1/models \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN"
    curl -s http://127.0.0.1:8000/v1/chat/completions \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"model":"auto","messages":[{"role":"user","content":"Explain capability routing in one sentence."}]}'

Control the class when a model should serve long context or latency-sensitive
work:

```json
{"model": "auto", "x_switchboard_class": "long", "messages": [...]}
```

## Notes and limits

- Both models declare `text`, so either can serve plain chat. The cheaper tier
  wins first; availability routing can still pick the other after failures.
- A `401` from SiliconFlow is passed through with its status. Check that the key
  is exported and belongs to the right account.
- A `404` usually means the model id is not available on your account; verify it
  against the upstream `/v1/models`.
- Streaming is not forwarded; the switchboard requests one JSON completion.
- Add a `vision` model to the pool if you need image input. Declaring vision on
  a text-only model leads to upstream errors, not graceful rerouting.

See [CONFIG.md](CONFIG.md) for the full key reference and
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) for error messages.