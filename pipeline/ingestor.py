"""Step 1: a document's units to its entities, facts, summaries and claims."""
import re
from collections import Counter

from shared import ask, cut, embed, find, run_all, surface_spans

SKIP_SHAPE = {"type": "object", "required": ["exclude"], "properties": {"exclude": {"type": "array", "items": {
    "type": "object", "required": ["kind", "reason"], "properties": {"kind": {"type": "string"}, "reason": {"type": "string"}}}}}}


def skip(doc, units, model, calls, route):
    """The kinds of unit that are not the work, each with the reason: {kind: reason}. The model names
    them in one call. A document with one unit to read loses its front matter and licence with no
    call, a document of one kind loses nothing, and a chat's turns are never offered."""
    rule = ("front_matter", "license")
    if sum(u["kind"] not in rule for u in units) == 1:
        return {u["kind"]: f"{u['kind'].replace('_', ' ')}: not the work itself" for u in units if u["kind"] in rule}
    kinds = {}
    for u in units:
        if u["kind"] not in ("user", "assistant"):
            text = doc["text"][u["start"]:u["end"]]
            first = " ".join(text.strip().split("\n", 1)[0].split())[:120]
            kinds.setdefault(u["kind"], []).append(
                f"  unit {u['position']} ({u['label'][:40]}, {len(text.split()):,} words): {first}")
    if len(kinds) < 2:
        return {}
    listing = "\n".join(f"KIND {kind}: {len(lines)} unit(s)\n" + "\n".join(lines) + "\n" for kind, lines in kinds.items())
    reply = ask(f"""We are building the record of a work: the entities it is about and the facts it states about them, read from its text one unit at a time. Text that is not the work itself, such as publishing boilerplate, a license, a dedication, a table of contents, a reference list, an index, or an appendix of apparatus, would only pollute that record and should not be read at all.

THE DOCUMENT: {doc['title'] or doc['source_uri']}, by {doc['author'] or 'an unknown author'}; source class {doc['source_class']}; dated {doc['occurred_at'] or 'unknown'}; {len(units)} units in all.

Its units, grouped by the kind the splitter gave them, each with its first line:

{listing}
Which kinds, if any, should be left out entirely? A kind is left out whole, so keep a kind in when any of its units is part of the work (an abstract, or an introduction by the author, for instance). Return JSON {{"exclude": [{{"kind", "reason"}}]}}; an empty list means read everything.""",
                SKIP_SHAPE, "skip", model, "low", calls, route)
    named = {x["kind"].strip().strip("'\"").casefold(): x["reason"] for x in reply["exclude"]}
    return {kind: named[kind.casefold()] for kind in kinds if kind.casefold() in named}


ENTITY_SHAPE = {"type": "object", "required": ["entities"], "properties": {"entities": {"type": "array", "items": {
    "type": "object", "required": ["name", "named", "kind", "surface_forms"], "properties": {
        "name": {"type": "string"}, "named": {"type": "boolean"}, "kind": {"type": "string"},
        "surface_forms": {"type": "array", "items": {"type": "string"}},
        "salience": {"type": ["string", "null"]}}}}}}


