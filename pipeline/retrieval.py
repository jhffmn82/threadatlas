"""A question to the records that answer it, packed for a reader."""
import collections
import functools
import json
import os
import re
import sqlite3
from pathlib import Path

import numpy

from shared import embed, read_records

K = 60            # reciprocal rank fusion's constant
FRONTIER = 20     # records a step of the walk goes on from
STEP = 10         # records a step takes along one kind of link
DISCOUNT = 0.8    # what each step takes a record's similarity down to
PASSAGE = 500     # the longest paragraph shown whole with a fact, in characters


def open_store(folder, extracted):
    """The store in `folder`, with each document's text and each unit's (start, end) from the folder `extracted`.
    `records` is every record that has a vector, in name order, and `record_of_row` gives each vector's place in it."""
    db = sqlite3.connect(Path(folder, "threadatlas.sqlite"))
    rows = db.execute("select record, doc_id, record_id from vec_row order by row").fetchall()
    records = sorted(set(rows))
    place = {record: i for i, record in enumerate(records)}
    return {"db": db, "records": records, "place": place, "record_of_row": numpy.array([place[row] for row in rows]),
            "vectors": numpy.load(Path(folder, "threadatlas.npy")).astype(numpy.float32),
            "embedding": db.execute("select model from vec_header").fetchone()[0],
            "texts": {d["doc_id"]: d["text"] for d in read_records(extracted, "document")},
            "bounds": {u["unit_id"]: (u["start"], u["end"]) for u in read_records(extracted, "unit")}}


def similarity(store, question):
    """Each record's similarity to the question, in the order of `records`: that of its closest vector."""
    score = numpy.full(len(store["records"]), -numpy.inf, numpy.float32)
    numpy.maximum.at(score, store["record_of_row"], store["vectors"] @ embed([question], store["embedding"])[0])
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
    was read from. A chunk leads to the facts read from it and to its unit's cells. A cell leads to the cells before
    and after it, and to its entity's facts and all the chunks in its unit. An abstract leads to its entity's cells and
    facts, or to all the document's facts when the entity is the document. Each but a chunk also leads to its entity's
    abstract, and to those of the same entity in the other `docs`."""
    kind, doc_id, record_id = record
    ask = lambda sql, *values: store["db"].execute(sql, values).fetchall()
    if kind == "chunk":
        return [ask("select 'fact', doc_id, fact_id from fact_in_chunk where (doc_id, chunk_id) = (?, ?)", *record[1:]),
                ask("select 'cell', doc_id, node_id || '@' || unit_id from chunk join cell using (doc_id, unit_id) "
                    "where (doc_id, chunk_id) = (?, ?)", *record[1:])]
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
        if kind == "cell":
            found.append(ask("select 'chunk', doc_id, chunk_id from chunk where (doc_id, unit_id) = (?, ?)",
                             doc_id, unit_id))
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


def whole_words(text, start, end):
    """The span with each end moved in to the nearest space, so that no word is split."""
    while 0 < start < end and not re.search(r"\s", text[start - 1:start + 1]):
        start += 1
    while start < end < len(text) and not re.search(r"\s", text[end - 1:end + 1]):
        end -= 1
    return start, end


def read_fact(store, record):
    """A fact's row, with its unit's kind, its line and its passage. Its line says it in words, with its entities'
    names. Its passage is the (document, start, end) of the text it was read from: its whole turn in a chat, else the
    paragraph of its unit that holds its quote, or in a paragraph over PASSAGE characters the quote and half of
    PASSAGE on each side. A fact with no quote has no passage."""
    row = store["db"].execute(
        "select fact.*, unit.kind, s.name subject_is, o.name object_is from fact left join unit using (unit_id) "
        "left join node s on (s.doc_id, s.node_id) = (fact.doc_id, subject) "
        "left join node o on object_is_node and (o.doc_id, o.node_id) = (fact.doc_id, object) "
        "where (fact.doc_id, fact_id) = (?, ?)", record[1:])
    fact = dict(zip([column[0] for column in row.description], row.fetchone()), passage=None)
    subject = fact["subject_name"] if fact["direction"] == "mentioned" else fact["subject_is"]
    said = [subject, fact["predicate"].replace("_", " "), fact["object_is"] or fact["object"]]
    fact["line"] = " ".join(said[::-1] if fact["direction"] == "inverse" else said)
    if fact["qualifiers"]:
        fact["line"] += f" ({fact['qualifiers']})"
    if fact["quote"]:
        text, (first, last) = store["texts"][fact["doc_id"]], store["bounds"][fact["unit_id"]]
        start, end = first, last
        if fact["kind"] not in ("user", "assistant"):
            blank = ("\n\n", "\r\n\r\n")
            start = max(first, *(text.rfind(line, first, fact["quote_start"]) for line in blank))
            end = min([last] + [at for line in blank if (at := text.find(line, fact["quote_end"], last)) != -1])
            if end - start > PASSAGE:
                start, end = whole_words(text, max(first, fact["quote_start"] - PASSAGE // 2),
                                         min(last, fact["quote_end"] + PASSAGE // 2))
        fact["passage"] = (fact["doc_id"], start, end)
    return fact


def text_of(store, record):
    """What a record says: a fact's line and its quote, or the text of a cell, an abstract or a chunk."""
    kind, doc_id, _ = record
    if kind == "fact":
        fact = read_fact(store, record)
        return f"{fact['line']} {fact['quote'] or ''}"
    if kind == "chunk":
        [(start, end)] = store["db"].execute(
            "select start, end from chunk where (doc_id, chunk_id) = (?, ?)", record[1:])
        return store["texts"][doc_id][start:end]
    name = {"cell": "node_id || '@' || unit_id", "abstract": "node_id"}[kind]
    return store["db"].execute(f"select text from {kind} where doc_id = ? and {name} = ?", record[1:]).fetchone()[0]


