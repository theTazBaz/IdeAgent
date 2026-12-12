"""
pipeline/eval/calibrate.py
==========================
Re-measure the cosine-similarity bands behind the low-confidence threshold
(rag.LOW_SIMILARITY) and the cosine rescaling range, on the CURRENT database.

    python -m pipeline.eval.calibrate

Groups (top-1 cosine of each query's shortlist):
  nonsense        10 fixed off-topic strings, searched as raw text      (local embedding + DB read)
  open question   cached queries that name no reference, raw query
  found reference cached queries whose reference is in the DB, rewritten query
  missing, no live  reference not in the DB, falling back to the raw query
  missing, + live   same queries after the live lookup

Needs cache.json from `python -m pipeline.eval.make_pool`. Read-only; no LLM calls.
Writes calibration.json (the numbers behind the report's Fig. 6).
"""
from __future__ import annotations

import json
from statistics import median

from pipeline import db, rag, search_db
from pipeline.eval import harness

NONSENSE = [
    "asdf qwerty zxcv", "best pizza toppings", "how to change a car tyre", "weather in Paris tomorrow",
    "xkcd purple monkey dishwasher", "tax filing deadline for freelancers", "lorem ipsum dolor sit amet",
    "football world cup fixtures", "recipe for banana bread", "cheap flights to Goa",
]


def top1(results: list[dict]) -> float | None:
    return results[0]["similarity"] if results else None


def groups_from_cache(cache: dict) -> dict[str, list[float]]:
    g: dict[str, list[float]] = {"open question": [], "found reference": [], "missing, no live": [], "missing, + live": []}
    for rec in cache.values():
        if "scores" not in rec:
            continue
        v, ref = rec["variants"], rec["intent"].get("reference_entity")
        if not ref:
            g["open question"].append(top1(v["naive"]["results"]))
        elif v["rewrite"]["entity_source"] == "database":
            g["found reference"].append(top1(v["rewrite"]["results"]))
        else:
            g["missing, no live"].append(top1(v["rewrite"]["results"]))
            g["missing, + live"].append(top1(v["rewrite+live"]["results"]))
    return {k: [x for x in xs if x is not None] for k, xs in g.items()}


def main() -> None:
    cache = harness.load_json(harness.CACHE_PATH, {})
    conn = db.get_conn()
    conn.rollback()
    conn.set_session(readonly=True)
    try:
        nonsense = [top1(search_db.vector_search(conn, q, top_k=5)) for q in NONSENSE]
    finally:
        conn.close()

    g = {"nonsense": nonsense, **groups_from_cache(cache)}
    thr = rag.LOW_SIMILARITY
    print(f"\nTop-1 cosine by group on the current database  (threshold {thr}, rescale {rag.COS_FLOOR}-{rag.COS_CEIL})\n")
    print(f"{'group':20}{'n':>4}{'min':>8}{'median':>8}{'max':>8}{'below thr':>12}")
    out = {}
    for name, xs in g.items():
        if not xs:
            print(f"{name:20}{0:>4}   (no queries yet)")
            continue
        below = sum(x < thr for x in xs) / len(xs)
        print(f"{name:20}{len(xs):>4}{min(xs):8.3f}{median(xs):8.3f}{max(xs):8.3f}{below:11.0%}")
        out[name] = {"n": len(xs), "min": round(min(xs), 4), "median": round(median(xs), 4),
                     "max": round(max(xs), 4), "share_below_threshold": round(below, 3), "values": [round(x, 4) for x in xs]}

    answerable = [x for k in ("open question", "found reference") for x in g.get(k, [])]
    if answerable and nonsense:
        gap = (max(nonsense) + min(answerable)) / 2
        print(f"\nHighest nonsense top-1: {max(nonsense):.3f}   lowest answerable top-1: {min(answerable):.3f}"
              f"   midpoint: {gap:.3f}")
        if max(nonsense) >= min(answerable):
            print("  -> the groups overlap: no single threshold separates them cleanly.")
        out["suggested_midpoint"] = round(gap, 4)
    harness.save_json(harness.EVAL_DIR / "calibration.json", out)
    print(f"\nWrote {harness.EVAL_DIR / 'calibration.json'}")


if __name__ == "__main__":
    main()
