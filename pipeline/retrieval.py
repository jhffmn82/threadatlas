"""A question to the records that answer it, packed for a reader."""
import json
import re
import sqlite3
from pathlib import Path

import numpy

from shared import embed, read_records


def open_store(folder, extracted):
    """The store in `folder`, with each document's text and each unit's (start, end) from the folder `extracted`.
    `records` is every record that has a vector, in name order, and `record_of_row` gives each vector's place in it."""
    db = sqlite3.connect(Path(folder, "threadatlas.sqlite"))
    rows = db.execute("select record, doc_id, record_id from vec_row order by row").fetchall()
    records = sorted(set(rows))
    place = {record: i for i, record in enumerate(records)}
    return {"db": db, "records": records, "record_of_row": numpy.array([place[row] for row in rows]),
            "vectors": numpy.load(Path(folder, "threadatlas.npy")).astype(numpy.float32),
            "texts": {d["doc_id"]: d["text"] for d in read_records(extracted, "document")},
            "bounds": {u["unit_id"]: (u["start"], u["end"]) for u in read_records(extracted, "unit")}}


def similarity(store, question):
    """Each record's similarity to the question, in the order of `records`: that of its closest vector."""
    score = numpy.full(len(store["records"]), -numpy.inf, numpy.float32)
    numpy.maximum.at(score, store["record_of_row"], store["vectors"] @ embed([question])[0])
    return score


def search(store, question, score, docs, kinds, hits):
    """The question's two ranked lists of at most `hits` records: by similarity, and by keyword, which is BM25 over
    any of its words. `docs` and `kinds` are the documents and the kinds of record to search, or None for all. A
    parent is searched when one of its instances is in `docs`."""
    limits, values, parents = "", [" OR ".join(f'"{word}"' for word in re.findall(r"\w+", question))], set()
    for column, allowed in (("record", kinds), ("doc_id", docs)):
        if allowed is not None:
            limits += f" and {column} in (select value from json_each(?))"
            values.append(json.dumps(sorted(allowed)))
    if docs is not None:
        parents = {str(parent) for parent, in store["db"].execute(
            "select parent_id from instance_of where doc_id in (select value from json_each(?))", values[-1:])}
    inside = numpy.array([(kinds is None or kind in kinds) and (docs is None or doc_id in docs or
                          kind == "parent" and record_id in parents) for kind, doc_id, record_id in store["records"]])
    best = numpy.argsort(-numpy.where(inside, score, -numpy.inf), kind="stable")[:hits]
    return [store["records"][i] for i in best if inside[i]], store["db"].execute(
        f"select record, doc_id, record_id from search where search match ?{limits} "
        "order by bm25(search), record, doc_id, record_id limit ?", (*values, hits)).fetchall()