@functools.cache
def reranker():
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    return TextCrossEncoder("Xenova/ms-marco-MiniLM-L-6-v2", threads=int(os.environ.get("THREADS", 0)) or None)


def rerank(store, question, pool):
    """Revalues `pool` by two rankings of it, joined as `fuse` joins its lists: by the values it has, and by how well
    each record answers the question, which the reranker scores by reading the two together."""
    text = {record: text_of(store, record) for record in pool}
    records = sorted(pool, key=lambda record: len(text[record]))    # texts of like length are scored faster together
    answers = dict(zip(records, reranker().rerank(question, [text[record] for record in records], batch_size=8)))
    value = collections.Counter()
    for worth in (pool, answers):
        for rank, record in enumerate(sorted(pool, key=lambda record: (-worth[record], record)), 1):
            value[record] += 1 / (K + rank)
    pool.update(value)


def bundle(store, pool):
    """The pool as bundles, the best first, each its head record and its facts in source order. A cell heads the
    facts of its entity in its unit. The other facts go by passage, each group under its best fact. An abstract or a
    chunk is a bundle alone. A bundle is worth its best record."""
    groups, bundles = {record: [] for record in pool if record[0] != "fact"}, []
    for record in sorted(record for record in pool if record[0] == "fact"):
        fact = read_fact(store, record)
        cell = ("cell", fact["doc_id"], f"{fact['subject']}@{fact['unit_id']}")
        groups.setdefault(cell if cell in pool else fact["passage"] or record, []).append((record, fact))
    for group, facts in groups.items():
        records = [record for record, _ in facts] + [group] * (group in pool)
        head = group if group in pool else min(records, key=lambda record: (-pool[record], record))
        facts.sort(key=lambda pair: pair[1]["quote_start"] or 0)
        bundles.append((-max(pool[record] for record in records), head, [fact for _, fact in facts]))
    return [(head, facts) for _, head, facts in sorted(bundles, key=lambda b: b[:2])]


