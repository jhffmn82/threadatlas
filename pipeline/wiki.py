"""A store as a wiki. Each page is made from the store when a reader opens it."""
import argparse
import collections
import functools
import gzip
import json
import math
import os
import re
import sqlite3
import threading
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jinja2

from retrieval import bundle, fuse, open_store, rerank, search, similarity, text_of, walk
from shared import ask, codex

PAGES = Path(__file__).with_name("pages")
TEMPLATES = jinja2.Environment(loader=jinja2.FileSystemLoader(PAGES), autoescape=True, trim_blocks=True, lstrip_blocks=True)
PALETTE = ("#2c5a8c", "#b0532c", "#3f7d5a", "#7b4ea3", "#a8841f", "#2f8a8a", "#a33f62", "#5d6f82")


def rows(wiki, sql, *values):
    """What the store answers. Readers share one connection, so they take turns: at once, they get each other's answers."""
    with wiki["turn"]:
        return wiki["db"].execute(sql, values).fetchall()


def years(date):
    """A date's years as numbers, 1 BC being 0 as the store counts them."""
    return [int(year) for year in re.findall(r"(?:^|/)(-?\d{4})", date or "")]


def when(date):
    """A date as a reader says it: -0749~ is about 750 BC, and 0150/0175 is AD 150 to 175."""
    said = " to ".join(f"{1 - y} BC" if y < 1 else f"AD {y}" if y < 1000 else str(y) for y in years(date))
    if said.count(" BC") == 2:
        said = said.replace(" BC", "", 1)
    if said.startswith("AD "):
        said = said.replace(" to AD ", " to ")
    return ("about " if "~" in (date or "") else "") + said or "undated"


def short(text, most):
    """The text on one line, cut at a word to at most `most` characters."""
    text = " ".join(text.split())
    return text if len(text) <= most else text[:most].rsplit(" ", 1)[0] + " …"


def plain(name):
    """A name in lower case and without accents."""
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()


def slug(name):
    return "-".join(re.findall(r"[a-z0-9]+", plain(name)))[:60]


