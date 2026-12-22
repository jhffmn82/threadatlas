"""Step 0: a file to a document and its units."""
import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

import pymupdf

from shared import cut, sentences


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


def norm(text):
    return " ".join(text.split()).casefold()


def names(line, copy, loose=False):
    """Whether a copy names a line: it is the line, the line's first eight words, or a run of five or more words
    inside it. A loose copy may be any part of the line."""
    if copy in (line, " ".join(line.split()[:8])) or loose and copy in line:
        return True
    w, l = re.findall(r"[^\W_]+", copy), re.findall(r"[^\W_]+", line)
    return len(w) >= 5 and any(l[i:i + len(w)] == w for i in range(len(l) - len(w) + 1))


def locate(pointer, text, spans, loose=False, window=5):
    """Where a pointer, a line's number and the words copied from it, points: the number of the line the copy
    names and the place in the text where the copied words begin. The copy is looked for at the line numbered,
    then at the nearest of the lines within `window`, then as the one line of the text it names, then as the one
    place where a copy that runs over lines is found. None when it is at none of them."""
    line = lambda j, n=1: norm(" ".join(text[s:e] for s, e in spans[j:j + n]))
    given = norm(pointer["text"])
    bare = re.sub(r"\s*(\.\.\.|…)$", "", re.sub(r"^\[\d+\]\s*", "", given))       # without "[n]" and a closing "..."
    copies = [c for c in (given, bare) if c]

    def at(j):
        return any(names(line(j), c, loose) or c == line(j, 2)
                   or len(c.split()) >= 5 and 0 <= line(j, 3).find(c) < len(line(j)) for c in copies)

    near = [j for d in range(window + 1) for j in (pointer["index"] - d, pointer["index"] + d) if 0 <= j < len(spans)]
    found = next((j for j in near if at(j)), None)
    if found is None:
        hits = [j for j in range(len(spans)) if any(names(line(j), c) for c in copies)]
        for c in copies:
            if len(hits) != 1 and len(c.split()) >= 5:
                places = re.finditer(r"\s+".join(map(re.escape, c.split()[:12])), text, re.I)
                hits = [max(j for j, (s, _) in enumerate(spans) if s <= m.start()) for m in places]
        if len(hits) != 1:
            return None
        found = hits[0]
    start, end = spans[found]
    for c in copies:
        m = re.compile(r"(?<!\S)" + r"\s+".join(map(re.escape, c.split()[:8])), re.I).search(text, start)
        if m and m.start() < end and text[start:m.start()].strip():      # words come before the copy in its line
            return found, m.start()
    return found, start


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


def units(doc_id, text, starts):
    """The unit records of a document from where each unit starts. A unit runs to the next start, the
    first from the top of the text and the last to its end. Its id is a hash of the document's id, the
    number of earlier units with the same text, and the text."""
    edges = [0] + [s["start"] for s in starts[1:]] + [len(text)]
    out, seen = [], Counter()
    for position, s in enumerate(starts):
        start, end = edges[position], edges[position + 1]
        body = text[start:end]
        out.append({"unit_id": hashlib.sha256(f"{doc_id}\n{seen[body]}\n{body}".encode("utf-8")).hexdigest(),
                    "doc_id": doc_id, "position": position, "label": s["label"], "kind": s["kind"],
                    "start": start, "end": end, "occurred_at": s["occurred_at"]})
        seen[body] += 1
    return out