def unseen(store, passage, shown):
    """(its words, a number): what is left of a passage without the parts already shown, and the number of the last
    shown passage that holds a part of it. `shown` is each passage shown so far with its number."""
    doc_id, start, end = passage
    held = None
    for (other, first, last), number in shown.items():
        if other == doc_id and first < end and start < last:
            held = number
            if first <= start:
                start = last
            if end <= last:
                end = first
            if end <= start:
                return "", held
    start, end = whole_words(store["texts"][doc_id], start, end)
    return store["texts"][doc_id][start:end].strip(), held


def render(store, head, facts, shown, previous):
    """(text, shown, top): a bundle as the reader sees it, with the passages shown after it and its first line's date,
    document and unit. That line leaves out what the bundle before it, whose own were `previous`, already gave. Then
    come a cell's or an abstract's text, the facts' lines, and the passages they were read from, those that overlap
    joined into one. A passage is numbered, and one shown before is pointed to by its number."""
    kind, doc_id, record_id = head
    one = lambda sql, *values: store["db"].execute(sql, values).fetchone()
    title, uri, date = one("select title, source_uri, occurred_at from document where doc_id = ?", doc_id)
    if title is None or title == Path(uri).stem:
        title = doc_id[:8]
    node_id, _, unit_id = record_id.partition("@")
    dated, spans = None, [fact["passage"] for fact in facts if fact["passage"]]
    if kind == "fact":
        [(dated, unit_id)] = [(fact["occurred_at"], fact["unit_id"]) for fact in facts if fact["fact_id"] == record_id]
    if kind == "chunk":
        unit_id, *span = one("select unit_id, start, end from chunk where (doc_id, chunk_id) = (?, ?)", *head[1:])
        spans = [(doc_id, *span)]
    label, unit_date = one("select label, occurred_at from unit where unit_id = ?", unit_id) or (None, None)
    top = (dated or unit_date or date or "undated", title, "abstract" if kind == "abstract" else label or "record")
    line = [part for part, before in zip(top, previous or (None,) * 3) if part != before]
    if kind in ("cell", "abstract"):
        [name] = one("select name from node where (doc_id, node_id) = (?, ?)", doc_id, node_id)
        line.append(f"{name}: {text_of(store, head)}")
    lines = [" | ".join(line)] + [f"  - {fact['line']}" for fact in facts]
    joined = []
    for _, start, end in spans:
        if joined and start <= joined[-1][1]:
            joined[-1][1] = max(joined[-1][1], end)
        else:
            joined.append([start, end])
    shown, pad = dict(shown), "  " if kind == "chunk" else "    "
    for start, end in joined:
        words, held = unseen(store, (doc_id, start, end), shown)
        if words:
            shown[doc_id, start, end] = len(shown) + 1
            lines.append(f'{pad}source [P{len(shown)}]: "{words}"')
        else:
            lines.append(f"{pad}source: see [P{held}] above")
    return "\n".join(lines), shown, top


@functools.cache
def tokenizer():
    import tiktoken
    return tiktoken.get_encoding("o200k_base")


def pack(store, bundles, budget, items=None):
    """(the bundles as text, their size in tokens): the bundles in their order, each whole, leaving out a chunk
    already shown and one that would go over `budget` tokens, and at most `items` of them."""
    packet, used, shown, previous = [], 0, {}, None
    for head, facts in bundles:
        if len(packet) == items:
            break
        text, after, top = render(store, head, facts, shown, previous)
        if head[0] == "chunk" and after == shown:
            continue
        size = len(tokenizer().encode(text, disallowed_special=()))
        if used + size <= budget:
            packet.append(text)
            used, shown, previous = used + size, after, top
    return packet, used


def retrieve(store, question, docs=None, kinds=None, hits=40, hops=1, reranked=True, budget=12000, items=None):
    """(the packet, its size in tokens, the pool): the bundles that answer the question, best first, as text, and
    every record they were chosen from with its value."""
    score = similarity(store, question)
    pool = fuse(store, search(store, question, score, docs, kinds, hits), score, docs)
    walk(store, pool, score, docs, hops)
    if reranked:
        rerank(store, question, pool)
    return *pack(store, bundle(store, pool), budget, items), pool
