"""Local stdio fixture (#1104): answers the first request with one deeply nested JSON line, then stays alive."""

import sys
import time

sys.stdin.readline()
sys.stdout.write("[" * 200_000 + "]" * 200_000 + "\n")
sys.stdout.flush()
time.sleep(60)
