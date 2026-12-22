"""The blocks every stage uses."""
import hashlib
import json
import re
import sqlite3
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float)}
SLOTS = threading.Semaphore(16)     # the Codex calls that run at once


class SchemaError(ValueError):
    pass


def is_of_type(value, name):
    if name == "null":
        return value is None
    if name == "boolean":
        return isinstance(value, bool)
    return name in TYPES and isinstance(value, TYPES[name]) and not isinstance(value, bool)


def check_schema(value, schema, path="$"):
    """Raise SchemaError, naming the path, unless the value fits the schema's type, required keys, items and enum."""
    allowed = schema.get("type", "object")
    allowed = allowed if isinstance(allowed, list) else [allowed]
    if not any(is_of_type(value, t) for t in allowed):
        raise SchemaError(f"{path}: expected {'/'.join(allowed)}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise SchemaError(f"{path}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                raise SchemaError(f"{path}.{key}: missing")
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                check_schema(value[key], sub, f"{path}.{key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            check_schema(item, schema["items"], f"{path}[{i}]")


def codex(prompt, model, effort, limit):
    """The model's reply to a prompt, through the Codex command line on a ChatGPT subscription."""
    with tempfile.TemporaryDirectory() as folder:
        reply = Path(folder) / "reply"
        with SLOTS:
            done = subprocess.run(["codex", "exec", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
                                   "--ignore-rules", "--sandbox", "read-only", "-C", folder, "-m", model,
                                   "-c", f"model_reasoning_effort={effort}", "-o", str(reply), "-"],
                                  input=prompt, encoding="utf-8", capture_output=True, timeout=limit)
        if done.returncode:
            raise RuntimeError(done.stderr[-2000:])
        return reply.read_text(encoding="utf-8")


def ask(prompt, shape, stage, model, effort, calls, route=codex, limit=900):
    """The reply to a prompt as a dict that fits `shape`. A reply that misses the shape is asked for once more
    with the error, and a second miss stops the run. A reply that fits is kept in `calls`, where a rerun reads
    it back."""
    key = hashlib.sha256(json.dumps([model, effort, prompt]).encode()).hexdigest()
    with closing(sqlite3.connect(calls)) as db:
        db.execute("create table if not exists call (key primary key, stage, model, effort, prompt, reply)")
        kept = db.execute("select reply from call where key = ?", (key,)).fetchone()
        if kept:
            return json.loads(kept[0])
        sent = prompt
        for last in (False, True):
            text = route(sent, model, effort, limit)
            try:
                reply = json.loads(text)
                check_schema(reply, shape)
                break
            except ValueError as error:
                if last:
                    raise
                sent = (f"{prompt}\n\nYour previous reply did not fit the required shape "
                        f"({type(error).__name__}: {error}). Reply again, in exactly the shape asked for.")
        with db:
            db.execute("insert or replace into call values (?, ?, ?, ?, ?, ?)", (key, stage, model, effort, sent, text))
        return reply


def run_all(function, items, width=16):
    """`function` over the items side by side, the results in the items' order. An error in one stops the run."""
    with ThreadPoolExecutor(width) as pool:
        return list(pool.map(function, items))


SENTENCE = re.compile(r"\S.*?(?:[.!?](?:[^\w\s]|_)*(?=\s)|(?=\s*\Z))", re.S)


def sentences(text):
    """The (start, end) of each sentence. A sentence ends at a stop, any marks after it, then white space."""
    return [m.span() for m in SENTENCE.finditer(text)]


def cut(text, cap):
    """The (start, end) of each part of a text cut into even parts of about `cap` words. Each cut moves to the
    nearest paragraph that starts within a tenth of a part of it, else the nearest sentence, else the nearest
    line, else it stays at its word."""
    words = [m.start() for m in re.finditer(r"\S+", text)]
    parts = -(-len(words) // cap)
    breaks = [[m.end() for m in re.finditer(r"\n\s*\n\s*", text)],
              [start for start, _ in sentences(text)],
              [m.end() for m in re.finditer(r"\n\s*", text)]]
    cuts = [0]
    for k in range(1, parts):
        at, reach = k * len(words) // parts, len(words) // (parts * 10)
        low, even, high = words[at - reach], words[at], words[at + reach]
        for tier in breaks + [[even]]:
            near = [b for b in tier if low <= b <= high]
            if near:
                break
        cuts.append(min(near, key=lambda b: abs(b - even)))
    return list(zip(cuts, cuts[1:] + [len(text)]))
