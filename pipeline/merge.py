"""Step 2: every document's records to one store."""
import collections
import itertools
import json
import math
import re
import sqlite3
import unicodedata
from pathlib import Path

import numpy
import tiktoken

from shared import SMALL, ask, codex, embed, read_records, run_all, sentences, write_records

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
create table parent (parent_id integer primary key, name text, kind text, aliases text, summary text);
create table instance_of (doc_id text, node_id text, parent_id integer, primary key (doc_id, node_id));
create table collection (collection_id integer primary key, name text, abstract text, within integer);
create table document_in (doc_id text, collection_id integer, primary key (doc_id, collection_id));
create table chunk (doc_id text, chunk_id text, unit_id text, start integer, end integer, primary key (doc_id, chunk_id));
create table fact_in_chunk (doc_id text, fact_id text, chunk_id text);
create table vec_header (model text, dimension integer);
create table vec_row (row integer primary key, record text, doc_id text, record_id text);
create virtual table search using fts5(record unindexed, doc_id unindexed, record_id unindexed, text);
create index unit_doc on unit (doc_id);
create index alias_node on alias (doc_id, node_id);
create index fact_subject on fact (doc_id, subject);
create index adjudicated_node on adjudicated_fact (doc_id, node_id);
create index cell_node on cell (doc_id, node_id);
create index abstract_node on abstract (doc_id, node_id);
create index instance_parent on instance_of (parent_id);
create index member_collection on document_in (collection_id);
create index chunk_unit on chunk (doc_id, unit_id);
create index fact_chunk on fact_in_chunk (doc_id, fact_id);
create index chunk_fact on fact_in_chunk (doc_id, chunk_id);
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


def offer(key, entities, apart, graph, floor=0.80, most=5):
    """The parents an entity is judged against, likeliest first, each with its entity that was found: {parent: entity}.
    Those holding an entity of the same name come first, then those holding one at similarity `floor` or more, the
    closer first in each. A parent holding an entity it is `apart` from is left out."""
    near = graph["vectors"][:len(graph["keys"])] @ graph["vectors"][graph["row"][key]]
    named = {row for name in names_of(entities[key]) for row in graph["named"].get(name, ())}
    found = {}
    for row in sorted(named.union(numpy.nonzero(near >= floor)[0]), key=lambda row: (row in named, near[row]), reverse=True):
        other = graph["keys"][row]
        parent = graph["parent"][other]
        if parent and not any(frozenset((key, held)) in apart for held in graph["members"][parent]):
            found.setdefault(parent, other)
        if len(found) == most:
            break
    return found


def called(doc):
    """What a document is called: its title, or what it is and its date when it has none."""
    return doc["title"] or f"{'a conversation' if doc['chat'] else 'an untitled work'} of {(doc['occurred_at'] or 'unknown date')[:10]}"


def side(key, entities, docs, graph, others=5):
    """An entity as the judge sees it: its text, then a line for each of `others` more of its parent's entities, those
    with the most facts first."""
    rest = sorted((k for k in graph["members"].get(graph["parent"].get(key), ()) if k != key),
                  key=lambda k: (-len(entities[k]["facts"]), k))
    lines = [about(entities[key], docs[key[0]])]
    if rest:
        lines.append("also united with it, in other documents (context only):")
    for k in rest[:others]:
        e, doc = entities[k], docs[k[0]]
        lines.append(f"  - {e['name']} ({e['kind']}) in {called(doc)}: {(e['abstract'] or '; '.join(e['facts'][:4]))[:300]}")
    if len(rest) > others:
        lines.append(f"  - and {len(rest) - others} more")
    return "\n".join(lines)


