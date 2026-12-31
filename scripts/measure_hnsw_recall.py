"""Measures the Postgres HNSW vector leg against the exact one on a seeded corpus.

`POSTGRES_VECTOR_SEARCH_MODE=hnsw` answers the vector leg from the HNSW index
instead of scanning every child chunk of the tenant. This script reports what
that trade costs and buys on one database:

* recall: of the parents the exact scan ranks in the top k, how many the HNSW
  path also returns (k = 4, the served top_k, and k = the candidate pool);
* how many candidates each mode returned, and how many HNSW searches fell
  back to the exact scan because the index scan, filtered by tenant after the
  fact, came back short;
* latency per search, p50 and p95, for both modes.

It calls `PostgresVectorStore.search_similarity(use_fts=False)`, so it measures
the code the API runs, not a copy of its SQL.

The corpus is synthetic: one child vector per document, drawn from a mixture
of clusters in 384 dimensions (documents about the same topic sit near each
other, at varying distances). That is enough to compare the two modes on one
corpus. It is not a claim about recall on real embeddings; re-run with a real
corpus before choosing production settings.

Each tenant needs at least `--pool` documents per cluster (count / tenants /
clusters), and the script refuses to run otherwise. With fewer, the exact
top `pool` runs out of related documents and is filled with unrelated ones at
near-zero similarity; no approximate index finds those reliably, and recall
at the pool then measures the recovery of documents that do not matter.
(Seen 2026-12-04: 20,000 documents, 8 tenants, 500 clusters is 5 per tenant
per cluster; recall at 4 was 0.99 and recall at 15 was 0.85.) Measure a seeded
corpus with the same `--count`, `--tenants` and `--clusters` it was seeded with.

`--retire-share 0.3` first marks about that share of every tenant's documents as no
longer in force (docs/governance/document-currency.md). Search drops those after the
index scan, as it drops other tenants' rows, so a corpus that keeps its old versions
gives each index scan fewer usable rows. Run it to see whether the index still fills
the candidate pool on your pgvector version.

Every run asks the planner (EXPLAIN) whether the HNSW read went through the HNSW index,
before and after each tenant's queries, and reports it as `hnsw_plan_uses_index`. With a
small tenant the planner may prefer the tenant's B-tree and a sort: that answer is exact,
and its recall of 1.0 says nothing about the index. So there are two questions, and two ways
to run:

* what a search returns, with the planner left alone (the default). `--require-index` fails
  the run when the planner did not use the index;
* what the index returns when it is used: `--force-index` makes any plan that sorts
  prohibitively expensive on the HNSW store's connections (`enable_sort = off`), so the
  rows have to come from the index in order. This is what a larger tenant gets, where the
  planner does choose the index.

The tables are analysed after a seed or a retirement, so the plan does not change part-way
through a measurement.

Run:
  python scripts/measure_hnsw_recall.py --postgres-dsn postgresql://... --seed --count 100000 --tenants 8
  python scripts/measure_hnsw_recall.py --postgres-dsn postgresql://... --count 100000 --tenants 8 --out result.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.legal_hold import guard_with_own_records  # noqa: E402
from backend.postgres_store import PostgresVectorStore  # noqa: E402

DIMENSIONS = 384


class ClusteredEmbedder:
    """Deterministic 384-dim vectors with neighbourhood structure: each text
    hashes to one of `clusters` topic centres plus noise of a per-text scale,
    so a query has near, middling and far neighbours rather than 100k points
    at one distance."""

    def __init__(self, clusters: int = 500, seed: int = 20261204):
        centres = np.random.default_rng(seed).standard_normal((clusters, DIMENSIONS))
        self._centres = centres / np.linalg.norm(centres, axis=1, keepdims=True)

    def _vec(self, text: str):
        # usedforsecurity=False: a deterministic fingerprint, not a security use.
        digest = int.from_bytes(hashlib.md5((text or "").encode(), usedforsecurity=False).digest(), "big")
        rng = np.random.default_rng(digest)
        scale = 0.01 + 0.05 * rng.random()
        vector = self._centres[digest % len(self._centres)] + scale * rng.standard_normal(DIMENSIONS)
        return (vector / np.linalg.norm(vector)).astype(np.float32)

    def cluster(self, text: str) -> int:
        """Which topic centre `text` was drawn around."""
        digest = int.from_bytes(hashlib.md5((text or "").encode(), usedforsecurity=False).digest(), "big")
        return digest % len(self._centres)

    def embed_chunks(self, chunks):
        return [self._vec(chunk) for chunk in chunks]

    def embed_query(self, query):
        return self._vec(query)


def tenant_ids(count: int, prefix: str) -> list[str]:
    return [f"{prefix}-{i}" for i in range(count)]


def seed(dsn: str, count: int, tenants: list[str], embedder: ClusteredEmbedder, log_every: int) -> float:
    """Inserts `count` one-chunk documents round-robin across `tenants`
    through `add_document`, so the HNSW index is built the way production
    builds it. Returns documents per second."""
    stores = [guard_with_own_records(PostgresVectorStore(dsn=dsn, tenant_id=tenant)) for tenant in tenants]
    started = time.perf_counter()
    try:
        for index in range(count):
            # Under 250 characters, so one parent and one child per document.
            text = f"Load corpus reference document {index}: labor rate schedule and glass endorsement notes."
            stores[index % len(stores)].add_document(
                filename=f"hnsw_doc_{index:06d}.txt", file_type="txt", file_size=len(text),
                text=text, embedding_engine=embedder,
            )
            if log_every and (index + 1) % log_every == 0:
                rate = (index + 1) / (time.perf_counter() - started)
                print(f"seeded {index + 1}/{count} ({rate:.1f} docs/sec)", flush=True)
    finally:
        for store in stores:
            store.close()
    return count / (time.perf_counter() - started)


def retire(dsn: str, tenants: list[str], share: float) -> int:
    """Marks about `share` of each tenant's seeded documents as no longer in force (and the
    rest as in force), chosen by a hash of the filename so a re-run picks the same ones.
    Search leaves retired documents out after the index scan, like the tenant filter, so this
    shows what a corpus with old versions kept in it costs the HNSW path. Returns how many
    documents are now retired."""
    retired = 0
    for tenant in tenants:
        store = PostgresVectorStore(dsn=dsn, tenant_id=tenant)
        try:
            conn = store._connect()
            try:
                retired += conn.execute(
                    # Only rows whose date changes are written: rewriting all of them on every run
                    # bloats the table and moves the planner's statistics between measurements.
                    "WITH wanted AS (SELECT id, CASE WHEN (hashtext(filename) & 1023) < %s THEN DATE '2000-01-01' END AS ends "
                    "FROM documents WHERE tenant_id = %s AND filename LIKE 'hnsw\\_doc\\_%%'), "
                    "changed AS (UPDATE documents d SET effective_to = w.ends FROM wanted w "
                    "WHERE d.id = w.id AND d.effective_to IS DISTINCT FROM w.ends RETURNING 1) "
                    "SELECT (SELECT count(*) FROM wanted WHERE ends IS NOT NULL), (SELECT count(*) FROM changed)",
                    (int(round(share * 1024)), tenant)).fetchone()[0]
                conn.commit()
            finally:
                conn.close()
        finally:
            store.close()
    return retired


def settle_statistics(dsn: str) -> None:
    """ANALYZE the three tables, so the planner's statistics are the same from the first measured
    query to the last. Without it autovacuum analyses the tables some time after a seed or a
    retirement, and the plan can change in the middle of a measurement."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("ANALYZE documents")
        conn.execute("ANALYZE parent_chunks")
        conn.execute("ANALYZE child_chunks")


