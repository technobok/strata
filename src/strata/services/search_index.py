"""Full-text search over datamodules (migration 0017, user decision 19, 2026-11-27).

``datamodule_search`` (FTS5, trigram) holds each datamodule's path, description,
tags and build script, and its reports' names, descriptions and SQL. SQLite
triggers keep it fresh (any write to those columns, a tag link, a tag rename, a
delete), so nothing here is called on a save; ``reindex`` rebuilds it all
(``strata-admin reindex``) should it ever drift.

A search matches substrings ignoring case: each word of 3 or more characters must
appear somewhere in the datamodule (shorter words are ignored, as the trigram
index cannot match them). The snippet is made here, from the column that matched,
escaped, with the words marked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from markupsafe import Markup, escape

from strata.db import get_db, transaction

MIN_CHARS = 3
TOO_SHORT = f"Type at least {MIN_CHARS} characters to search."
SNIPPET_CHARS = 60  # either side of the first word found

# The index's columns in the order a snippet prefers them, with how each is named.
_COLUMNS = (
    ("path", "path"),
    ("description", "description"),
    ("tags", "tags"),
    ("reports", "a report"),
    ("script", "build script"),
)


@dataclass
class Hit:
    datamodule_id: int
    where: str  # which part matched: "build script", "a report", ...
    snippet: Markup


def words(q: str) -> list[str]:
    """The words of a search the index can match (3 characters or more)."""
    return [w for w in q.split() if len(w) >= MIN_CHARS]


def _match_expression(found: list[str]) -> str:
    # Each word quoted as a phrase (a trigram phrase is a substring), all required.
    return " AND ".join('"' + w.replace('"', '""') + '"' for w in found)


def _snippet(text: str, found: list[str]) -> Markup | None:
    folded = text.casefold()
    starts = [i for w in found if (i := folded.find(w.casefold())) >= 0]
    if not starts:
        return None
    first = min(starts)
    lo, hi = max(0, first - SNIPPET_CHARS), min(len(text), first + SNIPPET_CHARS)
    window = " ".join(text[lo:hi].split())
    pattern = re.compile("|".join(re.escape(w) for w in found), re.IGNORECASE)
    marked, pos = [], 0
    for m in pattern.finditer(window):
        marked.append(escape(window[pos : m.start()]))
        marked.append(Markup("<mark>{}</mark>").format(m.group(0)))
        pos = m.end()
    marked.append(escape(window[pos:]))
    return Markup("{}{}{}").format(
        "…" if lo > 0 else "", Markup("").join(marked), "…" if hi < len(text) else ""
    )


def search(q: str) -> dict[int, Hit] | None:
    """The datamodules matching ``q``, by id, each with where and a snippet; None when
    ``q`` has no word the index can match (the caller shows TOO_SHORT)."""
    found = words(q)
    if not found:
        return None
    rows = (
        get_db()
        .execute(
            "SELECT rowid, path, description, tags, reports, script FROM datamodule_search "
            "WHERE datamodule_search MATCH ? ORDER BY rank",
            (_match_expression(found),),
        )
        .fetchall()
    )
    hits: dict[int, Hit] = {}
    for row in rows:
        dm_id = int(row[0])  # type: ignore[arg-type]
        for (_column, label), text in zip(_COLUMNS, row[1:], strict=True):
            snippet = _snippet(str(text or ""), found)
            if snippet is not None:
                hits[dm_id] = Hit(dm_id, label, snippet)
                break
        else:  # the index matched where casefold() finds nothing (some non-ASCII case)
            hits[dm_id] = Hit(dm_id, "", Markup(""))
    return hits


def reindex() -> int:
    """Rebuild the whole index from the tables; return how many datamodules it holds."""
    with transaction() as cur:
        cur.execute("DELETE FROM datamodule_search")
        cur.execute(
            "INSERT INTO datamodule_search (rowid, path, description, tags, script, reports) "
            "SELECT id, path, description, tags, script, reports FROM datamodule_search_source"
        )
        row = cur.execute("SELECT COUNT(*) FROM datamodule_search").fetchone()
    return int(row[0]) if row else 0