def judge(key, found, entities, docs, graph, model, calls, route=codex):
    """(parent, reason): the one of the parents `offer` found that an entity belongs to, None when it belongs to none
    of them. One call shows the entity and every candidate, each with the names it appears beside."""
    entity, speaker = entities[key], docs[key[0]]["speaker"]
    candidates = []
    for n, other in enumerate(found.values(), 1):
        its, theirs = entities[other], docs[other[0]]["speaker"]
        beside = sorted(its["cast"] & entity["cast"]) + sorted(its["cast"] - entity["cast"])
        source = ("they do not both come from conversations" if None in (speaker, theirs) else
                  "both come from one person's conversations" if speaker == theirs else
                  "they come from two different people's conversations")
        work = {(True, True): "both entities are whole documents", (True, False): "the entity is a whole document",
                (False, True): "the candidate is a whole document",
                (False, False): "neither entity is a whole document"}[entity["whole"], its["whole"]]
        candidates.append(f"Candidate {n}:\n{side(other, entities, docs, graph)}\nAppears beside: {', '.join(beside[:25])}\n"
                          f"Where they come from: {source}.\nWhat they are: {work}.")
    newline = "\n"
    reply = ask(f"""You are deciding which candidate, if any, is the same person, place, thing or concept as an entity. The others are different things with a similar name or description. Each is described only by what its document says. Under a candidate, "also united with it" lists other documents' instances already judged to be the same thing as it; they are context for what the entity is, and the question is not about them. Pick a candidate only when the entity and that candidate themselves are one thing, even under different names, spellings or roles, and even when one document knows it under a name the other never uses. Pick none when they are different things that share a name or a word, when one is a part, a possession, a place or an event of the other, or when nothing in their own descriptions connects them. A work is different from the person, place or thing it is named for or tells about. An entity that is a whole document is a work, whatever its title names, and it is one thing with an entity in another document that speaks of that same work. A shared role, trait or activity does not by itself connect two entities. A disagreement in kind or role is not by itself a reason to pick none; a contradiction in identity is. The reason must speak of the entity and the candidate, not of the instances united with it.

A conversation is one person's own account. When the two entities come from different people's conversations, an entity known only through its relation to its speaker belongs to that speaker's life: pick none unless a name or a fact that does not depend on the speaker identifies one public thing. A given name alone identifies no one. The name of a known company, product, platform, place or published work does identify one public thing, and needs no further fact.

The entity:
{side(key, entities, docs, graph)}
Appears beside: {', '.join(sorted(entity['cast'])[:25])}

{(newline * 2).join(candidates)}

Reply with a JSON object: {{"same": <the number of the candidate that is the same thing as the entity, the first listed if more than one is, or 0 if none is>, "reason": "<one sentence>"}}.""",
                {"type": "object", "required": ["same", "reason"], "properties": {
                    "same": {"type": "integer", "enum": list(range(len(found) + 1))}, "reason": {"type": "string"}}},
                "match", model, "medium", calls, route)
    return [None, *found][reply["same"]], reply["reason"]


def year(date):
    """The year a date opens with, which may be negative. A document with no date comes last."""
    found = re.match(r"-?\d+", date or "")
    return int(found[0]) if found else float("inf")


def ruled_apart(ingested, entities):
    """The pairs of entities of one document that the ingestor's judge called different."""
    called = {}
    for key, entity in entities.items():
        for name in entity["names"]:
            called.setdefault((key[0], name), []).append(key)
    return {frozenset((a, b)) for row in read_records(ingested, "ledger") if row["verdict"] == "different"
            for a in called.get((row["doc_id"], row["a"]), ()) for b in called.get((row["doc_id"], row["b"]), ()) if a != b}


def settle(keys, docs, entities, apart, graph, model, chat_model, calls, route=codex):
    """Put entities that have no parent under one: the one the judge picks, or a new one, which goes by its founder's id.
    They are judged side by side against the parents that stand, a chat's by `chat_model`, and only then join them. Two
    entities that are `apart` never share a parent: a shared name wins it, then the closer one, and the other is judged
    again on the candidates it has left."""
    target, given = {}, {}

    def barred(key, parent):
        return any(frozenset((key, other)) in apart for other in given.get(parent, ()))

    waiting = {key: offer(key, entities, apart, graph) for key in keys}
    while waiting := {key: found for key, found in waiting.items() if found}:
        said = run_all(lambda key: judge(key, waiting[key], entities, docs, graph,
                                         chat_model if docs[key[0]]["chat"] else model, calls, route), waiting)
        matched, again = [], []
        for (key, found), (parent, reason) in zip(waiting.items(), said):
            graph["ledger"].append({"entity": key, "offered": list(found), "parent": parent, "reason": reason})
            if parent:
                other = found[parent]
                matched.append((bool(names_of(entities[key]) & names_of(entities[other])),
                                float(graph["vectors"][graph["row"][key]] @ graph["vectors"][graph["row"][other]]), key, parent))
        for _, _, key, parent in sorted(matched, reverse=True):
            if barred(key, parent):
                again.append(key)
            else:
                target[key] = parent
                given.setdefault(parent, []).append(key)
        waiting = {key: {parent: other for parent, other in waiting[key].items() if not barred(key, parent)} for key in again}
    for key in keys:
        graph["parent"][key] = target.get(key, key)
        graph["members"].setdefault(graph["parent"][key], []).append(key)


