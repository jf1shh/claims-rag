"""Pre-download the two local models ClaimsRAG needs.

The app deliberately forces offline mode (HF_HUB_OFFLINE=1 in backend/app.py),
so on a fresh machine the models must already be in the Hugging Face cache or
the server refuses to start. Run this once after installing requirements:
`.venv/bin/python scripts/precache_models.py`

With EMBEDDING_MODEL_REVISION / RERANKER_MODEL_REVISION set, exactly that published
version of each model is downloaded, and the application loads the same one when it runs
with the same settings. The Dockerfile sets both (docs/governance/model-register.md).
"""
import os

MODELS = [
    ("sentence-transformers/all-MiniLM-L6-v2", "EMBEDDING_MODEL_REVISION"),
    ("cross-encoder/ms-marco-MiniLM-L-6-v2", "RERANKER_MODEL_REVISION"),
]


def plan(environ=os.environ):
    """[(model name, revision or None)] for what this script will download."""
    return [(name, environ.get(variable, "").strip() or None) for name, variable in MODELS]


if __name__ == "__main__":
    from sentence_transformers import CrossEncoder, SentenceTransformer

    for name, revision in plan():
        pinned = {"revision": revision} if revision else {}
        print(f"Pre-caching {name}{' at ' + revision if revision else ''} ...", flush=True)
        if name.startswith("cross-encoder"):
            CrossEncoder(name, **pinned)
        else:
            SentenceTransformer(name, **pinned)
    print("Model cache ready — the app can now start in offline mode.")
