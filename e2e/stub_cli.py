"""Tiny fake CLI agent for the e2e battery.

It behaves like a real agent CLI in the ways exec providers care about:
the prompt arrives as argv[1] (or stdin), the answer goes to stdout, a
prompt containing FAIL exits non-zero with a message on stderr.
"""

import sys

prompt = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
if "FAIL" in prompt:
    sys.stderr.write("stub cli refusing\n")
    sys.exit(3)
print("cli: " + prompt.strip())