def place(docs, entities, apart, model, chat_model, calls, route=codex):
    """The graph, with every entity under a parent. Documents go one at a time, oldest first, and a document's entities
    are settled together."""
    graph = {"vectors": numpy.zeros((len(entities), 384), numpy.float32), "keys": [], "row": {}, "parent": {}, "members": {},
             "named": {}, "ledger": []}
    groups = {}
    for key in entities:
        groups.setdefault(key[0], []).append(key)
    for doc_id in sorted(groups, key=lambda d: (year(docs[d]["occurred_at"]), docs[d]["occurred_at"] or "")):
        for key, vector in zip(groups[doc_id], embed([about(entities[key], docs[doc_id]) for key in groups[doc_id]])):
            row = len(graph["keys"])
            graph["vectors"][row] = vector
            graph["keys"].append(key)
            graph["row"][key] = row
            graph["parent"][key] = None
            for name in names_of(entities[key]):
                graph["named"].setdefault(name, []).append(row)
        settle(groups[doc_id], docs, entities, apart, graph, model, chat_model, calls, route)
    return graph


def other_names(entities, graph, model, calls, route=codex, most=40):
    """{parent: the folded names the model knows it by elsewhere}, asked `most` parents to a call. A parent is shown as its
    entity with the most facts, and one with no name a match may be made on is not asked about."""
    shown = {parent: entities[min(members, key=lambda key: (-len(entities[key]["facts"]), key))]
             for parent, members in graph["members"].items() if any(names_of(entities[key]) for key in members)}
    parents = list(shown)
    jobs = [parents[n:n + most] for n in range(0, len(parents), most)]

    def call(job):
        lines = "\n".join(f"{n}. {e['name']} ({e['kind']}): {(e['abstract'] or '; '.join(e['facts'][:4]))[:300]}"
                          for n, e in enumerate((shown[parent] for parent in job), 1))
        return ask(f"""Below are people, places, things and concepts that a collection of documents speaks of, numbered. For each, list the other names the same one goes by: in other languages, traditions, translations and spellings. List a name only when it is a name of that very one, not of a relative, a part, a namesake or something like it. Leave out an entry when you know of no other name for it.

{lines}

Reply with a JSON object: {{"entries": [{{"entry": <its number>, "names": [<its other names>]}}]}}.""",
                   {"type": "object", "required": ["entries"], "properties": {"entries": {"type": "array", "items": {
                       "type": "object", "required": ["entry", "names"], "properties": {
                           "entry": {"type": "integer", "enum": list(range(1, len(job) + 1))},
                           "names": {"type": "array", "items": {"type": "string"}}}}}}},
                   "names", model, "low", calls, route)["entries"]

    return {job[entry["entry"] - 1]: names_of(entry) for job, entries in zip(jobs, run_all(call, jobs)) for entry in entries}