def entities(doc, unit, model, calls, route):
    """(kept, dropped): the entities the model names in a unit, in one call. An entity is kept when its
    name or one of its surface forms is found in the unit's text as whole words. An occurrence belongs
    to the first entity listed that has it, and an entity left with none is dropped."""
    text = doc["text"][unit["start"]:unit["end"]]
    reply = ask(f"""TEXT ({unit['label']}):
{text}

Above is one unit of a longer document. Identify the entities it involves: anything that acts, is acted upon, or is discussed in its own right, plus anything named, however briefly mentioned.

Return JSON {{"entities": [{{"name", "named", "kind", "salience", "surface_forms"}}]}} where:
- name: for a named entity, the fullest name the text uses; for an unnamed one, a head word plus a parenthetical anchoring it to a named entity, like "car (Sam's car)"
- named: true if the text gives it a proper name
- kind: one lowercase word for the kind of thing it is
- salience: "major" only if it would appear in a two-sentence summary of this text, else "minor"
- surface_forms: every distinct string the text uses to refer to it, copied exactly, bare pronouns excluded""",
                ENTITY_SHAPE, "entities", model, "low", calls, route)
    kept, dropped, claimed = [], [], set()
    for e in reply["entities"]:
        name = " ".join(e["name"].split())
        if not name or name in {k["name"] for k in kept}:
            continue
        forms, spans, found = [], [], False
        for form in dict.fromkeys(e["surface_forms"] + [name]):
            hits = surface_spans(text, form)
            found = found or bool(hits)
            free = [span for span in hits if span not in claimed and span not in spans]
            if free:
                forms.append(form)
                spans += free
        if spans:
            claimed.update(spans)
            kept.append({"name": name, "named": e["named"], "kind": e["kind"].lower(),
                         "major": (e.get("salience") or "").strip().casefold() == "major", "forms": forms, "mentions": len(spans)})
        else:
            dropped.append({"name": name, "category": "span_claimed" if found else "no_surface_form",
                            "why": "every span already claimed by an earlier entity" if found else "no surface form in unit",
                            "forms": e["surface_forms"][:5]})
    return kept, dropped


FACT_SHAPE = {"type": "object", "required": ["facts"], "properties": {"facts": {"type": "array", "items": {
    "type": "object", "required": ["subject", "predicate", "object", "quote"], "properties": {
        "subject": {"type": "string"}, "predicate": {"type": "string"}, "object": {"type": "string"},
        "qualifiers": {"type": ["string", "null"]}, "quote": {"type": "string"}}}}}}


def norm(s):
    """One space between words, case folded."""
    return " ".join(s.split()).casefold()


def snake(s):
    """A predicate in lowercase_snake_case."""
    return re.sub(r"[\W_]+", "_", s.lower()).strip("_")


def fact_text(f):
    """A fact without its subject: its predicate, object and qualifiers."""
    return f"{f['predicate']} {f['object']}" + (f" [{f['qualifiers']}]" if f["qualifiers"] else "")


def loose_name(name):
    """A name as the model may write it back: case folded, one space between words, a leading article dropped."""
    return re.sub(r"^(the|a|an) ", "", norm(name))


def facts(doc, unit, listed, cap, model, calls, route):
    """(kept, rejected): the facts the model states about a unit's entities, `listed`, in one call per part
    of about `cap` words. A fact is kept when its subject is a listed entity, its object is not its subject,
    its quote is found in the part it was read from, and the unit does not have the fact already."""
    text = doc["text"][unit["start"]:unit["end"]]
    names = [e["name"] for e in listed]
    known = {loose_name(n): n for n in names}
    kept, rejected, seen = [], [], set()
    for first, last in cut(text, cap):
        part = text[first:last]
        reply = ask(f"""TEXT ({unit['label']}):
{part}

Above is part of a longer document; below, the entities of the section it is from. For each entity, give every lasting fact the text states about it: what it is, its attributes, its relationships to the other entities. Leave out passing actions and remarks.

Return JSON {{"facts": [{{"subject", "predicate", "object", "qualifiers", "quote"}}]}} where:
- subject: a name from ENTITIES, exactly as written
- predicate: the relation in snake_case, present tense; is_a for what kind of thing the subject is
- object: another entity's name exactly as written when the fact relates two entities, else a short value
- qualifiers: a short phrase for role, manner or condition, else null
- quote: one continuous passage of the text that states the fact, copied exactly with nothing skipped
- each fact is one attribute or one relationship
- a relationship between a major entity and a minor one is stated once, with the major as subject

ENTITIES: {", ".join(names)}
MAJOR: {", ".join(e["name"] for e in listed if e["major"])}""",
                    FACT_SHAPE, "facts", model, "low", calls, route)
        for f in reply["facts"]:
            written, obj = f["subject"].strip(), f["object"].strip()
            subject = written if written in names else known.get(loose_name(written))
            predicate = snake(f["predicate"]) or "related_to"
            if obj not in names and any(ch.isupper() for ch in obj):
                obj = known.get(loose_name(obj), obj)
            start, end, how = find(part, f["quote"])
            if subject is None:
                why = "unlisted_subject"
            elif norm(obj) == norm(subject):
                why = "self_reference"
            elif start is None:
                why = how
            elif (subject, predicate, norm(obj)) in seen:
                why = "duplicate"
            else:
                seen.add((subject, predicate, norm(obj)))
                at = unit["start"] + first
                kept.append({"fact_id": f"{doc['doc_id'][:8]}:u{unit['position']}:f{len(kept) + 1}", "subject": subject,
                             "predicate": predicate, "object": obj, "object_is_entity": obj in names,
                             "qualifiers": f.get("qualifiers") or None, "unit_id": unit["unit_id"],
                             "quote": part[start:end], "quote_start": at + start, "quote_end": at + end, "matched_by": how})
                continue
            rejected.append({"subject": written, "predicate": predicate, "object": obj, "quote": f["quote"][:160], "category": why})
    return kept, rejected


