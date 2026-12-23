"""GraphRAG-Bench: its documents to a store, its questions to answers, and its own evaluator's score."""
import json
import tarfile
import urllib.request
from pathlib import Path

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