def join(docs, entities, apart, graph, others_of, model, chat_model, calls, route=codex, most=5):
    """Unite the parents that are one thing, under the one founded first. Two are judged when they share a name, or when
    one holds a name `other_names` gave the other. A parent is judged against up to `most` others, the closer first and a
    call for each, leaving out those its founder was judged against when it was placed. Two parents holding entities that
    are `apart` are never united."""
    parent, members, row = graph["parent"], graph["members"], graph["row"]
    settled = {frozenset((r["entity"], other)) for r in graph["ledger"] if not r["parent"] for other in r["offered"]}
    settled |= {frozenset(parent[key] for key in pair) for pair in apart}
    pairs = set()
    for a in members:
        names = {name for key in members[a] for name in names_of(entities[key])} | others_of.get(a, set())
        others = {parent[graph["keys"][at]] for name in names for at in graph["named"].get(name, ())} - {a}
        near = [(float(graph["vectors"][row[a]] @ graph["vectors"][row[b]]), b) for b in others if frozenset((a, b)) not in settled]
        pairs |= {(closeness, *sorted((a, b), key=row.get)) for closeness, b in sorted(near, reverse=True)[:most]}
    pairs = sorted(pairs, reverse=True)
    said = run_all(lambda pair: judge(pair[2], {pair[1]: pair[1]}, entities, docs, graph,
                                      chat_model if docs[pair[1][0]]["chat"] or docs[pair[2][0]]["chat"] else model, calls, route), pairs)
    for (_, a, b), (same, reason) in zip(pairs, said):
        graph["ledger"].append({"entity": b, "offered": [a], "parent": same, "reason": reason})
        first, second = sorted((parent[a], parent[b]), key=row.get)
        if same and first != second and not any({parent[key] for key in pair} == {first, second} for pair in apart):
            for key in members[second]:
                parent[key] = first
            members[first] += members.pop(second)


def write(keys, docs, entities, model, calls, route=codex, most=20):
    """(page, strays) of a parent, from its entities. The page is its name, one its entities carry, its kind, and a line for
    each entity on its part in its document, those with the most facts first. A stray is an entity the model finds to be
    another thing than the parent, with its reason: {entity: reason}. A parent of one is copied from it. The model is
    shown `most` entities a call, and from the second call on it is told the name and kind the first one gave."""
    keys = sorted(keys, key=lambda key: (-len(entities[key]["facts"]), key))
    e = entities[keys[0]]
    if len(keys) == 1:
        own = e["abstract"] or "; ".join(e["facts"][:12]) or e["name"]
        return {"name": e["name"], "kind": e["kind"], "lines": [(keys[0], f"In {called(docs[keys[0][0]])}: {own}")]}, {}
    page, strays = None, {}
    for part in (keys[n:n + most] for n in range(0, len(keys), most)):
        names = sorted({name for key in part for name in entities[key]["names"] + entities[key]["forms"]})
        instances = "\n\n".join(f"[{n}] {about(entities[key], docs[key[0]])}\ndocument: {called(docs[key[0]])}"
                                for n, key in enumerate(part, 1))
        known = f" Others of its instances gave it the name {page['name']} and the kind {page['kind']}." if page else ""
        reply = ask(f"""A global entity is described by its instances, the entities that documents hold of it. Below are the instances of one global entity, numbered.{known} Give it a name and a kind, and write one line per instance saying what part that instance played in its document. The name must be one the instances actually use (a name or an alias listed below), the one a reader would look for first. The kind is one or two words. Each line says only what that instance's description says, in the third person, naming the document.

The instances were matched one at a time, so some may be here by mistake. The global entity is the one thing that most of them are. List as strays the instances that are something else: another person, place, thing or concept, with a life, a role or features of its own. One thing often goes by different names in different languages and traditions, and documents often disagree about it: neither makes an instance a stray. Someone dead, disguised or changed into another form is still the same one, and an instance that is a whole document is one thing with the work it holds. Some of the instances may together be a second thing, with a name and a story that the rest do not have: those are all strays, even when a document says that the two are one.

{instances}

Reply with a JSON object: {{"name": "<name>", "kind": "<kind>", "lines": [<{len(part)} strings, one per instance, in order>], "strays": [{{"instance": <its number>, "reason": "<one sentence>"}}]}}.""",
                    {"type": "object", "required": ["name", "kind", "lines", "strays"], "properties": {
                        "name": {"type": "string", "enum": names}, "kind": {"type": "string"},
                        "lines": {"type": "array", "items": {"type": "string"}},
                        "strays": {"type": "array", "items": {"type": "object", "required": ["instance", "reason"], "properties": {
                            "instance": {"type": "integer", "enum": list(range(1, len(part) + 1))}, "reason": {"type": "string"}}}}}},
                    "describe", model, "low", calls, route)
        page = page or {"name": reply["name"], "kind": reply["kind"], "lines": []}
        page["lines"] += zip(part, reply["lines"])
        strays |= {part[stray["instance"] - 1]: stray["reason"] for stray in reply["strays"]}
    return page, strays