CELL_SHAPE = {"type": "object", "required": ["summary", "cells"], "properties": {
    "summary": {"type": "string"},
    "cells": {"type": "array", "items": {"type": "object", "required": ["entity", "text"], "properties": {
        "entity": {"type": "string"}, "text": {"type": "string"}}}}}}


def cells(doc, unit, listed, model, calls, route):
    """(summary, cells): a unit in a few sentences, and a short passage on each of its major entities, in
    one call. A cell is kept when its entity is one of the unit's majors and it has text."""
    majors = [e["name"] for e in listed if e["major"]]
    known = {loose_name(e["name"]): e["name"] for e in listed}
    reply = ask(f"""TEXT ({unit['label']}):
{doc['text'][unit['start']:unit['end']]}

Above is one unit of a longer document. Write:
1. "summary": the unit in 3-5 concrete sentences, naming who and what it concerns.
2. "cells": for each entity below, 1-3 sentences in third person on what it does, what happens to it, or what is learned about it in this unit, written so it can be appended to that entity's running record.
Use only what the text says. Use no name that does not appear in the text.

Return JSON {{"summary": "...", "cells": [{{"entity", "text"}}]}}

ENTITIES: {", ".join(majors)}""",
                CELL_SHAPE, "cells", model, "low", calls, route)
    kept = []
    for c in reply["cells"]:
        written = c["entity"].strip()
        entity = written if written in majors else known.get(loose_name(written))
        if entity in majors and c["text"].strip():
            kept.append({"entity": entity, "text": " ".join(c["text"].split())})
    return " ".join(reply["summary"].split()), kept


SESSION_SHAPE = {"type": "object", "required": ["summary", "facts"],
                 "properties": {"summary": {"type": "string"}, "facts": {"type": "array"}}}


def name_words(name):
    """The words of a name longer than three letters, case folded, punctuation stripped."""
    words = ("".join(ch for ch in token if ch.isalpha()) for token in name.replace("_", " ").casefold().split())
    return {word for word in words if len(word) > 3}


