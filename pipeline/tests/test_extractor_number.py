"""number: the lines of a text the model can point at, or its sentences when it has no lines to speak of."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from extractor import number

# every line that is not blank is numbered, whole
text = "CHAPTER I\r\n\r\n  Dorothy lived in Kansas.\n   \nThe End\n"
assert [text[s:e] for s, e in number(text)] == ["CHAPTER I\r", "  Dorothy lived in Kansas.", "The End"]

# a text with almost no line breaks is numbered by sentence, and a closing quote stays with its sentence
text = 'She said, "Go." He went. Then silence'
assert [text[s:e] for s, e in number(text)] == ['She said, "Go."', "He went.", "Then silence"]

# so is a text broken at every word
text = "Knowledge\ngraphs\nhelp.\nThey\nscale.\n"
assert [text[s:e] for s, e in number(text)] == ["Knowledge\ngraphs\nhelp.", "They\nscale."]

# a text with no words has nothing to point at
assert number(" \n") == []

print("number: ok")
