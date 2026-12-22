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
