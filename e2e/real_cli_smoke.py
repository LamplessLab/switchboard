#!/usr/bin/env python3
"""Opt-in smoke test: drive real agent CLIs through switchboard's exec provider.

Each CLI gets its own throwaway switchboard instance (one provider per
instance) because the router answers every request with `auto`, so a model
name cannot select a specific upstream. Needs the CLIs installed and logged
in; slow (tens of seconds), so it is not part of e2e.py or CI.

Usage: .venv/bin/python e2e/real_cli_smoke.py [name ...]
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
HOME = os.path.expanduser("~")
NPM = os.path.join(HOME, ".npm-global", "bin")
CLINE_ISO = os.path.join(HOME, ".hermes", "cache", "scratch", "cli-probe", "cline-iso")
TOKEN = "real-cli-token"
PROMPT = "Reply with exactly OK and nothing else."
PORT = 8995

CLIS = {
    "codebuddy": [os.path.join(NPM, "codebuddy"), "-p", "--tools", "", "{prompt}"],
    "opencode": [
        os.path.join(HOME, ".opencode", "bin", "opencode"),
        "run",
        "-m",
        os.environ.get("OPENCODE_MODEL", "opencode/deepseek-v4.1-flash-free"),
        "{prompt}",
    ],
    "kilo": [
        os.path.join(HOME, ".kilo", "bin", "kilo"),
        "run",
        "-m",
        os.environ.get("KILO_MODEL", "kilo/nvidia/nemotron-3.5-lightning:free"),
        "{prompt}",
    ],
    "cline": [
        os.path.join(NPM, "cline"),
        "--data-dir",
        os.path.join(CLINE_ISO, "data"),
        "--config",
        CLINE_ISO,
        "-m",
        "deepseek/deepseek-v4.1-flash",
        "-p",
        "{prompt}",
    ],
    "cmdc": [
        os.path.join(NPM, "cmdc"),
        "-p",
        "--skip-onboarding",
        "--plan",
        "{prompt}",
    ],
}


def yaml_list(parts):
    return "[" + ", ".join(json.dumps(part) for part in parts) + "]"


def wait_health(port, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.3)
    return False


def run_one(name, command):
    config = os.path.join(tempfile.mkdtemp(prefix=f"real-{name}-"), "sb.yaml")
    with open(config, "w") as fh:
        fh.write(
            "providers:\n"
            f"  - name: {name}\n"
            "    kind: exec\n"
            "    cost_tier: free\n"
            f"    command: {yaml_list(command)}\n"
            "    models:\n"
            "      - name: default\n"
            "        capabilities: [text, default]\n"
            "auth:\n"
            "  mode: single\n"
            "spend_caps:\n"
            "  ceiling_usd: 50.0\n"
            "  window_s: 86400\n"
            "timeouts:\n"
            "  text: 180\n"
            "  vision: 180\n"
            "  long: 180\n"
            "  fast: 60\n"
            "  default: 180\n"
        )
    env = dict(os.environ, SWITCHBOARD_AUTH_TOKEN=TOKEN)
    with open(os.path.join(os.path.dirname(config), "server.log"), "w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "switchboard", "serve", "--config", config, "--port", str(PORT)],
            cwd=REPO,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            if not wait_health(PORT):
                return name, "SERVER NEVER HEALTHY", 0.0
            body = json.dumps(
                {"model": "auto", "messages": [{"role": "user", "content": PROMPT}]}
            ).encode()
            request = urllib.request.Request(
                f"http://127.0.0.1:{PORT}/v1/chat/completions",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {TOKEN}",
                },
            )
            started = time.time()
            try:
                with urllib.request.urlopen(request, timeout=200) as response:
                    payload = json.loads(response.read())
                content = payload["choices"][0]["message"]["content"]
                status = f"200 {content!r}"
            except urllib.error.HTTPError as exc:
                status = f"{exc.code} {exc.read()[:200]!r}"
            elapsed = time.time() - started
            return name, status, elapsed
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def main():
    names = sys.argv[1:] or list(CLIS)
    failures = 0
    for name in names:
        name, status, elapsed = run_one(name, CLIS[name])
        ok = status.startswith("200") and "OK" in status
        failures += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} {name:10s} {elapsed:6.1f}s  {status[:160]}")
    print(f"\n{len(names) - failures}/{len(names)} CLIs answered through switchboard")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
