"""Is the corpus embedded by the model this deployment is configured to query with?

A query vector and a document vector can only be compared when the same model produced
both. The stores record, per document, the id of the model that embedded it
(`rag_engine.embedding_model_id`: `name@revision`). This module compares those records
with the configured model:

    current      recorded with the configured model
    other_model  recorded with a different one: its vectors are searched with queries
                 they cannot be compared to, and nothing else would report it
    unrecorded   indexed before the model was recorded (2026-12-04), or by an engine that
                 declares no id. Not known to be wrong, so it is reported and allowed.

Outside development and test, the application refuses to start while any document is
recorded with another model. `scripts/reembed_documents.py` brings the corpus to the
configured model. See docs/governance/model-register.md.
"""
import logging

from backend.rag_engine import embedding_model_id

log = logging.getLogger(__name__)

_MAX_NAMES = 5


class MixedEmbeddingModels(RuntimeError):
    """Documents in the store were embedded by a model other than the configured one."""


def configured_model_id(settings):
    return embedding_model_id(getattr(settings, "embedding_model", None),
                              getattr(settings, "embedding_model_revision", None))


def corpus_report(vector_store, configured_id) -> dict:
    """Counts the store's documents by whether their recorded model is the configured one.
    One grouped count over `documents`; no vector is read."""
    counts = vector_store.embedding_model_counts()
    other = {model: count for model, count in counts.items() if model is not None and model != configured_id}
    return {
        "configured_model": configured_id,
        "documents": {
            "current": int(counts.get(configured_id, 0)) if configured_id is not None else 0,
            "other_model": int(sum(other.values())),
            "unrecorded": int(counts.get(None, 0)),
        },
        "other_models": sorted(other)[:_MAX_NAMES],
        "consistent": not other,
    }


def check_at_startup(settings, vector_store) -> dict | None:
    """Raises MixedEmbeddingModels outside development and test when the store holds documents
    recorded with another model; logs a warning there instead. Returns the report, or None when
    the store could not be asked: an unreachable database is the readiness probe's to report,
    and must not turn into a restart loop here."""
    configured = configured_model_id(settings)
    try:
        report = corpus_report(vector_store, configured)
    except NotImplementedError:
        return None
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.warning("embedding model check skipped: the store could not be read (%s)", type(exc).__name__)
        return None
    documents = report["documents"]
    if documents["unrecorded"]:
        log.warning(
            "%d document(s) have no embedding model recorded (indexed before 2026-12-04). They are searched "
            "as they are. scripts/reembed_documents.py can record or re-embed them.", documents["unrecorded"])
    if report["consistent"]:
        return report
    message = (
        f"{documents['other_model']} document(s) were embedded by another model "
        f"({', '.join(report['other_models'])}) than the configured {configured}. Their vectors cannot be "
        "compared with this deployment's queries. Run scripts/reembed_documents.py --apply with this "
        "configuration, or restore the previous EMBEDDING_MODEL / EMBEDDING_MODEL_REVISION.")
    if getattr(settings, "app_env", "development") in {"development", "test"}:
        log.warning("%s", message)
        return report
    raise MixedEmbeddingModels(message)