def pgvector_version(dsn: str) -> str | None:
    import psycopg

    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
    return row[0] if row else None


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))]


def disable_sorts(store: PostgresVectorStore) -> PostgresVectorStore:
    """Sets `enable_sort = off` on every connection `store` opens from now on (call it before the
    store's first query). The planner then cannot answer the HNSW read from the tenant's B-tree
    and a sort, so the rows come from the vector index in order. The results of the store's
    other statements are unchanged; only their plans are."""
    configure = store._configure_connection

    def configure_without_sorts(conn) -> None:
        configure(conn)
        conn.execute("SET enable_sort = off")
        # The penalty on sorts makes every plan look expensive enough to compile; that would add
        # about 100 ms to each query and make the latency figures meaningless.
        conn.execute("SET jit = off")
        conn.commit()

    store._configure_connection = configure_without_sorts
    return store


def measure(dsn: str, tenants: list[str], embedder: ClusteredEmbedder, queries: int, pool: int,
            hnsw_candidates: int, iterative_scan: str | None = None, ef_search: int | None = None,
            force_index: bool = False) -> dict:
    """Runs the same queries through an exact-mode and an hnsw-mode store per
    tenant and compares what comes back."""
    latency = {"exact": [], "hnsw": []}
    returned = {"exact": [], "hnsw": []}
    recall_top4: list[float] = []
    recall_pool: list[float] = []
    recall_related: list[float] = []
    padded = 0
    fallbacks = 0
    plans: list[dict] = []  # the plan of the HNSW read, before and after each tenant's queries
    for tenant in tenants:
        stores = {
            "exact": PostgresVectorStore(dsn=dsn, tenant_id=tenant, vector_search_mode="exact"),
            "hnsw": PostgresVectorStore(dsn=dsn, tenant_id=tenant, vector_search_mode="hnsw",
                                        hnsw_candidates=hnsw_candidates),
        }
        if force_index:
            disable_sorts(stores["hnsw"])
        if iterative_scan:
            stores["hnsw"].hnsw_iterative_scan = iterative_scan
        if ef_search:
            stores["hnsw"].hnsw_ef_search = ef_search
        try:
            for store in stores.values():  # open the pooled connection outside the timings
                store.search_similarity(embedder.embed_query("warm up"), "warm up", top_k=pool, use_fts=False,
                                        candidate_pool=pool)
            warm_up_fallbacks = getattr(stores["hnsw"], "hnsw_exact_fallbacks", 0)
            plans.append(stores["hnsw"].explain_hnsw_scan(embedder.embed_query("plan check"), pool=pool))
            for number in range(queries):
                text = f"load query {number} for {tenant}"
                vector = embedder.embed_query(text)
                ids = {}
                topic = embedder.cluster(text)
                related: list = []
                for mode, store in stores.items():
                    started = time.perf_counter()
                    rows = store.search_similarity(vector, text, top_k=pool, use_fts=False, candidate_pool=pool)
                    latency[mode].append((time.perf_counter() - started) * 1000.0)
                    ids[mode] = [row["id"] for row in rows]
                    returned[mode].append(len(rows))
                    if mode == "exact":
                        related = [row["id"] for row in rows if embedder.cluster(row.get("content", "")) == topic]
                if ids["exact"]:
                    recall_pool.append(len(set(ids["hnsw"]) & set(ids["exact"])) / len(ids["exact"]))
                    top4 = ids["exact"][:4]
                    recall_top4.append(len(set(ids["hnsw"]) & set(top4)) / len(top4))
                    padded += len(related) < len(ids["exact"])
                if related:
                    recall_related.append(len(set(ids["hnsw"]) & set(related)) / len(related))
            fallbacks += getattr(stores["hnsw"], "hnsw_exact_fallbacks", 0) - warm_up_fallbacks
            plans.append(stores["hnsw"].explain_hnsw_scan(embedder.embed_query("plan check"), pool=pool))
        finally:
            for store in stores.values():
                store.close()
    return {
        "queries": len(recall_pool),
        # A recall figure describes the index only if the planner read through it. Asked directly
        # (EXPLAIN), before and after each tenant's queries: with a wide scan and a small tenant the
        # planner may prefer the tenant's B-tree and a sort, which is exact and is not this index.
        "hnsw_plan_uses_index": bool(plans) and all(plan["uses_hnsw_index"] for plan in plans),
        "hnsw_plan": {
            "checks": len(plans),
            "used_hnsw_index": sum(1 for plan in plans if plan["uses_hnsw_index"]),
            "child_chunks_indexes": sorted({name for plan in plans for name in plan["child_chunks_indexes"]}),
            "child_chunks_node_types": sorted({name for plan in plans for name in plan["child_chunks_node_types"]}),
            "ef_search": sorted({plan["ef_search"] for plan in plans}),
            "knn_lim": sorted({plan["knn_lim"] for plan in plans}),
        },
        "hnsw_exact_fallbacks": fallbacks,
        "pool": pool,
        "hnsw_candidates": hnsw_candidates,
        "recall_at_4": round(statistics.fmean(recall_top4), 4) if recall_top4 else None,
        "recall_at_pool": round(statistics.fmean(recall_pool), 4) if recall_pool else None,
        "min_recall_at_pool": round(min(recall_pool), 4) if recall_pool else None,
        # Of the exact scan's results on the query's own topic, how many the HNSW path returned.
        # When a tenant has fewer than `pool` documents in force on a topic, the exact scan pads
        # its results with unrelated documents, which no approximate index is expected to find:
        # `queries_padded` counts those queries, and this figure leaves the padding out.
        "recall_related": round(statistics.fmean(recall_related), 4) if recall_related else None,
        "min_recall_related": round(min(recall_related), 4) if recall_related else None,
        "queries_padded": padded,
        "returned": {mode: {"mean": round(statistics.fmean(values), 2), "min": min(values)}
                     for mode, values in returned.items() if values},
        "latency_ms": {mode: {"p50": round(_percentile(values, 0.50), 2), "p95": round(_percentile(values, 0.95), 2)}
                       for mode, values in latency.items() if values},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--postgres-dsn", required=True, help="Postgres + pgvector DSN (schema at alembic head)")
    parser.add_argument("--count", type=int, default=100_000, help="documents in the corpus")
    parser.add_argument("--tenants", type=int, default=8, help="tenants sharing the tables")
    parser.add_argument("--tenant-prefix", default="hnsw-recall-tenant")
    parser.add_argument("--clusters", type=int, default=500,
                        help="topic clusters in the corpus; keep count / tenants / clusters at or above --pool")
    parser.add_argument("--seed", action="store_true", help="insert the corpus, then measure")
    parser.add_argument("--queries", type=int, default=50, help="queries per measured tenant")
    parser.add_argument("--measure-tenants", type=int, default=4, help="how many of the tenants to query")
    parser.add_argument("--pool", type=int, default=15, help="candidate pool (RERANK_CANDIDATE_POOL)")
    parser.add_argument("--hnsw-candidates", type=int, default=100, help="POSTGRES_HNSW_CANDIDATES")
    parser.add_argument("--retire-share", type=float, default=None,
                        help="before measuring, mark this share (0 to 0.9) of each tenant's seeded documents as "
                             "no longer in force and the rest as in force; omit to leave the corpus as it is")
    parser.add_argument("--iterative-scan", choices=("strict_order", "relaxed_order"), default=None,
                        help="measure this hnsw.iterative_scan mode instead of the store's own (pgvector 0.8.0+)")
    parser.add_argument("--ef-search", type=int, default=None,
                        help="measure with hnsw.ef_search set to this (1 to 1000) instead of the store's own")
    parser.add_argument("--force-index", action="store_true",
                        help="measure the index itself: make sorting plans prohibitively expensive for the HNSW "
                             "store, so the planner cannot answer from the tenant's B-tree and a sort")
    parser.add_argument("--require-index", action="store_true",
                        help="exit 1 when the planner did not read through the HNSW index on every plan check")
    parser.add_argument("--log-every", type=int, default=10_000)
    parser.add_argument("--out", default=None, help="write the result as JSON to this path")
    parser.add_argument("--min-recall", type=float, default=None,
                        help="exit 1 when recall at the pool size is below this")
    parser.add_argument("--min-related-recall", type=float, default=None,
                        help="exit 1 when recall over the query's own topic (padding left out) is below this")
    parser.add_argument("--max-fallback-share", type=float, default=None,
                        help="exit 1 when more than this share of HNSW searches fell back to the exact scan")
    args = parser.parse_args(argv)
    if min(args.count, args.tenants, args.clusters, args.queries, args.pool, args.hnsw_candidates,
           args.measure_tenants) <= 0:
        parser.error("counts must be positive")
    if args.retire_share is not None and not 0 <= args.retire_share <= 0.9:
        parser.error("--retire-share must be between 0 and 0.9")
    # What matters is how many documents in force each tenant has per topic.
    per_tenant_cluster = int(args.count * (1 - (args.retire_share or 0.0))) // (args.tenants * args.clusters)
    if per_tenant_cluster < args.pool:
        parser.error(
            f"{args.count} documents over {args.tenants} tenants and {args.clusters} clusters is "
            f"{per_tenant_cluster} in force per tenant per cluster, fewer than --pool {args.pool}: the exact top "
            f"{args.pool} would be padded with unrelated documents and recall at the pool would measure "
            "those. Lower --clusters or raise --count."
        )

    embedder = ClusteredEmbedder(clusters=args.clusters)
    tenants = tenant_ids(args.tenants, args.tenant_prefix)
    result: dict = {"documents": args.count, "tenants": args.tenants, "clusters": args.clusters,
                    "documents_per_tenant_per_cluster": per_tenant_cluster}
    if args.seed:
        result["seed_docs_per_second"] = round(seed(args.postgres_dsn, args.count, tenants, embedder, args.log_every), 1)
    if args.retire_share is not None:
        result["retire_share"] = args.retire_share
        result["retired_documents"] = retire(args.postgres_dsn, tenants, args.retire_share)
    if args.seed or args.retire_share is not None:
        settle_statistics(args.postgres_dsn)
        # Fewer documents in force per topic means more queries whose exact results are padded
        # with unrelated documents: read `recall_related`, not `recall_at_pool`, for this run.
    result.update(measure(args.postgres_dsn, tenants[: args.measure_tenants], embedder, args.queries, args.pool,
                          args.hnsw_candidates, args.iterative_scan, args.ef_search, args.force_index))
    result["index_forced"] = args.force_index
    result["iterative_scan"] = args.iterative_scan or PostgresVectorStore.hnsw_iterative_scan
    result["ef_search_override"] = args.ef_search
    result["pgvector"] = pgvector_version(args.postgres_dsn)
    result["hnsw_fallback_share"] = round(result["hnsw_exact_fallbacks"] / max(1, result["queries"]), 4)
    text = json.dumps(result, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    if args.require_index and not result["hnsw_plan_uses_index"]:
        print("FAIL: the planner did not read through the HNSW index on every check "
              f"({result['hnsw_plan']}), so the recall figures do not describe the index", file=sys.stderr)
        return 1
    if args.min_recall is not None and (result["recall_at_pool"] or 0.0) < args.min_recall:
        print(f"FAIL: recall at pool {result['recall_at_pool']} is below {args.min_recall}", file=sys.stderr)
        return 1
    if args.min_related_recall is not None and (result["recall_related"] or 0.0) < args.min_related_recall:
        print(f"FAIL: recall on the query's own topic {result['recall_related']} is below {args.min_related_recall}",
              file=sys.stderr)
        return 1
    if args.max_fallback_share is not None and result["hnsw_fallback_share"] > args.max_fallback_share:
        print(f"FAIL: {result['hnsw_fallback_share']:.0%} of HNSW searches fell back to the exact scan "
              f"(limit {args.max_fallback_share:.0%})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
