"""
pipeline/search_db.py
=====================
Database helpers for the RAG search pipeline.

Two entry points:
  - get_entity_by_name()  → exact, then fuzzy, lookup of a named entity
  - vector_search()       → pgvector cosine similarity across all tables
"""
from __future__ import annotations

import re

import psycopg2
import numpy as np

from pipeline import db, embed


# ------------------------------------------------------------------
# Name lookup (exact first, then fuzzy)
# ------------------------------------------------------------------
_LOOKUPS = [
    ("movie",        "movies",        "title"),
    ("character",    "characters",    "name"),
    ("relationship", "relationships", "label"),
    ("song",         "songs",         "title"),
]


_MIN_FUZZY_CHARS = 3     # shorter queries only match exactly
_MIN_COVERAGE = 0.5      # query words must make up at least half of the matched name


# Words that carry no identity in a name; "&" is read as "and", so "Batman & Joker" == "Batman and the Joker".
_STOPWORDS = {"and", "the", "of"}


# Words users add around a name ("rancho and farhan relationship", "the song Believer"). They describe the
# kind of record, not its name, so they are dropped from the QUERY side only; stored names keep them.
_QUERY_NOISE = {
    "relationship", "relationships", "dynamic", "dynamics", "duo", "pair", "friendship", "bond", "connection",
    "character", "characters", "movie", "movies", "film", "films", "song", "songs", "between",
}


def _words(text: str, query: bool = False) -> list[str]:
    """
    Lowercase words with punctuation removed, "&" read as "and", and stopwords dropped.
    With query=True it also drops possessives ("farhan's" -> "farhan") and descriptive words.
    """
    t = text.lower().replace("&", " and ")
    if query:
        t = re.sub(r"['\u2019]s\b", "", t)
    n = "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in t)
    words = [w for w in n.split() if w not in _STOPWORDS]
    return [w for w in words if w not in _QUERY_NOISE] if query else words


def _normalise(name: str) -> str:
    return " ".join(_words(name))


def _fuzzy_score(query: str, candidate: str) -> float | None:
    """
    Score how well `candidate` matches `query`, or None if it isn't a match.

    Every query word must appear in the candidate as a WHOLE word (so "Up" does
    not match "Superman"), and the query words must cover at least half of the
    candidate's words (so "Up" does not match "Pump It Up"). Bracketed parts of
    the candidate such as "(feat. X)" are ignored when counting, and "and" / "&" /
    "the" / "of" are ignored on both sides ("Cooper and Murph" matches "Cooper & Murph").
    """
    q = _words(query, query=True)
    if not q or len(" ".join(q)) < _MIN_FUZZY_CHARS:
        return None
    c = _words(re.sub(r"[\(\[].*?[\)\]]", " ", candidate))
    if not c or not all(w in c for w in q):
        return None
    coverage = len(set(q)) / len(set(c))
    return coverage if coverage >= _MIN_COVERAGE else None


_TYPE_ALIASES = {"movies": "movie", "characters": "character", "relationships": "relationship", "songs": "song"}


def _norm_type(entity_type: str | None) -> str | None:
    t = (entity_type or "").strip().lower()
    t = _TYPE_ALIASES.get(t, t)
    return t if t in {lk[0] for lk in _LOOKUPS} else None


def get_entity_by_name(
    conn: psycopg2.extensions.connection,
    name: str,
    prefer_type: str | None = None,
) -> dict | None:
    """
    Find one entity (movie, character, relationship or song) matching `name`.

    Every record whose name equals `name` (case-insensitive) or fuzzy-matches it
    (whole words, see _fuzzy_score: "Joker" ~ "The Joker", "Dr Brand" ~ "Dr. Amelia
    Brand", "Cooper and Murph" ~ "Cooper & Murph") is a candidate. The best is chosen by
        1. match quality   (an exact name or a full-coverage match beats a partial one),
        2. `prefer_type`   (the type the question's intent names, e.g. "character"),
        3. exact over fuzzy, then the shorter name, then table order.
    So when several record types share a name, the intended type wins ("Joker" the
    character over "Joker" the movie), but a wrong type guess never beats a clearly better match.

    Returns a dict with keys: id, type, name, description, core_emotional_logic
    or None if nothing is found.
    """
    prefer = _norm_type(prefer_type)
    tokens = _words(name, query=True)
    fuzzy_ok = bool(tokens) and len(" ".join(tokens)) >= _MIN_FUZZY_CHARS
    best = None  # (key, entity)
    with conn.cursor() as cur:
        for entity_type, table, col in _LOOKUPS:
            where, params = f"LOWER({col}) = LOWER(%s)", [name]
            if fuzzy_ok:
                where += " OR (" + " AND ".join([f"LOWER({col}) LIKE %s"] * len(tokens)) + ")"
                params += [f"%{t}%" for t in tokens]
            cur.execute(
                f"SELECT id, {col}, description, core_emotional_logic FROM {table} WHERE {col} IS NOT NULL AND ({where})",
                params,
            )
            for row in cur.fetchall():
                exact = row[1].strip().lower() == name.strip().lower()
                quality = 1.0 if exact else (_fuzzy_score(name, row[1]) if fuzzy_ok else None)
                if quality is None:
                    continue
                key = (quality, entity_type == prefer, exact, -len(row[1]))
                if best is None or key > best[0]:
                    best = (key, _row_to_entity(entity_type, row))
    return best[1] if best else None


