"""Step 1: a document's units to its entities, facts, summaries and claims."""
import re
from collections import Counter

from shared import ask, cut, embed, find, run_all, surface_spans

SKIP_SHAPE = {"type": "object", "required": ["units"], "properties": {"units": {"type": "array", "items": {
    "type": "object", "required": ["unit", "reason", "verdict"], "properties": {
        "unit": {"type": ["integer", "string"]}, "reason": {"type": "string"},
        "verdict": {"type": "string", "enum": ["leave out", "keep"]}}}}}}


def skip(doc, units, words, model, calls, route):
    """The units that are not the work, each with the reason: {position: reason}. The model names them in one
    call, shown the first `words` words of each unit. A chat, or a document of one unit, is read whole."""
    if len(units) < 2 or units[0]["kind"] in ("user", "assistant"):
        return {}
    listing = ""
    for u in units:
        text = doc["text"][u["start"]:u["end"]]
        opening = re.match(rf"\s*(?:\S+\s*){{0,{words}}}", text)[0].strip()
        listing += f"UNIT {u['position']} ({u['label']}; {u['kind']}; {len(text.split()):,} words)\n{opening}\n\n"
    reply = ask(f"""We are building the record of a work: the entities it is about and the facts it states about them, read from its text one unit at a time. Text that is not the work itself, such as publishing boilerplate, a license, a dedication, a table of contents, a reference list, an index, or an appendix of apparatus, would only pollute that record and should not be read at all.

THE DOCUMENT: {doc['title'] or doc['source_uri']}, by {doc['author'] or 'an unknown author'}; source class {doc['source_class']}; dated {doc['occurred_at'] or 'unknown'}; {len(units)} units in all.

Its units, each with its number, its label, the kind the splitter gave it, its length, and its first {words} words:

{listing}
Above are the units of the document. Which of them, if any, should be left out? Judge each on its own text; its label and kind may be wrong. A unit that holds only text that is not the work is left out. A unit that also holds some of the work, such as an abstract or the author's own introduction, is kept.

Return JSON {{"units": [{{"unit", "reason", "verdict": "leave out" | "keep"}}]}}, with an entry for each unit you thought of leaving out: its number, one sentence of reason, then the verdict. An empty list means read everything.""",
                SKIP_SHAPE, "skip", model, "low", calls, route)
    out = {str(x["unit"]).strip(): x["reason"] for x in reply["units"] if x["verdict"] == "leave out"}
    return {u["position"]: out[str(u["position"])] for u in units if str(u["position"]) in out}


def ask_list(prompt, shape, stage, model, calls, route):
    """The list the reader gives for a prompt. An empty one is asked for twice more, with a
    blank line added so that `ask` does not replay the empty reply."""
    for n in range(3):
        listed = ask(prompt + "\n" * n, shape, stage, model, "low", calls, route)[stage]
        if listed:
            break
    return listed


ENTITY_SHAPE = {"type": "object", "required": ["entities"], "properties": {"entities": {"type": "array", "items": {
    "type": "object", "required": ["name", "named", "kind", "surface_forms"], "properties": {
        "name": {"type": "string"}, "named": {"type": "boolean"}, "kind": {"type": "string"},
        "surface_forms": {"type": "array", "items": {"type": "string"}},
        "salience": {"type": ["string", "null"]}}}}}}


