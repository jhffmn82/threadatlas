"""A folder of documents to a store, on the Codex subscription."""
import argparse
import collections
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from extractor import extract
from ingestor import ingest
from merge import merge
from shared import SMALL, codex, read_records, write_records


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
    if "error" in reply:
        raise RuntimeError(reply["error"]["message"])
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


def build(root, out, reader, judge, calls, route, embedding=SMALL):
    """The files under the folder `root` to a store, in the folders `extracted`, `ingested` and `store` of `out`. The
    documents are ingested one at a time, in the order of their paths, and one that fails is named with its error.
    Returned are the paths of the files that are not in; while there are any, the store is not made. A search of the
    store goes by the vectors of the model `embedding`."""
    extracted, ingested, store = (Path(out, stage) for stage in ("extracted", "ingested", "store"))
    for folder in (extracted, ingested, store):
        folder.mkdir(parents=True, exist_ok=True)
    extract(root, extracted, reader, "low", calls, route=route)
    units = collections.defaultdict(list)
    for unit in read_records(extracted, "unit"):
        units[unit["doc_id"]].append(unit)
    missing = {path.relative_to(root).as_posix() for path in Path(root).rglob("*") if path.is_file()}

    def rows():
        for doc in read_records(extracted, "document"):
            print(time.ctime(), doc["source_uri"], flush=True)
            try:
                yield from ingest({**doc, "units": units[doc["doc_id"]]}, reader, judge, calls, route)
                missing.discard(doc["source_uri"])
            except Exception as error:
                print(f"{doc['source_uri']} left out: {type(error).__name__}: {error}", flush=True)

    write_records(ingested, rows())
    if not missing:
        print(time.ctime(), "merge", flush=True)
        merge(extracted, ingested, store, judge, reader, calls, route, embedding)
    return sorted(missing)


if __name__ == "__main__":
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("root", help="the folder of documents")
    command.add_argument("out", help="the folder for the store and the records it is made from")
    command.add_argument("calls", help="the file that keeps every reply; several stores can share one")
    command.add_argument("--most", type=int, default=95, help="the percent of the week's Codex limit at which it waits")
    given = command.parse_args()
    missing = build(given.root, given.out, "gpt-5.6-luna", "gpt-5.6-terra", given.calls, paced(codex, given.most))
    if missing:
        sys.exit("\n".join(["Not merged: these files are not in. The same command tries them again, and one that fails every "
                            "time has to leave the folder.", *missing]))
    print(time.ctime(), "done", flush=True)
