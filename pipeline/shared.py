"""The blocks every stage uses."""
import re

SENTENCE = re.compile(r"\S.*?(?:[.!?][^\w\s]*(?=\s)|(?=\s*\Z))", re.S)


def sentences(text):
    """The (start, end) of each sentence. A sentence ends at a stop, any marks after it, then white space."""
    return [m.span() for m in SENTENCE.finditer(text)]
