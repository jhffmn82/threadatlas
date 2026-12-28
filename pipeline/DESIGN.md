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

- A fact is V1's: a subject, a predicate, an object that is an entity or a value, qualifiers, a date, and a
  verbatim quote with its offsets in the document's text.
- A claim lists the facts it was made from.
- The store keeps V1's tables, so V1's retrieval and wiki builder read it unchanged.
- A fact's text form (subject, predicate, object, qualifiers) and the source text are both indexed. A hit on
  either leads to the fact's row.
- A unit has a kind: its region kind in a document that was read, the speaker in a chat turn. A document record
  has no `sha256`, `ingested_at` or `loader`.

## Blocks

A block is one function with one job.

Shared, in `shared.py`:

| Block | Job | Used by |
|---|---|---|
| `ask` | One model call: a prompt and the shape of the reply go in, a checked reply comes out, or, after five tries, the call fails. Each reply that fits is kept, so a rerun reads it back, and so are the tokens of every paid reply. | every stage |
| `run_all` | Run many calls side by side in a rolling pool. | every stage |
| `write_records`, `read_records` | Write a run's records to one file a type when the run ends, and read them back. | every stage |
| `sentences` | The start and end of each sentence of a text. | extractor, `cut`, merge |
| `cut` | Cut a text into even parts of about a given number of words, each cut at a natural break. | extractor, ingestor |
| `find` | Find a quote in a text and return where it is and how it was found, or why it was not. | ingestor |
| `surface_spans` | Each place a name stands in a text as whole words. | ingestor |
| `embed` | Text to vector. | ingestor, merge, retrieval |

`ask` reaches the model through its route: `codex`, the Codex command line on a ChatGPT subscription, or `openai`,
the paid API, for Kaggle. No other code knows which it is.

Extractor, in `extractor.py`:

1. `load`: a file to its text, one loader per file format. A chat comes with its units, one a turn.
2. `number`: number the lines the model will point at, or the sentences of a text with almost no line breaks.
3. `locate`: the line a pointer names, checked by its copied words, and the place where they begin.
4. `outline`: the model names the source class, title, author, date, works, regions and pieces, each by a numbered
   line and its copied words, and code checks every pointer. A text over 300,000 characters is read in even parts,
   and a part where one piece holds over 60% is asked again.
5. `split`: code cuts a piece over 4,000 words into near-even parts at natural breaks.
6. `merge`: the model joins a piece under 100 words to the piece before or after it.
7. `group`: the model groups consecutive pieces into units under 4,000 words, each of one kind. It is shown where
   each work begins.
8. `units`: where each unit starts to unit records that cover the text.
9. `write`: the document's record and a record for each of its units.
10. `extract`: the blocks run over every file in a folder, six at a time, to `documents.jsonl` and `units.jsonl`.
    A file that fails is left out and named, and the others go on.

Where it differs from V1:

- `split` is code where V1 asked the model, whose breaks left parts very uneven.
- A long text is outlined in parts; V1 sent it whole. An outline is asked again only when one piece holds most of
  a part.
- A document has the one date its own page states; V1 also looked dates up on the web.
- A date typed in the wrong form, such as `830~` or `~0100`, is put right; V1 dropped it.
- The outline prompt says a translator or an editor is not the author, and takes the date from the line "This work was
  written ..." when there is one; V1's did neither.
- The outline does not ask for a contents count or a separate publication.
- A label is at most 80 characters.
- A unit with no heading is named by its first 80 characters; V1 called it "opening".
- A unit may start inside a numbered line, at its copied words.
- A joined piece keeps every heading in it, and a join has no size limit.
- The `group` prompt drops V1's "a unit is all body, or all notes, or all appendix", which made the model group a
  paper's whole body.
- The `group` prompt says never to join two works; V1 cut a unit where the date changed, and it dated each work.
- A sentence ends at a stop, any punctuation after it, then white space; V1 ended it at the stop.
- A file that only looks like JSON is read as text, and a chat with no session id is left out.

Ingestor, in `ingestor.py`. It is V1's ingestor with facts read in windows.