def open_wiki(folder, extracted, front, sources, title):
    """The store in `folder` ready to be read as pages: its books, units, entities, pages and collections in memory, and
    its facts and texts to be looked up. A page is a parent of the store. `linked` is, for each two pages, the facts that
    name both. `names` is the pages by every name a book gives them, `ideas` by the names without a capital, and `tops`
    the collections inside no other.
    `sources` gives where each file came from, and `front` is what a model wrote for the front page."""
    db = sqlite3.connect(f"file:{Path(folder, 'threadatlas.sqlite').as_posix()}?mode=ro", uri=True, check_same_thread=False)
    db.row_factory = sqlite3.Row
    searcher = ThreadPoolExecutor(1)        # a store answers only in the thread that opened it
    store = searcher.submit(open_store, folder, extracted).result()
    wiki = {"db": db, "turn": threading.Lock(), "title": title, "front": front, "searcher": searcher, "store": store,
            "texts": store["texts"], "bounds": store["bounds"], "books": {}, "units": {}, "nodes": {}, "pages": {}, "collections": {},
            "names": collections.defaultdict(dict), "ideas": collections.defaultdict(dict)}
    for row in sorted(rows(wiki, "select * from document"), key=lambda r: (years(r["occurred_at"]) or [9999], r["title"])):
        wiki["books"][row["doc_id"][:8]] = {
            "key": row["doc_id"][:8], "doc_id": row["doc_id"], "title": row["title"], "author": row["author"],
            "when": when(row["occurred_at"]), "year": (years(row["occurred_at"]) or [None])[0], "units": [],
            "collections": [], "source": sources.get(row["source_uri"]), "href": f"/b/{row['doc_id'][:8]}"}
    for row in rows(wiki, "select * from unit order by doc_id, position"):
        book = wiki["books"][row["doc_id"][:8]]
        unit = {**row, "book": book, "at": len(book["units"]), "href": f"/t/{book['key']}/{row['position']}"}
        wiki["units"][row["unit_id"]] = unit
        book["units"].append(unit)
    held = {(row[0], row[1]): row[2] for row in rows(
        wiki, "select doc_id, subject, count(*) from fact where direction != 'mentioned' and quote is not null group by 1, 2")}
    for row in rows(wiki, "select * from parent"):
        wiki["pages"][row["parent_id"]] = {**row, "aliases": json.loads(row["aliases"]), "members": [], "linked": {}}
    order = {key: i for i, key in enumerate(wiki["books"])}
    for row in sorted(rows(wiki, "select * from node join instance_of using (doc_id, node_id)"),
                      key=lambda r: (order[r["doc_id"][:8]], int(r["node_id"].partition(":n")[2] or -1))):
        node = {**row, "book": wiki["books"][row["doc_id"][:8]], "page": wiki["pages"][row["parent_id"]],
                "facts": held.get((row["doc_id"], row["node_id"]), 0)}
        wiki["nodes"][row["node_id"]] = node
        node["page"]["members"].append(node)
    for page in wiki["pages"].values():
        page["books"] = list({node["book"]["key"]: node["book"] for node in page["members"]}.values())
        page["facts"] = sum(node["facts"] for node in page["members"])
        page["href"] = address(page["members"][0])
        for name in {page["name"], *(node["name"] for node in page["members"])}:
            if re.search(r"[^\W\d_]", name):
                wiki["ideas" if name == name.lower() else "names"][" ".join(re.findall(r"\w+", name.lower()))][page["parent_id"]] = page
    for row in rows(wiki, "select doc_id, fact_id, subject, predicate, object from fact where object_is_node and quote is not null"):
        a, b = wiki["nodes"][row["subject"]]["page"], wiki["nodes"][row["object"]]["page"]
        if a is not b:
            a["linked"].setdefault(b["parent_id"], []).append(row)
            b["linked"].setdefault(a["parent_id"], []).append(row)
    for row in rows(wiki, "select * from collection"):
        key = str(row["collection_id"])
        wiki["collections"][key] = {**row, "key": key, "books": [], "href": f"/c/{key}"}
    for row in rows(wiki, "select * from document_in order by collection_id"):
        book, collection = wiki["books"][row["doc_id"][:8]], wiki["collections"][str(row["collection_id"])]
        collection["books"].append(book)
        book["collections"].append(collection)
    for collection in wiki["collections"].values():
        collection["books"].sort(key=lambda book: order[book["key"]])
        collection["within"] = wiki["collections"].get(str(collection["within"]))
    wiki["tops"] = [collection for collection in wiki["collections"].values() if not collection["within"]]
    if len(wiki["tops"]) == 1:                      # one collection holds every book, so its groups are listed instead
        wiki["tops"] = [collection for collection in wiki["collections"].values() if collection["within"]] or wiki["tops"]
    return wiki


def address(node):
    """Where an entity's page is. Any entity's address opens the page the entity is on, so an address goes on working
    when a store is made again and its pages are joined or split."""
    return f"/e/{node['node_id'].replace(':', '-')}/{slug(node['page']['name'])}"


def named(node, name=None):
    """An entity as a link: to its book's part of its page when the page has several."""
    place = "#" + node["node_id"].replace(":", "-") if len(node["page"]["members"]) > 1 else ""
    return {"text": name or node["name"], "href": address(node) + place}


def worded(wiki, fact, about=None):
    """A fact or a claim as a sentence in parts, each a text with a link when it is an entity's name; the entity `about`
    is not linked. An inverse fact is stored on its object, so it is turned round. A mentioned fact is stored on its
    book, and its subject is only a name. A predicate that ends in its object's words is cut before them."""
    subject = {"text": fact["subject_name"]} if fact["direction"] == "mentioned" else named(wiki["nodes"][fact["subject"]])
    if fact["subject"] == about:
        subject = {"text": subject["text"]}
    thing = named(wiki["nodes"][fact["object"]]) if fact["object_is_node"] else {"text": fact["object"]}
    if fact["direction"] == "inverse":
        subject, thing = thing, subject
    said = fact["predicate"].replace("_", " ")
    if said.lower().endswith(" " + thing["text"].lower()):
        said = said[:-len(thing["text"])].strip()
    if said.endswith("is a") and re.match(r"(?!eu|one\b)[aeio]", thing["text"], re.I):
        said += "n"
    return {"parts": [subject, {"text": said}, thing], "more": fact["qualifiers"]}


def quotation(wiki, fact):
    """A fact's quotation, which opens the text at its place."""
    unit = wiki["units"][fact["unit_id"]]
    return {"text": short(fact["quote"], 280), "unit": short(unit["label"], 90), "book": unit["book"]["title"],
            "href": f"{unit['href']}?fact={fact['fact_id'].partition(':')[2]}#here"}


