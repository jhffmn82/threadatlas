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
