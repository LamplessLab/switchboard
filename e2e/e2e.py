"""Black-box e2e battery against a live `switchboard serve` + stub upstream.

Run with the interpreter that has switchboard installed:

    pip install -e ".[dev]"
    python e2e/e2e.py

Uses ports 8970-8973 on 127.0.0.1; nothing external is contacted.
"""

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SB = [sys.executable, "-m", "switchboard"]
STUB_PORT, SB_PORT, SB2_PORT, SB3_PORT, SB4_PORT = 8970, 8971, 8972, 8973, 8974
TOKEN = "test-token"
LOG = os.path.join(HERE, "stub.log")

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def req(method, path, body=None, token=TOKEN, port=SB_PORT, raw=None, timeout=35):
    url = f"http://127.0.0.1:{port}{path}"
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read().decode(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}", {}


def chat(payload, **kw):
    return req("POST", "/v1/chat/completions", payload, **kw)


def wait_health(port, timeout=15):
    for _ in range(60):
        status, _, _ = req("GET", "/health", token=None, port=port, timeout=2)
        if status == 200:
            return True
        time.sleep(0.25)
    return False


def stub_requests():
    if not os.path.exists(LOG):
        return []
    with open(LOG) as f:
        return [json.loads(line) for line in f if line.strip()]


def serve(config, port, env):
    return subprocess.Popen(
        SB + ["serve", "--config", os.path.join(HERE, config), "--port", str(port)],
        cwd=REPO,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def cli(*argv):
    out = subprocess.check_output(SB + list(argv), text=True, cwd=REPO)
    return json.loads(out)


def main():
    open(LOG, "w").close()
    procs = []
    try:
        # keys-mode config derived from sb.yaml so providers stay in one place
        import yaml

        with open(os.path.join(HERE, "sb.yaml")) as f:
            base = yaml.safe_load(f)
        keys_db = os.path.join(HERE, "keys.db")
        if os.path.exists(keys_db):
            os.remove(keys_db)
        base["auth"] = {"mode": "keys", "keys_file": keys_db}
        keys_cfg = os.path.join(HERE, "sb-keys.yaml")
        with open(keys_cfg, "w") as f:
            yaml.safe_dump(base, f)
        alice_key = cli("keys", "issue", "alice", "--config", keys_cfg, "--key-id", "alice-1")[
            "plaintext"
        ]

        stub = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "stub_upstream.py"), str(STUB_PORT), LOG],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        procs.append(stub)
        env = dict(os.environ, SWITCHBOARD_AUTH_TOKEN=TOKEN)
        procs.append(serve("sb.yaml", SB_PORT, env))
        procs.append(serve("sb-tiny-cap.yaml", SB2_PORT, env))
        procs.append(serve("sb-keys.yaml", SB3_PORT, env))
        procs.append(serve("sb-exec.yaml", SB4_PORT, env))
        assert wait_health(SB_PORT), "primary server never became healthy"
        wait_health(SB2_PORT)
        assert wait_health(SB3_PORT), "keys-mode server never became healthy"
        assert wait_health(SB4_PORT), "exec-mode server never became healthy"

        # --- auth ---
        s, b, _ = req("GET", "/v1/models", token=None)
        check("models without token -> 401", s == 401, f"got {s}")
        s, b, _ = req("GET", "/v1/models", token="wrong")
        check("models wrong token -> 401", s == 401, f"got {s}")
        s, b, _ = req("GET", "/v1/models")
        ok = s == 200 and "data" in json.loads(b)
        check("models with token -> 200 json", ok, f"got {s} {b[:80]}")

        s, b, _ = chat({"messages": [{"role": "user", "content": "hi"}]}, token=None)
        check("chat without token -> 401", s == 401, f"got {s}")

        # --- failover: fail500 has the lowest rank, must fall through ---
        open(LOG, "w").close()
        s, b, _ = chat({"messages": [{"role": "user", "content": "hi"}]})
        hits = [r.get("model") for r in stub_requests()]
        ok = s == 200 and hits and hits[0] == "fail500" and len(hits) >= 2
        check("failover after upstream 500 -> 200", ok, f"got {s}, upstream hits {hits}")

        # --- basic chat ---
        s, b, _ = chat({"messages": [{"role": "user", "content": "hi"}]})
        ok = s == 200 and json.loads(b)["choices"][0]["message"]["content"].startswith("stub:")
        check("basic chat -> 200 stub content", ok, f"got {s} {b[:120]}")

        # --- exec provider: a CLI agent as an upstream (exec-only instance) ---
        s, b, _ = chat({"messages": [{"role": "user", "content": "hi cli"}]}, port=SB4_PORT)
        ok = s == 200 and json.loads(b)["choices"][0]["message"]["content"] == "cli: hi cli"
        check("exec provider: CLI stdout becomes the reply", ok, f"got {s} {b[:120]}")

        s, b, _ = chat(
            {"messages": [{"role": "user", "content": "hi cli"}], "stream": True},
            port=SB4_PORT,
        )
        ok = s == 200 and "[DONE]" in b and "cli: hi cli" in b
        check("exec provider: synthesized SSE", ok, f"got {s} {b[:120]}")

        s, b, _ = req("GET", "/health", token=None, port=SB4_PORT)
        entry = next(
            (u for u in json.loads(b).get("upstreams", []) if u.get("name") == "stub-cli"), {}
        )
        ok = s == 200 and entry.get("kind") == "exec" and entry.get("base_url") == ""
        check("exec provider: /health reports it as exec", ok, f"got {entry}")

        s, b, _ = chat({"messages": [{"role": "user", "content": "FAIL"}]}, port=SB4_PORT)
        check(
            "exec provider: CLI failure -> 5xx",
            s is not None and 500 <= s < 600,
            f"got {s} {b[:120]}",
        )

        # --- streaming ---
        s, b, h = chat({"messages": [{"role": "user", "content": "hi"}], "stream": True})
        text = ""
        for line in b.splitlines():
            if line.startswith("data: ") and "[DONE]" not in line:
                try:
                    text += json.loads(line[6:])["choices"][0]["delta"].get("content") or ""
                except Exception:
                    pass
        ok = s == 200 and "[DONE]" in b and text == "hello world"
        check("streaming SSE passthrough", ok, f"got {s} text={text!r}")

        # --- vision routing ---
        s, b, _ = chat(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "what is this"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,AAAA"},
                            },
                        ],
                    }
                ]
            }
        )
        ok = s == 200 and "stub:stub-vision" in b
        check("vision request routes to vision model", ok, f"got {s} {b[:120]}")

        # --- long context routing ---
        huge = "x" * 40000
        s, b, _ = chat({"messages": [{"role": "user", "content": huge}]})
        ok = s == 200 and "stub:stub-long" in b
        check("long prompt routes to long model", ok, f"got {s} {b[:120]}")

        # --- explicit model name ---
        s, b, _ = chat({"model": "stub-backup", "messages": [{"role": "user", "content": "hi"}]})
        check("explicit model name accepted", s == 200, f"got {s} {b[:120]}")

        # --- bad input ---
        s, b, _ = chat(None, raw=b"{not json")
        check("malformed json -> 400", s == 400, f"got {s} {b[:120]}")
        s, b, _ = chat({"messages": "nope"})
        check("messages not a list -> 4xx", s is not None and 400 <= s < 500, f"got {s} {b[:120]}")
        s, b, _ = req("POST", "/v1/embeddings", {"input": "x"})
        check("unknown endpoint -> 404", s == 404, f"got {s}")
        s, b, _ = req(
            "POST",
            "/v1/messages",
            {"model": "auto", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]},
        )
        check("anthropic /v1/messages served", s == 200, f"got {s} {b[:120]}")

        # --- management API ---
        s, b, _ = req("GET", "/dashboard")
        check("dashboard html -> 200", s == 200 and "<html" in b.lower(), f"got {s}")
        s, b, _ = req("GET", "/api/providers")
        check("api/providers -> 200 json", s == 200 and "providers" in json.loads(b), f"got {s}")

        # --- spend cap ---
        s, b, _ = chat({"messages": [{"role": "user", "content": "hi"}]}, port=SB2_PORT)
        check("tiny spend cap rejects -> 429", s == 429, f"got {s} {b[:120]}")

        # --- per-user keys mode ---
        s, b, _ = req("GET", "/v1/models", token=alice_key, port=SB3_PORT)
        check("keys mode: issued key -> 200", s == 200, f"got {s} {b[:120]}")
        s, b, _ = req("GET", "/v1/models", token="nope", port=SB3_PORT)
        check("keys mode: unknown key -> 401", s == 401, f"got {s}")
        rev = cli("keys", "revoke", "alice-1", "--config", keys_cfg)
        s, b, _ = req("GET", "/v1/models", token=alice_key, port=SB3_PORT)
        check("keys mode: revoked key -> 401", rev["ok"] is True and s == 401, f"got {s}")

        # --- concurrency ---
        with ThreadPoolExecutor(max_workers=16) as pool:
            codes = list(
                pool.map(
                    lambda _: chat({"messages": [{"role": "user", "content": "hi"}]})[0],
                    range(16),
                )
            )
        check("16 concurrent requests all 200", all(c == 200 for c in codes), f"got {codes}")

        # --- health shape ---
        s, b, _ = req("GET", "/health", token=None)
        data = json.loads(b)
        check("health payload has status", s == 200 and "status" in data, f"got {s} {b[:120]}")

    finally:
        for p in procs:
            try:
                p.send_signal(signal.SIGTERM)
            except Exception:
                pass
        for p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
