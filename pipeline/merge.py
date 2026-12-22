"""Step 2: every document's records to one store."""
import json
import re
import sqlite3
import unicodedata
from pathlib import Path

import numpy

from shared import read_records

TABLES = """
create table document (doc_id text primary key, title text, author text, occurred_at text, source_uri text);
create table unit (unit_id text primary key, doc_id text, position integer, label text, kind text, occurred_at text);
create table node (doc_id text, node_id text, name text, kind text, primary key (doc_id, node_id));
create table alias (doc_id text, node_id text, alias text);
create table fact (doc_id text, fact_id text, subject text, subject_name text, predicate text, object text,
    object_is_node integer, qualifiers text, unit_id text, quote text, quote_start integer, quote_end integer,
    occurred_at text, direction text, primary key (doc_id, fact_id));
create table adjudicated_fact (doc_id text, node_id text, predicate text, object text, qualifiers text, from_facts text);
create table cell (doc_id text, node_id text, unit_id text, text text);
create table abstract (doc_id text, node_id text, text text);
create index unit_doc on unit (doc_id);
create index alias_node on alias (doc_id, node_id);
create index fact_subject on fact (doc_id, subject);
create index adjudicated_node on adjudicated_fact (doc_id, node_id);
create index cell_node on cell (doc_id, node_id);
create index abstract_node on abstract (doc_id, node_id);
"""


def load(extracted, ingested, path):
    """A new store at `path` with every document's records: the documents and units from the folder `extracted`,
    the rest from `ingested`. A fact whose quote is not its document's text at its offsets stops the load. A chat
    has no title; any other document without one goes by its file's name. A document's own node comes after its
    entities, because retrieval takes the last node of kind `document` for it."""
    rows = {kind: read_records(extracted, kind) for kind in ("document", "unit")}
    rows |= {kind: read_records(ingested, kind) for kind in ("node", "alias", "fact", "adjudicated_fact", "cell", "abstract")}
    chats = {u["doc_id"] for u in rows["unit"] if u["kind"] in ("user", "assistant")}
    for d in rows["document"]:
        d["title"] = None if d["doc_id"] in chats else d["title"] or Path(d["source_uri"]).stem
    texts = {d["doc_id"]: d["text"] for d in rows["document"]}
    for f in rows["fact"]:
        if f["quote"] is not None and texts[f["doc_id"]][f["quote_start"]:f["quote_end"]] != f["quote"]:
            raise ValueError(f"the quote of fact {f['fact_id']} is not its document's text at its offsets")
        f["subject_name"] = f["provenance"]["subject_name"]
    for c in rows["adjudicated_fact"]:
        c["from_facts"] = json.dumps(c["from_facts"])
    rows["node"].sort(key=lambda n: n["node_id"].endswith(":doc"))
    db = sqlite3.connect(path)
    db.executescript(TABLES)
    for table, its in rows.items():
        fields = [f":{column[1]}" for column in db.execute(f"pragma table_info({table})")]
        db.executemany(f"insert into {table} values ({', '.join(fields)})", its)
    db.commit()
    return db


def fold(text):
    """Lowercase words joined by single spaces, accents dropped: the form two names are matched in."""
    letters = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(re.findall(r"\w+", letters.casefold()))


