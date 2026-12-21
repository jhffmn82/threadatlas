"""cut: a text to even parts that start at natural breaks."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from shared import cut

plain = " ".join(f"w{i}" for i in range(40))
first = lambda text: [text[s:e].split()[0] for s, e in cut(text, 20)]

# 40 words at a cap of 20 are two parts; a break more than two words from word 20 does not move the cut
assert first(plain.replace("w5 ", "w5. ")) == ["w0", "w20"]

# a line that starts within two words of it takes the cut
line = plain.replace(" w21", "\nw21")
assert first(line) == ["w0", "w21"]

# a sentence that starts in reach comes before a line, and a paragraph before a sentence
sentence = line.replace("w18 ", "w18. ")
assert first(sentence) == ["w0", "w19"]
paragraph = sentence.replace(" w22", "\n\nw22")
assert first(paragraph) == ["w0", "w22"]

# the parts join back into the text, and a text within the cap is one part
assert "".join(paragraph[s:e] for s, e in cut(paragraph, 20)) == paragraph
assert cut(plain, 40) == [(0, len(plain))]

print("cut: ok")
