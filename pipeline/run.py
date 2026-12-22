"""A folder of documents to a store, on the Codex subscription."""
import json
import subprocess
import threading
import time


def weekly():
    """How much of the week's Codex limit is used, in percent, and when it resets, in seconds since 1970. Codex's app
    server reads both from the account; no model is called."""
    with subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, encoding="utf-8") as server:
        for asked in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "threadatlas", "version": "1"}}},
                      {"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"}):
            print(json.dumps(asked), file=server.stdin, flush=True)
        reply = next(said for said in map(json.loads, server.stdout) if said.get("id") == 2)
        server.kill()
    week = reply["result"]["rateLimits"]["primary"]
    return week["usedPercent"], week["resetsAt"]


def paced(route, most):
    """`route`, with every call held from when `most` percent of the week's limit is used until the limit resets. The
    usage is read at most once a minute, and every ten minutes while the calls are held."""
    turn, read = threading.Lock(), 0

    def call(*asked):
        nonlocal read
        with turn:
            while time.time() - read > 60:
                used, resets = weekly()
                if used < most:
                    read = time.time()
                else:
                    print(f"{used}% of the week's limit is used; it resets {time.ctime(resets)}", flush=True)
                    time.sleep(600)
        return route(*asked)

    return call