def read(db, ingested):
    """(documents, entities), each a dict by its id: what matching and the judge need of the store. A document's title
    is None when it is only the file's name, and a chat's speaker is the folder it sits in. An entity's id is its
    document's and its node's; its cast is the folded names of the entities it shares a unit with. A chat's user is no
    entity here, nor is a document with no title. A document as an entity has only the facts of its own record, not
    those the ingestor left on it for want of a major entity."""
    chats = {doc_id for doc_id, in db.execute("select doc_id from unit where kind in ('user', 'assistant')")}
    docs = {}
    for doc_id, title, uri, when in db.execute("select doc_id, title, source_uri, occurred_at from document"):
        docs[doc_id] = {"title": None if title is None or Path(uri).name.startswith(title + ".") else title, "occurred_at": when,
                        "chat": doc_id in chats, "speaker": Path(uri).parent.name if doc_id in chats else None}
    nodes = {(n["doc_id"], n["node_id"]): n for n in read_records(ingested, "node")}
    entities = {}
    for (doc_id, node_id), n in nodes.items():
        whole = node_id.endswith(":doc")
        if whole and docs[doc_id]["title"] is None or docs[doc_id]["chat"] and fold(n["name"]) == "user":
            continue
        entities[doc_id, node_id] = {"name": n["name"], "kind": n["kind"], "names": n.get("names", [n["name"]]), "forms": [],
                                     "abstract": None, "facts": [], "cast": set(), "whole": whole}
    for doc_id, node_id, form in db.execute("select doc_id, node_id, alias from alias"):
        if (doc_id, node_id) in entities:
            entities[doc_id, node_id]["forms"].append(form)
    for doc_id, node_id, text in db.execute("select doc_id, node_id, text from abstract"):
        if (doc_id, node_id) in entities:
            entities[doc_id, node_id]["abstract"] = text
    for doc_id, node_id, predicate, obj, is_node, qualifiers, quote in db.execute(
            "select doc_id, subject, predicate, object, object_is_node, qualifiers, quote from fact order by doc_id, fact_id"):
        e = entities.get((doc_id, node_id))
        if e and e["whole"] == (quote is None):
            value = nodes[doc_id, obj]["name"] if is_node else obj
            e["facts"].append(f"{predicate.replace('_', ' ')} {value}" + (f" ({qualifiers})" if qualifiers else ""))
    beside = {}
    for edge in read_records(ingested, "edge"):
        if edge["predicate"] == "appears_in" and (edge["doc_id"], edge["subject"]) in entities:
            for unit in edge["units"]:
                beside.setdefault((edge["doc_id"], unit), []).append(entities[edge["doc_id"], edge["subject"]])
    for (doc_id, _), its in beside.items():
        names = {fold(e["name"]) for e in its}
        for e in its:
            e["cast"] |= names - {fold(e["name"])}
        whole = entities.get((doc_id, f"{doc_id[:8]}:doc"))
        if whole:
            whole["cast"] |= names
    return docs, entities


def about(entity, doc):
    """An entity in words: what similarity compares and the judge reads."""
    lines = [f"name: {entity['name']}", f"kind: {entity['kind']}"]
    forms = [form for form in entity["forms"] if form != entity["name"]]
    if forms:
        lines.append("also called: " + "; ".join(forms[:15]))
    if doc["title"]:
        lines.append(f"document: {doc['title']}")
    if entity["abstract"]:
        lines.append("summary: " + entity["abstract"])
    elif entity["facts"]:
        lines.append("facts: " + "; ".join(entity["facts"][:12]))
    return "\n".join(lines)


def names_of(entity):
    """The folded names a match may be made on: those with a capital letter or a digit, a leading article aside."""
    return {fold(name) for name in entity["names"]
            if any(c.isupper() or c.isdigit() for c in re.sub("^(the|a|an) ", "", name, flags=re.IGNORECASE))}


def offer(entity, vector, graph, floor=0.80, most=5):
    """The parents an entity is judged against, likeliest first, each with its entity that was found: {parent: entity}.
    Those holding an entity of the same name come first, then those holding one at similarity `floor` or more, the
    closer first in each."""
    near = graph["vectors"][:len(graph["keys"])] @ vector
    named = {row for name in names_of(entity) for row in graph["named"].get(name, ())}
    found = {}
    for row in sorted(named.union(numpy.nonzero(near >= floor)[0]), key=lambda row: (row in named, near[row]), reverse=True):
        key = graph["keys"][row]
        found.setdefault(graph["parent"][key], key)
        if len(found) == most:
            break
    return found
