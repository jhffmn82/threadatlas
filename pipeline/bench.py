"""GraphRAG-Bench: its documents to a store, its questions to answers, and its own evaluator's score."""
import collections
import functools
import json
import multiprocessing
import os
import sqlite3
import statistics
import subprocess
import sys
import tarfile
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from retrieval import open_store, retrieve, tokenizer
from shared import ask, openai, run_all

COMMIT = "fdbab5959b18c96532580877ffe27d112bccc0ec"
PACKAGES = ["datasets==3.3.2", "langchain==0.3.26", "langchain_core==0.3.69", "langchain_openai==0.3.28",
            "langchain_community==0.3.27", "langchain_ollama==0.3.5", "numpy", "pydantic==2.11.7", "ragas==0.2.15",
            "rouge_score==0.1.2", "json5", "json_repair", "sentence-transformers==6.2.0"]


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


def answers(questions, shown, model, calls, route=functools.partial(openai, tiers=("default",))):
    """The questions as the benchmark's evaluator reads them, each with its packet and the reader's answer."""
    def one(pair):
        question, records = pair
        context = "\n".join(records)
        reply = ask(f"""{HEADER}

Records:
{context}

Question: {question['question']}

Answer from the records. Reply with a JSON object: {{"reasoning": "<brief reasoning from the records>", "answer": "<your answer>"}}.""",
                    {"required": ["answer"]}, "reader", model, None, calls, route)
        return {"id": question["id"], "question": question["question"], "question_type": question["question_type"],
                "source": question["source"], "ground_truth": question["answer"], "evidence": question["evidence"],
                "generated_answer": str(reply["answer"]), "context": records}

    return run_all(one, list(zip(questions, shown)))


def evaluator(folder):
    """The Python that runs the benchmark's evaluator, in an environment of its own in `folder`."""
    python = Path(folder, "env", "bin", "python")
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "virtualenv"], check=True)
    subprocess.run([sys.executable, "-m", "virtualenv", "-q", Path(folder, "env")], check=True)
    subprocess.run([python, "-m", "pip", "install", "-q", *PACKAGES], check=True)
    return python


def score(answered, folder, out, parts=8):
    """{question type: [each question's scores]} from the benchmark's evaluator, unchanged, on `parts` parts of the
    answers at once. A question whose call to the evaluator's model times out has no scores."""
    python, running, types = evaluator(folder), [], collections.defaultdict(list)
    Path(out).mkdir(exist_ok=True)
    for part in range(parts):
        given = Path(out, f"input-{part}.json")
        given.write_text(json.dumps(answered[part::parts], ensure_ascii=False), encoding="utf-8")
        with open(Path(out, f"log-{part}.txt"), "w") as log:
            running.append(subprocess.Popen(
                [python, "-m", "Evaluation.generation_eval", "--mode", "API", "--model", "gpt-4o-mini",
                 "--base_url", "https://api.openai.com/v1", "--embedding_model", "BAAI/bge-large-en-v1.5",
                 "--data_file", given, "--output_file", Path(out, f"scores-{part}.json"), "--detailed_output"],
                cwd=Path(folder, f"GraphRAG-Benchmark-{COMMIT}"), stdout=log, stderr=subprocess.STDOUT,
                env={**os.environ, "LLM_API_KEY": os.environ["OPENAI_API_KEY"]}))
    for part, process in enumerate(running):
        process.wait()
        for kind, its in json.loads(Path(out, f"scores-{part}.json").read_text()).items():
            types[kind] += its["detailed"]
    return types


def board(types):
    """The leaderboard's figures: {question type: {measure: (its mean x 100, how many questions have it)}}, and as
    `average` the plain mean of the types' answer correctness."""
    row = {}
    for kind, its in types.items():
        measures = collections.defaultdict(list)
        for question in its:
            for measure, value in question["metrics"].items():
                if value == value:
                    measures[measure].append(100 * value)
        row[kind] = {measure: (round(statistics.mean(values), 2), len(values)) for measure, values in measures.items()}
    return {**row, "average": round(statistics.mean(row[kind]["answer_correctness"][0] for kind in types), 2)}


PRICES = {("gpt-5.6-luna", "flex"): (0.10, 0.60), ("gpt-5.6-luna", "default"): (0.20, 1.20),
          ("gpt-5.6-terra", "flex"): (1.00, 6.00), ("gpt-5.6-terra", "default"): (2.00, 12.00),
          ("gpt-4o-mini-2024-07-18", "default"): (0.15, 0.60)}      # $ per million tokens in, out


def bill(calls):
    """{stage and model: (calls, tokens in, tokens out, dollars)} of every paid reply."""
    rows = collections.defaultdict(lambda: [0, 0, 0, 0.0])
    for stage, model, tier, tokens_in, tokens_out in sqlite3.connect(calls).execute(
            "select stage, model, tier, tokens_in, tokens_out from paid"):
        price_in, price_out = PRICES[model, tier]
        row = rows[f"{stage}, {model}"]
        for n, more in enumerate((1, tokens_in, tokens_out, (tokens_in * price_in + tokens_out * price_out) / 1e6)):
            row[n] += more
    return dict(rows)
