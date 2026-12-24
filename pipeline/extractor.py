"""Step 0: a file to a document and its units."""
import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

import pymupdf

from shared import ask, codex, cut, run_all, sentences, write_records


def chat_turns(obj):
    """The list of {role, content} turns inside a chat's JSON, wherever it sits; None when there is none."""
    if isinstance(obj, list) and obj and all(isinstance(t, dict) and "role" in t and "content" in t for t in obj):
        return obj
    if isinstance(obj, dict):
        for value in obj.values():
            found = chat_turns(value)
            if found:
                return found
    return None


def turn_time(value):
    """A turn's time as ISO 8601, read from ISO 8601 or the form 'yyyy/mm/dd (Dow) hh:mm'; None when it is neither."""
    try:
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        pass
    parts = value.replace("/", " ").replace(":", " ").split()
    try:
        hour, minute = (int(parts[-2]), int(parts[-1])) if len(parts) >= 5 else (0, 0)
        return datetime(int(parts[0]), int(parts[1]), int(parts[2]), hour, minute).isoformat()
    except (ValueError, IndexError):
        return None


def load(path):
    """A file as a document: its id, its text, and what the format itself states. A PDF gives its
    text layer and is published. A chat gives its turns written out, with one unit a turn. Anything
    else is UTF-8."""
    data = Path(path).read_bytes()
    doc = {"doc_id": hashlib.sha256(data).hexdigest(), "text": "", "title": None, "source_class": None,
           "units": None, "flags": []}
    if data.startswith(b"%PDF-"):
        doc["text"] = "\n".join(page.get_text() for page in pymupdf.open(stream=data, filetype="pdf"))
        doc["source_class"] = "published"
        return doc
    try:
        chat = json.loads(data)
    except ValueError:
        chat = None
    turns = chat_turns(chat)
    if turns is None and not (isinstance(chat, dict) and chat.get("turns") == []):      # not a chat
        doc["text"] = data.decode("utf-8", errors="replace")
        return doc
    turns = turns or []
    doc.update(title=str(chat["session_id"]), source_class="record", units=[])
    for n, turn in enumerate(turns, 1):
        if not str(turn["content"]).replace("\u200b", "").strip():      # a turn that says nothing
            continue
        when = str(turn.get("timestamp") or "").strip()
        label = f"SESSION {chat['session_id']} TURN {n} {when}".rstrip()
        doc["units"].append({"start": len(doc["text"]), "label": label, "kind": turn["role"],
                             "occurred_at": turn_time(when) if when else None})
        doc["text"] += f"{label}\n{turn['role']}: {turn['content']}\n\n"
    undated = sum(u["occurred_at"] is None for u in doc["units"])
    if undated:
        doc["flags"].append(f"date: {undated} turn(s) with no time the file gives")
    if len(turns) > len(doc["units"]):
        doc["flags"].append(f"empty turns: {len(turns) - len(doc['units'])} skipped")
    return doc


def number(text):
    """The (start, end) of each place the model can point at, numbered by its position: every line that is not
    blank. A text with under one line break in 500 characters, or under two words a line, has its sentences."""
    lines = [m.span() for m in re.finditer(r"[^\n]*\S[^\n]*", text)]
    if text.count("\n") < len(text) / 500 or len(text.split()) < 2 * len(lines):
        return sentences(text)
    return lines


def words(text):
    """The words of a text in lower case, without its marks; the marks of a text that has no words."""
    return re.findall(r"[^\W_]+", text.casefold()) or text.split()


