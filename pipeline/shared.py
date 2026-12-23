"""The blocks every stage uses."""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import numpy
import requests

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


def codex(prompt, model, effort, limit=180):
    """The model's reply to a prompt, through the Codex command line on a ChatGPT subscription, and None, for it is
    not paid by the token."""
    with tempfile.TemporaryDirectory() as folder:
        reply = Path(folder) / "reply"
        with SLOTS:
            done = subprocess.run(["codex", "exec", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
                                   "--ignore-rules", "--sandbox", "read-only", "-C", folder, "-m", model,
                                   "-c", f"model_reasoning_effort={effort}", "-o", str(reply), "-"],
                                  input=prompt, encoding="utf-8", capture_output=True, timeout=limit)
        if done.returncode:
            raise RuntimeError(done.stderr[-2000:])
        return reply.read_text(encoding="utf-8"), None


def openai(prompt, model, effort, limit=600, tiers=("flex", "default")):
    """The model's reply to a prompt, through the OpenAI API with the key in OPENAI_API_KEY, and what is paid for: the
    tier that served it, the tokens in and the tokens out. The tier is Flex, at half price, or the standard one when
    Flex has no room. A model with no `effort` to set is asked at temperature 0."""
    for tier in tiers:
        got = requests.post("https://api.openai.com/v1/chat/completions", timeout=limit,
                            headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
                            json={"model": model, "service_tier": tier,
                                  **({"reasoning_effort": effort} if effort else {"temperature": 0}),
                                  "response_format": {"type": "json_object"},
                                  "messages": [{"role": "user", "content": prompt}]})
        if got.status_code != 429 or "flex_unavailable" not in got.text:
            break
    if got.status_code != 200:
        raise RuntimeError(f"OpenAI {got.status_code}: {got.text}")
    said = got.json()
    return said["choices"][0]["message"]["content"], (
        said["service_tier"], said["usage"]["prompt_tokens"], said["usage"]["completion_tokens"])


def ask(prompt, shape, stage, model, effort, calls, route=codex, waits=(60, 300, 900, 1800)):
    """The reply to a prompt as a dict that fits `shape`. A call that fails is made again after each of the `waits`, in
    seconds, and a reply that misses the shape is asked for again at once, with the error. The failure of the last try
    is raised. A reply that fits is kept in `calls`, where a rerun reads it back, and so are the tokens of every paid
    reply."""
    key = hashlib.sha256(json.dumps([model, effort, prompt]).encode()).hexdigest()
    with closing(sqlite3.connect(calls, timeout=900)) as db:
        db.execute("create table if not exists call (key primary key, stage, model, effort, prompt, reply)")
        db.execute("create table if not exists paid (key, stage, model, tier, tokens_in, tokens_out)")
        kept = db.execute("select reply from call where key = ?", (key,)).fetchone()
        if kept:
            return json.loads(kept[0])
        sent = prompt
        for wait in (*waits, None):
            try:
                text, paid = route(sent, model, effort)
                if paid:
                    with db:
                        db.execute("insert into paid values (?, ?, ?, ?, ?, ?)", (key, stage, model, *paid))
                reply = json.loads(text)
                check_schema(reply, shape)
                break
            except ValueError as error:
                if wait is None:
                    raise
                sent = (f"{prompt}\n\nYour previous reply did not fit the required shape "
                        f"({type(error).__name__}: {error}). Reply again, in exactly the shape asked for.")
            except (RuntimeError, subprocess.TimeoutExpired, requests.RequestException) as error:
                if wait is None:
                    raise
                print(f"{stage}: {type(error).__name__}: {str(error)[-200:]}; again in {wait} s", flush=True)
                time.sleep(wait)
        with db:
            db.execute("insert or replace into call values (?, ?, ?, ?, ?, ?)", (key, stage, model, effort, sent, text))
        return reply


def run_all(function, items, width=16):
    """`function` over the items side by side, the results in the items' order. An error in one is raised,
    and the items not yet begun are dropped."""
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


QUOTE_MARKS = str.maketrans("‘’“”", "''\"\"")
HYPHENS = "-‐‑‒–—−\u00ad"
PIECE = re.compile(rf"(?<=[^\W\d_])-\r?\n(?=[^\W\d_])|([{HYPHENS}]*\s[{HYPHENS}\s]*|--+|—)|[{HYPHENS}]+|_+|(.)")


