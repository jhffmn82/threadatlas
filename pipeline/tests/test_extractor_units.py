"""units: where a document's units start to its unit records."""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from extractor import units

text = "\ufeffPreface.\nNOTE\nSame.\nNOTE\nSame.\n"
a, b = text.index("NOTE"), text.rindex("NOTE")
got = units("d1", text, [{"start": 1, "label": "Preface.", "kind": "front_matter", "occurred_at": "1900"},
                         {"start": a, "label": "NOTE", "kind": "body", "occurred_at": "1900"},
                         {"start": b, "label": "NOTE", "kind": "body", "occurred_at": None}])

# the units cover the text with no gap: the first from its top, each to the next start, the last to its end
assert [(u["position"], u["start"], u["end"]) for u in got] == [(0, 0, a), (1, a, b), (2, b, len(text))]

# each unit keeps what its start said and names its document
assert [(u["doc_id"], u["label"], u["kind"], u["occurred_at"]) for u in got] == [
    ("d1", "Preface.", "front_matter", "1900"), ("d1", "NOTE", "body", "1900"), ("d1", "NOTE", "body", None)]

# the id hashes the document's id, how many earlier units have the same text, and the text
uid = lambda n, body: hashlib.sha256(f"d1\n{n}\n{body}".encode("utf-8")).hexdigest()
assert [u["unit_id"] for u in got] == [uid(0, text[:a]), uid(0, "NOTE\nSame.\n"), uid(1, "NOTE\nSame.\n")]

# a document with no starts has no units
assert units("d2", "", []) == []

print("units: ok")
