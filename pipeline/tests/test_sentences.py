"""sentences: a text to the span of each sentence."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from shared import sentences

text = 'He paid 3.5 dollars. "Go!" she said.\n\nThen he left '
got = sentences(text)

# a stop ends a sentence when white space follows it or the marks after it; a stop inside a number does not
assert [text[s:e] for s, e in got] == ["He paid 3.5 dollars.", '"Go!"', "she said.", "Then he left"]

# a text with no words has no sentences
assert sentences(" \n") == []

print("sentences: ok")