def entities(doc, unit, around, model, calls, route):
    """(kept, dropped): the entities the model names in a unit, in one call. An entity is kept when its
    name or one of its surface forms is found in the unit's text as whole words. An occurrence belongs
    to the first entity listed that has it, and an entity left with none is dropped. `passage` is about
    `around` words of the text, half before the place of its longest surface form and half from there on."""
    text = doc["text"][unit["start"]:unit["end"]]
    listed = ask_list(f"""TEXT ({unit['label']}):
{text}

Above is one unit of a longer document. Identify the entities it involves: anything that acts, is acted upon, or is discussed in its own right, ideas as well as people and things, plus anything named, however briefly mentioned.

Return JSON {{"entities": [{{"name", "named", "kind", "salience", "surface_forms"}}]}} where:
- name: for a named entity, the fullest name the text uses; for an unnamed one, a head word plus a parenthetical anchoring it to a named entity, like "car (Sam's car)"
- named: true if the text gives it a proper name
- kind: one lowercase word for the kind of thing it is
- salience: "major" only if it would appear in a two-sentence summary of this text, else "minor"
- surface_forms: every distinct string the text uses to refer to it, copied exactly, bare pronouns excluded""",
                      ENTITY_SHAPE, "entities", model, calls, route)
    kept, dropped, claimed = [], [], set()
    for e in listed:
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
            at = max(spans, key=lambda span: span[1] - span[0])[0]
            passage = text[:at].split()[-(around // 2):] + text[at:].split()[:around // 2]
            kept.append({"name": name, "named": e["named"], "kind": e["kind"].lower(),
                         "major": (e.get("salience") or "").strip().casefold() == "major", "forms": forms, "mentions": len(spans),
                         "passage": " ".join(passage)})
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
    of about `cap` words. A fact is kept when its object is not its subject, its quote is found in the part
    it was read from, and the unit does not have the fact already. A subject not in `listed` stays as written."""
    text = doc["text"][unit["start"]:unit["end"]]
    names = [e["name"] for e in listed]
    known = {loose_name(n): n for n in names}

    def one(span):
        return ask_list(f"""TEXT ({unit['label']}):
{text[slice(*span)]}

Above is part of a longer document; below, the entities of the section it is from. For each entity, give every lasting fact the text states about it: what it is, its attributes, its relationships to the other entities. Leave out passing actions and remarks.

Return JSON {{"facts": [{{"subject", "predicate", "object", "qualifiers", "quote"}}]}} where:
- subject: a name from ENTITIES, exactly as written
- predicate: the relation in snake_case, present tense; is_a for what kind of thing the subject is
- object: another entity's name exactly as written when the fact relates two entities, else a short literal value that does not repeat the predicate; never a bare true or false
- qualifiers: a short phrase for role, manner or condition, else null
- quote: one continuous passage of the text that states the fact, copied exactly with nothing skipped
- each fact is one attribute or one relationship
- a relationship between a major entity and a minor one is stated once, with the major as subject

ENTITIES: {", ".join(names)}
MAJOR: {", ".join(e["name"] for e in listed if e["major"])}""",
                        FACT_SHAPE, "facts", model, calls, route)

    kept, rejected, seen = [], [], set()
    parts = cut(text, cap)
    for (first, last), found in zip(parts, run_all(one, parts)):
        part = text[first:last]
        for f in found:
            written, obj = f["subject"].strip(), f["object"].strip()
            subject = written if written in names else known.get(loose_name(written), written)
            predicate = snake(f["predicate"]) or "related_to"
            if obj not in names and any(ch.isupper() for ch in obj):
                obj = known.get(loose_name(obj), obj)
            start, end, how = find(part, f["quote"])
            if norm(obj) == norm(subject):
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
- object: a short literal value that does not repeat the predicate, or the name of another subject; never a bare true or false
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
        f"units: {', '.join(str(u) for u in sorted({l['ui'] for l in members}))}",
        f"text: {' / '.join(l['passage'] for l in sorted(members, key=lambda l: l['ui'])[:3])}"])


NAMESAKES_SHAPE = {"type": "object", "required": ["groups", "reason"], "properties": {
    "groups": {"type": "array", "items": {"type": "array"}}, "reason": {"type": "string"}}}


def namesakes(locals_, call_chars, model, calls, route):
    """[(groups, reason)]: for each name that named entities of two or more units share, those entities in
    one group for each thing the judge finds under the name. It sees all of a name's together, whatever
    their kinds, and a call holds as many names as have up to `call_chars` characters of entries. One the
    judge leaves out is in no group."""
    named, batches, size = {}, [], 0
    for l in locals_:
        if l["named"]:
            named.setdefault(norm(l["name"]), []).append(l)
    for its in named.values():
        if len(its) > 1:
            entries = "\n\n".join(f"ENTRY {k}\n{dossier([l])}" for k, l in enumerate(its, 1))
            if not batches or size + len(entries) > call_chars:
                batches.append([])
                size = 0
            batches[-1].append((its, entries))
            size += len(entries)

    def sort(batch):
        """The groups and the reason for each name of one call."""
        listing = "\n\n".join(f"NAME {n}: {its[0]['name']}\n\n{entries}" for n, (its, entries) in enumerate(batch, 1))
        numbers = [str(n) for n in range(1, len(batch) + 1)]
        reply = ask(f"""Below are names that several units of one document use, each with a numbered entry from every unit that uses it. The entries under a name may be about one thing or about namesakes. For each name, sort its entries into groups, one group for each individual thing. Weigh what each is said to be, its facts, the text around one mention of it and, above all, who and what it relates to. Kinds are per-unit guesses and often differ for the same thing.

Return JSON {{"1": {{"groups": [[entry numbers], ...], "reason": "one sentence"}}, ...}}, with every name under its number and each entry in exactly one group.

{listing}""",
                    {"type": "object", "required": numbers, "properties": dict.fromkeys(numbers, NAMESAKES_SHAPE)},
                    "namesakes", model, "medium", calls, route)
        out = []
        for n, (its, _) in zip(numbers, batch):
            left = dict(enumerate(its, 1))
            groups = [[left.pop(k) for k in numbered(group, len(its)) if k in left] for group in reply[n]["groups"]]
            out.append(([g for g in groups if g], reply[n]["reason"]))
        return out

    return [name for names in run_all(sort, batches) for name in names]


def reconcile(read, call_chars, similar_enough, max_tries, pairs_per_call, model, calls, route):
    """(entities, ledger): a document's entities, joined from its units' entities. `read` is each unit
    with the entities and the facts read from it. Named entities with one name are first joined, or kept
    apart, as `namesakes` sorts them. After that a pair is offered to the judge when one side is major and
    the name of one is the other's name or surface form, or the two names share a word and their
    embeddings are `similar_enough`. What an entity is said to be never offers a pair. Pairs go strongest
    first, each group in one pair a round, `pairs_per_call` to a call, and a unit entity in at most
    `max_tries` of them. `same` joins two groups; any other answer keeps them apart until the last look,
    and so does holding entities of one unit. The last look asks once about each two major groups that
    share a name and were not judged as they now stand. The ledger has a row for each decision."""
    locals_ = []
    for unit, listed, stated in read:
        for e in listed:
            its = [f for f in stated if f["subject"] == e["name"]]
            locals_.append({"id": len(locals_), "ui": unit["position"], "unit_id": unit["unit_id"], "name": e["name"],
                            "words": name_words(e["name"]),
                            "kind": e["kind"], "named": e["named"], "major": e["major"],
                            "forms": list(dict.fromkeys(e["forms"] + [e["name"]])),
                            "surfaces": {s.casefold() for s in e["forms"] + [e["name"]]},
                            "is_a": [f["object"] for f in its if f["predicate"] == "is_a"],
                            "facts": [fact_text(f) for f in its],
                            "relations": [f"{f['predicate']} {f['object']}" for f in its if f["object_is_entity"]],
                            "with": {x["name"] for x in listed} - {e["name"]}, "passage": e["passage"]})
    vectors = embed([f"{l['name']} ({l['kind']}): " + "; ".join(l["facts"][:10]) for l in locals_])
    sims = vectors @ vectors.T
    parent = list(range(len(locals_)))
    ledger, ruled_apart = [], {}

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

    def settle(queue, members, how):
        """Puts pairs of groups to the judge, joins those it calls the same, and logs every answer. A pair kept
        apart is held in `ruled_apart` with the size the two groups had."""
        def verdicts(batch):
            """The judge's answers on one call's pairs: {place in the batch: (verdict, reason)}."""
            pairs = "\n\n".join(f"PAIR {n}\n\nA\n{dossier(members[a])}\n\nB\n{dossier(members[b])}" for n, (a, b) in enumerate(batch, 1))
            reply = ask(f"""Below are PAIRS of entities read from different units of one document, each with a dossier. For each pair, decide whether the two are the same individual thing. Weigh what each is called, what it is said to be, its facts, the text around one mention of it and, above all, who and what it relates to. Kinds are per-unit guesses and often differ for the same thing.

Return JSON {{"verdicts": [{{"pair": n, "verdict": "same" | "different", "reason": "one sentence"}}]}}

{pairs}""",
                        JUDGE_SHAPE, "judge", model, "medium", calls, route)
            return {n - 1: (v["verdict"], v.get("reason", "")) for v in reply["verdicts"] for n in numbered([v["pair"]], len(batch))}

        batches = [queue[k:k + pairs_per_call] for k in range(0, len(queue), pairs_per_call)]
        for batch, answers in zip(batches, run_all(verdicts, batches)):
            for n, (a, b) in enumerate(batch):
                verdict, reason = answers.get(n, ("unsure", "no verdict returned"))
                if verdict == "same":
                    parent[root(b)] = root(a)
                else:
                    ruled_apart[frozenset((a, b))] = len(members[a]) + len(members[b])
                row(a, b, verdict, how, reason)

    for things, reason in namesakes(locals_, call_chars, model, calls, route):
        for n, its in enumerate(things):
            for l in its[1:]:
                parent[l["id"]] = its[0]["id"]
                row(its[0]["id"], l["id"], "same", "same_name", reason)
            for other in things[:n]:
                ruled_apart[frozenset((other[0]["id"], its[0]["id"]))] = len(other) + len(its)
                row(other[0]["id"], its[0]["id"], "different", "same_name", reason)

    tried = [0] * len(locals_)
    while True:
        members, scored = groups(), []
        for a in locals_:
            if tried[a["id"]] >= max_tries:
                continue
            for b in locals_[:a["id"]]:
                ra, rb = root(a["id"]), root(b["id"])
                if tried[b["id"]] >= max_tries or ra == rb or not (a["major"] or b["major"]):
                    continue
                if alike(a, b):
                    order, cosine = 0, 1.0
                elif a["words"] & b["words"]:
                    order, cosine = 1, float(sims[a["id"], b["id"]])
                else:
                    continue
                if cosine < similar_enough or anchored(a, b) or anchored(b, a):
                    continue
                # never offered: two groups that hold entities of one unit, or a pair the judge kept apart
                if {x["ui"] for x in members[ra]} & {y["ui"] for y in members[rb]} or any(
                        frozenset((x["id"], y["id"])) in ruled_apart for x in members[ra] for y in members[rb]):
                    continue
                scored.append((order, cosine, b["id"], a["id"]))
        taken, queue = set(), []
        for _, _, i, j in sorted(scored, key=lambda s: (s[0], -s[1])):
            ra, rb = root(i), root(j)
            if ra not in taken and rb not in taken:
                taken.update((ra, rb))
                queue.append((ra, rb))
                tried[i] += 1
                tried[j] += 1
        if not queue:
            break
        settle(queue, members, "judged")

    members = groups()
    major = [r for r, its in members.items() if any(l["major"] for l in its)]
    settle([(a, b) for n, a in enumerate(major) for b in major[n + 1:]
            if ruled_apart.get(frozenset((a, b))) != len(members[a]) + len(members[b])
            and any(alike(x, y) for x in members[a] for y in members[b])], members, "last look")
    return joined(groups().values()), ledger


ABSTRACT_SHAPE = {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}}
ENTITY_ABSTRACT_SHAPE = {"type": "object", "required": ["summary", "kind"], "properties": {
    "summary": {"type": "string"}, "kind": {"type": "string"}}}


def abstracts(read, told, entities, cap, call_chars, model, calls, route):
    """(abstract, entities): the document's abstract, and its entities, each with one kind, its cells and
    its abstract. `read` is each unit with its entities and facts, `told` each unit with its summary and
    cells. The document's abstract is one call over the units' summaries, or the summary itself when
    there is one. An entity's records are its distinct facts and its cells; a major with none becomes
    minor. A major with more than two records gets its abstract and its kind from a call, which holds as
    many entities as have up to `call_chars` characters of records together; with two or fewer, the
    records are its abstract. In a document of one unit a major's cells are its abstract, with no call.
    With no call, an entity's kind is its units' most common one."""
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
            facts_of.setdefault(index_of.get((unit["position"], f["subject"])), []).append(fact_text(f))
    for unit, _, cells in told:
        for c in cells:
            cells_of.setdefault(index_of[(unit["position"], c["entity"])], []).append((unit["label"], c["text"]))

    def write_up(batch):
        """The abstract and the kind of each entity of one call."""
        listing = "\n\n".join(
            f"ENTITY {n}: {e['name']}\nReading the units one at a time, we called it {', '.join(e['kinds'])}.\nRECORDS:\n{records}"
            for n, (e, records) in enumerate(batch, 1))
        numbers = [str(n) for n in range(1, len(batch) + 1)]
        reply = ask(f"""Below are entities of one document, each with its own records, in reading order.

For each entity, write one summary of the whole in at most {cap} words: what it is, what matters most about it, and how it unfolds from beginning to end. Ground every statement only in that entity's own records; use no outside knowledge and no name that does not appear in them.

Then give its kind, as one lowercase word.

Return JSON {{"1": {{"summary": "...", "kind": "..."}}, ...}}, with every entity under its number.

{listing}""",
                    {"type": "object", "required": numbers, "properties": dict.fromkeys(numbers, ENTITY_ABSTRACT_SHAPE)},
                    "entity_abstract", model, "low", calls, route)
        return [(" ".join(reply[n]["summary"].split()) or None, reply[n]["kind"].strip().lower()) for n in numbers]

    out = [{**e, "major": e["major"] and (e["index"] in facts_of or e["index"] in cells_of), "kind": e["kinds"][0], "abstract": None,
            "cells": [f"[{label}] {text}" for label, text in cells_of.get(e["index"], [])]} for e in entities]
    batches, size = [], 0
    for e in out:
        if not e["major"]:
            continue
        facts, texts = list(dict.fromkeys(facts_of.get(e["index"], []))), [text for _, text in cells_of.get(e["index"], [])]
        if len(read) == 1:
            e["abstract"] = " ".join(texts) or (" ".join(facts) if len(facts) <= 2 else None)
        elif len(facts) + len(texts) <= 2:
            e["abstract"] = " ".join(facts + texts)
        else:
            records = newline.join(facts + e["cells"])
            if not batches or size + len(records) > call_chars:
                batches.append([])
                size = 0
            batches[-1].append((e, records))
            size += len(records)
    for batch, written in zip(batches, run_all(write_up, batches)):
        for (e, _), (text, kind) in zip(batch, written):
            e["abstract"], e["kind"] = text, kind or e["kind"]
    return abstract, out


CLAIM_SHAPE = {"type": "object", "required": ["facts"], "properties": {
    "unsupported": {"type": "array"},
    "facts": {"type": "array", "items": {"type": "object", "required": ["predicate", "object", "from"], "properties": {
        "predicate": {"type": "string"}, "object": {"type": "string"}, "qualifiers": {"type": ["string", "null"]},
        "from": {"type": "array"}}}}}}


def landed(read, entities, chat):
    """{entity index: [(fact, direction, unit label)]} for the major entities, and the same under "doc" for
    the document. A fact lands on its subject when that is major ("forward"). A fact about a minor entity,
    or a thing its unit's list left out, lands on its object when that is a major entity ("inverse"), except
    in a chat; any other lands on the document ("mentioned")."""
    index_of = {tuple(member): e["index"] for e in entities for member in e["members"]}
    out = {e["index"]: [] for e in entities if e["major"]}
    out["doc"] = []
    for unit, _, stated in read:
        for f in stated:
            subject = index_of.get((unit["position"], f["subject"]))
            obj = index_of.get((unit["position"], f["object"])) if f["object_is_entity"] else None
            if subject in out:
                out[subject].append((f, "forward", unit["label"]))
            elif obj in out and not chat:
                out[obj].append((f, "inverse", unit["label"]))
            else:
                out["doc"].append((f, "mentioned", unit["label"]))
    return out


def numbered(listed, n):
    """The numbers a reply lists, as distinct integers from 1 to n."""
    out = []
    for x in listed:
        x = int(x) if str(x).strip().isdigit() else 0
        if 1 <= x <= n and x not in out:
            out.append(x)
    return out


def claims(read, entities, min_facts, model, calls, route):
    """{entity index: {"claims", "unsupported"}} for each major entity with at least `min_facts` facts, in a
    document of more than one unit. One call sees the entity's facts, numbered, each with its unit and its
    quote, then its cells. It returns the entity's claims, each with the numbers of the facts it was made
    from, and the numbers of the facts their own passages do not state. Those facts are `unsupported`, by
    fact id, and stand behind no claim; a claim with no other fact behind it is left out."""
    newline = "\n"
    its = landed(read, entities, False)

    def one(e):
        listing = [f"{n}. " + (f"{e['name']} {f['predicate']} {f['object']}" if direction == "forward"
                               else f"{f['subject']} {f['predicate']} {e['name']}")
                   + (f" [{f['qualifiers']}]" if f["qualifiers"] else "") + f"  ({label}: \"{' '.join(f['quote'].split())}\")"
                   for n, (f, direction, label) in enumerate(its[e["index"]], 1)]
        reply = ask(f"""Below is everything one document says about one entity, {e['name']} ({', '.join(e['kinds'])}): its facts, numbered, each with the unit it came from and the words it rests on, then its narrative cells in reading order. The units were read one at a time, so the facts repeat, overlap and sometimes disagree, and some are stated from the side of a lesser thing, with the entity as their object.

Write the entity's consolidated record:
- "facts": each durable relationship or fact stated once, always with the entity as its subject: "predicate" (lowercase_snake_case, present tense, as the listed facts name it, turned round where the entity was the object), "object" (a string), "qualifiers" (one short phrase for role, manner or condition, as a string, else null; never an object), and "from": the numbers of every listed fact it is drawn from. A fact drawn from nothing listed is not allowed.
- "unsupported": the numbers of listed facts whose own passage does not state them (a loose citation that says something else, or only part of it); draw on none of these.

Return JSON {{"facts": [...], "unsupported": [...]}}

FACTS:
{newline.join(listing)}

CELLS:
{newline.join(e['cells']) or '(none)'}""",
                    CLAIM_SHAPE, "claims", model, "medium", calls, route)
        ids = [f["fact_id"] for f, _, _ in its[e["index"]]]
        unsupported = [ids[n - 1] for n in numbered(reply.get("unsupported", []), len(ids))]
        made = []
        for item in reply["facts"]:
            behind = [ids[n - 1] for n in numbered(item["from"], len(ids)) if ids[n - 1] not in unsupported]
            if behind:
                made.append({"predicate": snake(item["predicate"]) or "related_to",
                             "object": item["object"], "qualifiers": item.get("qualifiers") or None, "facts": behind})
        return {"claims": made, "unsupported": unsupported}

    judged = [e for e in entities if e["major"] and len(read) > 1 and len(its[e["index"]]) >= min_facts]
    return {e["index"]: result for e, result in zip(judged, run_all(one, judged))}


SUPPORT_SHAPE = {"type": "object", "required": ["unsupported"], "properties": {"unsupported": {"type": "array"}}}
CORRECT_SHAPE = {"type": "object", "required": ["corrections"], "properties": {"corrections": {"type": "array", "items": {
    "type": "object", "required": ["number", "verdict"], "properties": {
        "number": {"type": ["integer", "string"]}, "verdict": {"type": "string"}, "predicate": {"type": ["string", "null"]},
        "object": {"type": ["string", "null"]}, "qualifiers": {"type": ["string", "null"]}}}}}}
QUOTE_RULE = ("a passage states a fact when it carries the claim itself, in whatever words the document uses:"
              " it need not repeat the fact's wording, the subject may be a pronoun or a shorter form, and a table row,"
              " a heading or a caption states what it lists")


def verify(read, entities, claimed, chat, batch, model, calls, route):
    """(flagged, reworded, dropped): what became of the facts their own passages do not state. A claims call has
    flagged the facts it saw (`claimed`); every other landed fact goes through the support check, `batch`
    to a call. Each flagged fact then gets a second look: it stands, or it is reworded to what its
    passage does state, or it is dropped. A rewording with no object, or whose object repeats the subject
    or the predicate, is refused and the fact dropped. A reworded fact goes through the support check once
    more and is dropped if it fails. `reworded` is {fact id: its new predicate, object
    and qualifiers}, `dropped` is {fact id: the pass that dropped it}; a flagged fact in neither stands."""
    newline = "\n"
    its = landed(read, entities, chat)
    by_id = {f["fact_id"]: f for landed_here in its.values() for f, _, _ in landed_here}
    known = {unit["unit_id"]: {loose_name(e["name"]): e["name"] for e in listed} for unit, listed, _ in read}

    def listing(facts):
        return newline.join(f"{n}. {f['subject']} {fact_text(f)}  (\"{' '.join(f['quote'].split())}\")" for n, f in enumerate(facts, 1))

    def parts(facts):
        return [facts[at:at + batch] for at in range(0, len(facts), batch)]

    def unstated(facts, stage):
        """The ids of the facts the support check says their own passages do not state."""
        def one(part):
            reply = ask(f"""Below are statements one document makes, numbered, each with the passage it rests on.

Return JSON {{"unsupported": [numbers]}}: the numbers of the facts whose own passage does not state them (a loose citation that says something else, or only part of it).

{QUOTE_RULE}. A bare value is the usual near miss: a number quoted without the heading or label that names what it measures carries the figure but not the claim, and does not state it. Only call a fact unsupported when its passage genuinely does not carry the claim. Return an empty list when every passage states its fact.

FACTS:
{listing(part)}""",
                        SUPPORT_SHAPE, stage, model, "low", calls, route)
            return [part[n - 1]["fact_id"] for n in numbered(reply["unsupported"], len(part))]

        return [fid for found in run_all(one, parts(facts)) for fid in found]

    def second_look(part):
        """The model's verdict on each flagged fact of a part, in one call."""
        return ask(f"""Below are statements one document makes, numbered, each with the passage it rests on. An earlier and cheaper check suspected the passage does not state the statement. That check is often wrong, and this is the second look: decide each one on the passage in front of you.

{QUOTE_RULE}.

Answer for EVERY statement, with a "verdict":
- "stands": the passage does state the statement as written. This is the right answer whenever the claim is there, even if the passage says it in other words or says more besides.
- "corrected": the passage states something about the same subject, but not this. Give the "predicate" (lowercase_snake_case, present tense) and "object" it does state, with "qualifiers" or null. Keep the subject. The object is another entity's name exactly as the passage writes it, or a short value in the passage's own words, never in snake_case; the qualifiers are one short phrase or null, never a remark about the passage.
- "drop": the passage says nothing durable about that subject at all.

Return JSON {{"corrections": [{{"number", "verdict", "predicate", "object", "qualifiers"}}]}}, where "number" is the number of the statement you are answering, as it is printed below.

STATEMENTS:
{listing(part)}""",
                   CORRECT_SHAPE, "correct", model, "medium", calls, route)["corrections"]

    flagged = {fid for result in claimed.values() for fid in result["unsupported"]}
    flagged.update(unstated([f for key, landed_here in its.items() if key not in claimed for f, _, _ in landed_here], "support"))
    flagged, reworded, dropped = sorted(flagged), {}, {}
    looked = parts([by_id[fid] for fid in flagged])
    for part, corrections in zip(looked, run_all(second_look, looked)):
        answers = {n: item for item in corrections for n in numbered([item["number"]], len(part))}
        for n, f in enumerate(part, 1):
            item = answers.get(n, {"verdict": "no answer"})
            verdict = item["verdict"].strip().lower()
            if verdict == "corrected":
                predicate = snake(item.get("predicate") or "") or f["predicate"]
                obj = (item.get("object") or "").strip()
                obj = known[f["unit_id"]].get(loose_name(obj), obj)
                qualifiers = (item.get("qualifiers") or "").strip() or None
                if not obj or norm(obj).replace("_", " ") in (norm(f["subject"]).replace("_", " "), predicate.replace("_", " ")):
                    dropped[f["fact_id"]] = "rewording refused"
                elif (predicate, norm(obj), qualifiers) != (f["predicate"], norm(f["object"]), f["qualifiers"]):
                    reworded[f["fact_id"]] = {"predicate": predicate, "object": obj, "qualifiers": qualifiers}
            elif verdict in ("drop", "no answer"):
                dropped[f["fact_id"]] = "second look" if verdict == "drop" else "no answer"
    for fid in unstated([{**by_id[fid], **new} for fid, new in reworded.items()], "verify"):
        dropped[fid] = "recheck"
        del reworded[fid]
    return flagged, reworded, dropped


def write(doc, excluded, read, told, lost, entities, abstract, claimed, flagged, reworded, dropped, ledger, chat):
    """The document's records, in order, each with the document's id: a node for the document and for each
    major entity, with the entity's surface forms and the units it appears in; each unit's summary and each
    major's cells; the claims; the abstracts; the ledger; the document's own facts, which have
    no quote; every fact `verify` did not drop, in its wording after `verify` and filed by that wording;
    a row for each fact `verify` dropped and for each entity and fact the readings left out (`lost`); and a
    completion record with the units `skip` left out and the counts no other record gives."""
    tag = doc["doc_id"][:8]
    doc_node, title = f"{tag}:doc", doc["title"] or doc["source_uri"]
    unit_of = {unit["unit_id"]: unit for unit, _, _ in read}
    majors = [(f"{tag}:n{e['index']}", e) for e in entities if e["major"]]
    node_of = {tuple(member): nid for nid, e in majors for member in e["members"]}
    out = [{"record": "node", "node_id": doc_node, "name": title, "kind": "document", "created_from_unit": doc["units"][0]["unit_id"]}]
    for nid, e in majors:
        out.append({"record": "node", "node_id": nid, "name": e["name"], "kind": e["kind"], "names": e["names"],
                    "created_from_unit": min(e["unit_ids"], key=lambda uid: unit_of[uid]["position"])})
        out += [{"record": "alias", "alias": form, "node_id": nid, "first_seen_unit": uid} for form, uid in e["first_unit_of"].items()]
        out.append({"record": "edge", "predicate": "appears_in", "subject": nid, "object": doc_node, "units": e["unit_ids"]})
    for unit, summary, cells in told:
        if summary:
            out.append({"record": "cell", "node_id": doc_node, "unit_id": unit["unit_id"], "text": summary, "provenance": {"kind": "unit_summary"}})
        by_node = {}
        for c in cells:
            if (unit["position"], c["entity"]) in node_of:
                by_node.setdefault(node_of[(unit["position"], c["entity"])], []).append(c)
        out += [{"record": "cell", "node_id": nid, "unit_id": unit["unit_id"], "text": " ".join(c["text"] for c in its),
                 "provenance": {"entity_names": [c["entity"] for c in its]}} for nid, its in by_node.items()]
    out += [{"record": "adjudicated_fact", "node_id": nid, "predicate": c["predicate"], "object": c["object"], "qualifiers": c["qualifiers"],
             "from_facts": c["facts"]} for nid, e in majors if e["index"] in claimed for c in claimed[e["index"]]["claims"]]
    out += [{"record": "abstract", "node_id": nid, "text": text}
            for nid, text in [(doc_node, abstract)] + [(nid, e["abstract"]) for nid, e in majors] if text]
    out += [{"record": "ledger", **row} for row in ledger]

    dates = [flag for flag in doc["flags"] if flag.startswith("date:")]
    own = [("has_title", doc["title"]), ("has_author", doc["author"]), ("has_date", doc["occurred_at"]),
           ("has_source_class", doc["source_class"]), ("belongs_to_history", doc["source_uri"].split("/")[-2] if chat else None)]
    for n, (predicate, value) in enumerate([x for x in own if x[1]], 1):
        out.append({"record": "fact", "fact_id": f"{tag}:doc:f{n}", "subject": doc_node, "predicate": predicate, "object": str(value),
                    "object_is_node": False, "direction": "forward", "qualifiers": None, "unit_id": None, "quote": None,
                    "quote_start": None, "quote_end": None, "occurred_at": doc["occurred_at"],
                    "provenance": {"from": "document record", "matched_by": None, "subject_name": title, "corrected_from": None,
                                   **({"flags": dates} if predicate == "has_date" and dates else {})}})
    final = []
    for unit, listed, stated in read:
        names, kept = {e["name"] for e in listed}, []
        for f in stated:
            new = reworded.get(f["fact_id"])
            if new:
                kept.append({**f, **new, "object_is_entity": new["object"] in names, "was": {k: f[k] for k in new}})
            elif f["fact_id"] not in dropped:
                kept.append({**f, "was": None})
        final.append((unit, listed, kept))
    for key, landed_here in landed(final, entities, chat).items():
        for f, direction, _ in landed_here:
            unit = unit_of[f["unit_id"]]
            target = node_of.get((unit["position"], f["object"])) if f["object_is_entity"] and direction != "inverse" else None
            out.append({"record": "fact", "fact_id": f["fact_id"], "subject": doc_node if key == "doc" else f"{tag}:n{key}",
                        "predicate": f["predicate"], "object": f["subject"] if direction == "inverse" else target or f["object"],
                        "object_is_node": target is not None, "direction": direction, "qualifiers": f["qualifiers"],
                        "unit_id": f["unit_id"], "quote": f["quote"], "quote_start": f["quote_start"], "quote_end": f["quote_end"],
                        "occurred_at": unit["occurred_at"],
                        "provenance": {"matched_by": f["matched_by"], "subject_name": f["subject"], "corrected_from": f["was"]}})

    by_id = {f["fact_id"]: f for _, _, stated in read for f in stated}
    out += [{"record": "rejection", "stage": "verify", "unit_id": by_id[fid]["unit_id"], "category": "unsupported",
             **{k: by_id[fid][k] for k in ("subject", "predicate", "object", "quote")}, "why": why} for fid, why in dropped.items()]
    out += [{"record": "rejection", **row} for row in lost]
    out.append({"record": "completion", "excluded": [{"position": p, "reason": why} for p, why in excluded.items()], "counts": {
        "unit_entities": sum(len(listed) for _, listed, _ in read), "majors": len(majors), "minors": len(entities) - len(majors),
        "facts_kept": len(by_id), "facts_flagged": len(flagged)}})
    return [{"doc_id": doc["doc_id"], **record} for record in out]


def ingest(doc, reader, judge, calls, route, skip_words=500, fact_words=500, chat_chars=40000, around=40,
           sort_chars=15000, similar_enough=0.35, max_tries=5, pairs_per_call=10, abstract_words=400,
           abstract_chars=6000, min_facts=4, facts_per_check=60):
    """One document's records, start to finish. The model `reader` reads the text and checks the facts; the
    model `judge` joins entities and writes the abstracts and the claims. A chat is read over all its turns
    at once, its abstract is its reading's summary, and it gets no claims. In any other document the units
    are read side by side, each on its own, and a unit with no entities gets no further call."""
    excluded = skip(doc, doc["units"], skip_words, reader, calls, route)
    units = [u for u in doc["units"] if u["position"] not in excluded]
    chat = any(u["kind"] in ("user", "assistant") for u in units)
    if chat:
        stated, rejected, abstract = session(doc, units, chat_chars, reader, calls, route)
        stated = [f for u in units for f in stated if f["unit_id"] == u["unit_id"]]
        read, merged, ledger = chat_entities(units, stated, salience(stated, abstract, reader, calls, route))
        told, claimed = [], {}
        lost = [{"stage": "facts", **x} for x in rejected]
    else:
        def one(unit):
            listed, dropped = entities(doc, unit, around, reader, calls, route)
            stated, rejected, summary, its = [], [], None, []
            if listed:
                stated, rejected = facts(doc, unit, listed, fact_words, reader, calls, route)
                summary, its = cells(doc, unit, listed, reader, calls, route)
            return (unit, listed, stated), (unit, summary, its), [
                {"stage": stage, "unit_id": unit["unit_id"], **x} for stage, left in (("facts", rejected), ("entities", dropped)) for x in left]

        readings = run_all(one, units)
        read, told, lost = [r for r, _, _ in readings], [t for _, t, _ in readings], [x for _, _, left in readings for x in left]
        merged, ledger = reconcile(read, sort_chars, similar_enough, max_tries, pairs_per_call, judge, calls, route)
        abstract, merged = abstracts(read, told, merged, abstract_words, abstract_chars, judge, calls, route)
        claimed = claims(read, merged, min_facts, judge, calls, route)
    flagged, reworded, dropped = verify(read, merged, claimed, chat, facts_per_check, reader, calls, route)
    return write(doc, excluded, read, told, lost, merged, abstract, claimed, flagged, reworded, dropped, ledger, chat)