def describe(docs, entities, apart, graph, model, light, calls, route=codex):
    """Every parent written out: {parent: page}. The strays the writing finds leave their parent, are `apart` from what
    stays in it, and are settled again, one of each parent at a time. The parents that lost or gained an entity are
    written again, until there are no strays."""
    parent, members, pages, waiting = graph["parent"], graph["members"], {}, list(graph["members"])
    while waiting:
        queues, changed = [], {}
        for old, (page, strays) in zip(waiting, run_all(lambda p: write(members[p], docs, entities, model, calls, route), waiting)):
            pages[old] = page
            if strays:
                graph["ledger"] += [{"entity": key, "offered": [old], "parent": None, "reason": reason} for key, reason in strays.items()]
                stay = [key for key in members.pop(old) if key not in strays]
                apart |= {frozenset((key, other)) for key in strays for other in stay}
                del pages[old]
                members[stay[0]] = stay
                parent.update(dict.fromkeys(stay, stay[0]) | dict.fromkeys(strays))
                changed[stay[0]] = True
                queues.append(list(strays))
        for turn in itertools.zip_longest(*queues):
            keys = [key for key in turn if key]
            settle(keys, docs, entities, apart, graph, model, light, calls, route)
            changed |= {parent[key]: True for key in keys}
        waiting = list(changed)
    return pages


def save(db, docs, entities, written):
    """The parents into the store, each with every name of its entities, and each entity's link to its parent. A person
    whose chats were read is a parent too, over the `user` of each of their chats, oldest first."""
    parents = [(p["name"], p["kind"], {name for key, _ in p["lines"] for name in entities[key]["names"] + entities[key]["forms"]},
                p["lines"]) for p in written.values()]
    speakers = {}
    for doc_id, node_id, name in db.execute(
            "select doc_id, node_id, name from node join document using (doc_id) order by occurred_at, doc_id"):
        if docs[doc_id]["chat"] and fold(name) == "user":
            speakers.setdefault(docs[doc_id]["speaker"], []).append(((doc_id, node_id), f"The user in {called(docs[doc_id])}."))
    parents += [("user", "person", {"user"}, lines) for _, lines in sorted(speakers.items())]
    for n, (name, kind, names, lines) in enumerate(parents):
        db.execute("insert into parent values (?, ?, ?, ?, ?)", (n, name, kind, json.dumps(sorted(names), ensure_ascii=False),
                                                                 "\n".join(f"[{node_id}] {line}" for (_, node_id), line in lines)))
        db.executemany("insert into instance_of values (?, ?, ?)", [(*key, n) for key, _ in lines])
    db.commit()


def chunk(db, extracted, size=256, overlap=32):
    """Each unit's text cut into chunks of `size` tokens, each starting `overlap` tokens before the last one ends, and
    each fact linked to the chunks that hold its whole quote. A chunk is stored as its unit and its place in the
    document's text, numbered through the document."""
    texts = {d["doc_id"]: d["text"] for d in read_records(extracted, "document")}
    encoder, number = tiktoken.get_encoding("o200k_base"), collections.Counter()
    for unit in read_records(extracted, "unit"):
        doc_id, start = unit["doc_id"], unit["start"]
        text = texts[doc_id][start:unit["end"]]
        tokens = encoder.encode(text, disallowed_special=())
        at = encoder.decode_with_offsets(tokens)[1] + [len(text)]
        for first in range(0, max(1, len(tokens) - overlap), size - overlap):
            last = min(first + size, len(tokens))
            number[doc_id] += 1
            db.execute("insert into chunk values (?, ?, ?, ?, ?)",
                       (doc_id, str(number[doc_id]), unit["unit_id"], start + at[first], start + at[last]))
    db.execute("insert into fact_in_chunk select doc_id, fact_id, chunk_id from fact join chunk using (doc_id, unit_id) "
               "where start <= quote_start and quote_end <= end")
    db.commit()


