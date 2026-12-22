"""A question to the records that answer it, packed for a reader."""
import sqlite3
from pathlib import Path

import numpy

from shared import read_records


def open_store(folder, extracted):
    """The store in `folder`, with each document's text and each unit's (start, end) from the folder `extracted`.
    `records` is every record that has a vector, in name order, and `record_of_row` gives each vector's place in it."""
    db = sqlite3.connect(Path(folder, "threadatlas.sqlite"))
    rows = db.execute("select record, doc_id, record_id from vec_row order by row").fetchall()
    records = sorted(set(rows))
    place = {record: i for i, record in enumerate(records)}
    return {"db": db, "records": records, "record_of_row": numpy.array([place[row] for row in rows]),
            "vectors": numpy.load(Path(folder, "threadatlas.npy")).astype(numpy.float32),
            "texts": {d["doc_id"]: d["text"] for d in read_records(extracted, "document")},
            "bounds": {u["unit_id"]: (u["start"], u["end"]) for u in read_records(extracted, "unit")}}
