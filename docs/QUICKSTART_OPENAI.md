# Quickstart: OpenAI

Use OpenAI as the upstream when you want hosted models of known quality and do
not mind paying for them. The spend cap still applies, so a runaway client
cannot buy tokens indefinitely.

## 1. Get an API key

Create a project key in the OpenAI dashboard. Export it — never put it in the
YAML:

    export OPENAI_API_KEY="<your-openai-key>"

## 2. Install switchboard

    pip install git+https://github.com/LamplessLab/switchboard
    switchboard --version

## 3. Write the config

Save this as `switchboard-openai.yaml`:

```yaml
providers:
  - name: openai
    kind: remote
    base_url: https://api.openai.com/v1
    cost_tier: mid
    api_key: ${OPENAI_API_KEY}
    models:
      - name: gpt-5-mini
        capabilities: [text, fast]
      - name: gpt-5
        capabilities: [text, vision, long]

auth:
  mode: single

spend_caps:
  ceiling_usd: 10.0
  window_s: 3600
```

`gpt-5-mini` is the cheap text tier; `gpt-5` handles vision and long-context
requests. Both are priced in the packaged sheet. If you use a model that is not
in `switchboard/prices.yaml`, it is booked at an estimated tier — never at zero
— and the spend gate applies to that estimate.

## 4. Serve

    export SWITCHBOARD_AUTH_TOKEN="<a-long-random-token>"
    switchboard serve --config switchboard-openai.yaml

## 5. Verify

    curl -s http://127.0.0.1:8000/health
    curl -s http://127.0.0.1:8000/v1/models \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN"
    curl -s http://127.0.0.1:8000/v1/chat/completions \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"model":"auto","messages":[{"role":"user","content":"Give me one reason to use a router."}]}'

Vision requests are detected from an `image_url` content part:

```json
{
  "model": "auto",
  "messages": [
    {"role": "user", "content": [
      {"type": "text", "text": "What is in this image?"},
      {"type": "image_url", "image_url": {"url": "https://example.com/cat.jpg"}}
    ]}
  ]
}
```

Long-context work can be forced with `"x_switchboard_class": "long"`; pinning
`"model": "gpt-5-mini"` while asking for that class fails closed with `400`
because the mini model does not declare `long`.

## Notes and limits

- `cost_tier` is a routing preference, not the bill. Set `mid` to reflect that
  this upstream is more expensive than a local or cheap-tier pool member.
- A provider `401` is passed through: the key is missing, wrong, or lacks access
  to the model. A `404` means the model id is not available to that key.
- The proxy forces `stream: false`; SSE clients will not receive chunks.
- Spend is tracked in memory per process. Restarting the server resets the
  window. Keep `ceiling_usd` low until you trust your client.
- Add a fallback provider (for example SiliconFlow or Ollama) so an OpenAI
  outage does not take the endpoint down. Availability routing fails over
  automatically when a healthy alternative exists.

See [CONFIG.md](CONFIG.md) for the full key reference and
[TROUBLESHOOTING.md](TROUBLESHOOTING.md) for error messages.