def index(db, docs, extracted, path, embedding):
    """What a search reads. By keyword: a row for each fact (its line and its quote), cell, abstract and chunk. By meaning:
    a vector for each fact's line, each chunk, and each sentence of a cell, an abstract or the summary of a parent of two
    entities or more, with the name it is about in front. The vectors go to a `.npy` file beside the store, and `vec_row`
    says which record each is of."""
    texts = {d["doc_id"]: d["text"] for d in read_records(extracted, "document")}
    title = {doc_id: f", {doc['title']}" if doc["title"] else "" for doc_id, doc in docs.items()}
    words, meanings = [], []
    for doc_id, fact_id, subject, predicate, thing, qualifiers, when, direction, quote in db.execute(
            "select fact.doc_id, fact_id, iif(direction = 'mentioned', subject_name, s.name), predicate, ifnull(o.name, object), "
            "qualifiers, occurred_at, direction, quote from fact join node s on (s.doc_id, s.node_id) = (fact.doc_id, subject) "
            "left join node o on object_is_node and (o.doc_id, o.node_id) = (fact.doc_id, object)"):
        said = [subject, predicate.replace("_", " "), thing]
        line = " ".join(said[::-1] if direction == "inverse" else said) + (f" ({qualifiers})" if qualifiers else "")
        line += (f", {when}" if when else "") + title[doc_id]
        words.append(("fact", doc_id, fact_id, f"{line}\n{quote or ''}"))
        meanings.append(("fact", doc_id, fact_id, line))
    for kind, doc_id, record_id, name, text in db.execute(
            "select 'cell', doc_id, node_id || '@' || unit_id, name, text from cell join node using (doc_id, node_id) union all "
            "select 'abstract', doc_id, node_id, name, text from abstract join node using (doc_id, node_id)"):
        words.append((kind, doc_id, record_id, text))
        meanings += [(kind, doc_id, record_id, f"{name}{title[doc_id]}: {text[a:b]}") for a, b in sentences(text)]
    for doc_id, chunk_id, start, end in db.execute("select doc_id, chunk_id, start, end from chunk"):
        words.append(("chunk", doc_id, chunk_id, texts[doc_id][start:end]))
        meanings.append(words[-1])
    for parent_id, name, summary in db.execute(
            "select parent_id, name, summary from parent join instance_of using (parent_id) where name != 'user' "
            "group by parent_id having count(*) > 1"):
        text = re.sub(r"(?m)^\[.*?\] ", "", summary)
        meanings += [("parent", None, str(parent_id), f"{name}: {text[a:b]}") for a, b in sentences(text)]
    db.executemany("insert into search values (?, ?, ?, ?)", words)
    db.executemany("insert into vec_row values (?, ?, ?, ?)", [(n, *row[:3]) for n, row in enumerate(meanings)])
    vectors = embed([row[3] for row in meanings], embedding)
    db.execute("insert into vec_header values (?, ?)", (embedding, vectors.shape[1]))
    numpy.save(Path(path).with_suffix(".npy"), vectors.astype(numpy.float16))
    db.commit()


def weigh(docs, entities, graph):
    """{work: {parent: weight}} for every document but the chats: how much of the work is about each parent, and how rare
    the parent is. An entity counts 1, and 1 more for each fact. A weight is the parent's share of its work's count times
    the root of its rarity, the log of all documents over those that hold it. How related two works are is the sum, over
    the parents they share, of one's weight times the other's."""
    counts = {doc_id: collections.Counter() for doc_id, doc in docs.items() if not doc["chat"]}
    for key, parent in graph["parent"].items():
        if key[0] in counts:
            counts[key[0]][parent] += 1 + len(entities[key]["facts"])
    rarity = {parent: max(0, math.log(len(docs) / (1 + len({doc_id for doc_id, _ in members}))))
              for parent, members in graph["members"].items()}
    return {doc_id: {parent: n / count.total() * math.sqrt(rarity[parent]) for parent, n in count.items()}
            for doc_id, count in counts.items()}


