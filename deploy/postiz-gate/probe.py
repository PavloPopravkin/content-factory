#!/usr/bin/env python3
"""One question to the Postiz gate, put as Caddy puts it. Exit 1: two tries a minute apart both failed.

`GET /launches` is an open row of the route table (class `read`), so the right answer is 204 with the code `ok` at any
time, inside the Shabbat window too. Standard library only: it runs even when the release's venv is broken.
"""
import http.client
import os
import sys
import time

OPEN_ROUTE = "/launches"
TIMEOUT_S = 3  # as long as Caddy waits
PAUSE_S = 60


def ask(port: int, host: str) -> str:
    """What is wrong with the gate; an empty string when nothing is."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT_S)
    try:
        connection.request("GET", "/policy/gate", headers={
            "X-Forwarded-Method": "GET", "X-Forwarded-Host": host, "X-Forwarded-Uri": OPEN_ROUTE})
        response = connection.getresponse()
        code = response.headers.get("X-CF-Gate-Code")
        return "" if (response.status, code) == (204, "ok") else f"status {response.status}, code {code}"
    except (OSError, http.client.HTTPException) as exc:
        return f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()


def main() -> int:
    port, host = int(os.environ["CF_GATE_PORT"]), os.environ["CF_POSTIZ_HOSTS"].split(",")[0].strip()
    for pause in (PAUSE_S, 0):
        problem = ask(port, host)
        if not problem:
            return 0
        print(f"postiz gate: {problem}", file=sys.stderr, flush=True)
        time.sleep(pause)
    return 1


if __name__ == "__main__":
    sys.exit(main())