def in_order(wiki, facts):
    """Facts with a quotation, in the order their books say them."""
    return sorted((fact for fact in facts if fact["quote"]), key=lambda fact: (
        wiki["units"][fact["unit_id"]]["position"], fact["quote_start"], fact["fact_id"]))


def claims(wiki, node):
    """What a book says of an entity, in the order it says it: each a sentence with the quotations behind it. A claim
    the ingestor made has the facts it was made from. The facts no claim was made from follow the same way, those that
    say the same thing as one. A claim that kept the predicate of an inverse fact is turned round as the fact is."""
    of = "where doc_id = ? and {} = ?", node["doc_id"], node["node_id"]
    facts = {fact["fact_id"]: fact for fact in in_order(wiki, rows(
        wiki, "select * from fact " + of[0].format("subject") + " and direction != 'mentioned'", *of[1:]))}
    place, lines, loose = {key: i for i, key in enumerate(facts)}, [], dict(facts)
    for claim in rows(wiki, "select * from adjudicated_fact " + of[0].format("node_id"), *of[1:]):
        behind = [facts[key] for key in sorted(set(json.loads(claim["from_facts"])) & facts.keys(), key=place.get)]
        if behind:
            kept = {fact["direction"] for fact in behind if fact["predicate"] == claim["predicate"]}
            things = [fact["object"] for fact in behind if fact["object_is_node"]
                      and wiki["nodes"][fact["object"]]["name"].lower() == claim["object"].lower()]
            lines.append(({"subject": node["node_id"], "predicate": claim["predicate"], "qualifiers": claim["qualifiers"],
                           "object": things[0] if things else claim["object"], "object_is_node": bool(things),
                           "direction": "inverse" if kept == {"inverse"} else "forward"}, behind))
            for fact in behind:
                loose.pop(fact["fact_id"], None)
    same = collections.defaultdict(list)
    for fact in loose.values():
        same[fact["direction"], fact["predicate"], fact["object"].lower()].append(fact)
    lines += [(facts[0], facts) for facts in same.values()]
    return [{"said": worded(wiki, said, node["node_id"]), "quotes": [quotation(wiki, fact) for fact in behind]}
            for said, behind in sorted(lines, key=lambda line: place[line[1][0]["fact_id"]])]


def coloured(kinds):
    """A colour for each of the commonest kinds, and grey for the rest."""
    return collections.defaultdict(lambda: "#9aa5b1", zip([kind for kind, _ in collections.Counter(kinds).most_common()], PALETTE))


def ring(wiki, around, centre=None, width=720, height=480):
    """A figure of pages on a ring and the links among them, with `centre`'s page in the middle. A line is thicker the
    more facts it stands for, and a circle larger the more books its page is in."""
    spot = {}
    for i, page in enumerate(around):
        angle = 2 * math.pi * i / len(around) - math.pi / 2
        spot[page["parent_id"]] = (width / 2 + (width / 2 - 170) * math.cos(angle), height / 2 + (height / 2 - 50) * math.sin(angle))
    lines = [(*spot[a], *spot[b], len(wiki["pages"][a]["linked"][b])) for a in spot for b in wiki["pages"][a]["linked"]
             if b in spot and a < b]
    if centre:
        lines += [(width / 2, height / 2, *spot[key], len(centre["linked"][key])) for key in spot]
    colours = coloured([page["kind"] for page in around + [centre] * bool(centre)])
    dots = [{"x": x, "y": y, "r": min(5 + 2 * math.sqrt(len(page["books"])), 16), "page": page, "colour": colours[page["kind"]],
             "side": "middle" if abs(x - width / 2) < 40 else "start" if x > width / 2 else "end"}
            for page in around for x, y in [spot[page["parent_id"]]]]
    return {"width": width, "height": height, "dots": dots, "centre": centre, "colours": colours,
            "lines": [(*line[:4], 0.5 + 0.45 * math.log2(line[4])) for line in lines]}


def connections(wiki, page):
    """The pages linked to this one, those with the most facts between them first."""
    linked = sorted(((wiki["pages"][key], facts) for key, facts in page["linked"].items()),
                    key=lambda pair: (-len(pair[1]), pair[0]["name"]))
    return [{"page": other, "facts": len(facts), "books": len({fact["doc_id"] for fact in facts}),
             "how": collections.Counter(fact["predicate"].replace("_", " ") for fact in facts).most_common(4)}
            for other, facts in linked]


