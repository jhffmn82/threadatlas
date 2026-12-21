# The ThreadAtlas pipeline

Three stages turn documents into the store that retrieval and the wiki read:

1. **Extractor**: a file to a document and its units.
2. **Ingestor**: units to entities, facts, summaries and claims.
3. **Global merge**: every document's records to one store.

The design is V1's, the notebooks in `development_code/`. This folder is that design built again from small
blocks.

## When a change from V1 is allowed

A change may alter how much the model is shown, in what order, and how calls are run and stored. It may not add
a rule about what a text contains. Kinds, names and identity are the model's decisions as it reads.

## Records

- A fact is V1's: a subject, a predicate, an object that is an entity or a value, qualifiers, a date, an author,
  and a verbatim quote with its offsets in the document's text.
- A claim lists the facts it was made from.
- The store keeps V1's tables, so V1's retrieval and wiki builder read it unchanged.
- A fact's text form (subject, predicate, object, qualifiers) and the source text are both indexed. A hit on
  either leads to the fact's row.

## Blocks

A block is one function with one job and its own test.

Shared, in `shared.py`:

| Block | Job | Used by |
|---|---|---|
| `ask` | One model call: a prompt and the shape of the reply go in, a checked reply comes out, or the run stops. Each call is stored, so a rerun reads it back. | every stage |
| `run_all` | Run many calls side by side in a rolling pool. | every stage |
| `records` | Read and write each record type, with its fields named in one place. | every stage |
| `cut` | Cut a stretch of text into bounded pieces at sentence ends. | extractor, ingestor, merge |
| `find` | Find a quote in a text and return where it is. | extractor, ingestor, merge |
| `embed` | Text to vector, each text once. | ingestor, merge, retrieval |

`ask` reaches the model through the Codex command line on a ChatGPT subscription. The route is one function, and
no other code knows which it is.

Extractor, in `extractor.py`:

1. `load`: bytes to text, one loader per file format.
2. `number`: number the lines the model will point at.
3. `outline`: the model names the title, author, date and sections.
4. `units`: sections to units.
5. `write`

Ingestor, in `ingestor.py`:

1. `entities`: per unit, the model names each entity.
2. `facts`: per window, facts with a verbatim quote, kept when `find` locates it.
3. `cells`: per unit, a summary and a line for each major entity.
4. `abstracts`: one for the document and one for each major entity.
5. `claims`: per major entity, from its facts, each claim listing them.
6. `verify`: a doubtful fact is read again in its passage.
7. `write`

Global merge, in `merge.py`:

1. `load`: refuse the load if any quote does not slice from its text.
2. `offer`: for each entity, the parents it might belong to, by name and by vector.
3. `judge`: one pair, same or different, with the verdict logged.
4. `place`: attach the entity or found a new parent.
5. `describe`: a parent's name, kind and a line per instance.
6. `index`: each fact's text, each summary and the source chunks into the keyword and vector indexes.

Tests are in `tests/`, one file a block: `test_<block>.py` for a shared block and `test_<stage>_<block>.py` for a
stage's, as in `test_extractor_load.py`. Run one with `python tests/<file>`.

## Code rules

- One commit a block: the function and its test.
- A model call that fails stops the run. It is never read as an empty answer.
- No guard, retry or fallback without a failure that was seen.
- No branch for one corpus. File formats are told apart in `load` and nowhere else.
- A comment says what the code does, not how it came to be.
- Settings are arguments.

## Not yet decided

- Ingestor: V1 stores no fact between two minor entities and logs no rejection for it.
- Merge: whether an "is a" link inside a document may unite two existing parents.
- Merge: V1 offers a parent by name only when the name has a capital letter or a digit.