def belongs(works, bodies, weights, docs, entities, abstracts, model, calls, route=codex):
    """(place, reason): where in the list `bodies` the body is that a work belongs to, None when it belongs to none. `works`
    is the work alone, or a whole body when it is bodies that are compared. One call shows every body, each with its
    works and the names it shares."""
    def told(body):
        return (f"Works in it ({len(body)}): {'; '.join(called(docs[work]) for work in body[-30:])}\n"
                f"Its first work: {abstracts.get(body[0], '')}")

    sides = []
    for n, body in enumerate(bodies, 1):
        shared = collections.Counter()
        for a in works:
            for b in body:
                for parent in weights[a]:
                    if parent in weights[b]:
                        shared[parent] += weights[a][parent] * weights[b][parent]
        names = ", ".join(entities[parent]["name"] for parent, weight in shared.most_common(8) if weight) or "(none)"
        sides.append(f"Body {n}:\n{told(body)}\nNames it shares, strongest first: {names}")
    if len(works) == 1:
        what, side = "a work", f"The work:\nTitle: {called(docs[works[0]])}\nAbstract: {abstracts.get(works[0], '')}"
    else:
        what, side = "a group of works", f"The group:\n{told(works)}"
    newline = "\n"
    reply = ask(f"""You are deciding which body of work in a library, if any, {what} belongs to. A body of work is a set of works a reader would shelve together: one series, one author, one literary or historical tradition, or one field of research. Works set in one invented world, or telling one tradition of stories, are one body whoever wrote them and in whatever language or form; a difference of author, language, form or period does not separate them. Its works need not treat the same question; works of one series or one field belong together even when each is about something different. Pick a body when they belong together. Pick none when the only connection is a common word, a common first name, or a broad period or form such as being old or being a novel, or when nothing connects them.

{side}

{(newline * 2).join(sides)}

Reply with a JSON object: {{"body": <the number of the body it belongs to, the one it fits best if more than one, or 0 if none>, "reason": "<one sentence>"}}.""",
                {"type": "object", "required": ["body", "reason"], "properties": {
                    "body": {"type": "integer", "enum": list(range(len(bodies) + 1))}, "reason": {"type": "string"}}},
                "shelve", model, "medium", calls, route)
    return reply["body"] - 1 if reply["body"] else None, reply["reason"]


def shelve(db, docs, entities, graph, model, calls, route=codex, most=5):
    """The bodies of work, each a list of works. The works go one at a time, oldest first, each to a body or to begin its
    own. It is offered the `most` bodies that hold the works closest to it, by two rankings joined as retrieval joins its
    lists: how related they are, and how alike their abstracts. Then each body is offered the `most` related to it most
    closely, and joins the one it belongs with."""
    weights = weigh(docs, entities, graph)
    works = sorted(weights, key=lambda work: (year(docs[work]["occurred_at"]), docs[work]["occurred_at"] or "", work))
    row = {work: i for i, work in enumerate(works)}
    abstracts = dict(db.execute("select doc_id, text from abstract where node_id = substr(doc_id, 1, 8) || ':doc'"))
    vectors = embed([abstracts.get(work) or called(docs[work]) for work in works])
    alike = vectors @ vectors.T
    size = [math.sqrt(sum(weight ** 2 for weight in weights[work].values())) or 1 for work in works]
    related = numpy.array([[sum(weight * weights[b].get(parent, 0) for parent, weight in weights[a].items()) for b in works]
                           for a in works]) / numpy.outer(size, size)
    bodies, body_of = [], {}

    def asked(its, offered):
        place, reason = belongs(its, offered, weights, docs, entities, abstracts, model, calls, route)
        body = None if place is None else offered[place]
        graph["ledger"].append({"works": list(its), "offered": [other[0] for other in offered], "body": body and body[0],
                                "reason": reason})
        return body

    for i, work in enumerate(works):
        value, offered = collections.Counter(), []
        for ranked in (sorted((j for j in range(i) if related[i, j] > 0), key=lambda j: -related[i, j]),
                       sorted(range(i), key=lambda j: -alike[i, j])):
            for rank, j in enumerate(ranked, 1):
                value[j] += 1 / (60 + rank)
        for j, _ in value.most_common():
            if body_of[works[j]] not in offered:
                offered.append(body_of[works[j]])
        body = asked([work], offered[:most]) if offered else None
        if body is None:
            body = []
            bodies.append(body)
        body.append(work)
        body_of[work] = body
    for body in list(bodies):
        near = {other[0]: max(related[row[a], row[b]] for a in body for b in other) for other in bodies if other != body}
        others = sorted((other for other in bodies if near.get(other[0])), key=lambda other: -near[other[0]])[:most]
        home = asked(body, others) if others else None
        if home:
            home += body
            bodies.remove(body)
    return bodies