def between(wiki, page, other):
    """What the books say that links two pages, a list for each book."""
    found = collections.defaultdict(list)
    for fact in page["linked"][other["parent_id"]]:
        found[fact["doc_id"][:8]] += rows(wiki, "select * from fact where (doc_id, fact_id) = (?, ?)", fact["doc_id"], fact["fact_id"])
    return [{"book": book, "lines": [{"said": worded(wiki, fact), "quotes": [quotation(wiki, fact)]}
                                     for fact in in_order(wiki, found[key])]}
            for key, book in wiki["books"].items() if key in found]


def abstract(wiki, node):
    """What a model wrote to sum up an entity in its book, or a book, or nothing."""
    found = rows(wiki, "select text from abstract where (doc_id, node_id) = (?, ?)", node["doc_id"], node["node_id"])
    return found[0]["text"] if found else ""


def told(wiki, node):
    """An entity in one book: its abstract, its story section by section, and the book's claims about it."""
    whole = node["node_id"].endswith(":doc")        # the book itself, whose sections are on the book's own page
    cells = [] if whole else rows(
        wiki, "select unit_id, text from cell where (doc_id, node_id) = (?, ?)", node["doc_id"], node["node_id"])
    cells = sorted(({"unit": wiki["units"][cell["unit_id"]], "text": cell["text"]} for cell in cells),
                   key=lambda cell: cell["unit"]["position"])
    return {"node": node, "abstract": abstract(wiki, node), "cells": cells, "claims": claims(wiki, node)}


def without_title(line, title):
    """A line of a page's summary without the "In <title>," it opens with, whether the title is whole or its beginning."""
    rest = line[3 + len(os.path.commonprefix([line[3:], title])):]
    return rest[2].upper() + rest[3:] if line.startswith("In ") and rest[:2] in (", ", ": ") else line


def entity_page(wiki, page):
    """A page: what each book says of one entity, and what it is linked to."""
    line = dict(re.findall(r"^\[(\S+)\] (.*)$", page["summary"], re.M))
    lines = [{"node": node, "text": without_title(line.get(node["node_id"], ""), node["book"]["title"])} for node in page["members"]]
    names = collections.Counter(node["name"] for node in page["members"])
    linked = connections(wiki, page)
    figure = ring(wiki, [other["page"] for other in linked[:16]], page)
    return show("entity.html", wiki, page=page, title=page["name"], lines=lines, names=names.most_common(), linked=linked,
                figure=figure, colours=dict(figure["colours"]), told=[told(wiki, node) for node in page["members"]])


def link_page(wiki, page, other):
    """All that links two pages."""
    return show("link.html", wiki, page=page, other=other, title=f"{page['name']} and {other['name']}",
                found=between(wiki, page, other))


def trail(books):
    """The collections that hold any of these books, and the subgroup that holds them all."""
    tops = {c["collection_id"]: c for book in books for c in book["collections"] if not c["within"]}
    inner = {c["collection_id"]: c for book in books for c in book["collections"] if c["within"]}
    return list(tops.values()), list(inner.values()) if len(inner) == 1 else []


def cast(wiki, book):
    """A book's entities, those it says most about first."""
    return sorted((node for node in wiki["nodes"].values() if node["book"] is book and not node["node_id"].endswith(":doc")),
                  key=lambda node: (-node["facts"], node["name"]))


def book_page(wiki, book):
    """A book: its abstract, its sections with a summary of each, its entities, and the books that share the most with it."""
    itself = wiki["nodes"][book["key"] + ":doc"]
    summary = {row["unit_id"]: row["text"] for row in rows(
        wiki, "select unit_id, text from cell where (doc_id, node_id) = (?, ?)", book["doc_id"], itself["node_id"])}
    people, shared = cast(wiki, book), collections.defaultdict(list)
    for node in people:
        for other in node["page"]["books"]:
            if other is not book:
                shared[other["key"]].append(node["page"])
    near = sorted(shared.items(), key=lambda pair: (-len(pair[1]), pair[0]))[:8]
    main = list({node["page"]["parent_id"]: node["page"] for node in people[:18]}.values())
    return show("book.html", wiki, book=book, inside=book, title=book["title"], summary=summary, people=people, itself=itself,
                abstract=abstract(wiki, itself), figure=ring(wiki, main),
                start=next(unit for unit in book["units"] if unit["unit_id"] in summary),
                near=[(wiki["books"][key], len(pages), sorted(pages, key=lambda p: -len(p["books"]))[:8]) for key, pages in near])