def session(doc, units, cap, model, calls, route):
    """(kept, rejected, summary): a chat's facts, read in one call per stretch of whole turns of at most
    `cap` characters, and the stretches' summaries joined. A fact is kept when its turn exists, its subject
    is the user or is named in that turn, its object is not its subject, its quote is found in that turn and
    the turn does not have the fact already. A `stated` fact whose quote is another fact's is left out."""
    turns = {int(u["label"].split(" ")[3]): u for u in units}
    stretches, size = [], 0
    for u in units:
        if not stretches or size + u["end"] - u["start"] > cap:
            stretches.append([])
            size = 0
        stretches[-1].append(u)
        size += u["end"] - u["start"]
    found, rejected, summaries, seen, count = [], [], [], set(), {}
    for stretch in stretches:
        reply = ask(f"""TEXT (a conversation between a user and an assistant; each turn opens with its SESSION ... TURN n line):
{"".join(doc["text"][u["start"]:u["end"]] for u in stretch)}

Above is one conversation, or a stretch of one. The record is the user's memory. Record two kinds of fact, and nothing else:
- From the user's turns: what the user says about themselves, the people and things in their life, and their plans, preferences and decisions. Also, for every sentence in which the user states such a detail, one more fact with subject user, predicate stated, and the whole sentence as both its object and its quote. A question or request to the assistant is not a detail, though a detail stated inside one is.
- From the assistant's turns: each specific name, number, amount, ratio, step or option the assistant gives this user, with the thing it is about as the subject. No descriptions, definitions or general remarks.

Return JSON {{"summary": "...", "facts": [{{"turn", "subject", "predicate", "object", "qualifiers", "quote"}}]}} where:
- summary: the conversation in 3-5 sentences, naming what the user said about themselves
- turn: the number in the TURN line of the turn the fact comes from
- subject: user for what the user says of themselves; otherwise the thing the fact is about, named as that turn names it
- predicate: the relation in snake_case, present tense
- object: a short value, or the name of another subject
- qualifiers: a short phrase for role, manner or condition, else null
- quote: one continuous passage of that turn that states the fact, copied exactly with nothing skipped
- each fact other than a stated fact is one attribute or one relationship""",
                    SESSION_SHAPE, "session", model, "medium", calls, route)
        summaries.append(" ".join(reply["summary"].split()))
        for item in reply["facts"]:
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("subject", "predicate", "object", "quote")):
                continue
            unit = turns.get(item["turn"]) if isinstance(item.get("turn"), int) else None
            written, obj = item["subject"].strip(), item["object"].strip()
            subject = "user" if written.casefold() == "user" else written
            predicate = snake(item["predicate"]) or "related_to"
            rejection = {"subject": written, "predicate": predicate, "object": obj, "quote": item["quote"][:160]}
            if unit is None:
                rejected.append({"unit_id": stretch[0]["unit_id"], **rejection, "category": "not_found"})
                continue
            text = doc["text"][unit["start"]:unit["end"]]
            start, end, how = find(text, item["quote"])
            if subject != "user" and subject.casefold() not in text.casefold() and not name_words(subject) & name_words(text):
                why = "unlisted_subject"
            elif norm(obj) == norm(subject):
                why = "self_reference"
            elif start is None:
                why = how
            elif (unit["unit_id"], subject, predicate, norm(obj)) in seen:
                why = "duplicate"
            else:
                seen.add((unit["unit_id"], subject, predicate, norm(obj)))
                count[unit["unit_id"]] = count.get(unit["unit_id"], 0) + 1
                qualifiers = item.get("qualifiers")
                found.append({"fact_id": f"{doc['doc_id'][:8]}:u{unit['position']}:f{count[unit['unit_id']]}", "subject": subject,
                             "predicate": predicate, "object": obj, "object_is_entity": False,
                             "qualifiers": " ".join(qualifiers.split()) or None if isinstance(qualifiers, str) else None,
                             "unit_id": unit["unit_id"], "quote": text[start:end], "quote_start": unit["start"] + start,
                             "quote_end": unit["start"] + end, "matched_by": how})
                continue
            rejected.append({"unit_id": unit["unit_id"], **rejection, "category": why})
    subjects = {f["subject"] for f in found}
    others = {(f["quote_start"], f["quote_end"]) for f in found if f["predicate"] != "stated"}
    kept = []
    for f in found:
        if f["predicate"] == "stated" and (f["quote_start"], f["quote_end"]) in others:
            rejected.append({"unit_id": f["unit_id"], "subject": f["subject"], "predicate": "stated", "object": f["object"],
                             "quote": f["quote"][:160], "category": "duplicate"})
        else:
            kept.append({**f, "object_is_entity": f["object"] in subjects})
    return kept, rejected, " ".join(summaries) or None


SALIENCE_SHAPE = {"type": "object", "required": ["entities"], "properties": {"entities": {"type": "array"}}}


