"""split: a piece over the cap becomes even parts, and every other piece is left as it is."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from extractor import split

front = "A short preface.\n\n"
chapter = "".join(f"Paragraph {i} here.\n\n" for i in range(4))         # 12 words in four paragraphs
text = front + chapter
pieces = [{"start": 0, "label": "front matter", "kind": "front_matter", "occurred_at": None},
          {"start": len(front), "label": "CHAPTER I", "kind": "body", "occurred_at": "1900"}]

# at a cap of 6 words the preface stays whole; the chapter is two parts, each with its kind, date and part number
assert split(text, pieces, cap=6) == [
    pieces[0],
    {"start": len(front), "label": "CHAPTER I (part 1 of 2)", "kind": "body", "occurred_at": "1900"},
    {"start": text.index("Paragraph 2"), "label": "CHAPTER I (part 2 of 2)", "kind": "body", "occurred_at": "1900"}]

# the cap is 4,000 words unless another is given
whole = [{"start": 0, "label": "all", "kind": "body", "occurred_at": None}]
assert len(split("word " * 4000, whole)) == 1 and len(split("word " * 4001, whole)) == 2

print("split: ok")
