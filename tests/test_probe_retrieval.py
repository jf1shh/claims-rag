from scripts.probe_retrieval import _expected, _facts, summarize


def test_facts_are_the_reference_numbers_without_thousands_separators():
    assert _facts("Capped at $5,000; the $3,500 receipt and 30 days.") == ["30", "3500", "5000"]


def test_expected_accepts_a_single_source_a_list_or_none():
    assert _expected({"source": "a.pdf"}) == ["a.pdf"]
    assert _expected({"source": ["a.pdf", "b.pdf"]}) == ["a.pdf", "b.pdf"]
    assert _expected({"source": None}) == []


def test_summary_counts_unranked_sources_as_misses():
    rows = [
        {"ranks": {"a.pdf": 1}, "served": True, "facts": 2, "facts_found": 2},
        {"ranks": {"b.pdf": None}, "served": False, "facts": 2, "facts_found": 0},
    ]
    s = summarize(rows, top_k=15)
    assert s["all_sources_in_top4"] == 1
    assert s["all_sources_served_at_top_k4"] == 1
    assert s["mrr"] == 0.5
    assert s["missing"] == 1
    assert s["fact_recall"] == 0.5


def test_summary_counts_rows_where_a_distractor_outranks_the_source():
    rows = [
        {"ranks": {"a.pdf": 2}, "served": True, "facts": 1, "facts_found": 1, "distractor_outranks": True},
        {"ranks": {"b.pdf": 1}, "served": True, "facts": 1, "facts_found": 1, "distractor_outranks": False},
    ]
    assert summarize(rows, top_k=15)["distractor_outranks"] == 1


def test_hard_rows_are_well_formed_and_their_documents_exist():
    import os

    from eval.golden_hard_queries import HARD_GOLDEN_QUERIES
    from eval.golden_queries import GOLDEN_QUERIES
    from scripts.probe_retrieval import _expected

    hard_dir = os.path.join(os.path.dirname(__file__), "..", "eval", "hard_corpus")
    extra = set(os.listdir(hard_dir))
    # The original corpus (rag_store.db) is not in git, so the originals are the
    # documents the original golden rows already name.
    original = {name for r in GOLDEN_QUERIES for name in _expected(r)}
    ids = [r["id"] for r in HARD_GOLDEN_QUERIES]
    assert len(ids) == len(set(ids))
    for row in HARD_GOLDEN_QUERIES:
        assert row["query"] and row["reference"] and _expected(row)
        assert row["kind"] in {"near-miss", "multi-source", "paraphrase"}
        for name in _expected(row):
            assert name in extra or name in original, f"{row['id']}: unknown source {name}"
        for name in row.get("avoid", []):
            assert name not in _expected(row)
            if name.endswith(".txt"):
                assert name in extra
            else:
                assert name in original, f"{row['id']}: unknown avoid {name}"


def test_facts_match_whole_numbers_only():
    from scripts.probe_retrieval import _fact_in

    assert _fact_in("8", "a rate of 8% applies")
    assert not _fact_in("8", "a rate of 18% or 2008")
    assert not _fact_in("15", "up to 150 miles")
    assert not _fact_in("5", "within 0.5 days")
    assert _fact_in("0.60", "pays 0.60 per mile")
    assert _fact_in("5000", "capped at 5000.")


def test_superseded_editions_say_so_in_their_own_text_and_name_a_real_replacement():
    import os

    from eval.golden_hard_queries import HARD_GOLDEN_QUERIES, SUPERSEDED_EDITIONS
    from scripts.probe_retrieval import _expected

    hard_dir = os.path.join(os.path.dirname(__file__), "..", "eval", "hard_corpus")
    avoided = {name for row in HARD_GOLDEN_QUERIES for name in row.get("avoid", [])}
    sources = {name for row in HARD_GOLDEN_QUERIES for name in _expected(row)}
    assert len(SUPERSEDED_EDITIONS) == 3
    for filename, currency in SUPERSEDED_EDITIONS.items():
        with open(os.path.join(hard_dir, filename), encoding="utf-8") as handle:
            text = handle.read()
        assert f"Superseded effective {currency['effective_to']}" in text
        assert filename in avoided, f"{filename} is not a near-miss of any hard row"
        assert currency["superseded_by"] in sources
        assert filename not in sources  # no hard row expects a superseded edition as its answer


def test_given_the_superseded_editions_are_retired_then_no_hard_row_retrieves_one(tmp_path):
    import os

    from backend.rag_engine import SQLiteVectorStore
    from eval.golden_hard_queries import HARD_GOLDEN_QUERIES, SUPERSEDED_EDITIONS
    from scripts.probe_retrieval import add_extra_docs, avoided_in_results, probe, retire_superseded
    from scripts.seed_retrieval_load_corpus import _FakeEmbedder

    hard_dir = os.path.join(os.path.dirname(__file__), "..", "eval", "hard_corpus")
    store = SQLiteVectorStore(db_path=str(tmp_path / "probe.db"), storage_dir=str(tmp_path / "docs"))
    embedder = _FakeEmbedder()
    add_extra_docs(hard_dir, store, embedder)
    # Stand-ins for the editions in force, which live in the original corpus (not in git).
    rows = [row for row in HARD_GOLDEN_QUERIES if set(row.get("avoid", [])) & set(SUPERSEDED_EDITIONS)]
    for row in rows:
        for name in ([row["source"]] if isinstance(row["source"], str) else row["source"]):
            if store.get_document_metadata(name, None) is None:
                store.add_document(name, name.rsplit(".", 1)[-1], 10, row["reference"], embedder)

    def retired_seen(results):
        return sum(1 for r in results if any(r["avoid_ranks"].get(name) is not None for name in SUPERSEDED_EDITIONS))

    before = probe(store, embedder, None, 15, 15, rows)
    assert len(rows) == 5 and retired_seen(before) == 5  # keyword search finds every superseded edition

    assert retire_superseded(store) == sorted(SUPERSEDED_EDITIONS)
    after = probe(store, embedder, None, 15, 15, rows)

    assert retired_seen(after) == 0 and avoided_in_results(after) == 0
    assert all(r["distractor_outranks"] is False for r in after)
    listed = {d["filename"]: d for d in store.get_all_documents()}
    assert listed["SOP_Vehicle_Storage_Fees_2025.txt"]["currency"] == "retired"
    assert listed["SOP_Vehicle_Storage_Fees_2025.txt"]["superseded_by"] == "SOP_Vehicle_Storage_Fees.txt"

