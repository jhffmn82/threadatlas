"""GraphRAG-Bench: its documents to a store, its questions to answers, and its own evaluator's score."""
import functools
import json
import multiprocessing
import tarfile
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from retrieval import open_store, retrieve, tokenizer

COMMIT = "fdbab5959b18c96532580877ffe27d112bccc0ec"


def benchmark(name, folder, root):
    """The questions of one GraphRAG-Bench set, `medical` or `novel`. The benchmark's repository is unpacked in
    `folder`, and each of the set's documents is written to `root` as a text file named for its source."""
    url = f"https://codeload.github.com/GraphRAG-Bench/GraphRAG-Benchmark/tar.gz/{COMMIT}"
    with urllib.request.urlopen(url) as reply, tarfile.open(fileobj=reply, mode="r|gz") as tar:
        tar.extractall(folder)
    data = Path(folder, f"GraphRAG-Benchmark-{COMMIT}", "Datasets")
    corpus = json.loads(Path(data, "Corpus", f"{name}.json").read_bytes())
    for doc in corpus if isinstance(corpus, list) else [corpus]:
        Path(root, f"{doc['corpus_name']}.txt").write_bytes(doc["context"].encode())
    return json.loads(Path(data, "Questions", f"{name}_questions.json").read_bytes())


HEADER = """The records below are dated and name their documents; a "source" is the passage of the
document its facts were read from. When records disagree, the one with the later date is current. If the
question asks for a fact the records do not state, say so. If it asks for advice or a recommendation, give
one, built on what the records say about the person asking: what they own, use and prefer."""


@functools.cache
def opened(out):
    """The store in `out`, and {source_uri: doc_id} for its documents."""
    store = open_store(Path(out, "store"), Path(out, "extracted"))
    return store, {uri: doc_id for doc_id, uri in store["db"].execute("select doc_id, source_uri from document")}


def packet(out, budget, question):
    """The records the reader is shown for a question, from the question's own source alone."""
    store, source = opened(out)
    return retrieve(store, question["question"], {source[f"{question['source']}.txt"]}, budget=budget)[0]


def packets(questions, out, budget=12000):
    """A packet a question, about `budget` tokens each with the header, made in a process a core."""
    size = budget - len(tokenizer().encode(HEADER))
    with ProcessPoolExecutor(mp_context=multiprocessing.get_context("spawn")) as pool:
        return list(pool.map(functools.partial(packet, out, size), questions))
