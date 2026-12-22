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