1. `skip`: leave out the units that are not the work, each judged on its first 500 words.
2. `entities`: per unit, the entities the text names, each major or minor.
3. `facts`: per window of about 500 words, facts with a verbatim quote, kept when `find` locates it.
4. `cells`: per unit, a summary and a line for each major entity.
5. `session`: a chat is read in one call per stretch of turns, each fact tied to its turn.
6. `salience`: a chat's entities each get a kind and are marked major or minor, in one call.
7. `reconcile`: the units' entities to the document's. A judge sorts the entities that share a name, one group
   for each individual; other pairs go to a judge, at most five times an entity; every decision is logged.
8. `abstracts`: one for the document and one for each major entity, several entities to a call.
9. `claims`: per major entity with four or more facts, each claim listing the facts it was made from.
10. `verify`: a fact its passage does not state stands, is reworded or is dropped.
11. `write`: the document's records, each fact filed by its wording after `verify`.
12. `chat_entities`: a chat's entities. The same name in two turns is one entity, with no judge.
13. `ingest`: the blocks run over one document, in order.

Where it differs from V1:

- Facts are read in windows of about 500 words; V1 read a whole unit in one call.
- `skip` judges each unit; V1 judged whole kinds by their units' first lines, and never left out more than half.
- The prompts for entities, facts, chats, salience and the judge are shorter.
- The prompt for entities asks for ideas as well as people and things.
- An empty list of entities or facts is asked for again, at most twice.
- A judge sorts the entities that share a name; V1 joined those of one kind with no judge.
- `reconcile` matches a name to a name or a surface form, never two surface forms, and what an entity is said to
  be never offers a pair.
- The judge says same or different; V1 also let it say unsure and asked again.
- The judge also sees about 40 words of the text around each entity, and each pair's two dossiers stand together;
  V1 showed no text and listed the pairs by number.
- After the rounds, the judge gets one last look at each two major entities that share a name and that it hasn't
  judged as they stand, even when one unit lists both; V1 never asked again about a pair it had called different.
- A node keeps every name its entity had; V1 kept twelve.
- An abstract is at most 400 words; V1 also held it to half the length of its records.
- One call writes the abstracts of several entities; V1 made a call for each.
- A claim always has its entity as the subject; V1 marked the facts that had it as the object, and some claims
  kept their wording.
- There are no attributes, contradictions or candidate records.
- A fact about a minor entity that points at no major one is stored on the document as `mentioned`, with its
  unit; V1 did this only in chats.
- A fact about a thing its unit's entity list left out is kept and filed the same way; V1 dropped it.
- `verify` records which pass dropped a fact.
- `verify` rechecks only a fact it reworded; V1 also rechecked one the second look upheld.
- A fact has no `valid_from`, `author`, `tier` or `rank`.

Global merge, in `merge.py`:

1. `load`: every document's records into V1's tables. A quote that is not its text at its offsets stops the load.
2. `read`: each entity as matching and the judge see it: its names, its summary or facts, and the names beside it.
3. `offer`: up to five parents an entity might belong to. Those that share a name with it come first, a name being one
   with a capital letter or a digit; then those at similarity 0.80 or more.
4. `judge`: one call shows an entity with all its offers and picks one or none.
5. `place`: documents go one at a time, oldest first. An entity joins the parent picked, or founds one.
6. `other_names`: the light model gives the other names each parent goes by, 40 parents to a call.
7. `join`: parents that share a name, or where one holds another name of the other, and that have not been compared are
   judged a pair a call, and united when they are one thing.
8. `describe`: a parent's name, its kind and a line for each of its entities. The same call names the entities that are
   something else: they leave, are judged again, and never share a parent with the ones that stayed. A parent that lost
   or gained an entity is written again, until none leaves.
9. `save`: the parents, and each entity's link to its parent. A person whose chats were read is one parent.
10. `weigh`: how much of a book or paper each parent is, which says how related two of them are.
11. `belongs`: one call shows a book or paper with up to five bodies of work and picks one or none.
12. `shelve`: the books and papers into bodies of work, one at a time, oldest first; then the bodies are compared.
13. `catalogue`: each body of two works or more gets a name, a description and subgroups, for the wiki.
14. `chunk`: each unit cut into chunks of 256 tokens, with the facts each one holds.
15. `index`: facts, summaries and chunks into the keyword and vector indexes.
16. `merge`: the blocks run in order, to `threadatlas.sqlite`, `threadatlas.npy` and `verdicts.jsonl`.

Where it differs from V1:

- Documents are placed one at a time and the parents joined once, at the end; V1 placed 32 side by side and joined after
  each tenth of the corpus.