@lru_cache(maxsize=128)
def plain(text):
    """A text in lower case with single spaces, straight quote marks and no hyphens or underscores, and where in `text`
    each of its characters is. A dash, `--` or `—`, is a space, and a word broken at a hyphen by a line end is whole
    again."""
    out = [(c, m.start()) for m in PIECE.finditer(text.translate(QUOTE_MARKS))
           for c in (" " if m[1] else unicodedata.normalize("NFKC", m[2] or "").casefold())]
    return "".join(c for c, _ in out), [at for _, at in out]


def surface_spans(text, surface):
    """The (start, end) of each place a name stands in a text as whole words, both read as `plain` gives them."""
    (flat, at), name = plain(text), plain(surface)[0].strip()
    return [(at[m.start(1)], at[m.end(1) - 1] + 1)
            for m in re.finditer(rf"(?<!\w)(?=({re.escape(name)})(?!\w))", flat)] if name else []


def find(text, quote):
    """Where a quote is in a text, as (start, end, how): `exact`; `normalised`, as `plain` gives both; `unwrapped`,
    without the quote marks around it; or `words`, the longest run of its words, at least 85% of them, that a
    passage at most three words longer than the quote holds in order. Else (None, None, why): `empty`,
    `paraphrase` when 70% of its words are in the text in order, or `not_found`."""
    quote = quote.strip()
    if not quote:
        return None, None, "empty"
    if quote in text:
        return text.index(quote), text.index(quote) + len(quote), "exact"
    (flat, at), wanted = plain(text), plain(quote)[0].strip()
    if wanted and wanted in flat:
        start = flat.index(wanted)
        return at[start], at[start + len(wanted) - 1] + 1, "normalised"
    straight = quote.translate(QUOTE_MARKS)
    bare = re.sub(r"(?s)^'(.*)'$|^\"|\"$", r"\1", straight).strip()
    if bare != straight and surface_spans(text, bare):
        return *surface_spans(text, bare)[0], "unwrapped"
    words, have = re.findall(r"\w+", plain(bare)[0]), list(re.finditer(r"\w+", flat))
    for size in range(len(words), max(4, -(-len(words) * 85 // 100)) - 1, -1):
        hits = []
        for k in range(len(words) - size + 1):
            for i in range(len(have)):
                if have[i][0] == words[k]:
                    rest = iter(range(i, min(i + len(words) + 3, len(have))))
                    last = [next((j for j in rest if have[j][0] == word), None) for word in words[k:k + size]][-1]
                    if last is not None:
                        hits.append((last - i, i, last))
        if hits:
            _, i, j = min(hits)
            return at[have[i].start()], at[have[j].end() - 1] + 1, "words"
    rest = iter([m[0] for m in have])
    return None, None, "paraphrase" if sum(word in rest for word in words) >= 0.7 * max(1, len(words)) else "not_found"


SMALL = "BAAI/bge-small-en-v1.5"


@lru_cache
def embedder(model):
    from fastembed import TextEmbedding
    return TextEmbedding(model)


def embed(texts, model=SMALL):
    """One vector of length 1 a text. The shortest texts go first, for a batch is padded to its longest text."""
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    vectors = numpy.array(list(embedder(model).embed([texts[i] for i in order], batch_size=16)), numpy.float32)
    return vectors.reshape(-1, embedder(model).embedding_size)[numpy.argsort(order)]


FILES = {"alias": "aliases", "ledger": "ledger"}


def write_records(folder, rows):
    """Records to one file a type in `folder`, a record a line: a `fact` goes to `facts.jsonl`. Each file is
    written new."""
    lines = {}
    for row in rows:
        lines.setdefault(row["record"], []).append(json.dumps(row, ensure_ascii=False) + "\n")
    for kind, its in lines.items():
        Path(folder, FILES.get(kind, kind + "s") + ".jsonl").write_text("".join(its), encoding="utf-8")


def read_records(folder, kind):
    """The records of one type, in the order they were written, or none when the run wrote none."""
    path = Path(folder, FILES.get(kind, kind + "s") + ".jsonl")
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as file:
        return [json.loads(line) for line in file]