def locate(pointer, text, spans, loose=False, window=5):
    """Where a pointer, a line's number and the first eight words copied from a place in it, points: the number of
    the line and the place where the words begin. Words name a line when they are its first eight or its end, or
    when five or more in a row begin in it and run on into the next two. The line is the nearest to the number,
    within `window`, that the words name, else the one line of the text they name. Near the number the words may
    also begin with the whole of a short line, and loose ones may be fewer than five. None when there is no line."""
    copy = words(re.sub(rf"^\s*\[{pointer['index']}\]", "", pointer["text"]))[:8]      # without the listing's "[n]"

    def named(j, near):
        line, *after = [words(text[s:e]) for s, e in spans[j:j + 3]]
        run = sum(after, line)
        return copy in (line[:8], line[-len(copy):]) or near and copy[:len(line)] == line or (
            len(copy) >= 5 or near and loose) and any(run[i:i + len(copy)] == copy for i in range(len(line)))

    if not copy:
        return None
    near = [j for d in range(window + 1) for j in (pointer["index"] - d, pointer["index"] + d) if 0 <= j < len(spans)]
    found = [j for j in near if named(j, True)][:1] or [j for j in range(len(spans)) if named(j, False)]
    if len(found) != 1:
        return None
    start, end = spans[found[0]]
    at = re.compile(r"(?:[^\w\s]|_)*(?<![^\W_])" + r"[\W_]+".join(map(re.escape, copy)), re.I).search(text, start)
    return found[0], at.start() if at and at.start() < end else start


KINDS = ["front_matter", "body", "notes", "references", "appendix", "license"]


def pointer(none="object", **more):
    """The shape of a pointer: a line's number, the words copied from it, and what else the model says of it."""
    fields = {"index": {"type": "integer"}, "text": {"type": "string"}, **more}
    return {"type": ["object", none], "required": list(fields), "properties": fields}


STRING = {"type": "string"}
OUTLINE_SHAPE = {
    "required": ["source_class", "title", "author", "date", "works", "regions", "pieces"],
    "properties": {
        "source_class": {"type": "string", "enum": ["canonical", "published", "authored"]},
        "title": pointer("null", title=STRING), "author": pointer("null", name=STRING),
        "date": pointer("null", value=STRING),
        "works": {"type": "array", "items": pointer(title=STRING)},
        "regions": {"type": "array", "items": pointer(kind={"type": "string", "enum": KINDS})},
        "pieces": {"type": "array", "items": pointer()}}}

OUTLINE = """Below is one document as numbered lines. Answer with JSON only. Point at a place by the number of its line and by the eight words that begin there, copied exactly as listed, so a program can find it; copy fewer when the line ends sooner. A region or piece begins at the first word of its heading, the chapter or section number included. Leave out whatever stands before that word on its line, such as a page mark, a row of dashes or the end of the sentence before. Never invent a line.

{
  "source_class": "canonical" (a published literary or classic work), "published" (a paper, article, or report), or "authored" (a person's own notes, email, letters, drafts),
  "title": {"index": n, "text": "...", "title": "the title as it should read"} or null,
  "author": {"index": n, "text": "...", "name": "the person's name as it should read"} or null; a translator or an editor is not the author,
  "date": {"index": n, "text": "...", "value": "..."} or null: the line "This work was written ..." when the file has one, else the line stating when the work itself was written, or first published when that is all the file gives; never the date of a translation, an edition, a transcription or an ebook; null when the file states none. Write the value as YYYY, YYYY-MM or YYYY-MM-DD; a year before the common era is a signed year counting a year zero, so 1 BC is 0000 and 2 BC is -0001; put ~ after an approximate date, and write a range as its two ends joined by /,
  "works": [{"index": n, "text": "...", "title": "the work's title as it should read"}, ...]: every separate work the document holds, in order, each pointed at the line where it begins. A separate work is one its author wrote as a whole of its own, such as a book, a play, a story, a poem, a letter, a treatise or a paper; the chapters, scenes and sections of one work are not separate works, and a document that is one work lists that one,
  "regions": [{"index": n, "text": "...", "kind": "..."}, ...],
  "pieces": [{"index": n, "text": "..."}, ...]
}

Regions tile the document in order, each running from its line to the next region's line; the first region begins at line 0. Kinds: "front_matter" (publisher notices, the contents list, transcriber's or translator's notes; an author's own preface or introduction is body), "body" (the work itself), "notes" (footnotes, endnotes, commentary, wherever they fall), "references" (a bibliography or reference list), "appendix" (the work's own appendices), "license" (ebook or license boilerplate). Give every region the document has: a scholarly edition may alternate body and notes several times, and a paper's appendices usually follow its references.

Pieces are the document's own divisions: chapters, acts and scenes, sections, dated entries, poems, stories, in every region that has them. A paper's pieces are its sections, the abstract first, and its appendix sections. Point at the line where each piece begins in the text, never at its entry in the contents list. A heading that runs over two lines (a number on one line, its title on the next) is one piece: point at its first line.

%s
"""

MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def stated_date(value, line):
    """A date the model read from a line, kept when its first year is on that line, and its month and day kept
    only when the line names the month. A year is filled out to four digits, a "~" is put after it, and a "~"
    between two years makes a range. None when the year is not there."""
    value = re.sub(r"(?<=\d)~(?=-?\d)", "/", value)
    value = re.sub(r"(~?)(-?)(\d+)([-\d]*)(~?)", lambda m: f"{m[2]}{m[3]:0>4}{m[4]}{m[1] or m[5]}", value)
    m = re.fullmatch(r"(-?\d{4})(?:-(0[1-9]|1[0-2])(?:-\d\d)?)?~?(?:/-?\d{4}(?:-\d\d(?:-\d\d)?)?~?)?", value)
    if not m:
        return None
    year = int(m[1])
    if str(year if year > 0 else 1 - year) not in line:
        return None
    if m[2] and not (MONTHS[int(m[2]) - 1] in line.lower() or re.search(rf"\b0?{int(m[2])}\b", line)):
        return m[1]
    return value


def outline(doc, model, effort, calls, route=codex, room=300_000, again="medium", limit=600):
    """The document with its source class, title, author and date, and its pieces in order, which cover the text.
    A text over `room` characters is read in even parts, a call each, and the first part names the document. A part
    where one piece holds over 60% is asked again at the effort `again`, and that reply stands. A piece starts where
    each work, region and piece the model points at begins. Its label is the first 80 characters of its
    heading, or of the title of the work that begins there, and it has the kind of the region it lies in and the
    document's date. A pointer to no line is dropped and flagged. A call may take `limit` seconds."""
    text = doc["text"]
    parts = [[] for _ in range(len(text) // room + 1)]
    for start, end in number(text):
        parts[start * len(parts) // len(text)].append((start, end))

    def line(span):
        return " ".join(text[slice(*span)].split())

    def read(spans):
        """A part's reply, with the place of each work, region and piece it points at."""
        prompt = OUTLINE % "\n".join(f"[{i}] {line(span)}" for i, span in enumerate(spans))
        for level in (effort, again):
            said = ask(prompt, OUTLINE_SHAPE, "outline", model, level, calls, lambda *asked: route(*asked, limit))
            places = [[locate(p, text, spans) for p in said[k]] for k in ("works", "regions", "pieces")]
            first, last = spans[0][0], spans[-1][1]
            edges = sorted({first, last, *(at[1] for at in sum(places, []) if at)})
            if max(b - a for a, b in zip(edges, edges[1:])) <= 0.6 * (last - first):
                break
        return said, *places

    replies = run_all(read, parts)
    said = replies[0][0]
    about = {k: said[k] and locate(said[k], text, parts[0], loose=True) for k in ("title", "author", "date")}
    date = stated_date(said["date"]["value"], line(parts[0][about["date"][0]])) if about["date"] else None
    lost = Counter(k for k in about if said[k] and not about[k])

    regions, titles, labels = [], {}, {}
    for spans, (reply, works, places, heads) in zip(parts, replies):
        titles |= {at[1]: p["title"] for at, p in zip(works, reply["works"])
                   if at and (at[0] or not regions)}     # at a later part's first line the work is the last one, going on
        found = sorted((at[1], p["kind"]) for at, p in zip(places, reply["regions"]) if at)
        if regions and found and found[0][1] == regions[-1][1]:     # the part goes on in the last one's region
            found = found[1:]
        regions += found
        labels |= {start: line((start, spans[i][1])) for i, start in filter(None, heads)}
        for name, those in (("work", works), ("region", places), ("piece", heads)):
            lost.update(name for at in those if not at)

    regions[0] = (0, regions[0][1])
    pieces = []
    for start in sorted({s for s, _ in regions} | set(titles) | set(labels)):
        kind = [k for s, k in regions if s <= start][-1]
        label = labels.get(start) or titles.get(start) or ("opening" if kind == "body" else kind.replace("_", " "))
        pieces.append({"start": start, "label": label[:80], "kind": kind, "occurred_at": date, "work": start in titles})
    return {**doc, "source_class": doc["source_class"] or said["source_class"],
            "title": said["title"]["title"] if about["title"] else None,
            "author": said["author"]["name"] if about["author"] else None, "pieces": pieces,
            "flags": doc["flags"] + [f"pointers: {n} {k} matched no line" for k, n in lost.items()]}


def split(text, pieces, cap=4000):
    """The pieces, with each one over `cap` words cut into even parts by `cut`. A part keeps its piece's kind
    and date, and its label is the piece's with "(part k of n)"."""
    edges = [0] + [p["start"] for p in pieces[1:]] + [len(text)]
    out = []
    for p, start, end in zip(pieces, edges, edges[1:]):
        parts = cut(text[start:end], cap)
        out += [p] if len(parts) == 1 else [
            {**p, "start": start + s, "label": f"{p['label']} (part {k} of {len(parts)})"}
            for k, (s, _) in enumerate(parts, 1)]
    return out


MERGE = """Below are the pieces of one document in order, each with its kind, its length in words, and its heading; every piece under %d words also shows its whole text. Decide for each short piece whether it belongs with the piece before it, with the piece after it, or stands on its own: a bare heading, a part title, or a title line belongs with what follows it; a closing line or a sliver cut off a paragraph belongs with what precedes it; a short poem, letter, entry, or note that is a piece in its own right stands alone. Answer with JSON only: {"merges": [{"index": n, "into": "previous" or "next" or "alone"}, ...]}, one entry per short piece, index from the list.

%s
"""
MERGE_SHAPE = {"required": ["merges"], "properties": {"merges": {"type": "array", "items": {
    "required": ["index", "into"], "properties": {
        "index": {"type": "integer"}, "into": {"type": "string", "enum": ["previous", "next", "alone"]}}}}}}


def bodies(text, pieces):
    """The text of each piece."""
    edges = [p["start"] for p in pieces] + [len(text)]
    return [text[start:end] for start, end in zip(edges, edges[1:])]


def merge(text, pieces, model, effort, calls, route=codex, short=100):
    """The pieces, with each one under `short` words joined to the piece before or after it when the model says it
    belongs there. Pieces of two kinds never join. A joined piece has the label of each heading in it."""
    inside = bodies(text, pieces)
    size = [len(body.split()) for body in inside]
    if len(pieces) == 1 or min(size) >= short:
        return pieces
    shown = "\n".join(f"[{i}] {p['kind']} | {size[i]} words | {p['label']}"
                      + (f"\n    text: {' '.join(inside[i].split())}" if size[i] < short else "")
                      for i, p in enumerate(pieces))
    said = ask(MERGE % (short, shown), MERGE_SHAPE, "merge", model, effort, calls, route)
    joins = {(m["index"], m["into"]) for m in said["merges"]}

    out = []
    for i, p in enumerate(pieces):
        if i and p["kind"] == out[-1]["kind"] and (size[i] < short and (i, "previous") in joins
                                                   or size[i - 1] < short and (i - 1, "next") in joins):
            headings = [q["label"] for q in (out[-1], p) if q["label"] not in ("opening", q["kind"].replace("_", " "))]
            out[-1] = {**out[-1], "label": " / ".join(headings) or p["label"], "work": out[-1]["work"] or p["work"]}
        else:
            out.append(p)
    return out


GROUP = """Below is the outline of one document: its pieces in order, each with its kind, its length in words, and its heading; a piece where a separate work begins is marked (work). Group consecutive pieces into units. A unit is one piece together with the pieces that belong under it: a section with its subsections, a chapter with its scenes. Never join two peers (two works, two chapters, two top-level sections) merely because they fit, and never join pieces of different kinds. Pieces marked (part) are the parts of one piece already split for length: they stay separate and never rejoin. A unit must stay under %d words; a single piece over that stands alone. Every piece belongs to exactly one unit, in order, with no gaps. Answer with JSON only: {"units": [{"first": n, "last": n}, ...]}, where first and last are piece numbers from the list.

%s
"""
GROUP_SHAPE = {"required": ["units"], "properties": {"units": {"type": "array", "items": {
    "required": ["first", "last"], "properties": {"first": {"type": "integer"}, "last": {"type": "integer"}}}}}}


def group(text, pieces, model, effort, calls, route=codex, cap=4000):
    """The pieces joined into units where the model says one belongs under another. Pieces of two kinds never join, and
    a group over `cap` words is left as its pieces. A unit of several pieces is labelled "first .. last"."""
    if len(pieces) == 1:
        return pieces
    size = [len(body.split()) for body in bodies(text, pieces)]
    shown = "\n".join(f"[{i}] {p['kind']} | {size[i]} words | {'(work) ' * p['work']}{p['label']}" for i, p in enumerate(pieces))
    said = ask(GROUP % (cap, shown), GROUP_SHAPE, "group", model, effort, calls, route)
    firsts = {u["first"] for u in said["units"]}

    runs = []
    for i, p in enumerate(pieces):
        if i == 0 or i in firsts or p["kind"] != pieces[i - 1]["kind"]:
            runs.append([])
        runs[-1].append(i)

    out = []
    for run in runs:
        first, last = pieces[run[0]], pieces[run[-1]]
        if len(run) == 1 or sum(size[i] for i in run) > cap:
            out += [pieces[i] for i in run]
        else:
            out.append({**first, "label": f"{first['label']} .. {last['label']}"})
    return out


def units(doc_id, text, starts):
    """The unit records of a document from where each unit starts. A unit runs to the next start, the
    first from the top of the text and the last to its end. Its id is a hash of the document's id, the
    number of earlier units with the same text, and the text. One labelled "opening", which has no
    heading, is named by its first 80 characters."""
    edges = [0] + [s["start"] for s in starts[1:]] + [len(text)]
    out, seen = [], Counter()
    for position, s in enumerate(starts):
        start, end = edges[position], edges[position + 1]
        body = text[start:end]
        label = re.sub(r"^opening( \.\. opening)?", lambda _: " ".join(body[:400].split())[:80], s["label"])
        out.append({"unit_id": hashlib.sha256(f"{doc_id}\n{seen[body]}\n{body}".encode("utf-8")).hexdigest(),
                    "doc_id": doc_id, "position": position, "label": label, "kind": s["kind"],
                    "start": start, "end": end, "occurred_at": s["occurred_at"]})
        seen[body] += 1
    return out


def write(doc, source_uri, starts):
    """The document's record, then a record for each of its units. The document's date is the earliest of its units'."""
    its = units(doc["doc_id"], doc["text"], starts)
    dates = [u["occurred_at"] for u in its if u["occurred_at"]]
    return [{"record": "document", "doc_id": doc["doc_id"], "source_uri": source_uri, "title": doc["title"],
             "author": doc.get("author"), "source_class": doc["source_class"], "text": doc["text"],
             "occurred_at": min(dates, default=None), "flags": doc["flags"]},
            *({"record": "unit", **u} for u in its)]


def extract(root, out, model, effort, calls, width=6, route=codex, room=300_000):
    """Every file under the folder `root` to `documents.jsonl` and `units.jsonl` in the folder `out`, in the order of
    their paths, `width` files at a time. A chat with no turns is left out, and so is a file that fails, which is
    named with its error. Every call goes through `route`, and a text over `room` characters is outlined in parts."""
    def one(path):
        try:
            doc = load(path)
            starts = doc["units"]
            if starts is None:
                doc = outline(doc, model, effort, calls, route, room)
                starts = split(doc["text"], doc["pieces"])
                starts = merge(doc["text"], starts, model, effort, calls, route)
                starts = group(doc["text"], starts, model, effort, calls, route)
            return write(doc, path.relative_to(root).as_posix(), starts) if starts else []
        except Exception as error:
            print(f"{path.name} left out: {type(error).__name__}: {error}", flush=True)
            return []

    files = sorted(path for path in Path(root).rglob("*") if path.is_file())
    write_records(out, [row for rows in run_all(one, files, width) for row in rows])
