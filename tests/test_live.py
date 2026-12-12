"""Offline tests for live lookups: TMDB retries and failure tracking. Run: python tests/test_live.py (no network, no DB)"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from pipeline import live_enrich, rag
from pipeline.eval import harness
from pipeline.scrapers import tmdb


class _Resp:
    status_code = 200
    def raise_for_status(self): pass
    def json(self): return {}


class _FlakyClient:
    """Raises the given errors on successive calls, then succeeds."""
    def __init__(self, errors): self.errors, self.calls = list(errors), 0
    def get(self, url, params=None):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return _Resp()


def test_tmdb_retries_every_kind_of_transport_error_with_growing_waits():
    tmdb.config.TMDB_API_KEY = "test"
    waits, orig = [], tmdb.time.sleep
    tmdb.time.sleep = waits.append
    try:
        errs = [httpx.ConnectError("reset"), httpx.ReadError("dropped"), httpx.ConnectTimeout("slow"), httpx.RemoteProtocolError("bad")]
        client = _FlakyClient(errs)
        assert tmdb._get(client, "http://x").status_code == 200
        assert client.calls == 5 and waits == [1.0, 2.0, 3.0, 4.0]
    finally:
        tmdb.time.sleep = orig


def test_tmdb_gives_up_after_the_last_attempt():
    tmdb.config.TMDB_API_KEY = "test"
    orig, tmdb.time.sleep = tmdb.time.sleep, lambda s: None
    try:
        client = _FlakyClient([httpx.ConnectError("reset")] * 10)
        try:
            tmdb._get(client, "http://x")
            raise AssertionError("should have raised")
        except httpx.ConnectError:
            pass
        assert client.calls == tmdb._MAX_RETRIES
    finally:
        tmdb.time.sleep = orig


def test_enrich_live_records_why_it_returned_nothing():
    live_enrich._cache.clear()
    orig = (live_enrich.tmdb.get_movie, live_enrich.wiki.get_wikipedia_summary, live_enrich.llm_synthesize.synthesize)
    try:
        def boom(t): raise httpx.ConnectError("Connection reset by peer")
        live_enrich.tmdb.get_movie = boom
        assert live_enrich.enrich_live("Titanic", "movie") is None
        assert live_enrich.LAST_ERROR.startswith("ConnectError")

        live_enrich.tmdb.get_movie = lambda t: {"title": "Something Else Entirely"}
        assert live_enrich.enrich_live("Zzyzx Rising", "movie") is None
        assert live_enrich.LAST_ERROR == "no matching title"

        live_enrich.tmdb.get_movie = lambda t: {"title": "Titanic"}
        live_enrich.wiki.get_wikipedia_summary = lambda q: "text"
        live_enrich.llm_synthesize.synthesize = lambda kind, facts: {"description": "d", "core_emotional_logic": "l"}
        assert live_enrich.enrich_live("Titanic", "movie")["name"] == "Titanic"
        assert live_enrich.LAST_ERROR is None
    finally:
        live_enrich.tmdb.get_movie, live_enrich.wiki.get_wikipedia_summary, live_enrich.llm_synthesize.synthesize = orig
        live_enrich._cache.clear()


def test_harness_records_live_status_so_network_failures_are_visible():
    full = [{"name": "A", "type": "movie", "similarity": .7, "description": "d", "core_emotional_logic": "l"}]
    outcome = {"entity": None, "error": "ConnectError: reset"}

    def fake_retrieve(conn, client, q, **kw):
        live = bool(kw.get("live"))
        if live:
            live_enrich.LAST_ERROR = outcome["error"]
        # only the live variant can find a title that is missing from the database
        return {"intent": kw["intent"], "entity": outcome["entity"] if live else None, "search_string": q, "results": full}

    orig = (rag.step_a_extract_intent, rag.retrieve, rag.score_candidates)
    rag.step_a_extract_intent = lambda c, q: {"reference_entity": "Titanic", "reference_type": "movie"}
    rag.retrieve = fake_retrieve
    rag.score_candidates = lambda *a, **k: ("s", {})
    try:
        rec = harness.collect(None, None, "Movies similar to Titanic")
        assert rec["variants"]["rewrite+live"]["live_status"] == "ConnectError: reset"   # a network failure, visibly

        outcome.update(entity={"source": "live", "name": "Titanic"}, error=None)
        live_enrich.LAST_ERROR = None
        rec = harness.collect(None, None, "Movies similar to Titanic 2")
        assert rec["variants"]["rewrite+live"]["live_status"] == "ok"
    finally:
        rag.step_a_extract_intent, rag.retrieve, rag.score_candidates = orig
        live_enrich.LAST_ERROR = None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("ok  ", fn.__name__)
    print(f"{len(fns)} tests passed")
