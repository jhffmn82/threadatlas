"""Step 0: a file to a document and its units."""
import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

import pymupdf


def load(path):
    """A file as a document: its id, its text, and what the format itself states. A PDF gives its
    text layer. A chat gives its turns written out, with one unit a turn. Anything else is UTF-8."""
    data = Path(path).read_bytes()
    doc = {"doc_id": hashlib.sha256(data).hexdigest(), "text": "", "title": None, "source_class": None, "units": None}
    if data.startswith(b"%PDF-"):
        doc["text"] = "\n".join(page.get_text() for page in pymupdf.open(stream=data, filetype="pdf"))
        return doc
    try:
        chat = json.loads(data)
        turns = chat["turns"]
    except (ValueError, TypeError, KeyError):       # not a chat
        doc["text"] = data.decode("utf-8", errors="replace")
        return doc
    doc.update(title=str(chat["session_id"]), source_class="record", units=[])
    for n, turn in enumerate(turns, 1):
        if not str(turn["content"]).replace("\u200b", "").strip():      # a turn that says nothing
            continue
        when = turn.get("timestamp") or ""
        label = f"SESSION {chat['session_id']} TURN {n} {when}".rstrip()
        doc["units"].append({"start": len(doc["text"]), "label": label, "kind": turn["role"],
                             "occurred_at": datetime.fromisoformat(when).isoformat() if when else None})
        doc["text"] += f"{label}\n{turn['role']}: {turn['content']}\n\n"
    return doc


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
