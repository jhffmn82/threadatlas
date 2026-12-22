"""The blocks every stage uses."""
import re

SENTENCE = re.compile(r"\S.*?(?:[.!?](?:[^\w\s]|_)*(?=\s)|(?=\s*\Z))", re.S)


def sentences(text):
    """The (start, end) of each sentence. A sentence ends at a stop, any marks after it, then white space."""
    return [m.span() for m in SENTENCE.finditer(text)]


def cut(text, cap):
    """The (start, end) of each part of a text cut into even parts of about `cap` words. Each cut moves to the
    nearest paragraph that starts within a tenth of a part of it, else the nearest sentence, else the nearest
    line, else it stays at its word."""
    words = [m.start() for m in re.finditer(r"\S+", text)]
    parts = -(-len(words) // cap)
    breaks = [[m.end() for m in re.finditer(r"\n\s*\n\s*", text)],
              [start for start, _ in sentences(text)],
              [m.end() for m in re.finditer(r"\n\s*", text)]]
    cuts = [0]
    for k in range(1, parts):
        at, reach = k * len(words) // parts, len(words) // (parts * 10)
        low, even, high = words[at - reach], words[at], words[at + reach]
        for tier in breaks + [[even]]:
            near = [b for b in tier if low <= b <= high]
            if near:
                break
        cuts.append(min(near, key=lambda b: abs(b - even)))
    return list(zip(cuts, cuts[1:] + [len(text)]))
