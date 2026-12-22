"""Step 2: every document's records to one store."""
import json
import sqlite3
from pathlib import Path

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
