"""Offline tests for pipeline/search_db.py. Run:  python tests/test_search_db.py   (no DB, no model)"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import embed, search_db
from pipeline.search_db import _fuzzy_score


def test_fuzzy_matches_whole_words_only():
    assert _fuzzy_score("Joker", "The Joker") == 1.0
    assert _fuzzy_score("the joker", "The Joker") == 1.0
    assert _fuzzy_score("Dr Brand", "Dr. Amelia Brand") is not None
    assert _fuzzy_score("Hawayein", 'Hawayein (From "Jab Harry Met Sejal")') == 1.0
    for q, c in [("Up", "Superman"), ("Her", "Hermione"), ("Her", "Mother"), ("Joker", "OK"), ("Up", "Pump It Up")]:
        assert _fuzzy_score(q, c) is None, (q, c)
    assert _fuzzy_score("it", "It") is None            # too short to fuzzy-match


def test_and_ampersand_and_the_are_ignored():
    for q, c in [("Batman and the Joker", "Batman & Joker"), ("Batman and Joker", "Batman & Joker"),
                 ("Batman & Joker", "Batman & Joker"), ("Cooper and Murph", "Cooper & Murph"),
                 ("Pride and Prejudice", "Pride & Prejudice"), ("The Joker", "Joker"),
                 ("Lord of the Rings", "The Lord of the Rings")]:
        assert _fuzzy_score(q, c) == 1.0, (q, c)
    assert _fuzzy_score("Batman and the Joker", "Batman & Alfred") is None     # different pair
    assert _fuzzy_score("and the of", "Batman & Joker") is None                # nothing left to match on
    assert _fuzzy_score("Cooper and Murph", "Cooper & Brand") is None


def test_descriptive_words_and_possessives_in_the_query_are_ignored():
    for q in ["rancho and farhan relationship", "Rancho and Farhan's relationship", "rancho & farhan friendship",
              "the relationship between Rancho and Farhan", "farhan and rancho duo"]:
        assert _fuzzy_score(q, "Rancho & Farhan") == 1.0, q
    assert _fuzzy_score("rancho and farhan relationship", "Rancho & Virus") is None     # a different pair
    assert _fuzzy_score("interstellar movie", "Interstellar") == 1.0
    assert _fuzzy_score("song of the sea movie", "Song of the Sea") is not None         # stored names keep their words
    assert _fuzzy_score("the relationship", "Rancho & Farhan") is None                  # nothing left to match on


class FakeCursor:
    """Answers the two queries vector_search makes."""

    def __init__(self, rows, excluded_rows):
        self.rows, self.excluded_rows, self.last = rows, excluded_rows, None

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def execute(self, sql, params=None):
        self.last = "lookup" if "WHERE id::text = %s" in sql else "search"
        self.params = params

    def fetchall(self):
        return self.excluded_rows if self.last == "lookup" else self.rows


class FakeConn:
    def __init__(self, rows, excluded_rows=()):
        self.cur = FakeCursor(rows, list(excluded_rows))

    def cursor(self): return self.cur


def _row(name, sim, t="song"):
    return (t, name, "desc", "logic", sim)


def test_repeated_rows_are_collapsed_and_top_k_is_still_filled():
    embed.embed_text = lambda text, is_query=False: [0.0] * 768
    rows = [_row("A — X", .9), _row("A — X", .9), _row("A — X", .89), _row("B — Y", .8), _row("C — Z", .7), _row("D — W", .6)]
    out = search_db.vector_search(FakeConn(rows), "q", top_k=3)
    assert [r["name"] for r in out] == ["A — X", "B — Y", "C — Z"]
    assert out[0]["similarity"] == 0.9                       # the best-scoring copy is the one kept


def test_all_copies_of_the_reference_entity_are_excluded():
    embed.embed_text = lambda text, is_query=False: [0.0] * 768
    rows = [_row("Alfred", .9, "character"), _row("Alfred", .88, "character"), _row("Bruce", .8, "character")]
    conn = FakeConn(rows, excluded_rows=[("character", "Alfred")])
    out = search_db.vector_search(conn, "q", top_k=5, exclude_id="some-id")
    assert [r["name"] for r in out] == ["Bruce"]


def test_same_name_in_different_tables_is_not_a_duplicate():
    embed.embed_text = lambda text, is_query=False: [0.0] * 768
    rows = [_row("Coco", .9, "movie"), _row("Coco", .8, "character")]
    assert len(search_db.vector_search(FakeConn(rows), "q", top_k=5)) == 2


def test_fetches_extra_rows_to_make_up_for_duplicates():
    embed.embed_text = lambda text, is_query=False: [0.0] * 768
    conn = FakeConn([_row("A", .9)])
    search_db.vector_search(conn, "q", top_k=4)
    assert conn.cur.params[-1] == 4 * search_db._DUP_FACTOR


class TableCursor:
    """Answers get_entity_by_name's per-table query with every row of that table (scoring is done in Python)."""

    def __init__(self, tables):
        self.tables, self.rows = tables, []

    def __enter__(self): return self
    def __exit__(self, *a): return False

    def execute(self, sql, params=None):
        import re as _re
        self.rows = self.tables.get(_re.search(r"FROM (\w+)", sql).group(1), [])

    def fetchall(self): return self.rows


class TableConn:
    def __init__(self, **tables):
        self.tables = {k: [(f"{k}-{i}", n, "desc", "logic") for i, n in enumerate(v)] for k, v in tables.items()}

    def cursor(self): return TableCursor(self.tables)


def _lookup(conn, name, prefer=None):
    e = search_db.get_entity_by_name(conn, name, prefer_type=prefer)
    return (e["type"], e["name"]) if e else None


def test_shared_name_resolves_to_the_intended_type():
    conn = TableConn(movies=["Joker"], characters=["The Joker", "Arthur Fleck / Joker"])
    assert _lookup(conn, "Joker") == ("movie", "Joker")                       # no hint: exact match, movies first
    assert _lookup(conn, "Joker", "character") == ("character", "The Joker")  # hint wins at equal quality
    assert _lookup(conn, "Joker", "movie") == ("movie", "Joker")
    assert _lookup(conn, "Joker", "characters") == ("character", "The Joker")  # plural form is accepted


def test_a_wrong_type_hint_never_beats_a_clearly_better_match():
    conn = TableConn(movies=["Interstellar"], songs=["Interstellar Overdrive"])
    assert _lookup(conn, "Interstellar", "song") == ("movie", "Interstellar")  # partial song < exact movie


def test_hint_falls_back_when_that_type_has_no_match():
    conn = TableConn(movies=["Titanic II"], characters=["Jack Dawson"])
    assert _lookup(conn, "Jack Dawson", "movie") == ("character", "Jack Dawson")
    assert _lookup(conn, "Nobody Here", "movie") is None


def test_unknown_hint_is_ignored_and_pairs_with_and_still_match():
    conn = TableConn(movies=["Joker"], relationships=["Batman & Joker", "Batman & Alfred"])
    assert _lookup(conn, "Joker", "banana") == ("movie", "Joker")
    assert _lookup(conn, "Batman and the Joker", "relationship") == ("relationship", "Batman & Joker")
    assert _lookup(conn, "Batman and the Joker") == ("relationship", "Batman & Joker")


def test_stopword_only_names_match_nothing():
    conn = TableConn(movies=["The Who"], characters=["Of Mice"])
    assert _lookup(conn, "and the of") is None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("ok  ", fn.__name__)
    print(f"{len(fns)} tests passed")