- Parents are also compared by the other names the model knows them by; V1 compared only those that shared a name, so
  Demeter and Ceres never met.
- The judge sees all of an entity's offers in one call; V1 took a call for each, up to five.
- Only an entity's names are matched as names; V1 also matched its surface forms.
- An accent is dropped and its letter kept; V1 dropped the letter, so "Brahmâ" matched "Brahm".
- An "is a" fact never unites two entities; V1 put such a pair to the judge.
- Two entities the ingestor's judge called different never share a parent; V1 did not check.
- `describe` has the model write every entity's line; V1 stopped at a parent's first twenty.
- An entity matched by mistake is taken out when its parent is written; V1 never undid a match.
- The judge's model writes the parents, because the light one left Isis with Demeter; V1 used the light one.
- A chunk stays inside one unit and carries its id; V1 cut across the whole document.
- Sentences are cut with the shared `sentences`; V1 had its own rule.
- `belongs` shows every body in one call, by its works' titles; V1 took a call for each, and showed its name and
  description.
- Bodies are compared once and named last; V1 did both after each tenth of the corpus.
- Chats get no collections; V1 grouped them by topic.
- A body with only one subgroup is stored without it; V1 stored it.
- `load` does not clear LongMemEval's answer marks, as V1's did; that belongs to the step that makes the files.

Retrieval, in `retrieval.py`:

1. `search`: the records closest to the question by meaning, and those that share its words.
2. `fuse`: the two ranked lists to one pool of records with values.
3. `walk`: add what the graph links to the best of the pool. A fact links to both of its entities, and a chunk to its unit.
4. `rerank`: a cross-encoder's ranking joined with the pool's own.
5. `bundle`: group the pool into items, such as an entity's summary in a unit with its facts there.
6. `render`: a bundle as text: each fact's line, then the numbered passages it was read from.
7. `pack`: whole bundles, best first, up to the token budget.
8. `retrieve`: a question to its packet, through all of these.

Where it differs from V1:

- A fact links to both of its entities; V1 linked it to its subject alone.
- A chunk links to its unit's summaries, and they link to it; V1 linked a chunk only to its facts.
- The reranker is on, and its ranking is joined with the pool's; V1 left it off, or let it replace the order.
- A fact's line is shown with its passage; V1 showed the passage alone.
- A chunk is headed by its unit's name and date; V1 gave its number.
- A chunk whose text is already shown is left out; V1 printed a pointer to it.
- The settings V1 used only for side comparisons are gone: a similarity floor, date order, passage width and searching
  by one list alone.

Harness, in `run.py`: `python pipeline/run.py <documents> <out> <calls>` takes a folder of documents to a store on the
Codex subscription.

1. `weekly`: how much of the week's Codex limit is used and when it resets, read with no model call.
2. `paced`: a route that holds every call once a given share of the week is used, until the limit resets.
3. `build`: every file through `extract`, each document through `ingest` one at a time, and, once every file is in, all
   of them through `merge` to one store. A file that fails is named, the others go on, and the same command tries it
   again.

A run that stops is carried on by the same command, from the replies kept in `calls`. Stores that share a `calls` file
ask for a reply once.

`books.ps1` runs it as a Windows task that comes back after a failure or a restart of the PC, until the store is made or
`run.py` has failed three times in a row.

`build` takes the model a store is searched with: `bge-small` unless told, and `bge-large` for GraphRAG-Bench. The store
names its model, and a question is embedded with the same one. Names are always compared with `bge-small`.

GraphRAG-Bench, in `bench.py`:

1. `benchmark`: one of its sets, `medical` or `novel`, as a folder of documents and its questions.
2. `packets`: for each question, about 12,000 tokens of records from its own document.
3. `answers`: the reader's answer to each question, from its packet.
4. `score`: the benchmark's own evaluator, unchanged, in an environment of its own.
5. `board` and `bill`: the leaderboard's figures, and what each stage of the run paid.

## Code rules

- One commit a block.
- A model call that fails is made again, up to five tries. If it still fails, its document is left out and named, or the
  merge stops. It is never read as an empty answer.
- No guard, retry or fallback without a failure that was seen.
- No branch for one corpus. File formats are told apart in `load` and nowhere else.
- A comment says what the code does, not how it came to be.
- Settings are arguments.