def salience(facts, summary, model, calls, route):
    """{name: {"kind", "major"}} for every subject of a chat's facts. One call gives each a kind and marks it
    major or minor, with the chat's summary and every fact about it in view. The user is a major person, an
    entity the reply leaves out is minor with no kind, and the kind `thing` is no kind. A chat whose facts
    are all the user's gets no call."""
    about = {}
    for f in facts:
        about.setdefault(f["subject"], []).append(f)
    listing = []
    for name, its in about.items():
        if name != "user":
            listing.append(name)
            listing += [f"  - {fact_text(f)} (\"{' '.join(f['quote'].split())}\")" for f in its]
    marks = {}
    if listing:
        newline = "\n"
        reply = ask(f"""Below is one conversation between a user and an assistant, as its summary and the facts read from it, grouped under the entity each fact is about. The record is the user's memory.

For each entity, give its kind and its salience:
- kind: one lowercase word for the kind of thing it is; never thing
- salience: "major" for something worth finding again in a later conversation: a named person, place, organisation, store, product, work, event or project, or a specific thing the user owns, plans, attends or returns to; "minor" for the scaffolding of this one conversation: a category, a section of the assistant's answer, one option among several, a step in a list, an abstract topic. When in doubt, minor.

Return JSON {{"entities": [{{"name", "kind", "salience"}}]}}, one for each entity below, its name exactly as written.

SUMMARY: {summary or "(none)"}

ENTITIES:
{newline.join(listing)}""",
                    SALIENCE_SHAPE, "salience", model, "low", calls, route)
        for item in reply["entities"]:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                marks.setdefault(norm(item["name"]), item)
    out = {}
    for name in about:
        item = marks.get(norm(name), {})
        kind = str(item.get("kind") or "").strip().casefold()
        out[name] = {"kind": "person", "major": True} if name == "user" else {
            "kind": None if kind in ("", "thing") else kind, "major": str(item.get("salience") or "").strip().casefold() == "major"}
    return out


def joined(groups):
    """One entity for each group of unit entities, numbered in order. Its name is the most used of its named
    members' names, the longest on a tie; it is major when any member is."""
    entities = []
    for index, members in enumerate(groups):
        names = Counter(l["name"] for l in ([l for l in members if l["named"]] or members))
        kinds = Counter(l["kind"] for l in members)
        first_unit_of = {}
        for l in members:
            for form in l["forms"]:
                first_unit_of.setdefault(form, l["unit_id"])
        entities.append({"index": index, "name": max(names, key=lambda n: (names[n], len(n))),
                         "kinds": sorted(kinds, key=lambda k: (-kinds[k], k)), "named": any(l["named"] for l in members),
                         "major": any(l["major"] for l in members), "names": sorted({l["name"] for l in members}),
                         "unit_ids": list(dict.fromkeys(l["unit_id"] for l in members)),
                         "first_unit_of": first_unit_of, "members": [(l["ui"], l["name"]) for l in members]})
    return entities


def chat_entities(units, facts, marks):
    """(read, entities, ledger): a chat's turns, each with its entities and its facts, and the chat's entities.
    A turn's entities are the subjects of its facts, each with the kind and the mark `salience` gave it. The
    same name in two turns, whatever its case and spacing, is one entity, with no judge, and the ledger has a
    row for each such join. A chat's entity has no abstract."""
    read, groups, ledger = [], {}, []
    for unit in units:
        stated = [f for f in facts if f["unit_id"] == unit["unit_id"]]
        listed = [{"name": name, "named": True, **marks[name], "forms": [name]} for name in dict.fromkeys(f["subject"] for f in stated)]
        read.append((unit, listed, stated))
        for e in listed:
            group = groups.setdefault(norm(e["name"]), [])
            if group:
                ledger.append({"a": group[0]["name"], "a_unit": group[0]["ui"], "b": e["name"], "b_unit": unit["position"],
                               "verdict": "same", "how": "same_name", "evidence": f"both named {e['name']!r} by one reading"})
            group.append({**e, "ui": unit["position"], "unit_id": unit["unit_id"]})
    return read, [{**e, "kind": e["kinds"][0], "abstract": None} for e in joined(groups.values())], ledger