def _row_to_entity(entity_type: str, row: tuple) -> dict:
    return {
        "id":                  str(row[0]),
        "type":                entity_type,
        "name":                row[1],
        "description":         row[2],
        "core_emotional_logic": row[3],
    }


# ------------------------------------------------------------------
# Vector similarity search
# ------------------------------------------------------------------
# Fetch this many times top_k rows so that, after dropping repeated rows, top_k distinct ones remain.
_DUP_FACTOR = 5


def _dup_key(entity_type: str, name: str) -> tuple[str, str]:
    return entity_type, " ".join((name or "").lower().split())


def vector_search(
    conn: psycopg2.extensions.connection,
    query_text: str,
    filter_type: str | None = None,
    top_k: int = 5,
    exclude_id: str | None = None,
) -> list[dict]:
    """
    Embed `query_text` and run a cosine similarity search across all tables,
    returning distinct entries (repeated rows of the same entry are collapsed).

    Args:
        conn:        Open psycopg2 connection.
        query_text:  The search string to embed (should be a dense description,
                     NOT the raw user question).
        filter_type: Optional – one of "movies", "characters",
                     "relationships", "songs" to restrict the search.
        top_k:       Number of results to return.
        exclude_id:  Optional – id of an entity to leave out (the reference
                     entity, so it doesn't come back as its own match).

    Returns:
        List of dicts: {type, name, description, core_emotional_logic, similarity}
    """
    query_vec = embed.embed_text(query_text, is_query=True)
    vec = db._vec(query_vec)

    # Build the UNION ALL query — optionally filter to one table
    subqueries = {
        "movies":        "SELECT id, 'movie'        AS type, title        AS name, description, core_emotional_logic, text_embedding FROM movies",
        "characters":    "SELECT id, 'character'    AS type, name         AS name, description, core_emotional_logic, text_embedding FROM characters",
        "relationships": "SELECT id, 'relationship' AS type, label        AS name, description, core_emotional_logic, text_embedding FROM relationships",
        "songs":         "SELECT id, 'song'         AS type, title || ' — ' || artist AS name, description, core_emotional_logic, text_embedding FROM songs",
    }

    if filter_type and filter_type in subqueries:
        union_sql = subqueries[filter_type]
    else:
        union_sql = "\n    UNION ALL\n    ".join(subqueries.values())

    sql = f"""
    WITH combined AS (
        {union_sql}
    )
    SELECT type, name, description, core_emotional_logic,
           1 - (text_embedding <=> %s::vector) AS similarity
    FROM combined
    WHERE text_embedding IS NOT NULL
      AND (%s::text IS NULL OR id::text <> %s)
    ORDER BY similarity DESC
    LIMIT %s;
    """

    with conn.cursor() as cur:
        # The reference entity may exist in several identical rows: leave out every copy, not just one id.
        excluded: set[tuple[str, str]] = set()
        if exclude_id:
            cur.execute(f"WITH combined AS ({union_sql}) SELECT type, name FROM combined WHERE id::text = %s", (exclude_id,))
            excluded = {_dup_key(t, n) for t, n in cur.fetchall()}
        cur.execute(sql, (vec, exclude_id, exclude_id, top_k * _DUP_FACTOR))
        rows = cur.fetchall()

    # Identical rows are in the table more than once; keep the best-scoring copy of each.
    results, seen = [], set(excluded)
    for row in rows:
        key = _dup_key(row[0], row[1])
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "type":                row[0],
            "name":                row[1],
            "description":         row[2],
            "core_emotional_logic": row[3],
            "similarity":          float(row[4]),
        })
        if len(results) == top_k:
            break
    return results