def unwrapped(text):
    """The text with a space for each line end that only wraps a paragraph of prose. A line end wraps when the next word
    would not have fitted on the line, and a paragraph is prose when nine in ten of its line ends do. Every character
    keeps its place; an indent after such a line end becomes carriage returns, which are not shown."""
    lengths = sorted(len(line.rstrip()) for line in text.split("\n") if line.strip()) or [0]
    width = max(lengths[len(lengths) * 9 // 10] - 3, 60)
    out = list(text)
    for paragraph in re.finditer(r"(?:[^\n]*\S[^\n]*(?:\n|$))+", text):
        ends = [m.start() for m in re.finditer(r"\n(?=[^\n]*\S)", paragraph[0])]
        wraps = [len(paragraph[0][:end].rpartition("\n")[2].rstrip()) + 1 + len(paragraph[0][end:].split(None, 1)[0]) > width
                 for end in ends]
        if ends and sum(wraps) >= 0.9 * len(ends):
            for end in ends:
                indent = len(re.match(r"\n[^\S\n]*", paragraph[0][end:])[0])
                out[paragraph.start() + end:paragraph.start() + end + indent] = " " + "\r" * (indent - 1)
    return "".join(out)


def marked(text, spans, here):
    """The text cut wherever a quotation begins or ends: (words, the numbers of the quotations over them, whether they are
    in `here`, the span the reader came for)."""
    edges = sorted({0, len(text), *here, *(edge for span in spans for edge in span)})
    over = [[] for _ in edges]
    for n, (start, end) in enumerate(spans, 1):
        for i in range(edges.index(start), edges.index(end)):
            over[i].append(n)
    return [(text[a:b].replace("\r", ""), numbers, bool(here) and here[0] <= a < here[1])
            for a, b, numbers in zip(edges, edges[1:], over)]


def text_page(wiki, unit, asked):
    """A section of a book as the source has it, with every quotation marked, the facts read from it, and the passage the
    reader came for: a fact's quotation, or the span of a search result."""
    start, end = wiki["bounds"][unit["unit_id"]]
    facts = in_order(wiki, rows(wiki, "select * from fact where doc_id = ? and unit_id = ?", unit["doc_id"], unit["unit_id"]))
    came = next((fact for fact in facts if fact["fact_id"].partition(":")[2] == asked.get("fact")), None)
    here = [came["quote_start"], came["quote_end"]] if came else [int(asked[side]) for side in ("from", "to") if side in asked]
    said = {row["node_id"]: row["text"] for row in rows(wiki, "select node_id, text from cell where doc_id = ? and unit_id = ?",
                                                        unit["doc_id"], unit["unit_id"])}
    present = sorted((wiki["nodes"][key] for key in said if not key.endswith(":doc")), key=lambda node: (-node["facts"], node["name"]))
    book = unit["book"]
    return show("text.html", wiki, unit=unit, book=book, inside=book, title=f"{short(unit['label'], 80)}, {book['title']}",
                summary=said.get(book["key"] + ":doc"), present=present, came=came and worded(wiki, came),
                facts=[{"said": worded(wiki, fact), "href": quotation(wiki, fact)["href"]} for fact in facts],
                pieces=marked(unwrapped(wiki["texts"][unit["doc_id"]][start:end]),
                              [(fact["quote_start"] - start, fact["quote_end"] - start) for fact in facts],
                              [min(max(at - start, 0), end - start) for at in here]),
                before=book["units"][unit["at"] - 1] if unit["at"] else None,
                after=book["units"][unit["at"] + 1] if unit["at"] + 1 < len(book["units"]) else None)


def widest(wiki, books):
    """(page, how many of these books it is in, their facts about it) for every page in them, the widest first."""
    keys, found = {book["key"] for book in books}, []
    for page in wiki["pages"].values():
        members = [node for node in page["members"] if node["book"]["key"] in keys]
        if members and not all(node["node_id"].endswith(":doc") for node in members):
            found.append((page, len({node["book"]["key"] for node in members}), sum(node["facts"] for node in members)))
    return sorted(found, key=lambda row: (-row[1], -row[2], row[0]["name"]))


def opening(wiki, book):
    """The first sentence or so of a book's abstract."""
    return short(abstract(wiki, wiki["nodes"][book["key"] + ":doc"]), 260)


def collection_page(wiki, collection):
    """A body of work: its books by subgroup, and the entities that run through them."""
    found = widest(wiki, collection["books"])
    groups = [c for c in wiki["collections"].values() if c["within"] is collection] or [collection]
    return show("collection.html", wiki, collection=collection, inside=collection, title=collection["name"], found=found,
                groups=groups, opening=functools.partial(opening, wiki), figure=ring(wiki, [page for page, _, _ in found[:18]]))


def books_page(wiki):
    alone = [book for book in wiki["books"].values() if not book["collections"]]
    return show("books.html", wiki, title="Books", alone=alone, opening=functools.partial(opening, wiki))


def listed(name):
    """A name as a list sorts it: without case, accents or an article in front."""
    return re.sub(r"^\W*(?:(?:the|a|an) )?\W*", "", plain(name))


def limit(wiki, asked):
    """The book or the collection that the reader's search or list is limited to, and its books; or None and every book."""
    key = asked.get("in")
    if key in wiki["books"]:
        return wiki["books"][key], [wiki["books"][key]]
    inside = wiki["collections"].get(key)
    return inside, inside["books"] if inside else list(wiki["books"].values())


def entities_page(wiki, asked):
    """The entities under one letter or of one kind, in one book, one collection or all; or, when none is asked for, the
    widest."""
    inside, books = limit(wiki, asked)
    found = widest(wiki, books)
    letter = lambda page: listed(page["name"])[:1] if listed(page["name"])[:1].isalpha() else "0"
    letters = sorted(collections.Counter(letter(page) for page, _, _ in found).items())
    kinds = collections.Counter(page["kind"] for page, _, _ in found).most_common(40)
    heading = f"Entities in {inside.get('title') or inside['name']}" if inside else "Entities"
    if "letter" in asked:
        found, heading = [row for row in found if letter(row[0]) == asked["letter"]], f"{heading}: {asked['letter'].upper()}"
    if "kind" in asked:
        found, heading = [row for row in found if row[0]["kind"] == asked["kind"]], f"{heading}: {asked['kind']}"
    whole = bool(asked)
    if whole:
        found.sort(key=lambda row: listed(row[0]["name"]))
    return show("entities.html", wiki, title=heading, inside=inside, letters=letters, kinds=kinds, whole=whole,
                found=found if whole else found[:150])


def pages_named(wiki, question, books, most=6):
    """(page, its first entity in these books, how many of them it is in) for the pages whose name, or whose name in some
    book, is in the question; the longest names first, then the widest. A name without a capital, as "king" or "honor",
    counts only when it is the whole question."""
    keys = {book["key"] for book in books}
    words = re.findall(r"\w+", question.lower())
    asked = {" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, min(i + 7, len(words) + 1))}
    named_so = {name: wiki["names"][name] for name in asked & wiki["names"].keys()}
    named_so[" ".join(words)] = {**wiki["names"].get(" ".join(words), {}), **wiki["ideas"].get(" ".join(words), {})}
    found = {}
    for name in sorted(named_so, key=lambda name: (-len(name.split()), name)):
        held = [(page, [node for node in page["members"] if node["book"]["key"] in keys]) for page in named_so[name].values()]
        for page, nodes in sorted((row for row in held if row[1]), key=lambda row: (-len(row[0]["books"]), row[0]["name"]))[:3]:
            found.setdefault(page["parent_id"], (page, nodes[0], len({node["book"]["key"] for node in nodes})))
    return list(found.values())[:most]


def answer(store, question, docs, most=20):
    """The question's best bundles of records, found as `retrieve` finds them."""
    score = similarity(store, question)
    pool = fuse(store, search(store, question, score, docs, None, 40), score, docs)
    walk(store, pool, score, docs, 1)
    rerank(store, question, pool)
    return [(head, facts, text_of(store, head)) for head, facts in bundle(store, pool)[:most]]


def result(wiki, head, facts, text):
    """A bundle as the reader sees it: what it is about, a model's words about it, the facts and their quotations, or the
    passage itself."""
    kind, doc_id, record_id = head
    node_id, _, unit_id = record_id.partition("@")
    lines = [{"said": worded(wiki, fact), "quotes": [quotation(wiki, fact)] if fact["quote"] else []} for fact in facts]
    out = {"book": wiki["books"][doc_id[:8]], "lines": lines, "node": None, "unit": None, "text": "", "passage": None}
    if kind in ("cell", "abstract"):
        itself = node_id.endswith(":doc")
        out.update(node=None if itself else named(wiki["nodes"][node_id]), unit=wiki["units"].get(unit_id), text=text)
    if kind == "fact":
        out["unit"] = wiki["units"].get(facts[0]["unit_id"])
    if kind == "chunk":
        [row] = rows(wiki, "select * from chunk where (doc_id, chunk_id) = (?, ?)", doc_id, record_id)
        out["unit"] = wiki["units"][row["unit_id"]]
        out["passage"] = {"text": short(text, 700), "href": f"{out['unit']['href']}?from={row['start']}&to={row['end']}#here"}
    return out


def search_page(wiki, asked):
    """A question's results: the pages it names, then what the store holds that answers it, in one book, one collection
    or all."""
    question, (inside, books), found = asked.get("q", ""), limit(wiki, asked), []
    if re.search(r"\w", question):
        docs = {book["doc_id"] for book in books} if inside else None
        found = [result(wiki, *bundled) for bundled in wiki["searcher"].submit(answer, wiki["store"], question, docs).result()]
    return show("search.html", wiki, title=f"Search: {question}" if question else "Search", question=question, inside=inside,
                pages=pages_named(wiki, question, books), found=found)


def timeline(wiki, left=330, width=1080, row=38):
    """The library by date: a row for each collection, and in it a dot for each half century its books begin in, larger
    the more books it stands for."""
    dated = [book["year"] for book in wiki["books"].values() if book["year"] is not None]
    first, last = min(dated), max(dated)
    across = lambda year: left + (width - left - 20) * (year - first) / (last - first)
    out = []
    for n, collection in enumerate(wiki["tops"]):
        spans = collections.defaultdict(list)
        for book in collection["books"]:
            if book["year"] is not None:
                spans[book["year"] // 50].append(book)
        out.append({"collection": collection, "y": 10 + row * (n + 0.5), "dots": [
            (across(sum(book["year"] for book in books) / len(books)), min(4 + 1.5 * math.sqrt(len(books)), 18), books)
            for books in spans.values()]})
    marks = [(across(year), when(f"{year:05}" if year < 0 else f"{year:04}"))
             for year in (n + (n <= 0) for n in range(math.ceil(first / 500) * 500, last + 1, 500))]
    return {"rows": out, "marks": marks, "width": width, "height": 34 + row * len(out), "left": left}


def followed(wiki):
    """One fact from its entity to its source, to show how every page works: the first on the widest page that links two
    pages and names both in its quotation."""
    page = widest(wiki, wiki["books"].values())[0][0]
    for node in page["members"]:
        for fact in in_order(wiki, rows(wiki, "select * from fact where doc_id = ? and subject = ? and object_is_node",
                                        node["doc_id"], node["node_id"])):
            other = wiki["nodes"][fact["object"]]
            if other["page"] is not page and node["name"] in fact["quote"] and other["name"] in fact["quote"]:
                return {"page": page, "node": named(node), "said": worded(wiki, fact), "quote": quotation(wiki, fact), "book": node["book"]}


def write_front(wiki, path, model, effort, calls, route=codex):
    """What a model writes for the front page, kept in the file `path`: an abstract that sums up the collections."""
    newline, inner = "\n", collections.defaultdict(list)
    for collection in wiki["collections"].values():
        if collection["within"]:
            inner[collection["within"]["key"]].append(collection["name"])
    held = lambda c: newline.join(
        f"- {b['title']} | {b['author'] or 'author unknown'} | {b['when']} | {opening(wiki, b)}" for b in c["books"])
    reply = ask(f"""You are writing the abstract at the top of a wiki called {wiki['title']}. The wiki holds {len(wiki['books'])} books in the {len(wiki['tops'])} collections listed below, and the list of collections comes right after your abstract. The reader is curious and may know nothing of the subject.

Sum up the collections in one paragraph of five to seven sentences: what the library as a whole holds, then what each collection brings to it, with every collection covered, in the order listed. Name a few figures, stories or books where that makes a collection clear. Say only what the lists below support. Do not praise the wiki or say how it was made.

Write plainly, in full sentences, in the present tense. No dashes.

{(newline * 2).join(f"COLLECTION: {c['name']}. {c['abstract']}{newline}Its groups: {'; '.join(inner[c['key']]) or 'none'}{newline}Its books, oldest first:{newline}{held(c)}" for c in wiki['tops'])}

Reply with a JSON object: {{"abstract": "<paragraph>"}}.""",
                {"type": "object", "required": ["abstract"], "properties": {"abstract": {"type": "string"}}},
                "front", model, effort, calls, route)
    Path(path).write_text(json.dumps(reply, ensure_ascii=False, indent=1), encoding="utf-8")


def front_page(wiki):
    """The front page: the abstract a model wrote for it, and the rest from the store."""
    tops = [(c, [page for page, _, _ in widest(wiki, c["books"])[:7]]) for c in wiki["tops"]]
    counts = [(len(wiki["books"]), "books", "/books"), (len(wiki["pages"]), "pages", "/entities"),
              (sum(len(page["books"]) > 1 for page in wiki["pages"].values()), "pages that join two books or more", "/entities"),
              (rows(wiki, "select count(*) from fact where quote is not null")[0][0], "facts, each with its quotation", None)]
    return show("front.html", wiki, title=wiki["title"], tops=tops, counts=counts, timeline=timeline(wiki),
                followed=followed(wiki))


def show(template, wiki, **parts):
    return TEMPLATES.get_template(template).render(wiki=wiki, short=short, trail=trail, named=named, **parts)


def respond(wiki, path, asked):
    """The page at an address, or None when there is none."""
    match path.strip("/").split("/"):
        case [""]:
            return front_page(wiki)
        case ["books"]:
            return books_page(wiki)
        case ["entities"]:
            return entities_page(wiki, asked)
        case ["search"]:
            return search_page(wiki, asked)
        case ["c", key] if key in wiki["collections"]:
            return collection_page(wiki, wiki["collections"][key])
        case ["b", key] if key in wiki["books"]:
            return book_page(wiki, wiki["books"][key])
        case ["t", key, position] if key in wiki["books"]:
            for unit in wiki["books"][key]["units"]:
                if str(unit["position"]) == position:
                    return text_page(wiki, unit, asked)
        case ["e", key, *_] if key.replace("-", ":") in wiki["nodes"]:
            page = wiki["nodes"][key.replace("-", ":")]["page"]
            other = wiki["nodes"].get(asked.get("with", "").replace("-", ":"))
            if other and other["page"]["parent_id"] in page["linked"]:
                return link_page(wiki, page, other["page"])
            return entity_page(wiki, page)


def serve(wiki, host, port):
    """Answers readers at `host` and `port` until stopped."""
    class Reader(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            asset = PAGES / url.path.strip("/")
            status, kind = 200, "text/html"
            if asset.parent == PAGES and asset.suffix in (".css", ".js") and asset.exists():
                body, kind = asset.read_text(encoding="utf-8"), {".css": "text/css", ".js": "text/javascript"}[asset.suffix]
            else:
                body = respond(wiki, url.path, dict(urllib.parse.parse_qsl(url.query)))
                if body is None:
                    status, body = 404, show("missing.html", wiki, title="No such page")
            body = body.encode()
            self.send_response(status)
            if "gzip" in self.headers.get("Accept-Encoding", ""):
                body = gzip.compress(body, 5)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ThreadingHTTPServer((host, port), Reader).serve_forever()


if __name__ == "__main__":
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("store", help="the folder of the store")
    command.add_argument("extracted", help="the folder of the documents and units it was made from")
    command.add_argument("front", help="the file of what a model writes for the front page, written when it isn't there")
    command.add_argument("title", help="what the wiki is called")
    command.add_argument("--sources", help="a list of the files, each with where it came from")
    command.add_argument("--host", default="127.0.0.1", help="0.0.0.0 answers other computers too")
    command.add_argument("--port", type=int, default=8800)
    command.add_argument("--model", default="gpt-6.1-terra")
    given = command.parse_args()
    listing = json.loads(Path(given.sources).read_text(encoding="utf-8")) if given.sources else []
    opened = open_wiki(given.store, given.extracted, None, {item["file"]: item["source"] for item in listing}, given.title)
    if not Path(given.front).exists():
        write_front(opened, given.front, given.model, "medium", Path(given.front).with_suffix(".calls.sqlite"))
    opened["front"] = json.loads(Path(given.front).read_text(encoding="utf-8"))
    opened["searcher"].submit(answer, opened["store"], given.title, None)      # loads the models before the first reader asks
    print(f"{given.title} is at http://{given.host}:{given.port}", flush=True)
    serve(opened, given.host, given.port)