JUDGE_SHAPE = {"type": "object", "required": ["verdicts"], "properties": {"verdicts": {"type": "array", "items": {
    "type": "object", "required": ["pair", "verdict"], "properties": {
        "pair": {"type": ["integer", "string"]}, "verdict": {"type": "string", "enum": ["same", "different"]},
        "reason": {"type": "string"}}}}}}
ROUTES = ["shared_name", "shared_word"]


def alike(a, b):
    """The name of one unit entity is the other's name or one of its surface forms."""
    return a["name"].casefold() in b["surfaces"] or b["name"].casefold() in a["surfaces"]


def anchored(x, y):
    """x is an unnamed thing anchored to y by its parenthetical, as "car (Sam's car)" is to "Sam": the
    two are not offered as one thing."""
    name = x["name"]
    if not y["named"] or not name.endswith(")") or "(" not in name:
        return False
    head, inner = name[:-1].rsplit("(", 1)
    return norm(y["name"]) in inner.casefold() and not name_words(head) & name_words(y["name"]) and not alike(x, y)


def dossier(members):
    """What a group of unit entities is, for the judge."""
    return "\n".join([
        f"names: {', '.join(sorted({l['name'] for l in members}))}",
        f"forms: {', '.join(sorted({s for l in members for s in l['surfaces']})[:12])}",
        f"kinds: {', '.join(sorted({l['kind'] for l in members}))}",
        f"is: {', '.join(sorted({x for l in members for x in l['is_a']})[:6]) or '(nothing stated)'}",
        f"facts: {'; '.join(sorted({x for l in members for x in l['facts']})[:10]) or '(none)'}",
        f"relations: {'; '.join(sorted({x for l in members for x in l['relations']})[:10]) or '(none)'}",
        f"with: {', '.join(sorted({n for l in members for n in l['with']})[:10]) or '(nothing)'}",
        f"units: {', '.join(str(u) for u in sorted({l['ui'] for l in members}))}"])


