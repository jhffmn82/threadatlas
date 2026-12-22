"""A question to the records that answer it, packed for a reader."""
import collections
import json
import re
import sqlite3
from pathlib import Path

import numpy

from shared import embed, read_records

K = 60     # reciprocal rank fusion's constant


def open_store(folder, extracted):
    """The store in `folder`, with each document's text and each unit's (start, end) from the folder `extracted`.
    `records` is every record that has a vector, in name order, and `record_of_row` gives each vector's place in it."""
    db = sqlite3.connect(Path(folder, "threadatlas.sqlite"))
    rows = db.execute("select record, doc_id, record_id from vec_row order by row").fetchall()
    records = sorted(set(rows))
    place = {record: i for i, record in enumerate(records)}
    return {"db": db, "records": records, "place": place, "record_of_row": numpy.array([place[row] for row in rows]),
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


def abstract_of(store, doc_id, node_id):
    """An entity's abstract as a record, or its document's when it has none of its own, as in a chat. None when
    neither has one."""
    return store["db"].execute(
        "select 'abstract', doc_id, node_id from abstract where doc_id = :doc and node_id in (:node, (select node_id "
        "from node where doc_id = :doc and kind = 'document' order by rowid desc limit 1)) "
        "order by node_id = :node desc", {"doc": doc_id, "node": node_id}).fetchone()


def fuse(store, lists, score, docs):
    """The records a question starts from, each with its value: 1 / (K + its rank), summed over the lists that hold
    it, with similarity telling equal values apart. A parent is not a record to show, so it brings in the ten closest
    abstracts of its instances in `docs`, at its own value."""
    value = collections.Counter()
    for ranked in lists:
        for rank, record in enumerate(ranked, 1):
            value[record] += 1 / (K + rank)
    near = lambda record: 1e-12 * float(score[store["place"][record]])
    pool = {record: v + near(record) for record, v in value.items() if record[0] != "parent"}
    for parent in sorted((record for record in value if record[0] == "parent"), key=lambda r: (-value[r], r)):
        instances = store["db"].execute("select doc_id, node_id from instance_of where parent_id = ?", parent[2:])
        found = {abstract_of(store, *i) for i in instances if docs is None or i[0] in docs} - {None}
        for record in sorted(found, key=lambda r: (-near(r), r))[:10]:
            pool.setdefault(record, value[parent] + near(record))
    return pool
