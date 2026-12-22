"""A question to the records that answer it, packed for a reader."""
import collections
import json
import re
import sqlite3
from pathlib import Path

import numpy

from shared import embed, read_records

K = 60            # reciprocal rank fusion's constant
FRONTIER = 20     # records a step of the walk goes on from
STEP = 10         # records a step takes along one kind of link
DISCOUNT = 0.8    # what each step takes a record's similarity down to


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


def links(store, record, docs):
    """The records one step from this one in the graph, a list for each kind of link. A fact belongs to its subject
    and, when its object is an entity, to that one too: it leads to the cell of each in its unit, and to the chunks it
    was read from. A chunk leads to the facts read from it. A cell leads to the cells before and after it and to its
    entity's facts in its unit, and an abstract to its entity's cells and facts, or to all the document's facts when
    the entity is the document. Each of the three also leads to its entity's abstract, and to those of the same entity
    in the other `docs`."""
    kind, doc_id, record_id = record
    ask = lambda sql, *values: store["db"].execute(sql, values).fetchall()
    if kind == "chunk":
        return [ask("select 'fact', doc_id, fact_id from fact_in_chunk where (doc_id, chunk_id) = (?, ?)", *record[1:])]
    node_id, _, unit_id = record_id.partition("@")
    entities = [node_id]
    if kind == "fact":
        [(subject, thing, is_node, unit_id)] = ask(
            "select subject, object, object_is_node, unit_id from fact where (doc_id, fact_id) = (?, ?)", *record[1:])
        entities = [subject, thing] if is_node else [subject]
        cells = [("cell", doc_id, f"{entity}@{unit_id}") for entity in entities]
        found = [[cell for cell in cells if cell in store["place"]],
                 ask("select 'chunk', doc_id, chunk_id from fact_in_chunk where (doc_id, fact_id) = (?, ?)",
                     *record[1:])]
    else:
        cells = ask("select 'cell', cell.doc_id, node_id || '@' || unit_id from cell join unit using (unit_id) "
                    "where (cell.doc_id, node_id) = (?, ?) order by position", doc_id, node_id)
        facts = ask("select 'fact', doc_id, fact_id from fact where doc_id = ?1 and ?3 in ('', unit_id) and (subject = "
                    "?2 or object_is_node and object = ?2 or ?3 = '' and ?2 = (select node_id from node where "
                    "doc_id = ?1 and kind = 'document'))", doc_id, node_id, unit_id)
        at = cells.index(record) if kind == "cell" else 0
        found = [cells[max(at - 1, 0):at + 2] if kind == "cell" else cells, facts]
    for entity in entities:
        others = ask("select b.doc_id, b.node_id from instance_of a join instance_of b using (parent_id) where "
                     "(a.doc_id, a.node_id) = (?, ?) and (b.doc_id, b.node_id) != (a.doc_id, a.node_id)",
                     doc_id, entity)
        found += [[abstract_of(store, doc_id, entity)],
                  [abstract_of(store, *i) for i in others if docs is None or i[0] in docs]]
    return found


def walk(store, pool, score, docs, hops):
    """Adds to `pool` the records within `hops` steps of it. A step goes on from the FRONTIER best records of the last,
    and takes along each kind of link the STEP closest to the question. A record is worth its similarity times
    DISCOUNT for each step, and the records reached are valued by their rank as a third list is."""
    near = lambda record: float(score[store["place"][record]])
    best = lambda worth: sorted(worth, key=lambda record: (-worth[record], record))
    reached, start = {}, best(pool)[:FRONTIER]
    for hop in range(1, hops + 1):
        new = {}
        for record in start:
            for linked in links(store, record, docs):
                for other in best({r: near(r) for r in linked if r not in (None, record)})[:STEP]:
                    if other not in pool and other not in reached:
                        new[other] = near(other) * DISCOUNT ** hop
        reached.update(new)
        start = best(new)[:FRONTIER]
    for rank, record in enumerate(best(reached), 1):
        pool[record] = 1 / (K + rank) + 1e-12 * near(record)
