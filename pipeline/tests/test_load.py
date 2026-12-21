"""load: a file to a document, one loader per file format."""
import hashlib
import json
import sys
import tempfile
from pathlib import Path

import pymupdf

sys.path.insert(0, str(Path(__file__).parent.parent))
from extractor import load

with tempfile.TemporaryDirectory() as folder:
    folder = Path(folder)

    # plain text comes back as the file has it, a first "[" included, with nothing the file does not state
    raw = "[Illustration]\r\nCHAPTER I\r\n\r\nDorothy lived in Kansas.\r\n".encode("utf-8")
    (folder / "book.txt").write_bytes(raw)
    assert load(folder / "book.txt") == {"doc_id": hashlib.sha256(raw).hexdigest(), "text": raw.decode("utf-8"),
                                         "title": None, "source_class": None, "units": None}

    # a PDF gives its text layer
    pdf = pymupdf.open()
    pdf.new_page().insert_text((72, 72), "Knowledge graphs for retrieval")
    pdf.save(folder / "paper.pdf")
    doc = load(folder / "paper.pdf")
    assert doc["text"].strip() == "Knowledge graphs for retrieval" and doc["units"] is None

    # a chat is written out turn by turn; a turn that says nothing is skipped and its number is not reused
    chat = {"session_id": "s1", "turns": [{"role": "user", "content": "I moved to Denver.", "timestamp": "2023-05-20T02:38"},
                                          {"role": "assistant", "content": " \u200b "},
                                          {"role": "assistant", "content": "Noted."}]}
    (folder / "chat.json").write_text(json.dumps(chat), encoding="utf-8")
    doc = load(folder / "chat.json")
    first = "SESSION s1 TURN 1 2023-05-20T02:38\nuser: I moved to Denver.\n\n"
    assert doc["text"] == first + "SESSION s1 TURN 3\nassistant: Noted.\n\n"
    assert (doc["title"], doc["source_class"]) == ("s1", "record")
    assert doc["units"] == [
        {"start": 0, "label": "SESSION s1 TURN 1 2023-05-20T02:38", "kind": "user", "occurred_at": "2023-05-20T02:38:00"},
        {"start": len(first), "label": "SESSION s1 TURN 3", "kind": "assistant", "occurred_at": None}]

    # a session with no turns has no text and no units
    (folder / "empty.json").write_text(json.dumps({"session_id": "s2", "turns": []}), encoding="utf-8")
    doc = load(folder / "empty.json")
    assert (doc["text"], doc["units"]) == ("", [])

    # JSON that is not a chat is read as text
    (folder / "data.json").write_text('{"context": "a corpus"}', encoding="utf-8")
    assert load(folder / "data.json")["text"] == '{"context": "a corpus"}'

print("load: ok")