def reconcile(read, similar_enough, max_tries, pairs_per_call, model, calls, route):
    """(entities, ledger, candidates): a document's entities, joined from its units' entities. `read` is
    each unit with the entities and the facts read from it. Named entities with one name and one kind
    are joined with no judge. After that a pair is offered to the judge when one side is major and the
    name of one is the other's name or surface form, or the two names share a word and their embeddings
    are `similar_enough`. What an entity is said to be never offers a pair. Pairs go strongest first,
    each group in one pair a round, `pairs_per_call` to a call, and a unit entity in at most `max_tries`
    of them. `same` joins two groups; any other answer keeps them apart for good. Two groups that hold
    entities of one unit are never joined. The ledger has a row for each decision, the candidates a row
    for each pair offered."""
    locals_ = []
    for unit, listed, stated in read:
        for e in listed:
            its = [f for f in stated if f["subject"] == e["name"]]
            locals_.append({"id": len(locals_), "ui": unit["position"], "unit_id": unit["unit_id"], "name": e["name"],
                            "kind": e["kind"], "named": e["named"], "major": e["major"],
                            "forms": list(dict.fromkeys(e["forms"] + [e["name"]])),
                            "surfaces": {s.casefold() for s in e["forms"] + [e["name"]]},
                            "is_a": [f["object"] for f in its if f["predicate"] == "is_a"],
                            "facts": [fact_text(f) for f in its],
                            "relations": [f"{f['predicate']} {f['object']}" for f in its if f["object_is_entity"]],
                            "with": {x["name"] for x in listed} - {e["name"]}})
    vectors = embed([f"{l['name']} ({l['kind']}): " + "; ".join(l["facts"][:10]) for l in locals_])
    sims = vectors @ vectors.T
    parent = list(range(len(locals_)))
    ledger, candidates, ruled_apart = [], [], set()

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def groups():
        out = {}
        for l in locals_:
            out.setdefault(root(l["id"]), []).append(l)
        return out

    def row(a, b, verdict, how, evidence):
        ledger.append({"a": locals_[a]["name"], "a_unit": locals_[a]["ui"], "b": locals_[b]["name"], "b_unit": locals_[b]["ui"],
                       "verdict": verdict, "how": how, "evidence": evidence})

    first_named = {}
    for l in locals_:
        if l["named"]:
            first = first_named.setdefault((norm(l["name"]), l["kind"]), l)
            if first is l:
                continue
            if first["is_a"] and l["is_a"] and not set(first["is_a"]) & set(l["is_a"]):
                row(first["id"], l["id"], "unsure", "same_name_conflicting_is_a",
                    f"both named {l['name']!r} but {first['is_a'][:2]} against {l['is_a'][:2]}: the judge decides")
            else:
                parent[root(l["id"])] = root(first["id"])
                row(first["id"], l["id"], "same", "same_name", f"both named {l['name']!r}, both {l['kind']}")

    tried, rounds = [0] * len(locals_), 0
    while True:
        rounds += 1
        members, scored = groups(), []
        for a in locals_:
            if tried[a["id"]] >= max_tries:
                continue
            for b in locals_[:a["id"]]:
                ra, rb = root(a["id"]), root(b["id"])
                if tried[b["id"]] >= max_tries or ra == rb or not (a["major"] or b["major"]):
                    continue
                if alike(a, b):
                    reason, cosine = "shared_name", 1.0
                elif name_words(a["name"]) & name_words(b["name"]):
                    reason, cosine = "shared_word", float(sims[a["id"], b["id"]])
                else:
                    continue
                if cosine < similar_enough or anchored(a, b) or anchored(b, a):
                    continue
                # never offered: two groups that hold entities of one unit, or a pair the judge kept apart
                if {x["ui"] for x in members[ra]} & {y["ui"] for y in members[rb]} or any(
                        frozenset((x["id"], y["id"])) in ruled_apart for x in members[ra] for y in members[rb]):
                    continue
                scored.append((ROUTES.index(reason), cosine, b["id"], a["id"], reason))
        taken, queue = set(), []
        for _, cosine, i, j, reason in sorted(scored, key=lambda s: (s[0], -s[1])):
            ra, rb = root(i), root(j)
            if ra not in taken and rb not in taken:
                taken.update((ra, rb))
                queue.append((ra, rb))
                tried[i] += 1
                tried[j] += 1
                candidates.append({"a": locals_[i]["name"], "a_unit": locals_[i]["ui"], "b": locals_[j]["name"], "b_unit": locals_[j]["ui"],
                                   "round": rounds, "reason": reason, "cosine": round(cosine, 3)})
        if not queue:
            break
        for k in range(0, len(queue), pairs_per_call):
            batch = queue[k:k + pairs_per_call]
            number = {r: n for n, r in enumerate(sorted({r for pair in batch for r in pair}), 1)}
            newline = "\n"
            reply = ask(f"""Below are numbered dossiers of entities read from different units of one document, then PAIRS of them. For each pair, decide whether the two are the same individual thing. Weigh what each is called, what it is said to be, its facts and, above all, who and what it relates to. Kinds are per-unit guesses and often differ for the same thing.

Return JSON {{"verdicts": [{{"pair": n, "verdict": "same" | "different", "reason": "one sentence"}}]}}

DOSSIERS
{(newline * 2).join(f"[{n}]{newline}{dossier(members[r])}" for r, n in number.items())}

PAIRS
{newline.join(f"PAIR {n}: [{number[a]}] and [{number[b]}]" for n, (a, b) in enumerate(batch, 1))}""",
                        JUDGE_SHAPE, "judge", model, "medium", calls, route)
            verdicts = {}
            for v in reply["verdicts"]:
                n = int(v["pair"]) if str(v["pair"]).strip().isdigit() else 0
                if 1 <= n <= len(batch):
                    verdicts[n - 1] = (v["verdict"], v.get("reason", ""))
            for n, (a, b) in enumerate(batch):
                verdict, reason = verdicts.get(n, ("unsure", "no verdict returned"))
                if verdict == "same":
                    parent[b] = a
                else:
                    ruled_apart.add(frozenset((a, b)))
                row(a, b, verdict, "judged", reason)

    return joined(groups().values()), ledger, candidates


