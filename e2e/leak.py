"""RSS growth check: warm up, then 400 requests against a live serve; assert bounded growth.

python e2e/leak.py
"""

import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SB = [sys.executable, "-m", "switchboard"]
STUB_PORT, SB_PORT = 8970, 8971
TOKEN = "test-token"


def rss_kb(pid):
    return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)]).strip())


def req(body, timeout=30):
    r = urllib.request.Request(
        f"http://127.0.0.1:{SB_PORT}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
        method="POST",
    )
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return resp.status


def main():
    stub = subprocess.Popen(
        [
            sys.executable,
            os.path.join(HERE, "stub_upstream.py"),
            str(STUB_PORT),
            os.path.join(HERE, "stub.log"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sb = subprocess.Popen(
        SB + ["serve", "--config", os.path.join(HERE, "sb.yaml"), "--port", str(SB_PORT)],
        cwd=REPO,
        env=dict(os.environ, SWITCHBOARD_AUTH_TOKEN=TOKEN),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{SB_PORT}/health", timeout=1)
                break
            except Exception:
                time.sleep(0.25)
        body = {"messages": [{"role": "user", "content": "leak probe"}]}
        for _ in range(50):
            req(body)
        base = rss_kb(sb.pid)
        n = 400
        for _ in range(n):
            req(body)
        final = rss_kb(sb.pid)
        growth = final - base
        print(
            f"rss after warmup: {base} KB, after {n} more requests: {final} KB, growth: {growth} KB"
        )
        ok = growth < 20000
        print("PASS bounded rss growth" if ok else f"FAIL rss grew {growth} KB")
        return 0 if ok else 1
    finally:
        for p in (sb, stub):
            p.terminate()
        for p in (sb, stub):
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