def catalogue(db, docs, bodies, model, calls, route=codex):
    """The bodies of two works or more into the store as collections, the largest first, each with a name, a description
    and its subgroups, which are collections within it. A work the model leaves out of the subgroups goes in one called
    Other, and a body with only one subgroup is stored without it."""
    abstracts = dict(db.execute("select doc_id, text from abstract where node_id = substr(doc_id, 1, 8) || ':doc'"))
    bodies = sorted((body for body in bodies if len(body) > 1), key=len, reverse=True)

    def one(body):
        listing = "\n\n".join(f"[{n}] {called(docs[work])}\n{abstracts.get(work, '')}" for n, work in enumerate(body, 1))
        about = ask(f"""Below are the works of one body of work in a library. Name it the way a librarian would, and describe it in one sentence broad enough to cover all of them.

{listing}

Reply with a JSON object: {{"name": "<a short name>", "description": "<one sentence>"}}.""",
                    {"type": "object", "required": ["name", "description"], "properties": {
                        "name": {"type": "string"}, "description": {"type": "string"}}}, "catalogue", model, "low", calls, route)
        split = ask(f"""Below are the works of one body of work in a library, numbered. Sort them into subgroups a reader would find useful, by what the works are about. Decide how many subgroups it needs. Each work goes in exactly one subgroup.

{listing}

Reply with a JSON object: {{"subgroups": [{{"name": "<a short name>", "works": [<numbers>]}}]}}.""",
                    {"type": "object", "required": ["subgroups"], "properties": {"subgroups": {"type": "array", "items": {
                        "type": "object", "required": ["name", "works"], "properties": {"name": {"type": "string"}, "works": {
                            "type": "array", "items": {"type": "integer", "enum": list(range(1, len(body) + 1))}}}}}}},
                    "catalogue", model, "low", calls, route)
        subgroups, left = [], list(body)
        for sub in split["subgroups"] + [{"name": "Other", "works": range(1, len(body) + 1)}]:
            its = [body[n - 1] for n in dict.fromkeys(sub["works"]) if body[n - 1] in left]
            left = [work for work in left if work not in its]
            if its:
                subgroups.append((sub["name"], its))
        return about, subgroups

    rows = []
    for body, (about, subgroups) in zip(bodies, run_all(one, bodies)):
        top = len(rows)
        rows.append((about["name"], about["description"], None, body))
        if len(subgroups) > 1:
            rows += [(name, "", top, its) for name, its in subgroups]
    for n, (name, text, within, its) in enumerate(rows):
        db.execute("insert into collection values (?, ?, ?, ?)", (n, name, text, within))
        db.executemany("insert into document_in values (?, ?)", [(work, n) for work in its])
    db.commit()


def merge(extracted, ingested, out, model, light, calls, route=codex, embedding=SMALL):
    """The whole stage: every document's records to one store in the folder `out`, as `threadatlas.sqlite` and
    `threadatlas.npy`, with the judge's verdicts in `verdicts.jsonl`. The model `model` judges and describes the
    parents, and `light` gives their other names and judges what comes from a chat. A search goes by the vectors of the
    model `embedding`. The store is built new each time."""
    path = Path(out, "threadatlas.sqlite")
    path.unlink(missing_ok=True)
    db = load(extracted, ingested, path)
    docs, entities = read(db, ingested)
    apart = ruled_apart(ingested, entities)
    graph = place(docs, entities, apart, model, light, calls, route)
    join(docs, entities, apart, graph, other_names(entities, graph, light, calls, route), model, light, calls, route)
    save(db, docs, entities, describe(docs, entities, apart, graph, model, light, calls, route))
    catalogue(db, docs, shelve(db, docs, entities, graph, model, calls, route), model, calls, route)
    write_records(out, [{"record": "verdict", **row} for row in graph["ledger"]])
    chunk(db, extracted)
    index(db, docs, extracted, path, embedding)
    db.close()