ABSTRACT_SHAPE = {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}}
ENTITY_ABSTRACT_SHAPE = {"type": "object", "required": ["summary", "kind"], "properties": {
    "summary": {"type": "string"}, "kind": {"type": "string"}}}


def abstracts(read, told, entities, cap, model, calls, route):
    """(abstract, entities): the document's abstract, and its entities, each with one kind, its cells and
    its abstract. `read` is each unit with its entities and facts, `told` each unit with its summary and
    cells. The document's abstract is one call over the units' summaries, or the summary itself when
    there is one. An entity's records are its distinct facts and its cells; a major with none becomes
    minor. A major with more than two records gets its abstract and its kind from one call; with two or
    fewer, the records are its abstract. In a document of one unit a major's cells are its abstract,
    with no call. With no call, an entity's kind is its units' most common one."""
    newline = "\n"
    summaries = [f"[{unit['label']}] {summary}" for unit, summary, _ in told if summary]
    if len(summaries) > 1:
        reply = ask(f"""Below are the records of one document, in reading order. Write one summary of the whole in at most {cap} words: what it is, who and what matter most, and how it unfolds from beginning to end. Ground every statement only in these records; use no outside knowledge and no name that does not appear below.

Return JSON {{"summary": "..."}}

RECORDS:
{newline.join(summaries)}""",
                    ABSTRACT_SHAPE, "fold", model, "low", calls, route)
        abstract = " ".join(reply["summary"].split()) or None
    else:
        abstract = next((summary for _, summary, _ in told if summary), None)

    index_of = {tuple(member): e["index"] for e in entities for member in e["members"]}
    facts_of, cells_of = {}, {}
    for unit, _, stated in read:
        for f in stated:
            facts_of.setdefault(index_of[(unit["position"], f["subject"])], []).append(fact_text(f))
    for unit, _, cells in told:
        for c in cells:
            cells_of.setdefault(index_of[(unit["position"], c["entity"])], []).append((unit["label"], c["text"]))

    def one(e):
        """(abstract, kind) of a major entity; the kind None when no call is made."""
        facts, cells = list(dict.fromkeys(facts_of.get(e["index"], []))), cells_of.get(e["index"], [])
        if len(read) == 1:
            return " ".join(text for _, text in cells) or (" ".join(facts) if len(facts) <= 2 else None), None
        if len(facts) + len(cells) <= 2:
            return " ".join(facts + [text for _, text in cells]), None
        reply = ask(f"""Below are the records of one entity, {e['name']}, in reading order. Reading the units one at a time, we called it {', '.join(e['kinds'])}.

Write one summary of the whole in at most {cap} words: what it is, what matters most about it, and how it unfolds from beginning to end. Ground every statement only in these records; use no outside knowledge and no name that does not appear below.

Then give its kind, as one lowercase word.

Return JSON {{"summary": "...", "kind": "..."}}

RECORDS:
{newline.join(facts + [f"[{label}] {text}" for label, text in cells])}""",
                    ENTITY_ABSTRACT_SHAPE, "entity_abstract", model, "low", calls, route)
        return " ".join(reply["summary"].split()) or None, reply["kind"].strip().lower() or None

    out = [{**e, "major": e["major"] and (e["index"] in facts_of or e["index"] in cells_of), "kind": e["kinds"][0], "abstract": None,
            "cells": [f"[{label}] {text}" for label, text in cells_of.get(e["index"], [])]} for e in entities]
    majors = [e for e in out if e["major"]]
    for e, (text, kind) in zip(majors, run_all(one, majors)):
        e["abstract"], e["kind"] = text, kind or e["kind"]
    return abstract, out
